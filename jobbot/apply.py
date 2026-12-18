"""Fill and submit application forms on Greenhouse, Lever and Ashby.

The filler is label-driven rather than tied to one site's markup: it lists the
form's questions, answers them from the profile, and submits only when every
required question has an answer. CAPTCHAs and email-verification codes are
never worked around - those applications are handed back to the human.
"""
import json
import re
import time

from .models import Outcome
from .tailor import grounded
from .util import detail, norm

CONFIRM = re.compile(r"thank you|thanks for applying|application (has been|was) (received|submitted)|"
                     r"(we('ve| have)|i've) received your application|successfully (submitted|applied)|"
                     r"application submitted|application received", re.I)
VERIFY = re.compile(r"(verification|security) code|verify your email|enter the code", re.I)
DECLINE = re.compile(r"decline|prefer not|rather not|don'?t wish|do not wish|not (wish|want) to|"
                     r"(choose|chose|opt) not to|not to (disclose|say|answer|specify|identify)|no answer|undisclosed", re.I)
CONSENT = re.compile(r"agree|consent|acknowledge|privacy|confirm|certify|understand|terms", re.I)
POLICY = re.compile(r"privacy (policy|notice|statement)|terms (of|and)|data (processing|protection)|gdpr|\"?i agree", re.I)
CAPTCHA_SEL = ('iframe[src*="recaptcha/api2/bframe"], iframe[src*="recaptcha/enterprise/bframe"], '
               'iframe[src*="recaptcha/api2/anchor"]:not([src*="size=invisible"]), '
               'iframe[src*="hcaptcha.com"], iframe[src*="challenges.cloudflare.com"], iframe[title*="challenge" i]')


