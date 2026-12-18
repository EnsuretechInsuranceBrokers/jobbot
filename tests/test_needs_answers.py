"""Fewer forms stopping on questions: answers you gave once are found again under other wording,
acceptance statements are answered like consent boxes, and stopped forms are retried exactly when
something changed for them."""
import os

from jobbot.apply import llm_answers, question_sig, rule_answer, with_learned
from jobbot.state import AI_MISSED, State

from test_apply import pdf, run  # noqa: F401 - fixture


def test_answer_found_again_under_other_wording(profile):
    p = with_learned(profile, {"Have you previously interviewed with our company?": "No"})
    assert rule_answer("Previously interviewed with the company? *", p) == "No"
    assert rule_answer("Have you previously interviewed with our partner company?", p) is None
    assert rule_answer("Have you never previously interviewed with our company?", p) is None
    # one job's own answer beats the general one
    job_p = with_learned(p, {"Previously interviewed with the company": "Yes"})
    assert rule_answer("Have you previously interviewed with this company?", job_p) == "Yes"
    assert question_sig("Why?") is None  # too short to match loosely


def test_your_patterns_still_win(profile):
    profile["answers"]["willing to relocate"] = "Yes"
    p = with_learned(profile, {"Would you be willing to relocate?": "No"})
    assert rule_answer("Are you willing to relocate?", p) == "Yes"


def test_llm_answers_reports_when_the_ai_did_not_reply(profile, job):
    q = [{"jb": "a1", "label": "Why us?"}]

    class Down:
        enabled = True

        def ask(self, *a, **k):
            return None

    status = {}
    assert llm_answers(Down(), q, profile, job, {}, status) == {} and status["missed"]

    class Up(Down):
        def ask(self, *a, **k):
            return {"a1": None}  # the facts do not answer it: that is for you, not a retry

    status = {}
    llm_answers(Up(), q, profile, job, {}, status)
    assert not status.get("missed")

    status = {}
    llm_answers(None, q, profile, job, {}, status)  # AI answering is switched off: nothing to wait for
    assert not status.get("missed")


def test_stopped_form_retried_only_when_its_questions_change(tmp_path, job):
    s = State(str(tmp_path / "s.enc"), "k")
    answers = {"Q1": None}

    def job_sig(j, questions):
        return "q:" + str([answers.get(q) for q in questions])

    s.record(job, "attempting")
    s.record(job, "needs_answers", job_sig(job, ["Q1"]))
    s.jobs[job.key]["questions"] = ["Q1"]
    for _ in range(5):  # other answers change, global fingerprint changes: still waits for its own
        assert s.seen(job, 0, sig=f"other{_}", job_sig=job_sig)
    answers["Q1"] = "Yes"
    assert not s.seen(job, 0, sig="x", job_sig=job_sig)


def test_form_stopped_while_ai_down_is_retried_a_few_times(tmp_path, job):
    s = State(str(tmp_path / "s.enc"), "k")
    sig = lambda j, q: "q:same"  # noqa: E731
    for n in range(3):
        s.record(job, "attempting")
        s.record(job, "needs_answers", AI_MISSED)
        s.jobs[job.key]["questions"] = ["Q1"]
        assert s.seen(job, 0, "x", sig) == (n == 2), n
    s.record(job, "attempting")
    s.record(job, "needs_answers", "q:same")  # the AI replied (null): now it waits for you
    s.jobs[job.key]["questions"] = ["Q1"]
    assert s.seen(job, 0, "x", sig) and "misses" not in s.jobs[job.key]


FORM = """<!doctype html><html><body><form id="f">
<label for="n">Full name *</label><input id="n" required>
<label for="e">Email *</label><input id="e" type="email" required>
<label for="r">Resume *</label><input id="r" type="file" required>
<fieldset><legend>I understand this application is reviewed by a person and confirm the information I provide is accurate *</legend>
  <label><input type="radio" name="stmt" value="yes" required> Yes</label>
  <label><input type="radio" name="stmt" value="no"> No</label></fieldset>
<label for="ack">Do you acknowledge that we may contact you by text message? *</label>
<select id="ack" required><option value="">Select...</option><option>Yes, I acknowledge</option><option>No</option></select>
<SLOT>
<button type="submit">Submit application</button></form>
<script>document.getElementById('f').addEventListener('submit', ev => { ev.preventDefault();
  const r = document.querySelector('input[name=stmt]:checked');
  sessionStorage.setItem('data', JSON.stringify({stmt: r ? r.value : '', ack: document.getElementById('ack').value}));
  location.href = 'thanks.html'; });</script></body></html>"""


def test_acceptance_statements_are_answered_like_consent(browser, profile, job, pdf):  # noqa: F811
    outcome, data = run(browser, None, profile, job, pdf, html=FORM.replace("<SLOT>", ""))
    assert outcome.status == "submitted", outcome
    assert data == {"stmt": "yes", "ack": "Yes, I acknowledge"}


def test_statements_about_you_are_never_assumed(browser, profile, job, pdf):  # noqa: F811
    slot = """<fieldset><legend>Do you acknowledge that you hold a valid Narnian driving licence? *</legend>
      <label><input type="radio" name="auth" value="yes" required> Yes</label>
      <label><input type="radio" name="auth" value="no"> No</label></fieldset>"""
    outcome, _ = run(browser, None, profile, job, pdf, html=FORM.replace("<SLOT>", slot))
    assert outcome.status == "needs_answers"
    assert any("Narnia" in q for q in outcome.unanswered)
