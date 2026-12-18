import argparse
import os
import re
import sys
import time
import traceback

from . import util
from .util import detail, log


# Bump when the form engine learns to get past something it used to stop on, so applications
# that stopped for that reason are tried again instead of waiting out the re-apply window.
def is_preview():
    """A dry run GitHub starts for a pull request: it checks code changes and must not message the user
    (its 'DRY RUN' daily logs looked as if the real bot had stopped applying)."""
    return os.environ.get("GITHUB_EVENT_NAME") == "pull_request"


FORM_ENGINE = 4  # bump when form filling improves: forms that stopped on a question are retried


def run(args):
    from playwright.sync_api import sync_playwright

    from . import notify, report
    from .cover import cover_letter
    from .apply import PENDING, abandon_pending, resolve_pending, apply_to, apply_url
    from .config import ROOT, load_config, load_profile
    from .llm import make_llm
    from .match import select
    from .models import Outcome
    from .render import render_letter_pdf, render_resume
    from .sources import crawl
    from .state import State
    from .tailor import tailor

    cfg = load_config()
    profile = load_profile(args.demo)
    acfg = dict(cfg["apply"], llm_answer_questions=cfg["llm"].get("answer_questions", True))
    dry = bool(acfg.get("dry_run", True) or args.dry_run or args.demo or os.environ.get("JOBBOT_DRY_RUN") == "1")
    out_dir = os.path.join(ROOT, "out")
    os.makedirs(out_dir, exist_ok=True)
    state = State(os.path.join(ROOT, ".state", "demo.enc" if args.demo else "state.enc"), profile["state_key"])
    acfg["memory"] = state.meta.setdefault("answers", {})   # remembered multiple-choice answers
    from .apply import with_learned
    if not args.demo:
        # answers you gave on the dashboard (encrypted files committed to dashboard/answers/)
        from . import inbox
        inbox.collect(os.path.join(ROOT, "dashboard", "answers"), profile["state_key"], state)
    profile = with_learned(profile, state.meta.get("learned"))  # answers you typed once (laptop or dashboard)
    llm = make_llm(cfg["llm"], profile)
    log(f"mode: {'DRY RUN' if dry else 'LIVE'}{' (demo profile)' if args.demo else ''}; "
        f"llm: {'on' if llm.enabled else 'off'}; remembered jobs: {len(state.jobs)}")

    reapply = int(acfg.get("reapply_after_days", 0) or 0)
    # Fingerprint of what the bot can answer. A form that stopped on a question is tried again
    # as soon as this changes - i.e. after you add the answer - instead of waiting a week.
    import hashlib
    import json
    def fingerprint():
        # includes whether the AI is answering right now: a form that stopped while the AI was
        # down is tried again on the first run where it is back
        return hashlib.sha256(json.dumps([profile.get("answers"), llm.enabled, FORM_ENGINE], sort_keys=True,
                                         default=str).encode()).hexdigest()[:16]

    from .apply import rule_answer
    from .state import AI_MISSED

    def job_sig(job, questions):
        # What the bot would answer now to the questions this form stopped on: a form waiting for
        # you is tried again when one of ITS questions gets an answer, not when any answer changes.
        jp = with_learned(profile, (state.meta.get("learned_by_job") or {}).get(job.key))
        return "q:" + hashlib.sha256(json.dumps([[rule_answer(q, jp, job) for q in questions], FORM_ENGINE],
                                                default=str).encode()).hexdigest()[:16]

    def stop_sig(job, outcome):
        if outcome.status != "needs_answers" or not outcome.unanswered:
            return fingerprint()
        return AI_MISSED if outcome.ai_missed else job_sig(job, list(outcome.unanswered)[:12])

    sig = fingerprint()
    picks = select(crawl(cfg["sources"]), profile, cfg, lambda job: state.seen(job, reapply, sig, job_sig))
    log(f"new matching jobs: {len(picks)}")
    from .insights import skills_gap
    gap = skills_gap(picks, profile)

    # The quota is a number of COMPLETED applications, not attempts: a form that stops on a
    # question does not count, and the bot moves straight on to the next best job.
    daily = int(acfg.get("target_per_day", acfg.get("target_per_run", acfg.get("max_per_run", 29))))
    # The workflow is scheduled several times a day because GitHub sometimes drops or delays a
    # scheduled run. Runs share one daily quota: a later run only does what is still missing.
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3600 * float(acfg.get("utc_offset_hours", 0))))
    day = state.meta.get("day") or {}
    done_today = int(day.get("completed", 0)) if day.get("date") == today else 0
    counted = not dry and not args.limit            # previews and dry runs do not use up the day
    target = args.limit or (max(0, daily - done_today) if counted else daily)
    if counted and target == 0:
        log(f"today's quota is already met ({done_today} of {daily}); nothing to do")
        return
    max_attempts = int(target * float(acfg.get("attempt_factor", 3)))
    max_manual = args.limit or int(acfg.get("max_manual_per_run", 10))
    per_company, completed, attempts, n_manual = {}, 0, 0, 0

    results = []
    started, budget = time.time(), 60 * float(acfg.get("max_minutes", 70))
    file_name = re.sub(r"\W+", "_", profile["name"]).strip("_") + "_Resume.pdf"
    letter_name = file_name.replace("_Resume.pdf", "_Cover_Letter.pdf")
    with sync_playwright() as pw:
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")  # honour a corporate/sandbox proxy
        browser = pw.chromium.launch(executable_path=os.environ.get("JOBBOT_CHROMIUM") or None,
                                     proxy={"server": proxy} if proxy else None)
        context = browser.new_context(locale="en-US", viewport={"width": 1280, "height": 1600})
        n = 0

        def settle(done):
            """Record forms that finished (or gave up) waiting for their emailed code."""
            nonlocal completed
            for wjob, wout in done:
                for i, row in enumerate(results):
                    if row[0].key == wjob.key:
                        results[i] = (row[0], wout) + tuple(row[2:])
                completed += wout.status == "submitted"
                if not dry:
                    state.record(wjob, wout.status, fingerprint())
                    state.save()

        for job in picks:
            auto_open = completed < target and attempts < max_attempts
            if not auto_open and n_manual >= max_manual:
                break  # quota met (or attempts used up) and the manual list is full
            company = job.company.lower()
            if per_company.get(company, 0) >= acfg.get("max_per_company", 2):
                continue
            auto = apply_url(job) is not None
            if (auto and not auto_open) or (not auto and n_manual >= max_manual):
                continue
            if time.time() - started > budget:
                # Leave time to save state and upload the report; the rest is picked up next run.
                log(f"time budget reached after {n} jobs; remaining jobs wait for the next run")
                break
            per_company[company] = per_company.get(company, 0) + 1
            attempts, n_manual, n = attempts + auto, n_manual + (not auto), n + 1
            detail(f"[{n}] {job.title} @ {job.company} ({job.source}, score {job.score})")
            pdf, letter_pdf, used_llm = None, None, False
            try:
                # "Apply yourself" packets use keyword tailoring unless asked otherwise: the free AI
                # quota is small and is better spent on forms the bot can actually complete.
                ai = llm if auto or acfg.get("ai_for_manual", False) else None
                # With the user's own LaTeX resume (tailored only by bold) the model's bullet ordering is
                # never used, so that call would only buy a cover letter. Free tiers give ~50 calls a day:
                # keep them for the form questions that decide whether an application can be submitted.
                if profile.get("resume_tex") and not acfg.get("ai_cover_letters", False):
                    ai = None
                tailored, used_llm = tailor(profile, job, ai)
                job_dir = os.path.join(out_dir, f"{n:02d}_" + re.sub(r"\W+", "_", job.company)[:30])
                os.makedirs(job_dir, exist_ok=True)
                pdf = render_resume(browser, profile, tailored, job, os.path.join(job_dir, file_name))
                letter, _ = cover_letter(profile, tailored, job, ai)
                with open(os.path.join(job_dir, "cover_letter.txt"), "w") as f:
                    f.write(letter)
                if auto and not dry:
                    state.record(job, "attempting")
                    state.save()
                letter_pdf = render_letter_pdf(browser, tailored, letter, os.path.join(job_dir, letter_name))
                shot = os.path.join(job_dir, "form.png")
                job_profile = with_learned(profile, (state.meta.get("learned_by_job") or {}).get(job.key))  # this job's own answers
                outcome = apply_to(context, job, job_profile, pdf, acfg, llm, dry, cover=(letter_pdf, letter), shot=shot) if auto else \
                    Outcome("manual", "site is not auto-appliable")
            except Exception as e:  # noqa: BLE001
                outcome = Outcome("error", type(e).__name__)
            if outcome.status in ("submitted", "dry_run_ok", "ineligible") and pdf:
                # keep screenshots only where they help: forms that stopped or misbehaved
                try:
                    os.remove(os.path.join(os.path.dirname(pdf), "form.png"))
                except OSError:
                    pass
            detail(f"   -> {outcome.status}: {outcome.detail}" + "".join(f"\n      ? {q}" for q in outcome.unanswered))
            results.append((job, outcome, pdf, used_llm))
            completed += outcome.status in ("submitted", "dry_run_ok")
            if not dry:
                state.record(job, outcome.status, stop_sig(job, outcome))
                if outcome.unanswered:  # so the dashboard can ask them later, even after newer runs
                    state.jobs[job.key]["questions"] = list(outcome.unanswered)[:12]
                state.save()  # after every job, so a later crash loses nothing
                if acfg.get("alert_each", False):  # off by default: at 30 a day the daily log is enough
                    notify.alert(profile, job, outcome, [x for x in (pdf, letter_pdf) if x], state)
                if auto:
                    time.sleep(acfg.get("delay_seconds", 20))
            settle(resolve_pending())  # forms whose emailed code has arrived meanwhile
        if PENDING:
            log(f"waiting for {len(PENDING)} emailed code(s) before finishing")
            settle(resolve_pending(wait=240))
        settle(abandon_pending())
        browser.close()

    counts = {}
    for _, o, _, _ in results:
        counts[o.status] = counts.get(o.status, 0) + 1
    summary = {"submitted": counts.get("submitted", 0),
               "todo": sum(v for k, v in counts.items() if k not in ("submitted", "dry_run_ok", "ineligible"))}
    asked = state.meta.setdefault("unanswered", {})         # how often each open question has come up
    for _, o, _, _ in results:
        for q in o.unanswered:
            asked[q] = asked.get(q, 0) + 1
    if llm.gave_up:
        log("AI stopped answering during this run: resumes fell back to keyword tailoring and open questions were left for manual input")
    text = report.build(results, dry, out_dir, asked, ai_down=llm.gave_up)
    report.dashboard(state, results, dry, out_dir, gap)
    if acfg.get("public_badge", True) and not args.demo:
        report.badge(state, dry, os.path.join(ROOT, ".state", "badge.json"))
    log("results: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing to do"))
    from . import mailcode
    if mailcode.summary():
        log(mailcode.summary())
    if counted:
        state.meta["day"] = {"date": today, "completed": done_today + completed}
    log(f"quota: {completed} of {target} completed in {attempts} attempts"
        + (f" (today so far: {done_today + completed} of {daily})" if counted else "")
        + ("" if completed >= target else " - ran out of matching jobs, attempts or time"))
    log(f"resumes tailored by LLM: {sum(1 for r in results if r[3])}/{len(results)}; "
        f"model calls answered: {llm.answered}/{llm.calls}; took {int((time.time() - started) / 60)} min")
    if util.VERBOSE:
        print(text, file=sys.stderr)

    if not args.demo and os.environ.get("JOBBOT_SITE") == "1":
        # The private dashboard on GitHub Pages: built before the files are zipped away.
        from . import site
        from .apply import apply_url
        try:
            site.build(results, state, profile, os.path.join(ROOT, "site"), site.load_registration(),
                       run={"submitted": completed, "attempts": attempts, "today": done_today + completed if counted else completed,
                            "target": daily if counted else target, "mode": "dry run" if dry else "live",
                            "minutes": int((time.time() - started) / 60), "ai_calls": llm.calls, "ai_answered": llm.answered},
                       apply_url=apply_url)
        except Exception as e:  # noqa: BLE001 - the dashboard must never cost a run its results
            log(f"dashboard not built: {type(e).__name__}")
    if not args.demo:
        report.encrypt_zip(out_dir, profile["state_key"])
        if is_preview():
            log("pull-request preview: no daily log or email (they are for real runs only)")
        elif notify.daily_log(profile, results, dry, sum(1 for r in results if r[3]), state, quota=(done_today + completed if counted else completed, daily if counted else target, attempts),
                              ai_down=llm.gave_up):
            log("daily log sent to phone")
        state.save()  # dry runs record no jobs, so this only keeps settings such as the Telegram chat
        if profile.get("smtp") and results and not is_preview():
            try:
                report.send_email(profile["smtp"], text, results, summary)
                log("report emailed")
            except Exception as e:  # noqa: BLE001
                log(f"email failed: {type(e).__name__}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### jobbot ({'dry run' if dry else 'live'})\n\n| outcome | count |\n|---|---|\n"
                    + "".join(f"| {k} | {v} |\n" for k, v in sorted(counts.items()))
                    + "\nDetails are in the encrypted `jobbot-report` artifact (password = your `state_key`).\n")


def main():
    ap = argparse.ArgumentParser(prog="jobbot")
    ap.add_argument("--demo", action="store_true", help="use profile.example.yml, never submit, verbose output")
    ap.add_argument("--dry-run", action="store_true", help="fill forms but never submit")
    ap.add_argument("--limit", type=int, default=0, help="cap jobs handled this run")
    args = ap.parse_args()
    if args.demo:
        util.VERBOSE = True
    try:
        run(args)
    except Exception as e:  # noqa: BLE001
        if util.VERBOSE:
            raise
        # Logs of a public repo are public: print where it failed, never the message (it may hold personal data).
        frames = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno}" for f in reversed(traceback.extract_tb(e.__traceback__)[-4:]))
        log(f"fatal: {type(e).__name__} at {frames}")
        sys.exit(1)


if __name__ == "__main__":
    main()