def apply_url(job):
    """URL of the bare application form, or None if we cannot auto-apply there."""
    if job.source == "greenhouse":
        return f"https://boards.greenhouse.io/embed/job_app?for={job.board}&token={job.id}"
    if job.source == "lever" and job.url:
        return job.url.rstrip("/") + "/apply"
    if job.source == "ashby" and job.url:
        return job.url.rstrip("/") + "/application"
    url = job.url or ""
    m = re.search(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([\w-]+)/jobs/(\d+)", url)
    if m:
        return f"https://boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
    m = re.search(r"(https://jobs\.(?:eu\.)?lever\.co/[\w.-]+/[0-9a-f-]{36})", url)
    if m:
        return m.group(1) + "/apply"
    m = re.search(r"(https://jobs\.ashbyhq\.com/[\w.%-]+/[0-9a-f-]{36})", url)
    if m:
        return m.group(1) + "/application"
    return None


# Lists every question on the page. Each element gets a data-jb id so Python
# can act on it afterwards.
SCAN_JS = r"""
() => {
  window.__jb = window.__jb || 0;
  const tag = el => el.dataset.jb || (el.dataset.jb = 'f' + (++window.__jb));
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const shown = el => {
    if (!el) return false;
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  };
  const labelEl = el => {
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) return l; }
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const l = document.getElementById(lb.split(' ')[0]); if (l) return l; }
    if (el.closest('label')) return el.closest('label');
    let p = el.parentElement;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
      // never borrow a label that belongs to a different control
      // (a label "for" a wrapper that contains this control - Ashby's date pickers - is its label)
      // (a label "for" an id that does not exist - Ashby's location - is borrowed only when this is
      //  the one control around it; otherwise a hidden upload input nearby would take it)
      const forOther = x => { if (!x.htmlFor || x.htmlFor === el.id) return false;
        const t = document.getElementById(x.htmlFor);
        if (t) return !t.contains(el);
        return p.querySelectorAll('input:not([type=hidden]), select, textarea').length > 1; };
      const l = [...p.querySelectorAll('label, legend, [class*="label" i]')].find(x => !x.contains(el) && clean(x.innerText)
        && !forOther(x) && !x.querySelector('input, select, textarea'));
      if (l) return l;
    }
    return null;
  };
  const describe = (el, lab) => {
    const text = clean(lab ? lab.innerText : '') || clean(el.getAttribute('aria-label')) || clean(el.placeholder) || clean(el.name);
    const box = el.closest('[class*="field" i], [class*="question" i], li, fieldset') || el.parentElement;
    const required = el.required || el.getAttribute('aria-required') === 'true' || /[*✱]|\(required\)/i.test(text)
      || (lab && /required/i.test(lab.className + ' ' + [...lab.querySelectorAll('*')].map(x => x.className).join(' ')))
      || (box && /\brequired\b/i.test(String(box.className)) && !/optional/i.test(text));
    return { label: clean(text.replace(/[*✱]|\(required\)/gi, '')), required: !!required && !/\(optional\)/i.test(text) };
  };
  const groupLabel = inputs => {
    const fs = inputs[0].closest('fieldset');
    if (fs && fs.querySelector('legend') && clean(fs.querySelector('legend').innerText)) return fs.querySelector('legend');
    const rg = inputs[0].closest('[role="radiogroup"], [role="group"]');
    if (rg && rg.getAttribute('aria-labelledby')) { const l = document.getElementById(rg.getAttribute('aria-labelledby').split(' ')[0]); if (l) return l; }
    const ids = new Set(inputs.map(i => i.id).filter(Boolean));
    let p = inputs[0].parentElement;
    while (p && !inputs.every(i => p.contains(i))) p = p.parentElement;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
      const c = [...p.querySelectorAll('legend, label, [class*="label" i], [class*="question" i], [class*="title" i], h3, h4, p')].find(x =>
        clean(x.innerText) && !inputs.some(inp => x.contains(inp)) && !(x.htmlFor && ids.has(x.htmlFor))
        && !(x.closest('label') && inputs.some(inp => x.closest('label').contains(inp))));
      if (c) return c;
    }
    return null;
  };
  const out = [], groups = new Map();
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type) || el.disabled) continue;
    const info = el.tagName.toLowerCase() + '[' + type + ']' + (el.getAttribute('role') ? '{' + el.getAttribute('role') + '}' : '')
      + '#' + (el.id || '') + '.' + String(el.className).slice(0, 40);
    if (type === 'radio' || type === 'checkbox') {
      // Ashby keeps a hidden checkbox inside each Yes/No button pair: the buttons are the question.
      // Treating it as its own question made a "No" look unanswered and ticked a "Yes" back off.
      const sib = el.parentElement ? [...el.parentElement.children].filter(x => x.tagName === 'BUTTON' && /^(yes|no)$/i.test(clean(x.innerText))) : [];
      if (sib.length === 2) continue;
      const lab = labelEl(el);
      if (!shown(el) && !shown(lab)) continue;
      const key = type + ':' + (el.name || tag(el));
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(el);
      continue;
    }
    // react-select and friends add an invisible mirror input purely for validation: not a question
    if (el.getAttribute('aria-hidden') === 'true' || /requiredInput/i.test(String(el.className))) continue;
    if (type === 'file') {
      const lab = labelEl(el), d = describe(el, lab);
      out.push({ jb: tag(el), info, kind: 'file', label: clean(d.label + ' ' + (el.name || '') + ' ' + (el.id || '')), required: d.required, filled: el.files.length > 0 });
      continue;
    }
    if (!shown(el)) continue;
    const d = describe(el, labelEl(el));
    const f = { jb: tag(el), info, label: d.label, required: d.required, filled: !!el.value };
    if (el.tagName === 'SELECT') {
      f.kind = 'select';
      f.options = [...el.options].filter(o => o.value !== '' && !o.disabled).map(o => ({ text: clean(o.text), value: o.value }));
      f.filled = el.value !== '';
    } else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete') === 'list' || el.getAttribute('aria-haspopup') === 'listbox') {
      f.kind = 'combobox';
      const box = el.closest('[class*="select" i]');
      f.filled = !!el.value || !!(box && box.querySelector('[class*="single-value" i], [class*="multi-value" i]'));
    } else {
      f.kind = el.tagName === 'TEXTAREA' ? 'textarea' : 'text';
      if (type === 'date' || /datepicker|input-date|date-input/i.test(String(el.className) + ' ' + (el.parentElement ? el.parentElement.className : '')))
        f.date = type === 'date' ? 'iso' : 'us';
    }
    out.push(f);
  }
  for (const [key, inputs] of groups) {
    const options = inputs.map(i => ({ text: clean((labelEl(i) || {}).innerText) || i.value, jb: tag(i) }));
    const any = inputs.some(i => i.checked);
    if (inputs.length === 1 && key.startsWith('checkbox')) {
      const d = describe(inputs[0], labelEl(inputs[0]));
      const g = groupLabel(inputs);
      const q = g ? clean(g.innerText.replace(/[*✱]/g, '')) : '';
      out.push({ jb: options[0].jb, kind: 'checkbox', label: q && q !== d.label ? q + ' - ' + d.label : d.label, required: d.required || (g ? /[*✱]/.test(g.innerText) : false), filled: any });
      continue;
    }
    const g = groupLabel(inputs);
    const d = describe(inputs[0], g);
    out.push({ jb: options[0].jb, kind: key.startsWith('radio') ? 'radio' : 'checkboxes', label: g ? d.label : '', required: g ? d.required : inputs.some(i => i.required), options, filled: any });
  }
  // Yes / No rendered as a pair of buttons (Ashby): not inputs, so they need their own pass.
  const pairs = new Set();
  for (const b of document.querySelectorAll('button')) {
    const box = b.parentElement;
    if (!box || pairs.has(box) || !shown(b) || !/^(yes|no)$/i.test(clean(b.innerText))) continue;
    const btns = [...box.children].filter(x => x.tagName === 'BUTTON' && /^(yes|no)$/i.test(clean(x.innerText)));
    if (btns.length !== 2) continue;
    pairs.add(box);
    let p = box.parentElement, lab = null;
    for (let i = 0; i < 4 && p && !lab; i++, p = p.parentElement)
      lab = [...p.querySelectorAll('label, legend, [class*="title" i], [class*="label" i]')].find(x =>
        !x.contains(box) && clean(x.innerText) && !x.querySelector('input, select, textarea, button'));
    const text = lab ? clean(lab.innerText) : '';
    const on = x => x.getAttribute('aria-pressed') === 'true' || x.getAttribute('aria-checked') === 'true'
      || /(^|[_\s-])(active|selected|checked)([_\s-]|$)/i.test(String(x.className));
    out.push({ jb: tag(btns[0]), info: 'button-pair', kind: 'buttons', label: clean(text.replace(/[*\u2731]/g, '')),
      required: /[*\u2731]/.test(text) || !!(lab && /required/i.test(String(lab.className))),
      options: btns.map(x => ({ text: clean(x.innerText), jb: tag(x) })), filled: btns.some(on) });
  }
  return out;
}
"""


def _last(p):
    return p["experience"][0] if p.get("experience") else {}


def _edu(p):
    return p["education"][0] if p.get("education") else {}


def _degree(p):
    d = str(_edu(p).get("degree", ""))
    for level, key in (("Bachelor", r"\bb\.? ?(s|sc|a|e|tech|eng)\b|bachelor"), ("Master", r"\bm\.? ?(s|sc|a|e|tech|eng|ba)\b|master"),
                       ("Doctor", r"ph\.? ?d|doctor")):
        if re.search(key, d, re.I):
            return [f"{level}'s Degree", f"{level}'s", f"{level}s", f"{level} of Science", f"{level}", d]
    return d or None


def _field(p):
    e = _edu(p)
    if e.get("field"):
        return e["field"]
    m = re.search(r"\bin ([A-Z][A-Za-z&]+(?: [A-Z&][A-Za-z&]*)*)", str(e.get("degree", "")))
    return m.group(1) if m else None


def _year(p, which):
    years = re.findall(r"(?:19|20)\d\d", str(_edu(p).get("year", "")))
    return years[which] if years else None


BUILTIN = [  # (regex on short label, profile -> answer); first match wins
    (r"first name|given name|forename", lambda p: p["name"].split()[0]),
    (r"last name|family name|surname", lambda p: " ".join(p["name"].split()[1:]) or p["name"]),
    (r"preferred name", lambda p: p["name"].split()[0]),
    (r"^(full |legal |your )*name\b", lambda p: p["name"]),
    # "Please email me about future openings" is a yes/no, not a request for the address
    (r"^(?!.*(e-?mail me|send me|future|updates|newsletter|opt.?in|subscribe)).*e-?mail", lambda p: p["email"]),
    # "mobile" alone also appears in "experience in mobile engineering": only number-like labels
    (r"phone|telephone|contact (number|no)|mobile( (number|no\.?|phone))?\s*\*?\s*$|^\s*mobile\b(?!.*(engineer|develop|app|experience))",
     lambda p: p.get("phone")),
    (r"linkedin", lambda p: p["links"].get("linkedin")),
    (r"github", lambda p: p["links"].get("github")),
    (r"twitter|\bx\.com", lambda p: p["links"].get("twitter")),
    (r"portfolio|website|personal site|blog|other (link|url)", lambda p: p["links"].get("website")),
    (r"(current|present|most recent|latest).{0,25}(company|employer)|^org|^company( name)?$", lambda p: _last(p).get("company")),
    (r"(current|present|most recent|previous|latest).{0,25}(title|role|position|designation)|^title$|^job title", lambda p: _last(p).get("title")),
    (r"^school|^university|^college|^institution|school name|university name", lambda p: str(_edu(p).get("school", "")).split(",")[0] or None),
    (r"^degree", _degree),
    (r"^discipline|^major|field of study|area of study|specialization", _field),

    (r"zip|postal code|post code|pin ?code", lambda p: (re.findall(r"\b\d{5,6}\b", str(p.get("address", ""))) or [None])[-1]),
    (r"^(home |current |mailing |postal |permanent |residential )?address", lambda p: p.get("address") or p.get("location")),
    (r"^state\b|^province|state ?/ ?province|^region$", lambda p: p.get("state")),
    (r"^country|country of residence|country.{0,40}(live|reside|based|located)|which country", lambda p: p.get("country") or (p.get("location") or "").split(",")[-1].strip()),
    (r"^(current |your |present )?(job |work )?(location|city)|where are you (currently )?(based|located|living)|city.*(live|reside)",
     lambda p: p.get("location")),
]


# Structured fields that must win over the user's free-form patterns
# ("Start date year" is an education year, not "when can you start").
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def _month(p, which):
    """Month of the first (which=0) or last (which=-1) date in the education 'year' text, e.g.
    "Aug 2021 - Aug 2025" -> ["August", "Aug", "8", "08"] (several spellings: sites differ)."""
    found = re.findall(r"\b(" + "|".join(m[:3] for m in MONTHS) + r")[a-z]*\b", str(_edu(p).get("year", "")), re.I)
    if not found:
        return None
    n = [m[:3].lower() for m in MONTHS].index(found[which][:3].lower()) + 1
    return [MONTHS[n - 1], MONTHS[n - 1][:3], str(n), f"{n:02d}"]


STRUCTURED = [
    (r"^start (date )?year", lambda p: _year(p, 0)),
    (r"^end (date )?year|graduation year|year of graduation", lambda p: _year(p, -1)),
    (r"^start (date )?month", lambda p: _month(p, 0)),
    (r"^end (date )?month|graduation month", lambda p: _month(p, -1)),
]


IDENTITY = 6  # the first six built-ins: first / last / preferred / full name, email, phone


AT_LEAST_YEARS = re.compile(r"\b(?:at least|minimum of|min\.?|more than|over)\s+(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)\+?\s*(?:\+\s*)?years?", re.I)
WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def experience_years(profile, job=None):
    """Years of experience as a number, from the profile's own answer to that question."""
    v = profile.get("years_experience")
    if v is None:
        v = rule_answer("How many years of experience do you have?", profile, job)
    v = v[0] if isinstance(v, list) and v else v
    m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
    return float(m.group()) if m else None


def rule_answer(label, profile, job=None):
    """Answer from the user's `answers` map, then from built-in identity rules.

    A user answer may depend on where the job is: {"india|mumbai": "Yes", "default": "No"} -
    keys are regexes matched against the job location.
    """
    m = AT_LEAST_YEARS.search(label)
    if m and not re.search(r"\bage\b|\bold\b|of age|birth", label, re.I):  # "at least 18 years of age" is about age  # "Do you have at least 3 years of ...?" is a yes/no against the profile's experience
        have = experience_years(profile, job)
        if have is not None:
            need = WORD_NUM.get(m.group(1).lower(), m.group(1))
            return "Yes" if have >= float(need) else "No"
    for pattern, fn in STRUCTURED:
        if re.search(pattern, label, re.I):
            value = fn(profile)
            if isinstance(value, list):
                return value
            return str(value) if value else None
    for pattern, answer in (profile.get("answers") or {}).items():
        try:
            if not re.search(pattern, label, re.I):
                continue
        except re.error:
            continue
        if isinstance(answer, dict):
            where = (job.location if job else "") or ""
            for loc_pattern, value in answer.items():
                if loc_pattern != "default" and re.search(loc_pattern, where, re.I):
                    answer = {"default": value}
                    break
            answer = answer.get("default")
            if answer is None:
                return None
        # a list means "try these in order" - useful when sites word their options differently
        return [str(x) for x in answer] if isinstance(answer, list) else str(answer)
    loose = profile.get("learned_loose")
    if loose:
        hit = loose.get(question_sig(label) or "")
        if hit is not None:
            return [str(x) for x in hit] if isinstance(hit, list) else str(hit)
    for n, (pattern, fn) in enumerate(BUILTIN):
        # Name, email and phone questions can be wordy ("Please enter your preferred Last Name/Surname
        # (only enter ...)"); the other built-ins only apply to short labels, where they cannot misfire.
        if len(label) <= (140 if n < IDENTITY else 70):
            if re.search(pattern, label, re.I):
                value = fn(profile)
                if isinstance(value, list):
                    return [str(v) for v in value if v]
                return str(value) if value else None
    return None


NATIVE_AMERICAN = re.compile(r"american indian|alaska(n)? native|native american|first nations|indigenous", re.I)
AGREE = re.compile(r"^\W*(i )?(agree|accept|acknowledge|consent|confirm|yes)\b", re.I)
SYNONYMS = {"male": "man", "female": "woman", "man": "male", "woman": "female"}


def _duration(answer, options_text):
    """'2 weeks' against options counted in days -> 14 (so it can land in '0 to 30 days')."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?) ?(day|week|month|year)s?", answer)
    if not m:
        return None
    days = float(m.group(1)) * {"day": 1, "week": 7, "month": 30, "year": 365}[m.group(2)]
    for unit, size in (("day", 1), ("week", 7), ("month", 30), ("year", 365)):
        if unit in options_text:
            return days / size
    return None


def _bounds(text):
    """Numeric range an option describes: '3-5 years' -> (3, 5), '10+' -> (10, inf), '30 days or less' -> (0, 30)."""
    t = text.lower().replace(",", "")
    num = r"(\d+(?:\.\d+)?)"
    inf = float("inf")
    m = re.search(num + r"\s*(?:-|\u2013|\u2014|to)\s*" + num, t)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(num + r"\s*\+|(?:at least|minimum of)\s*" + num + "|" + num + r"\s*\w*\s*or (?:more|greater|above)", t)
    if m:
        return float(next(g for g in m.groups() if g)), inf
    m = re.search(r"(?:more than|over|greater than|above)\s*" + num, t)
    if m:
        return float(m.group(1)) + 1e-9, inf
    m = re.search(num + r"\s*\w*\s*or (?:less|fewer|below)|(?:up to|within|maximum of)\s*" + num, t)
    if m:
        return 0.0, float(next(g for g in m.groups() if g))
    m = re.search(r"(?:less than|under|fewer than|below)\s*" + num, t)
    if m:
        return 0.0, float(m.group(1)) - 1e-9
    if re.search(r"\bimmediate", t):
        return 0.0, 0.0
    return None


def _range_pick(x, options):
    """Index of the tightest option range containing x ('15 days or less' beats '90 days or less')."""
    best = None
    for i, o in enumerate(options):
        b = _bounds(o["text"])
        if b and b[0] <= x <= b[1] and (best is None or b[1] - b[0] < best[0]):
            best = (b[1] - b[0], i)
    return best[1] if best else None


def pick_option(answer, options):
    """Map a free-form answer onto one of the offered option texts. Returns index or None."""
    a = norm(answer)
    texts = [norm(o["text"]) for o in options]
    if NATIVE_AMERICAN.search(" ".join(texts)) and not NATIVE_AMERICAN.search(a) and "native" not in a:
        # "Indian" must never land on "American Indian or Alaska Native" (that means Native American)
        texts = ["" if NATIVE_AMERICAN.search(t) else t for t in texts]
    if a == "decline":
        return next((i for i, o in enumerate(options) if DECLINE.search(o["text"])), None)
    if a == "consent":  # internal token: the "I agree" style option
        hit = next((i for i, o in enumerate(options) if AGREE.search(o["text"])), None)
        if hit is None:
            # a single real option ("I will read the agreement", "I have read and acknowledge ...") is the agreement
            real = [i for i, o in enumerate(options) if o["text"].strip() and not re.match(r"^\W*(select|choose|please select)\b", o["text"], re.I)]
            if len(real) == 1 and not re.search(r"\b(no|not|decline|disagree|do not|don'?t)\b", options[real[0]]["text"], re.I):
                hit = real[0]
        return hit
    if a in SYNONYMS and a not in texts and SYNONYMS[a] in texts:
        a = SYNONYMS[a]
    try:
        number, converted = float(a), False
    except ValueError:
        number, converted = _duration(a, " ".join(texts)), True
    tests = (lambda t: t == a,
             lambda t: t.startswith(a + " ") or a.startswith(t + " "),
             lambda t: re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", t) is not None)
    for n, test in enumerate(tests):
        if n == 2 and number is not None:  # "2" must mean the range holding 2, not any option containing a 2
            hit = _range_pick(number, options)
            if hit is None and converted:
                # "2 weeks" against "15 days / 30 days / 60 days": the shortest period that covers it
                single = [(float(m.group(1)), i) for i, t in enumerate(texts)
                          for m in [re.fullmatch(r"(\d+(?:\.\d+)?) ?[a-z]*", t)] if m]
                hit = min((v, i) for v, i in single if v >= number)[1] if any(v >= number for v, _ in single) else None
            return hit
        hits = [i for i, t in enumerate(texts) if t and test(t)]
        if len(hits) == 1 or (hits and n == 0):
            return hits[0]
        if hits:
            return None  # ambiguous: do not guess
    if a in ("no", "none"):
        # "No" against sentences: "I have never been employed by X" is the one option that says no
        neg = [i for i, t in enumerate(texts) if re.search(r"\b(never|not|no|none)\b", t) and not re.search(r"\byes\b", t)]
        if len(neg) == 1:
            return neg[0]
    # Last resort: one option clearly shares more meaningful words than any other
    # ("Company careers page" -> "Careers Website").
    def words(t):
        return {w.rstrip("s") for w in t.split() if len(w) > 3}
    mine = words(a)
    scores = [len(mine & words(t)) for t in texts]
    best = max(scores, default=0)
    return scores.index(best) if best and scores.count(best) == 1 else None


def date_answer(answer, today=None):
    """A calendar date for a date field: an actual date as is, "2 weeks" / "30 days" / "1 month"
    counted from today, "immediately" as today. Anything else: None (not guessed)."""
    import datetime
    today = today or datetime.date.today()
    a = norm(answer)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d %B %Y", "%B %d %Y", "%B %Y", "%b %Y"):  # "August 2025" -> 1 Aug
        try:
            return datetime.datetime.strptime(answer.strip(), fmt).date()
        except ValueError:
            pass
    if re.search(r"immediate|right away|asap", a):
        return today
    m = re.search(r"(\d+)\s*(day|week|month)", a)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return today + datetime.timedelta(days=n * {"day": 1, "week": 7, "month": 30}[unit])


def numeric_answer(answer, label):
    """What to type into a number-only box. A bare number goes in as is; "2 weeks" or "12 LPA"
    only when the question names the same unit, so the number cannot be misread."""
    a = answer.strip()
    if re.fullmatch(r"\d+(\.\d+)?", a):
        return a
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]+)", a)
    if not m:
        return None
    unit = m.group(2).lower().rstrip("s")
    aliases = {"lpa": r"lpa|lakh|lac", "lakh": r"lpa|lakh|lac", "year": r"year|yrs?\b", "month": r"month",
               "week": r"week", "day": r"day"}
    return m.group(1) if re.search(aliases.get(unit, re.escape(unit)), label, re.I) else None


LLM_SYSTEM = """You fill in a job application for the candidate below. Answer each question ONLY from the candidate's facts.
Return JSON mapping each question id to an answer string, or null when the facts do not determine the answer
(never guess about legal status, visas, salary, demographics, dates, or anything not stated).
For questions with options the answer must be exactly one of the option texts.
For open questions about motivation or fit, write 2-4 honest sentences grounded in the candidate's real experience and the job posting; invent nothing."""


# Questions with legal or personal weight. The model never answers these: only an explicit
# entry in the user's `answers` may, so nothing of consequence is ever declared by guesswork.
SENSITIVE = re.compile(
    r"authori[sz]|eligib|sponsor|visa|work permit|citizen|nationality|immigration|export|clearance|"
    r"criminal|convict|felony|arrest|background check|drug|"
    r"disab|veteran|gender|\bsex\b|race|ethnic|religio|marital|pregnan|\bage\b|date of birth|"
    r"salary|compensation|\bctc\b|\bpay\b|"
    r"relative|related to|non-?compete|agreement|restrict|conflict of interest|government|"
    r"attest|certif|declar|acknowledg|consent|\bai\b|artificial intelligence", re.I)


# "Are you located in the US or Canada?" answered "No" means the employer will not consider
# the application; submitting it only adds noise for both sides.
# A statement to accept ("I have read and understand ...", "Do you acknowledge that ...?") offered as
# Yes/No or "I agree" options: answered like the consent checkbox it really is (apply.accept_consent).
STATEMENT = re.compile(r"\bi (hereby )?(have read|understand|acknowledge|certify|confirm|agree|consent|attest|accept)\b|"
                       r"\bby (submitting|checking|selecting|clicking|applying)\b|\bplease (read and )?(confirm|acknowledge|accept)\b|"
                       r"\b(do|will) you (acknowledge|agree|consent|accept|understand)\b", re.I)
# ... but never one that declares a fact about the person or commits to a place: those need the user's answer.
NOT_CONSENT = re.compile(r"authori[sz]|sponsor|visa|citizen|nationality|criminal|convict|felony|disab|veteran|gender|"
                         r"\brace\b|ethnic|religio|\bage\b|salary|compensation|relocat|on-?site|in[- ]office|hybrid|commut|"
                         r"located|reside|\blive\b|years? of|degree|related to|relative|government|previously (worked|employed)|"
                         # a fact about you, not something to accept: "... that you hold a licence", "I am over 18"
                         r"\byou (are|were|have|hold|possess|own|can|meet|currently|will be)\b|\bi (am|was|have (?!read)|hold|possess|meet|own)\b", re.I)


MUST_BE_THERE = re.compile(r"(are|will) you (be )?(currently |physically )?(located|based|resid\w+|living)\b|do you (currently )?(live|reside)\b", re.I)


def _memo_key(q):
    return norm(q["label"]) + "|" + "|".join(norm(o["text"]) for o in q.get("options") or [])


def llm_answers(llm, questions, profile, job, memory=None, status=None):
    """Answers from the model. Choices among fixed options are remembered between runs, so the
    same question always gets the same answer (and costs no quota); essays are written fresh.
    status["missed"] is set when the model was needed but did not reply (busy, rate-limited, off):
    such a form is tried again on a later run instead of waiting for an answer from you."""
    memory = memory if memory is not None else {}
    status = status if status is not None else {}
    known = {q["jb"]: memory[_memo_key(q)] for q in questions if q.get("options") and _memo_key(q) in memory}
    questions = [q for q in questions if q["jb"] not in known]
    if not questions:
        return known
    if not (llm and llm.enabled):
        status["missed"] = llm is not None
        return known
    facts = {k: v for k, v in profile.items() if k not in ("state_key", "smtp", "search")}
    listing = [{"id": q["jb"], "question": q["label"], **({"options": [o["text"] for o in q["options"]]} if q.get("options") else {})}
               for q in questions]
    reply = llm.ask(LLM_SYSTEM, f"CANDIDATE:\n{json.dumps(facts, default=str)}\n\nJOB: {job.title} at {job.company}\n"
                                f"{job.description[:3000]}\n\nQUESTIONS:\n{json.dumps(listing)}", as_json=True)
    if not isinstance(reply, dict):
        status["missed"] = True
        return known
    fresh = {k: str(v).strip() for k, v in reply.items() if isinstance(v, (str, int, float)) and str(v).strip()}
    for q in questions:
        if q.get("options") and q["jb"] in fresh and pick_option(fresh[q["jb"]], q["options"]) is not None:
            memory[_memo_key(q)] = fresh[q["jb"]]
    return {**known, **fresh}


class FormFiller:
    def __init__(self, page, profile, job, resume_pdf, cfg, llm=None, cover=None):
        self.page, self.profile, self.job, self.pdf = page, profile, job, resume_pdf
        self.cover_pdf, self.cover_text = cover or (None, None)
        self.cfg, self.llm = cfg, llm
        self.done, self.filled, self.llm_used = set(), 0, []
        self.ineligible = None  # the question whose truthful answer rules the candidate out
        self.ai_missed = False  # a question was left open only because the AI did not reply

    def loc(self, jb):
        return self.page.locator(f'[data-jb="{jb}"]')

    def _tick(self, jb):
        try:
            self.loc(jb).check(force=True, timeout=3000)
        except Exception:  # noqa: BLE001 - visually hidden input: click it through the DOM
            self.page.evaluate("jb => document.querySelector('[data-jb=\"' + jb + '\"]').click()", jb)

    def _combobox(self, f, answer):
        """react-select style dropdown / autocomplete. Never raises: returns whether a value was chosen.

        `answer` may be a list of acceptable answers: all of them are matched against the open
        menu first, and only the first is typed as a search if none matches. (Typing one answer
        and then the next leaves the menu filtered or closed, so later answers never saw the options.)
        """
        answers = [a for a in (answer if isinstance(answer, list) else [answer]) if a]
        if not answers:
            return False
        answer = answers[0]
        box = self.loc(f["jb"])
        opts = self.page.locator('[role="option"]:visible')
        step = "open"
        try:
            try:
                box.click(timeout=4000)
            except Exception:  # noqa: BLE001 - covered by a placeholder or label: open it from the keyboard
                box.focus(timeout=3000)
                self.page.keyboard.press("ArrowDown")
            self.page.wait_for_timeout(400)

            def choose(candidates=None):
                texts = [{"text": t} for t in opts.all_inner_texts()]
                f["seen_options"] = [t["text"][:30] for t in texts[:8]]
                pool = list(candidates or answers)
                if not candidates:  # a fixed list of places: "Mumbai, Maharashtra, India" is listed as "India"
                    pool += [part.strip() for a in answers if "," in a for part in reversed(a.split(",")) if part.strip()]
                for a in pool:
                    i = pick_option(a, texts)
                    if i is not None:
                        f["chosen"] = a
                        opts.nth(i).click(timeout=4000)
                        return True
                return False

            step = "choose"
            if choose():
                return True
            if all(norm(a) in ("decline", "consent") for a in answers):
                self.page.keyboard.press("Escape")
                return False
            # Autocomplete (city, school, ...): type, wait for suggestions, take the best one.
            # Try the full answer, then just its first part ("Austin, TX, United States" -> "Austin").
            # ... and without a leading article ("The Pennsylvania State University" is listed without "The").
            short = answer.split(",")[0].strip()
            for typed in dict.fromkeys([answer[:60], short[:60], re.sub(r"^the ", "", short, flags=re.I)[:60]]):
                step = f"type {len(typed)} chars"
                box.fill(typed, timeout=4000)
                for _ in range(8):
                    self.page.wait_for_timeout(500)
                    if opts.count():
                        break
                if opts.count():
                    step = "pick suggestion"
                    if not choose([answer]):
                        opts.first.click(timeout=4000)
                    return True
            step = "close"
            self.page.keyboard.press("Escape")
            box.fill("", timeout=3000)
        except Exception as e:  # noqa: BLE001
            detail(f"dropdown '{f['label'][:40]}' failed at step '{step}': {type(e).__name__}")
            try:
                self.page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
        return False

    def put(self, f, answer):
        """Enter one answer. Returns True when the field was actually filled."""
        ok = self._put(f, answer)
        chosen = f.get("chosen") or (answer[0] if isinstance(answer, list) else answer)
        if ok and f["required"] and MUST_BE_THERE.search(f["label"]) and re.match(r"no\b", norm(chosen)):
            self.ineligible = f["label"]
        return ok

    def _put(self, f, answer):
        kind = f["kind"]
        if kind in ("text", "textarea"):
            if norm(answer) in ("decline", "consent"):
                return False
            if f.get("date"):
                when = date_answer(answer)
                if when is None:
                    return False
                box = self.loc(f["jb"])
                box.fill(when.strftime("%Y-%m-%d" if f["date"] == "iso" else "%m/%d/%Y"), timeout=5000)
                box.press("Enter")  # closes the picker and commits the typed date
                return True
            if f.get("info", "").startswith("input[number]"):
                answer = numeric_answer(answer, f["label"])
                if answer is None:
                    return False  # e.g. "12 LPA" for a box that may want rupees: do not guess the unit
            self.loc(f["jb"]).fill(answer, timeout=5000)
            return True
        if kind == "combobox":
            return self._combobox(f, answer)
        if kind == "checkbox":
            if norm(answer) in ("yes", "true", "agree", "i agree"):
                self._tick(f["jb"])
                return True
            return False
        i = pick_option(answer, f["options"])
        if i is None:
            return False
        if kind == "buttons":
            self.loc(f["options"][i]["jb"]).click(timeout=5000)
        elif kind == "select":
            self.loc(f["jb"]).select_option(value=f["options"][i]["value"], timeout=5000)
        else:
            self._tick(f["options"][i]["jb"])
        return True

    def answer(self, f):
        if f["kind"] == "file":
            if re.search(r"resume|\bcv\b|curriculum", f["label"], re.I) and not re.search(r"cover", f["label"], re.I):
                self.loc(f["jb"]).set_input_files(self.pdf, timeout=10000)
                return True
            if self.cover_pdf and re.search(r"cover", f["label"], re.I):
                self.loc(f["jb"]).set_input_files(self.cover_pdf, timeout=10000)
                return True
            return False
        if f["kind"] == "textarea" and self.cover_text and re.search(r"cover letter", f["label"], re.I):
            return self.put(f, self.cover_text)
        if f["kind"] == "checkbox" and f["required"] and self.cfg.get("accept_consent", True) and CONSENT.search(f["label"]):
            self._tick(f["jb"])
            return True
        a = rule_answer(f["label"], self.profile, self.job) if f["label"] else None
        if a is None and f["label"] and (self.profile.get("salary") or {}).get("expected") == "ai":
            from .salary import answers_for, estimate, is_expected_salary
            if is_expected_salary(f["label"]):
                kind = "number" if f.get("info", "").startswith("input[number]") else f["kind"]
                a = answers_for(estimate(self.job, self.profile, self.llm, self.cfg.setdefault("salary_cache", {})),
                                f["label"], kind) or None
        candidates = [a] if isinstance(a, str) else list(a or [])
        if f["kind"] == "combobox" and len(candidates) > 1:
            candidates = [candidates]  # one pass over the open menu with every acceptable answer
        for candidate in candidates:
            if self.put(f, candidate):
                return True
        if a:
            return False
        if (f["required"] and self.cfg.get("accept_consent", True) and f["kind"] in ("select", "radio", "checkboxes", "combobox", "buttons")
                and (POLICY.search(f["label"]) or (STATEMENT.search(f["label"]) and not NOT_CONSENT.search(f["label"])))):
            return self.put(f, "consent")
        return False

    def fill(self):
        """Fill what the profile can answer. Returns the required questions left open."""
        answered, attempts = set(), {}
        for _ in range(4):  # answering can reveal follow-up questions or re-render the form
            fields = [f for f in self.page.evaluate(SCAN_JS) if f["jb"] not in self.done]
            if not fields:
                break
            for f in fields:
                if f.get("filled"):
                    self.done.add(f["jb"])
                    continue
                try:
                    ok = self.answer(f)
                    self.done.add(f["jb"])
                except Exception as e:  # noqa: BLE001
                    detail(f"could not fill '{f['label'][:50]}' ({f.get('info', f['kind'])}): {type(e).__name__}")
                    ok = False
                    attempts[f["label"]] = attempts.get(f["label"], 0) + 1
                    if attempts[f["label"]] >= 2:  # one retry on the next pass, then give up
                        self.done.add(f["jb"])
                if ok:
                    answered.add(f["jb"])
                    self.filled += 1
            self.page.wait_for_timeout(300)

        def still_open():
            # Judge by what the form shows now, so a re-rendered or duplicate field is not counted twice.
            seen, out = set(), []
            for f in self.page.evaluate(SCAN_JS):
                if f["required"] and not f.get("filled") and f["jb"] not in answered and f["label"] not in seen:
                    seen.add(f["label"])
                    out.append(f)
            return out

        open_fields = still_open()
        if open_fields and self.cfg.get("llm_answer_questions", True):
            askable = {f["jb"]: f for f in open_fields
                       if f["kind"] != "file" and f["label"] and not SENSITIVE.search(f["label"])}
            asked = {}
            replies = llm_answers(self.llm, list(askable.values()), self.profile, self.job, self.cfg.get("memory"), asked)
            self.ai_missed = bool(asked.get("missed"))
            for jb, a in replies.items():
                f = askable.get(jb)
                if f and not f.get("options") and not grounded(a, self.profile, self.job, max_len=1500, letter=True):
                    detail(f"model answer rejected (not grounded in the profile): '{f['label'][:50]}'")
                    continue
                try:
                    if f and self.put(f, a):
                        answered.add(jb)
                        self.filled += 1
                        self.llm_used.append((f["label"], a))
                        detail(f"model answered '{f['label'][:70]}' -> {a[:90]!r}")
                except Exception:  # noqa: BLE001
                    pass
            open_fields = still_open()
        for f in open_fields:
            detail(f"unanswered: '{f['label'][:60]}' kind={f['kind']} {f.get('info', '')}"
                   + (f" options={[o['text'][:25] for o in f['options'][:6]]}" if f.get("options") else ""))
        return [f["label"] or f"(unlabelled {f['kind']})" for f in open_fields]


def finish_with_emailed_code(page, job, since):
    """The form wants the code it emailed: read it from the user's mailbox (opt-in), type it in and
    submit again. True when the code went in and the form was submitted again."""
    from . import mailcode
    if not mailcode.configured():
        mailcode.STATS["not_configured"] = mailcode.STATS.get("not_configured", 0) + 1
        return False
    code = mailcode.fetch_code(since, getattr(job, "company", None))
    if not code:
        return False
    if not mailcode.enter_code(page, code):
        mailcode.STATS["no_field"] += 1
        return False
    mailcode.STATS["entered"] += 1
    again = page.get_by_role("button", name=re.compile(r"submit|verify|confirm|continue", re.I))
    if again.count():
        again.last.click(timeout=10000)
    detail("emailed security code entered")
    return True


def _captcha(page):
    for frame in page.locator(CAPTCHA_SEL).all():
        try:
            box = frame.bounding_box()
            if frame.is_visible() and box and box["height"] > 40 and box["width"] > 40:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _text(page):
    try:
        return page.inner_text("body", timeout=5000)
    except Exception:  # noqa: BLE001
        return ""


def _form_errors(page):
    """Validation messages the form is showing (so an unconfirmed submit can say why)."""
    try:
        texts = page.locator('[role="alert"]:visible, [class*="error" i]:visible, [class*="invalid" i]:visible').all_inner_texts()
    except Exception:  # noqa: BLE001
        return []
    seen = []
    for t in texts:
        t = re.sub(r"\s+", " ", t).strip()
        if 3 < len(t) < 160 and t not in seen:
            seen.append(t)
    return seen[:4]


def fill_form(page, url, job, profile, resume_pdf, cfg, llm=None, cover=None):
    """Open an application form and fill everything the profile (and the AI) can answer.
    Nothing is submitted. Returns (filler, questions still open)."""
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector("input[type=file], input[type=email], input[name=email]", state="attached", timeout=20000)
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:  # noqa: BLE001
        pass
    filler = FormFiller(page, profile, job, resume_pdf, cfg, llm, cover)
    return filler, filler.fill()


def apply_to(context, job, profile, resume_pdf, cfg, llm=None, dry_run=True, url=None, cover=None, shot=None):
    """Open the job's form, fill it, and submit unless dry_run. Returns an Outcome.

    `shot` is a path for a screenshot of the page whenever the outcome is not a clean
    success - it goes into the private report so a stuck form can be seen, not guessed at.
    """
    outcome = _apply(context, job, profile, resume_pdf, cfg, llm, dry_run, url, cover, shot)
    return outcome


def _apply(context, job, profile, resume_pdf, cfg, llm, dry_run, url, cover, shot):
    url = url or apply_url(job)
    if not url:
        return Outcome("manual", "site is not auto-appliable")
    page = context.new_page()
    keep_open = False  # a form waiting for its emailed code stays open (PENDING)
    try:
        filler, unanswered = fill_form(page, url, job, profile, resume_pdf, cfg, llm, cover)
        detail(f"{job.company}: filled {filler.filled} fields, {len(unanswered)} required unanswered")
        if filler.filled < 2:
            return Outcome("error", "application form not found (posting closed or layout changed)")
        if filler.ineligible and cfg.get("skip_if_ineligible", True):
            return Outcome("ineligible", filler.ineligible, llm_answers=filler.llm_used)
        if unanswered:
            return Outcome("needs_answers", "required questions the profile cannot answer"
                           + (" (the AI was not answering; tried again next run)" if filler.ai_missed else ""),
                           unanswered, filler.llm_used, ai_missed=filler.ai_missed)
        if _captcha(page):
            return Outcome("captcha", "form shows a CAPTCHA", llm_answers=filler.llm_used)
        submit = page.get_by_role("button", name=re.compile(r"submit|send application|^apply( now)?$", re.I))
        if not submit.count():
            submit = page.locator("button[type=submit], input[type=submit]")
        if not submit.count():
            return Outcome("error", "submit button not found", llm_answers=filler.llm_used)
        if dry_run:
            return Outcome("dry_run_ok", f"form complete ({filler.filled} fields); would submit", llm_answers=filler.llm_used)

        before_url, had_confirm = page.url, bool(CONFIRM.search(_text(page)))
        submitted_at = time.time()
        submit.last.click(timeout=10000)
        deadline = time.time() + 30
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            if _captcha(page):
                return Outcome("captcha", "CAPTCHA challenge after pressing submit", llm_answers=filler.llm_used)
            body = _text(page)
            if VERIFY.search(body) and not CONFIRM.search(body):
                from . import mailcode
                if mailcode.configured() and len(PENDING) < MAX_PENDING:
                    # Do not wait here: the email can take minutes. Keep this form open, go on with the
                    # next jobs, and finish it when its code arrives (resolve_pending, after every job).
                    PENDING.append({"page": page, "job": job, "since": submitted_at, "llm": filler.llm_used})
                    keep_open = True
                    return Outcome("verification", "waiting for the emailed code", llm_answers=filler.llm_used)
                return Outcome("verification", "site asked for an emailed verification code", llm_answers=filler.llm_used)
            moved = page.url != before_url and re.search(r"confirm|thank|success|submitted", page.url, re.I)
            if moved or (CONFIRM.search(body) and not had_confirm):
                return Outcome("submitted", "confirmation page seen", llm_answers=filler.llm_used)
        errors = _form_errors(page)
        if errors:
            return Outcome("rejected", "the form did not accept the submission: " + " | ".join(errors),
                           llm_answers=filler.llm_used)
        return Outcome("unconfirmed", "submitted but no confirmation seen - check your inbox", llm_answers=filler.llm_used)
    except Exception as e:  # noqa: BLE001 - message may echo typed values, so keep only the type
        return Outcome("error", type(e).__name__)
    finally:
        if shot and not keep_open:
            try:
                page.screenshot(path=shot, full_page=True, timeout=10000)
            except Exception:  # noqa: BLE001
                pass
        if not keep_open:
            page.close()


# Forms that are waiting for the code their site emailed: kept open while the run goes on.
PENDING = []
MAX_PENDING = 12
MAX_WAIT_MINUTES = 25
USED_MAIL = set()  # each code email is used once


def _finish_pending(p, code):
    """Type the code into a waiting form, submit, and see whether it went through."""
    from . import mailcode
    page = p["page"]
    try:
        if not mailcode.enter_code(page, code):
            mailcode.STATS["no_field"] += 1
            return Outcome("verification", "the code arrived but the form had no field for it", llm_answers=p["llm"])
        again = page.get_by_role("button", name=re.compile(r"submit|verify|confirm|continue", re.I))
        if again.count():
            again.last.click(timeout=10000)
        deadline = time.time() + 30
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            body = _text(page)
            if CONFIRM.search(body):
                mailcode.STATS["entered"] += 1
                return Outcome("submitted", "confirmed after entering the emailed code", llm_answers=p["llm"])
        if VERIFY.search(_text(page)):
            mailcode.STATS["not_accepted"] = mailcode.STATS.get("not_accepted", 0) + 1
            return Outcome("verification", "the form did not accept the emailed code", llm_answers=p["llm"])
        mailcode.STATS["entered"] += 1
        return Outcome("unconfirmed", "emailed code entered; no confirmation seen - check your inbox", llm_answers=p["llm"])
    except Exception as e:  # noqa: BLE001
        return Outcome("error", type(e).__name__)
    finally:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass


def resolve_pending(wait=0, poll=15, sleep=time.sleep, now=time.time):
    """Finish the waiting forms whose codes have arrived. With `wait`, keep checking that long
    (end of the run). Returns [(job, outcome)] for the forms that are settled now."""
    from . import mailcode
    settled = []
    deadline = now() + wait
    while PENDING:
        codes = mailcode.fetch_codes(min(p["since"] for p in PENDING), USED_MAIL)
        for p in list(PENDING):
            hit = mailcode.pick([c for c in codes if c[3] not in USED_MAIL], p["job"].company, p["since"],
                                only_one_waiting=len(PENDING) == 1)
            if hit:
                USED_MAIL.add(hit[3])
                PENDING.remove(p)
                settled.append((p["job"], _finish_pending(p, hit[2])))
            elif now() - p["since"] > MAX_WAIT_MINUTES * 60:
                PENDING.remove(p)
                mailcode.STATS["no_email"] += 1
                try:
                    p["page"].close()
                except Exception:  # noqa: BLE001
                    pass
                settled.append((p["job"], Outcome("verification", f"no code email within {MAX_WAIT_MINUTES} minutes",
                                                  llm_answers=p["llm"])))
        if not PENDING or mailcode.STATS.get("login_failed") or now() + poll > deadline:
            break
        sleep(poll)
    return settled


def abandon_pending():
    """End of the run: whatever still waits is left for the user."""
    from . import mailcode
    left = []
    for p in list(PENDING):
        mailcode.STATS["no_email"] += 1
        try:
            p["page"].close()
        except Exception:  # noqa: BLE001
            pass
        left.append((p["job"], Outcome("verification", "no code email before the run ended", llm_answers=p["llm"])))
    PENDING.clear()
    return left


def label_key(label):
    """How a question is remembered: its label with whitespace collapsed and a trailing '*' dropped."""
    return re.sub(r"\s+", " ", (label or "")).strip().rstrip("*").strip()[:300]


# Words that do not change what a question asks: "Are you legally authorized to work in the United
# States?" and "Authorized to work in the United States" are the same question. Negations, places,
# numbers and every other word still count, so "... in Canada" or "... not ..." stays a different one.
FILLER = set("""a an the you your yours are is am be been being was were do does did have has had to of in into for
on at and or this that these those will would could should can may please currently legally kindly with any if
we our us it its as by what which who whom how there here so also just still i me my""".split())


def _stem(w):
    for suffix in ("ing", "ed", "es", "s"):
        if len(w) > len(suffix) + 2 and w.endswith(suffix):
            return w[:-len(suffix)]
    return w


def question_sig(label):
    """The content words of a question, order-free: how an answer you gave once is found again when
    another company words the same question slightly differently. None for one-word labels."""
    words = sorted({_stem(w) for w in norm(label_key(label)).split() if w not in FILLER})
    return " ".join(words) if len(words) >= 2 else None


def with_learned(profile, learned):
    """The profile plus answers the user typed once for a question (state.meta["learned"], or one
    job's own). Matched exactly first, then by question_sig. The user's own `answers:` patterns come
    first and always win."""
    if not learned:
        return profile
    answers = dict(profile.get("answers") or {})
    loose = dict(profile.get("learned_loose") or {})
    for label, value in learned.items():
        pattern = r"^\s*" + re.escape(label) + r"\s*\*?\s*$"
        answers.setdefault(pattern, value)
        sig = question_sig(label)
        if sig:
            loose[sig] = value  # applied later = more specific (one job's answer beats the general one)
    return dict(profile, answers=answers, learned_loose=loose)
