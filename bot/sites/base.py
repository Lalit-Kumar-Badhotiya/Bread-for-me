"""Shared site-bot framework.

BaseSiteBot owns:
  * quota math (per-site cap + global daily cap + business hours)
  * human-like pacing
  * the fetch contract: `fetch_new_jobs(page)` (browser session passed in,
    since some sites must be scraped through a real browser profile)
  * the apply engine: pulls queued jobs in score order, hands each to the
    subclass `apply_job()`; typically a small wrapper around `wizard()`
    which drives: find Apply -> click -> login guard -> fill sweep ->
    declaration ticks -> resume upload -> leftover check -> Next/Submit,
    with screenshots + needs_you pings for anything it cannot handle.
  * generic form helpers (field collection, profile mapping, radio groups)

Subclasses implement: fetch_new_jobs() and apply_job().
LinkedIn stays MANUAL forever and is never part of this framework's apply
engine (user decision).
"""
import datetime as dt
import json
import random
import re
import time
from pathlib import Path

from playwright.sync_api import Page

from ..answers import AnswerLibrary
from ..notify import Notifier
from ..tracker import Tracker
from ..window import fix_offscreen_restore, normalize_mode, set_window_state
from ..ats import ats_family, safe_from_probe, SAFE_FORM_JS

ROOT = Path(__file__).resolve().parents[2]
SHOT_DIR = ROOT / "data" / "logs" / "shots"
RESUME_PATH = ROOT / "resume" / "resume.pdf"

LOGIN_URL_RX = re.compile(r"login|signin|sign-in|/ap/|auth", re.I)

# Human-ish context snippet (lowercase) -> profile.yaml leaf key
ALIAS_MAP = {
    "first name": "first_name", "given name": "first_name", "fname": "first_name",
    "last name": "last_name", "surname": "last_name", "lname": "last_name",
    "e-mail": "email", "email": "email",
    "phone": "phone", "mobile": "phone", "contact number": "phone",
    "city": "city",
    "linkedin": "linkedin",
    "github": "github", "portfolio": "portfolio", "website": "portfolio",
    "university": "university", "college": "university", "school/institute": "university",
    "degree": "highest_degree",
    "headline": "resume_headline",
    "zip": "city", "postal": "city",  # crude but better than empty
}

# JS: collect every fillable control with the context needed to map it.
# Text/select/textarea that are still empty; radio groups grouped by name.
COLLECT_JS = """
() => {
  const els = [...document.querySelectorAll('input, select, textarea')]
    .filter(e => e.offsetParent !== null);
  const cells = [];
  const radios = {};
  els.forEach(el => {
    const type = (el.type || '').toLowerCase();
    let label = '';
    try {
      const lbl = (el.id && document.querySelector(`label[for=\"${el.id}\"]`)) || el.closest('label');
      label = lbl ? lbl.textContent.trim().slice(0, 160) : '';
    } catch (e) {}
    let near = '';
    try {
      const host = el.closest('fieldset, .field, .form-group, section, li, td, div');
      near = host ? host.textContent.replace(/\\s+/g, ' ').trim().slice(0, 240) : '';
    } catch (e) {}

    if (type === 'radio') {
      const g = (radios[el.name] = radios[el.name] || {
        tag: 'radio-group', name: el.name, idx: cells.length,
        question: (near.slice(0, 240)) || label,
        options: [],
        required: !!(el.required || el.getAttribute('aria-required') === 'true'),
      });
      g.options.push({ value: el.value, label: '' + (label || el.value),
                       option_idx: cells.length });
      return;
    }
    if (['hidden','password','submit','button','file','image','reset'].includes(type)) return;
    if (type === 'checkbox') return;             // checkboxes handled separately
    if (el.value && el.tagName !== 'SELECT') return;  // already filled

    const cell = {
      tag: el.tagName.toLowerCase(), type, name: el.name || '', id: el.id || '',
      placeholder: el.placeholder || '',
      required: !!(el.required || el.getAttribute('aria-required') === 'true'),
      label, near, idx: cells.length,
    };
    if (cell.tag === 'select') cell.options = [...el.options].map(o => o.textContent.trim());
    cells.push(cell);
  });
  Object.values(radios).forEach(g => cells.push(g));
  return cells;
}
"""

# JS: after a fill sweep, list required-but-still-unhandled controls.
REQUIRED_JS = """
() => {
  const bad = [];
  const done = new Set();
  [...document.querySelectorAll('input, select, textarea')].forEach(el => {
    if (el.offsetParent === null) return;
    const t = (el.type || '').toLowerCase();
    if (t === 'radio') {
      if (done.has(el.name)) return;
      const group = [...document.querySelectorAll(`input[type=radio][name=\"${el.name}\"]`)]
        .filter(g => g.offsetParent !== null);
      done.add(el.name);
      const req = group.some(g => g.required || g.getAttribute('aria-required') === 'true');
      if (req && !group.some(g => g.checked)) {
        let q = '';
        try { const l = group[0].closest('label'); q = l ? l.textContent.trim() : '';
              if (!q) { const host = group[0].closest('fieldset, .field, section, li, div');
                        q = host ? host.textContent.replace(/\\s+/g,' ').trim().slice(0,80) : ''; } } catch (e) {}
        bad.push((q || el.name || 'choice') + ' [radio]');
      }
      return;
    }
    if (['hidden','submit','button','file','image','reset','checkbox'].includes(t)) return;
    const req = !!(el.required || el.getAttribute('aria-required') === 'true');
    if (req && !el.value) {
      let label = '';
      try { const l = (el.id && document.querySelector(`label[for=\"${el.id}\"]`)) || el.closest('label');
            label = l ? l.textContent.trim().slice(0, 80) : ''; } catch (e) {}
      bad.push(label || el.name || el.id || 'field');
    }
  });
  return bad.slice(0, 8);
}
"""


def posted_date_from_text(raw: str) -> str:
    """Relative date chips ('3 days ago', '2 weeks ago', 'today') -> ISO date
    so the scorer's freshness/max_age_days checks actually work."""
    l = (raw or "").lower()
    today = dt.date.today()
    if re.search(r"\bfew hours?\b|\bjust now\b|\btoday\b", l):
        return today.isoformat()
    m = re.search(r"(\d+)\s*hour", l)
    if m:
        return today.isoformat()
    for rx, mult in ((r"(\d+)\s*day", 1), (r"(\d+)\s*week", 7), (r"(\d+)\s*month", 30)):
        m = re.search(rx, l)
        if m:
            return (today - dt.timedelta(days=int(m.group(1)) * mult)).isoformat()
    return ""


def _flatten(d):
    """Leaf-key -> value (keys lowercased) across nested dicts."""
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict):
            out.update(_flatten(v))
        else:
            out[str(k).lower()] = v
    return out


class BaseSiteBot:
    name = "base"
    home = ""
    # subclass knobs ---------------------------------------------------------
    NEXT_PATTERNS = [r"^next$", r"^continue$", r"^next step", r"^continue to",
                     r"^save and continue$", r"^save & continue$", r"^proceed",
                     r"^review your application$", r"^review your answers$",
                     r"^review application$"]
    SUBMIT_PATTERNS = [r"^submit application$", r"^submit", r"^apply now$", r"^apply$"]
    # small-ATS listing pages host the real form behind a labelled entry
    # button ("APPLY FOR THIS JOB" on lever job pages — found live 2026-10-23)
    APPLY_PATTERNS = [r"^apply (?:for|to) th(?:is|e) job$", r"^apply for this job$",
                      r"^apply now$", r"^apply here$", r"^apply to this position$"]
    # post-submit wording that is extremely unlikely inside job description
    # copy ("applications submitted after ..." would NOT match these tight,
    # first-person phrases). Only scanned right after a submit click.
    POST_SUBMIT_PHRASES = ("your application has been submitted",
                           "your application was sent",
                           "we've received your application",
                           "we have received your application",
                           "your application has been received",
                           "thanks for applying",
                           "thank you for applying")
    APPLY_LOCATORS = ('button:has-text("Apply")', 'a:has-text("Apply")',
                      'button:has-text("Apply now")', 'a:has-text("Apply now")')
    # Post-submit phrases ONLY. Generic ones ("your application", "thank you!",
    # "have applied") matched scripts/JSON and pre-submit modal copy on
    # unsubmitted forms -> false "applied" verdicts (found live 2026-10-18 on
    # glassdoor/simplyhired/indeed/wellfound).
    CONFIRM_HINTS = ("thank you for your interest", "application has been",
                     "application submitted", "successfully applied",
                     "thanks for applying", "application sent",
                     "you have applied", "you've applied")
    DECLARATION_RX = None          # subclass regex -> auto-tick declaration boxes
    EXTERNAL_APPLY_GUARD = False   # if True: leaving our domain = needs_you
    # extra domains the guard accepts (subdomains included); used where the
    # site's apply legitimately hops to shared infra, e.g. indeed's
    # smartapply.indeed.com from the glassdoor/simplyhired flows
    ALLOWED_APPLY_FAMILIES = ()

    def __init__(self, cfg: dict, *, tracker: Tracker, settings: dict,
                 profile: dict, targets: dict, answers: AnswerLibrary,
                 notifier: Notifier):
        self.cfg = cfg or {}
        self.tracker = tracker
        self.settings = settings
        self.profile = profile
        self.targets = targets
        self.answers = answers
        self.notify = notifier
        self.force_hours = False   # set by the CLI when --force is passed
        self._leaf_index = _flatten(profile)
        if self.cfg.get("verify_on_detail"):
            # This site's listing cards omit experience/skills; score_job
            # queues such rows tentatively and detail_gate() re-checks the
            # full job page right before anything gets submitted.
            self.targets = dict(self.targets)
            self.targets["verify_on_detail"] = True
        SHOT_DIR.mkdir(parents=True, exist_ok=True)

    # ================================================================== quota
    @property
    def daily_cap(self) -> int:
        return int(self.cfg.get("daily_cap", 0))

    def quota_left(self) -> int:
        if not self.cfg.get("enabled", False):
            return 0
        site_left = self.daily_cap - self.tracker.applied_today(self.name)
        total_cap = int((self.settings.get("limits", {}) or {}).get("daily_total_cap", 0))
        total_left = total_cap - self.tracker.applied_today(None)
        return max(0, min(site_left, total_left))

    def in_business_hours(self) -> bool:
        if self.force_hours:
            return True
        r = self.settings.get("run", {}) or {}
        if not r.get("business_hours_only", True):
            return True
        h = dt.datetime.now().hour
        return int(r.get("start_hour", 9)) <= h < int(r.get("end_hour", 19))

    def human_pause(self, lo=None, hi=None):
        p = self.settings.get("pacing", {}) or {}
        lo = float(lo if lo is not None else p.get("min_action_delay_sec", 2))
        hi = float(hi if hi is not None else p.get("max_action_delay_sec", 4))
        time.sleep(random.uniform(lo, hi))

    # ========================================================= status/audit
    def shot(self, page: Page, tag: str) -> str:
        try:
            path = SHOT_DIR / f"{self.name}_{tag}_{int(time.time())}.png"
            page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception:
            return ""

    def safe_shot(self, page: Page, tag: str) -> str:
        try:
            return self.shot(page, tag)
        except Exception:
            return ""

    def gate_shot(self, page: Page, tag: str) -> str:
        """Screenshots for the detail gate's routine REJECTIONS (dead page,
        experienced posting, missing skills). Off by default: a full day can
        reject 800+ candidates and the PNG writes alone cost minutes."""
        if not (self.settings.get("run", {}) or {}).get("screenshot_skips", False):
            return ""
        return self.safe_shot(page, tag)

    def safe_html(self, page: Page, tag: str) -> str:
        """Save the rendered DOM next to the screenshots — offline debugging
        when a site changes its UI, plus regression-test fixtures."""
        try:
            SHOT_DIR.mkdir(parents=True, exist_ok=True)
            path = SHOT_DIR / f"{self.name}_{tag}_{int(time.time())}.html"
            html = (page.content() or "")[:800_000]
            path.write_text(f"<!-- url: {page.url or ''} -->\n" + html,
                            encoding="utf-8")
            return str(path)
        except Exception:
            return ""

    # Park reasons that are EXPECTED outcomes rather than signs of a broken
    # flow: a row of external-apply / captcha / parked-question jobs must not
    # stop the run — the breaker is for the wizard itself failing repeatedly.
    BENIGN_PARK_PREFIXES = (
        "external apply flow",
        "needs your input",
        "cloudflare verification",
        "manual login required",
        "job page did not render",
    )

    @classmethod
    def _breaker_stepped(cls, status: str, streak: int, note: str = "") -> int:
        """Circuit breaker: count consecutive UNEXPECTED needs_you/failed
        outcomes. Expected parks (external flows, captcha waits, parked
        questions, manual login, unrendered pages) reset the streak instead."""
        if status not in ("needs_you", "failed"):
            return 0
        if (note or "").lower().startswith(cls.BENIGN_PARK_PREFIXES):
            return 0
        return streak + 1

    # ================================================================ apply
    def apply(self, page: Page, max_apps: int | None = None):
        """Main entry: walk the queue and submit applications."""
        quota = self.quota_left()
        if max_apps:
            quota = min(quota, max_apps)
        if quota <= 0:
            self.notify.send(f"[{self.name}] no quota left today "
                             f"(applied today: {self.tracker.applied_today(self.name)}/{self.daily_cap})")
            return 0
        # A browser session outlives the visible quota: most candidates are
        # rejected on the detail page, and recycling the browser every
        # `quota` checks was pure overhead (120 relaunches on 2026-12-14).
        scan = int((self.settings.get("limits", {}) or {}).get(
            "apply_scan_buffer", 0) or 0)
        jobs = self.tracker.queued(source=self.name, limit=max(quota, scan))
        self.notify.send(f"[{self.name}] apply run: {len(jobs)} queued, quota {quota}")
        done = 0
        streak = 0
        breaker = int((self.settings.get("limits", {}) or {}).get(
            "circuit_breaker_streak", 3) or 0)
        for job in jobs:
            try:
                window_closed = bool(page.is_closed())
            except Exception:
                window_closed = False
            if window_closed:
                self.notify.send(f"[{self.name}] browser window was closed — stopping; "
                                 "remaining jobs stay queued")
                break
            if not self.quota_left():
                break
            if not self.in_business_hours():
                self.notify.send(f"[{self.name}] outside business hours — stopping")
                break
            dup = self.tracker.find_cross_site_dup(
                source=self.name, title=job["title"], company=job["company"],
                score=job["score"], job_id=job["id"])
            if dup:
                why = (f"cross-site duplicate of #{dup['id']} "
                       f"({dup['source']}, {dup['status']})")
                self.tracker.set_status(job["id"], "skipped", why)
                self.notify.send(f"[{self.name}] skipped duplicate: "
                                 f"'{(job['title'] or '')[:44]}' = "
                                 f"{dup['source']} #{dup['id']}")
                done += 1
                continue
            app_id = self.tracker.start_application(job["id"])
            try:
                status, note, shot = self.apply_job(page, job)
            except Exception as e:
                status, note = "failed", f"exception: {type(e).__name__}: {e}"
                shot = self.safe_shot(page, f"err_{job['id']}")
                self.notify.send(f"[{self.name}] EXCEPTION on '{(job['title'] or '')[:40]}': {e}",
                                 toast=True)
            if status == "needs_you" and self._learn_from_leftover(job, note):
                self.notify.send(f"[{self.name}] retrying '{(job['title'] or '')[:40]}' "
                                 "with the freshly learned answer(s)")
                try:
                    status, note, shot = self.apply_job(page, job)
                except Exception as e:
                    status, note = "failed", f"exception on retry: {type(e).__name__}: {e}"
                    shot = self.safe_shot(page, f"err_{job['id']}")
            # drop any tabs this job spawned (career-page copies, form tabs)
            self._close_extra_tabs(page)
            self.tracker.finish_application(app_id, status, note, shot)
            self.tracker.set_status(job["id"], status, note)
            if status in ("needs_you", "failed"):
                self.safe_html(page, f"{status}_{job['id']}")
            self.notify.send(f"[{self.name}] {status.upper()} — '{(job['title'] or '')[:48]}' "
                             f"@ {(job['company'] or '')[:20]}" + (f" | {note}" if note else ""))
            done += 1
            streak = self._breaker_stepped(status, streak, note)
            if breaker and streak >= breaker:
                self.notify.send(
                    f"[{self.name}] circuit breaker: {streak} jobs in a row did NOT "
                    f"apply — stopping this run (site flow may have changed). "
                    f"Fix, then: retry {self.name}", toast=True)
                self.tracker.log_event(
                    "run", f"[{self.name}] circuit breaker tripped after "
                           f"{streak} consecutive non-applies")
                break
            if status == "skipped":
                # rejected listings have no session to protect — a short
                # breath is enough; only real form interactions get the
                # full human pacing above
                self.human_pause(1.0, 2.0)
            else:
                self.human_pause()
        self.notify.send(f"[{self.name}] apply run finished: {done} processed "
                         f"(applied today: {self.tracker.applied_today(self.name)})")
        return done

    # ==================================================== screener learning
    def _learn_from_leftover(self, job, note: str) -> bool:
        """The wizard got stuck on unknown required inputs: ask the user right
        here in the terminal, save each answer into the answer library
        (answers.yaml), and tell the caller a retry is worthwhile.

        Returns True when at least one answer was learned (=> the apply step
        is retried once). Blank answers skip; Ctrl+C/EOF just stops learning.
        Set run.interactive_learning: false (or --no-learn) for unattended runs.
        """
        if not (self.settings.get("run", {}) or {}).get("interactive_learning", True):
            return False
        note = note or ""
        for prefix in ("needs your input: ", "partial: "):
            if note.startswith(prefix):
                questions = [q.strip() for q in note[len(prefix):].split(";") if q.strip()]
                break
        else:
            return False
        if not questions:
            return False
        print(f"\n[{self.name}] wizard is stuck on unknown screening question(s) for "
              f"'{(job['title'] or '')[:56]}' @ {(job['company'] or '')[:24]}':")
        learned = 0
        try:
            for q in questions:
                clean = re.sub(r"\s*\[radio\]\s*$", "", q)
                if self.answers.match(clean):
                    continue  # answer is known; the widget itself failed us instead
                extra = " (one of the option texts)" if clean != q else ""
                ans = input(f"  Q: {clean}{extra}\n  A (blank = skip): ").strip()
                if not ans:
                    continue
                self.answers.learn(clean, ans)
                learned += 1
                self.notify.send(f"[{self.name}] learned screener: {clean[:70]!r} "
                                 f"-> {ans[:60]!r}")
        except (EOFError, KeyboardInterrupt):
            print("\n  (learning skipped — this run continues as-is)")
        return learned > 0

    # ==================================================== profile mapping
    def profile_value_for(self, context: str) -> str | None:
        ctx_l = (context or "").lower()
        for alias, key in ALIAS_MAP.items():
            if alias in ctx_l:
                v = self._leaf_index.get(key)
                if v is not None and str(v).strip():
                    return str(v)
        return None

    def infer_screener(self, question: str) -> str | None:
        """Standard screeners answered straight from the profile."""
        q = (question or "").lower()
        if "authorized" in q or "legally" in q or "eligible" in q:
            return self._s((self.profile.get("work_auth") or {}).get("legally_authorized")) or "Yes"
        if "sponsorship" in q or "visa" in q:
            return self._s((self.profile.get("work_auth") or {}).get("require_sponsorship")) or "No"
        if "relocat" in q:
            return self._s((self.profile.get("experience") or {}).get("willing_to_relocate"))
        if "notice" in q:
            return self._s((self.profile.get("experience") or {}).get("notice_period"))
        if "ctc" in q or "salary" in q or "compensation" in q:
            exp = self.profile.get("experience") or {}
            if "current" in q and "expected" not in q:
                return self._s(exp.get("current_salary"))  # unknown -> learn it
            return self._s(exp.get("expected_salary"))
        if "currently employed" in q or "currently working" in q:
            return self._s((self.profile.get("experience") or {}).get("currently_employed"))
        return None

    @staticmethod
    def _s(v) -> str | None:
        return str(v).strip() if v is not None and str(v).strip() else None

    def answer_for(self, question: str) -> str | None:
        """Answers library first (curated), then profile inference."""
        return self.answers.match(question) or self.infer_screener(question)

    # ======================================================= form helpers
    @staticmethod
    def collect(page: Page):
        return page.evaluate(COLLECT_JS)

    @staticmethod
    def required_leftover(page: Page) -> list[str]:
        try:
            return page.evaluate(REQUIRED_JS)
        except Exception:
            return []

    def _resolve_form(self, page: Page):
        """Where the apply form actually lives: the main page when it carries
        the controls, else the child iframe that hosts them (indeed-group
        SmartApply + most external ATS embeds). Same behavior as before when
        the main page holds the form — the frame search only runs when the
        main page has fewer than 3 inputs."""
        try:
            if page.locator("input, select, textarea").count() >= 3:
                return page
        except Exception:
            pass
        try:
            for frame in page.frames[1:]:
                try:
                    if frame.locator("input").count() >= 3:
                        return frame
                except Exception:
                    continue
        except Exception:
            pass
        return page

    @staticmethod
    def _selector(cell: dict) -> str:
        if cell.get("id"):
            return f"#{cell['id']}"
        if cell.get("name"):
            n = str(cell["name"]).replace('"', '\\"')
            return f'[name="{n}"]'
        return ""

    def set_value(self, page: Page, cell: dict, value: str) -> bool:
        sel = self._selector(cell)
        if not sel:
            return False
        loc = page.locator(sel).first
        try:
            if cell["tag"] == "select":
                opts = cell.get("options") or []
                match = next((o for o in opts if o.strip().lower() == value.strip().lower()), None)
                if not match:
                    match = next((o for o in opts
                                  if value.strip().lower() in o.strip().lower()), None)
                if not match:
                    return False
                loc.select_option(label=match, timeout=4000)
                return True
            loc.fill(value, timeout=4000)
            return True
        except Exception:
            try:  # JS fallback for stubborn widgets
                page.eval_on_selector(sel, """(el, v) => {
                    el.value = v;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""", value)
                return True
            except Exception:
                return False

    @staticmethod
    def click_radio(page: Page, group: dict, answer: str) -> bool:
        a = (answer or "").strip().lower()
        if not a:
            return False
        for opt in group.get("options", []):
            lbl = (opt.get("label") or "").strip().lower()
            if a == lbl or a in lbl or lbl in a:
                name = str(group["name"]).replace('"', '\\"')
                val = str(opt.get("value") or "").replace('"', '\\"')
                sel = f'input[name="{name}"][value="{val}"]'
                try:
                    page.check(sel, timeout=3000)
                    return True
                except Exception:
                    continue
        return False

    @staticmethod
    def upload_resume_once(page: Page) -> bool:
        if not RESUME_PATH.exists():
            return False
        try:
            loc = page.locator("input[type=file]").first
            if loc.count() == 0:
                return False
            loc.set_input_files(str(RESUME_PATH), timeout=5000)
            return True
        except Exception:
            return False

    @staticmethod
    def click_matching(page: Page, patterns: list[str]) -> str | None:
        """Click the first visible clickable matching any pattern (regex), in order.

        Order matters: Next/Continue must be tried BEFORE submit so wizard
        steps are never skipped.
        """
        import re as _re
        for pat in patterns:
            try:
                rx = _re.compile(pat, _re.I)
                loc = page.get_by_role("button", name=rx).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=3000)
                    return pat
                subs = page.locator("input[type=submit]")
                for i in range(min(subs.count(), 6)):
                    el = subs.nth(i)
                    if el.is_visible() and rx.search(el.get_attribute("value") or ""):
                        el.click(timeout=3000)
                        return pat
                link = page.locator("a").filter(has_text=rx).first
                if link.count() and link.is_visible():
                    link.click(timeout=3000)
                    return pat
            except Exception:
                continue
        return None

    @staticmethod
    def find_apply(page: Page, locators, role_rx=None):
        """First VISIBLE match wins, per selector. Pages carry
        responsive/hydration duplicate buttons where the first DOM match can
        be a hidden twin — checking only `.first` used to skip the real
        button (found live 2026-10-19 on glassdoor)."""
        for sel in locators:
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 12)):
                    el = loc.nth(i)
                    try:
                        if el.is_visible():
                            return el
                    except Exception:
                        continue
            except Exception:
                continue
        if role_rx:
            for role in ("button", "link"):
                try:
                    loc = page.get_by_role(role, name=role_rx)
                    for i in range(min(loc.count(), 12)):
                        el = loc.nth(i)
                        try:
                            if el.is_visible():
                                return el
                        except Exception:
                            continue
                except Exception:
                    continue
        return None

    # ============================================================ wizard
    def tick_declarations(self, page: Page) -> int:
        """Auto-tick consent/authorization check-boxes if the site asks for them."""
        if not self.DECLARATION_RX:
            return 0
        n = 0
        try:
            boxes = page.locator("input[type=checkbox]:visible")
            for i in range(min(boxes.count(), 10)):
                box = boxes.nth(i)
                if box.is_checked():
                    continue
                txt = ""
                try:
                    lbl = (box.evaluate("el => (el.closest('label')||el.closest('div'))?.textContent") or "")
                    txt = re.sub(r"\s+", " ", lbl).lower()
                except Exception:
                    pass
                if txt and self.DECLARATION_RX.search(txt):
                    box.check(timeout=2000)
                    n += 1
                    self.human_pause(1.0, 2.5)
        except Exception:
            pass
        return n

    def _fill_pass(self, page: Page) -> bool:
        """One sweep: fill everything mappable. Returns True if anything filled."""
        progress = False
        for cell in self.collect(page):
            if cell.get("tag") == "radio-group":
                ans = self.answer_for(cell.get("question") or "")
                if ans and self.click_radio(page, cell, ans):
                    progress = True
                    self.human_pause(1.5, 3.5)
                continue
            ctx = " | ".join(x for x in (cell.get("label"), cell.get("placeholder"),
                                         cell.get("name"), cell.get("id")) if x)
            zone = " ".join(x for x in (cell.get("near"), cell.get("label")) if x)
            value = self.profile_value_for(ctx)
            if not value:
                value = self.answer_for(zone)
            if cell.get("tag") == "textarea" and not value:
                blob = self.answers.blobs.get("cover_letter") or ""
                value = self.answers.resolve(blob) if blob else None
            if value and self.set_value(page, cell, value):
                progress = True
                self.human_pause(1.5, 3.5)
        return progress

    def _login_needed(self, page: Page) -> bool:
        try:
            if re.search(LOGIN_URL_RX, (page.url or "")):
                return True
            return page.locator("input[type=password]:visible").count() > 0
        except Exception:
            return False

    def logged_in_signal(self, page: Page) -> bool | None:
        """Optional per-site override: extra evidence login is complete.

        None = unknown; bool otherwise. The wait considers login done when
        url/password checks clear AND signal is not False.
        """
        return None

    def preflight(self, page: Page) -> bool | None:
        """Cheap session check before a run: load home and ask the site's
        logged_in_signal. None = unknown (site has no signal)."""
        if not self.home:
            return None
        try:
            page.goto(self.home, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1000)
        except Exception:
            return None
        try:
            return self.logged_in_signal(page)
        except Exception:
            return None

    def reconcile_check(self, page: Page, job) -> bool | None:
        """Does the SITE itself confirm this job as applied?
        True = yes / False = clearly not / None = can't tell."""
        if self.applied_signal(page):
            return True
        try:
            has_apply_btn = page.get_by_role(
                "button",
                name=re.compile(r"^(easy apply|quick apply|apply now|apply)$",
                                re.I)).count() > 0
        except Exception:
            has_apply_btn = False
        return False if has_apply_btn else None

    @staticmethod
    def _dead_listing_and_text(title: str, text: str) -> str | None:
        """A not-found/expired listing page must never be judged as a job post."""
        low = (text or "").lower()
        title_l = (title or "").lower()
        if ("job is ooo" in low or "it's not here" in low
                or any(k in title_l for k in ("not found", "job is ooo",
                                              "expired", "no longer available"))):
            return "listing is dead (not-found/expired page)"
        return None

    def _dead_listing(self, page: Page, text: str) -> str | None:
        try:
            title = page.title() or ""
        except Exception:
            title = ""
        return self._dead_listing_and_text(title, text)

    def validate_dead_links(self, page: Page, limit: int = 8) -> int:
        """Sweep the front of the queue for dead listings so they never eat an
        apply slot. Only marks rows whose page clearly says gone; anything
        uncertain is left alone. Returns the number of rows checked."""
        if limit <= 0:
            return 0
        try:
            rows = self.tracker.queued(source=self.name, limit=limit)
        except Exception:
            return 0
        checked = 0
        for job in rows:
            try:
                page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(800)
                text = self._page_text(page)
                reason = self._dead_listing(page, text)
                if reason:
                    self.tracker.set_status(job["id"], "skipped", reason)
                    self.notify.send(f"[{self.name}] swept a dead listing: "
                                     f"'{(job['title'] or '')[:44]}'")
                checked += 1
            except Exception:
                continue
        return checked

    def log_unknown_questions(self, jid, questions) -> None:
        """Park unknown screening questions for later batch-answering (handy
        for --no-learn runs): data/logs/unknown_questions.jsonl"""
        try:
            path = SHOT_DIR.parent / "unknown_questions.jsonl"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": dt.datetime.now().isoformat(timespec="seconds"),
                    "site": self.name, "job_id": jid,
                    "questions": list(questions),
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ---- quiet-run window control --------------------------------------
    # settings.run.browser_window: minimized (default) — the browser borrows
    # the taskbar instead of the screen. AS OF 2026-10-26 the bot never
    # restores the window by itself: login / Cloudflare / any "hands needed"
    # step arrives as a toast (+optional Telegram) and the user clicks the
    # taskbar icon whenever convenient. run.pop_on_action: true restores
    # the old pop-up-for-hands behavior.
    def _quiet_window(self, page: Page, state: str) -> None:
        """Window state changes for quiet runs. Minimize actions always
        apply; "normal" (a pop-up) only fires when run.pop_on_action is
        explicitly set — never by default."""
        try:
            if normalize_mode(
                    (self.settings.get("run") or {}).get("browser_window")
            ) != "minimized":
                return
            if state == "normal" and not (
                    (self.settings.get("run") or {}).get("pop_on_action", False)):
                return          # the toast is the signal, not the screen
            set_window_state(page, state)
        except Exception:
            pass

    def await_manual_login(self, page: Page) -> bool:
        minutes = int((self.settings.get("limits", {}) or {}).get("login_manual_wait_min", 10))
        self.notify.send(f"ACTION NEEDED — log in to {self.name}: click the "
                         f"MINIMIZED browser icon in the taskbar and log in "
                         f"(waiting up to {minutes} min)", toast=True)
        try:
            deadline = time.time() + minutes * 60
            while time.time() < deadline:
                page.wait_for_timeout(5000)
                try:
                    fix_offscreen_restore(page)   # user's taskbar click -> visible
                    if (re.search(LOGIN_URL_RX, page.url or "")
                            or page.locator("input[type=password]:visible").count() > 0):
                        continue
                    if self.logged_in_signal(page) is False:
                        continue
                    return True
                except Exception:
                    continue
            return False
        finally:
            self._quiet_window(page, "minimized")  # taskbar again

    # Cloudflare / Turnstile interstitial markers ("Additional Verification
    # Required" page, seen on indeed). A human click clears it — poll while
    # the user does, then let the flow continue on the rendered page.
    CF_MARKERS = ("additional verification required", "verify you are human",
                  "troubleshooting cloudflare errors")

    def _cf_challenge(self, page: Page) -> bool:
        try:
            html = (page.content() or "").lower()
        except Exception:
            return False
        return any(m in html for m in self.CF_MARKERS)

    def await_manual_captcha(self, page: Page, job) -> bool:
        """Pause while the user solves a Cloudflare 'verify you are human'
        checkbox in the opened browser window (quiet runs pop the window up
        for this step). True as soon as the interstitial is gone."""
        minutes = int((self.settings.get("limits", {}) or {})
                      .get("captcha_manual_wait_min", 5))
        self.notify.send(f"ACTION NEEDED — Cloudflare check on {self.name} "
                         f"job {job['id']}: click the MINIMIZED browser icon "
                         f"in the taskbar, solve 'Verify you are human' "
                         f"(waiting up to {minutes} min)", toast=True)
        try:
            deadline = time.time() + minutes * 60
            while time.time() < deadline:
                try:
                    page.wait_for_timeout(4000)
                    if page.is_closed():
                        return False
                    fix_offscreen_restore(page)   # taskbar click -> visible
                    if not self._cf_challenge(page):
                        return True
                except Exception:
                    return False
            return False
        finally:
            self._quiet_window(page, "minimized")  # taskbar again

    # SmartApply identity gate: mid-flow the apply area (or the whole tab)
    # can bounce to Indeed's sign-in page even WITH a live session — the
    # identity service wants a fresh "Continue". Seen live 2026-11-02 on
    # glassdoor + indeed: url secure.indeed.com/..., a minimized
    # profile.indeed.com/... popup (popup guard telemetry), or the plain
    # "Ready to take the next step? / Email address" page (title "Sign In |
    # Indeed Accounts").
    SMARTAPPLY_SIGNIN_RX = re.compile(
        r"secure\.indeed\.com/(?:auth|signin)|profile\.indeed\.com", re.I)

    def _smartapply_signin_gate(self, page: Page) -> bool:
        """True when the page (root tab or any frame) is sitting on
        Indeed's sign-in identity gate instead of an application form."""
        try:
            urls = [page.url or ""]
            try:
                urls += [fr.url or "" for fr in page.frames]
            except Exception:
                pass
            for u in urls:
                if u and self.SMARTAPPLY_SIGNIN_RX.search(u):
                    return True
            txt = (page.inner_text("body") or "").lower()
        except Exception:
            return False
        # the sign-in headline + its only input; BOTH together so a normal
        # SmartApply contact block (which has an email field) never matches
        return ("ready to take the next step" in txt
                and "email address" in txt)

    def await_manual_fix(self, page: Page, jid, what: str, done_fn) -> bool:
        """Bounded hands-needed wait INSIDE a form flow (SmartApply sign-in
        gate, disabled submit awaiting a human tick). Toasts, then polls
        while the user clicks the taskbar icon and completes the step;
        done_fn(page) returning True ends the wait. False on timeout or a
        closed window (one done_fn retry covers the in-flight navigations
        these gates trigger). Mirrors await_manual_captcha."""
        minutes = int((self.settings.get("limits", {}) or {})
                      .get("captcha_manual_wait_min", 5))
        self.notify.send(f"ACTION NEEDED — {what} on {self.name} "
                         f"job {jid}: click the MINIMIZED browser icon "
                         f"in the taskbar and finish it "
                         f"(waiting up to {minutes} min)", toast=True)
        try:
            deadline = time.time() + minutes * 60
            while time.time() < deadline:
                try:
                    page.wait_for_timeout(4000)
                    if page.is_closed():
                        return False
                    fix_offscreen_restore(page)   # taskbar click -> visible
                    if done_fn(page):
                        return True
                except Exception:
                    try:
                        if done_fn(page):
                            return True
                    except Exception:
                        return False
            return False
        finally:
            self._quiet_window(page, "minimized")  # taskbar again

    def _confirmation_phrase(self, page: Page) -> str:
        """The matched confirmation phrase ("" when none). Reads VISIBLE text
        only — page.content() includes <script> JSON that false-matched."""
        try:
            url_l = (page.url or "").lower()
        except Exception:
            url_l = ""
        # \b keeps "…/application-complete" but not "incomplete"-style URLs:
        # a bare "complete" substring matched those before (found live
        # 2026-10-19 on the simplyhired confirmation blanks).
        m = re.search(r"confirmation|\bcomplet(?:e|ed)\b", url_l)
        if m:
            # URL-only signals fire while the SPA may still be painting (the
            # captured shot proved nothing) — give it a beat and prefer body
            # evidence once it renders.
            try:
                page.wait_for_timeout(2500)
            except Exception:
                pass
            try:
                content = page.inner_text("body").lower()
            except Exception:
                content = ""
            for h in self.CONFIRM_HINTS:
                if h in content:
                    return h
            return f"url contains '{m.group(0)}'"
        try:
            content = page.inner_text("body").lower()
        except Exception:
            content = ""
        for h in self.CONFIRM_HINTS:
            if h in content:
                return h
        return ""

    def _at_confirmation(self, page: Page) -> bool:
        return bool(self._confirmation_phrase(page))

    @classmethod
    def _phrase_in(cls, text: str) -> str:
        """First CONFIRM_HINTS present in arbitrary text (body/sample)."""
        low = (text or "").lower()
        for h in cls.CONFIRM_HINTS:
            if h in low:
                return h
        for h in cls.POST_SUBMIT_PHRASES:
            if h in low:
                return h
        return ""

    @staticmethod
    def _disabled_submit_probe(page: Page) -> dict | None:
        """A visible but DISABLED submit-style button (and whether a
        reCAPTCHA/consent widget is on the page). SmartApply review screens
        disable 'Submit your application' until a human reCAPTCHA check or
        a required acknowledgment is completed — found live 2026-10-23."""
        for fr in page.frames:
            try:
                hit = fr.evaluate(
                    "() => { const dis=[...document.querySelectorAll("
                    "  'button:disabled, input[type=submit]:disabled, ' +"
                    "  '[role=button][aria-disabled=\"true\"]')]"
                    " .filter(e => e.offsetParent !== null && /submit|send|apply/i"
                    "             .test(((e.innerText||e.value||'')+'').trim()));"
                    " if (!dis.length) return null;"
                    " const cap = document.querySelectorAll("
                    "   'iframe[src*=\"recaptcha\"], .g-recaptcha, [class*=\"recaptcha\"]')"
                    "   .length;"
                    " return {blocked: dis.length, captcha: cap > 0}; }")
                if hit:
                    return hit
            except Exception:
                continue
        return None

    @staticmethod
    def _host_family(host: str) -> str:
        """Normalize a host OR full URL for same-site comparison (drops
        scheme/path/port/www + country label):
        in.indeed.com -> indeed.com ; https://www.glassdoor.co.in -> glassdoor.co.in"""
        h = (host or "").lower()
        h = re.sub(r"^[a-z][a-z0-9+.-]*://", "", h)   # drop scheme
        h = h.split("/")[0].split(":")[0]             # drop path + port
        h = re.sub(r"^www\.", "", h)
        labels = h.split(".")
        if len(labels) >= 3 and len(labels[0]) == 2:
            h = ".".join(labels[1:])
        return h

    # ------------------------------------------------- external ATS chase
    @staticmethod
    def _url_host(url: str | None) -> str:
        try:
            m = re.match(r"https?://([^/?#]+)", url or "")
            return (m.group(1) or "").lower() if m else ""
        except Exception:
            return ""

    def _host_allowed(self, host: str) -> bool:
        """Same-site (or shared-infra allow-list) membership for apply hops."""
        fam = self._host_family(host)
        home_fam = self._host_family(self.home)
        if fam == home_fam or fam.endswith("." + home_fam):
            return True
        for a in self.ALLOWED_APPLY_FAMILIES:
            if fam == a or fam.endswith("." + a):
                return True
        return False

    @property
    def external_autofill_enabled(self) -> bool:
        """run.external_autofill (default true): when an apply flow hops to a
        company ATS, try to fill that form automatically instead of parking."""
        return bool((self.settings.get("run", {}) or {}).get("external_autofill", True))

    def _safe_external_form(self, page: Page) -> bool:
        """True when an external page unmistakably carries an application
        form (resume slot / screeners / a full field set + a submit-ish
        button). Deliberately rejects contact-form lookalikes (<=3 fields)."""
        try:
            return safe_from_probe(page.evaluate(SAFE_FORM_JS))
        except Exception:
            return False

    def _external_autofill_or_park(self, page: Page, jid, host: str,
                                   url: str | None = None):
        """Decide the fate of an off-domain apply hop.

        Returns None when the bot should TAKE OVER and fill the external
        application form, or a ('needs_you', ...) park tuple when it can't.
        Park wording keeps the 'external apply flow' prefix so the benign-
        park circuit-breaker list and the default retry exclusion still
        behave exactly as before."""
        if not self.external_autofill_enabled:
            return ("needs_you", f"external apply flow ({host})",
                    self.safe_shot(page, f"external_{jid}"))
        fam = ats_family(host)
        if url:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                self.notify.send(f"[{self.name}] external goto failed "
                                 f"({host}): {type(e).__name__}")
                return ("needs_you",
                        f"external apply flow ({host}): {url[:120]}",
                        self.safe_shot(page, f"formlink_{jid}"))
            page.wait_for_timeout(2500)
        if fam is None and not self._safe_external_form(page):
            self.safe_html(page, f"extcold_{jid}")
            return ("needs_you",
                    f"external apply flow ({host}) — "
                    "no application form detected on the page",
                    self.safe_shot(page, f"external_{jid}"))
        landed = self._url_host(page.url)
        if landed and not ats_family(landed) and not self._host_allowed(landed):
            # a redirect moved us somewhere else entirely (login portals,
            # mail shares, trackers); only proceed if that page is a form
            if not self._safe_external_form(page):
                return ("needs_you",
                        f"external apply flow ({landed or host})",
                        self.safe_shot(page, f"external_{jid}"))
        self.notify.send(f"[{self.name}] external ATS autofill: "
                         f"{fam or 'generic form'} on {host}")
        return None

    @staticmethod
    def _wrap_external_note(host: str, fam: str, result: tuple) -> tuple:
        """After we ATTEMPT an external chase, failed parks keep the benign
        'external apply flow' prefix (circuit breaker + retry exclusions)
        while still carrying the real reason for diagnosis."""
        status, note, shot = result
        if status in ("needs_you", "failed") \
                and not (note or "").lower().startswith("external apply flow"):
            note = (f"external apply flow (attempted {fam} ATS: {host}): "
                    f"{note}")[:240]
        return (status, note, shot)

    def _external_guard_block(self, page: Page, jid):
        """Same-site allow-list check: a (needs_you, ...) tuple or None.

        Shared by the initial apply click AND every later tab adoption. When
        external autofill is on and the target looks fillable (known ATS
        family, or an unknown host carrying a real application form), it
        returns None so the wizard continues and fills the external form."""
        if not self.EXTERNAL_APPLY_GUARD:
            return None
        host = self._url_host(page.url)
        if not host:
            return None
        if self._host_allowed(host):
            return None
        return self._external_autofill_or_park(page, jid, host)

    def applied_signal(self, page: Page) -> bool:
        """Site override: the page itself proves this job is (now) applied."""
        return False

    def dismiss_interstitial(self, page: Page) -> None:
        """Site override: skip/close optional nudge overlays that block the flow."""
        pass

    def external_apply_signal(self, page: Page) -> bool:
        """Site override: page shows the apply flow handed off to a company site."""
        return False

    # =============================================== chat-style apply flows
    def chatbot_present(self, page: Page, quick: bool = False) -> bool:
        """Site override: the Apply click opened a chat widget (no form).

        `quick=True` is the per-iteration probe inside the wizard loop: it
        must answer fast (single look, no retry waits) so form jobs don't pay
        a detection penalty on every step.
        """
        return False

    def chatbot_flow(self, page: Page, jid) -> tuple[str, str, str]:
        """Site override: drive the chat widget from question to submission."""
        return ("needs_you", "chat-style apply flow is not supported here",
                self.safe_shot(page, f"chat_{jid}"))

    # ======================================================= tab management
    @staticmethod
    def _tab_list(page: Page) -> list:
        try:
            return list(page.context.pages)
        except Exception:
            return []

    def _adopt_new_tab(self, page: Page, tabs_before: list):
        """After a click, switch to a freshly opened tab if there is one.

        Returns (page, followed). Late-arriving tabs are caught because the
        wizard calls this again at the top of every step."""
        try:
            fresh = [p for p in page.context.pages
                     if p not in tabs_before and not p.is_closed()]
        except Exception:
            fresh = []
        if not fresh:
            return page, False
        newp = fresh[-1]
        try:
            newp.wait_for_load_state("domcontentloaded", timeout=20000)
        except Exception:
            pass
        try:
            newp.wait_for_timeout(1500)
        except Exception:
            pass
        return newp, True

    def _close_extra_tabs(self, root: Page) -> None:
        """Close tabs this job spawned so long sessions don't pile up copies
        of the same career page. Never touches the root page."""
        try:
            pages = list(root.context.pages)
        except Exception:
            return
        for p in pages:
            if p is root:
                continue
            try:
                p.close()
            except Exception:
                continue

    def wizard(self, page: Page, jid, apply_loc) -> tuple[str, str, str]:
        """Generic apply flow from the Apply click to submission/confirmation.

        `page` = the root page (screenshots, url checks, confirm scans);
        the actual form target is resolved per-iteration via _resolve_form()
        so iframe-hosted flows work too.
        """
        tabs_before: list = self._tab_list(page)
        if apply_loc:
            try:
                apply_loc.click(timeout=5000)
            except Exception as e:
                return ("needs_you", f"apply click failed: {type(e).__name__}",
                        self.safe_shot(page, f"clickfail_{jid}"))
            page.wait_for_timeout(random.randint(1500, 3000))
            # "Apply"/"Apply Now ↗" often opens the real form in a NEW TAB
            # (glassdoor/simplyhired -> smartapply.indeed.com). Follow it —
            # and send it straight back to the taskbar: a freshly adopted
            # popup window would otherwise sit in the foreground for the
            # whole wizard (the context guard also covers this; this is
            # the belt to its suspenders).
            page, followed = self._adopt_new_tab(page, tabs_before)
            if followed:
                tabs_before = self._tab_list(page)
                self._quiet_window(page, "minimized")
            blocked = self._external_guard_block(page, jid)
            if blocked:
                return blocked
        if self._login_needed(page):
            landed = self._url_host(page.url)
            if landed and not self._host_allowed(landed):
                # external ATS login walls: never demand a manual 10-minute
                # login for a company portal the user may not even have
                return ("needs_you",
                        f"external apply flow ({landed}) — login required",
                        self.safe_shot(page, f"login_{jid}"))
            if not self.await_manual_login(page):
                return ("needs_you", "manual login required (timed out)",
                        self.safe_shot(page, f"login_{jid}"))
        self.dismiss_interstitial(page)
        if self.applied_signal(page):
            # e.g. Naukri 1-click apply: the click already submitted, page shows "Applied"
            return ("applied", "applied state detected after click",
                    self.safe_shot(page, f"app_{jid}"))
        if self.external_apply_signal(page):
            return ("needs_you", "external apply flow (company website)",
                    self.safe_shot(page, f"external_{jid}"))
        if self.chatbot_present(page):
            return self.chatbot_flow(page, jid)
        return self._form_loop(page, jid, tabs_before)

    def _form_loop(self, page: Page, jid, tabs_before: list) -> tuple[str, str, str]:
        """The fill -> next -> submit step loop shared by the site's own
        wizard AND external-ATS chases (see _external_autofill_or_park).

        When the loop runs on an EXTERNAL host, every failure keeps the
        benign 'external apply flow' prefix so a storm of un-fillable SPA
        apply portals can never trip the circuit breaker."""
        started_host = self._url_host(page.url)
        chasing = bool(started_host) and not self._host_allowed(started_host)
        result = self._form_loop_inner(page, jid, tabs_before)
        if chasing and result[0] in ("needs_you", "failed"):
            fam = ats_family(started_host) or "generic"
            result = self._wrap_external_note(started_host, fam, result)
        return result

    def _form_loop_inner(self, page: Page, jid, tabs_before: list) -> tuple[str, str, str]:
        max_steps = int((self.settings.get("limits", {}) or {}).get("max_wizard_steps", 30))
        budget = int((self.settings.get("limits", {}) or {}).get("per_job_budget_sec", 0) or 0)
        deadline = (time.time() + budget) if budget else 0.0
        stall = 0
        quiet = 0
        for _step in range(max_steps):
            if deadline and time.time() > deadline:
                return ("needs_you", f"per-job time budget ({budget}s) exceeded",
                        self.safe_shot(page, f"budget_{jid}"))
            if _step % 8 == 7:
                # mid-run taskbar clicks surface a window whose restore
                # placement can sit off-screen — pull it into view here too
                # (call sites above cover the dedicated hands-waits)
                fix_offscreen_restore(page)
            # a previous click (or a late popup) may have opened a new tab:
            # adopt it and re-check the external guard BEFORE clicking again,
            # so we never re-click a button that spawns duplicate career-page
            # tabs (found live 2026-10-19)
            late_page, followed = self._adopt_new_tab(page, tabs_before)
            if followed:
                page = late_page
                tabs_before = self._tab_list(page)
                self._quiet_window(page, "minimized")   # popup -> taskbar
                blocked = self._external_guard_block(page, jid)
                if blocked:
                    return blocked
            if self.chatbot_present(page, quick=True):
                # a chat widget opened (or was missed by the post-click race):
                # hand over BEFORE the wizard touches its elements — a direct
                # file-input upload here is rejected server-side and pollutes
                # the conversation (found live 2026-10-19, naukri 267/426)
                return self.chatbot_flow(page, jid)
            if self._smartapply_signin_gate(page):
                # identity auto-continue hops (profile.indeed.com with a live
                # session) move on by themselves — give them a beat before
                # noising the user (2026-11-02)
                try:
                    page.wait_for_timeout(8000)
                except Exception:
                    pass
            if self._smartapply_signin_gate(page):
                # SmartApply bounced to Indeed's sign-in mid-flow ("Ready to
                # take the next step?" / secure.indeed.com / profile popup):
                # one human Continue fixes it — wait instead of parking
                if self.await_manual_fix(
                        page, jid, "SmartApply wants a fresh sign-in — "
                        "click its Continue button",
                        lambda p: not self._smartapply_signin_gate(p)):
                    try:
                        page.wait_for_timeout(3000)
                    except Exception:
                        pass
                    continue   # the form re-renders with the identity applied
                return ("needs_you", "SmartApply sign-in gate still up "
                        "(manual wait timed out)",
                        self.safe_shot(page, f"signin_{jid}"))
            target = self._resolve_form(page)
            progress = self._fill_pass(target)
            self.tick_declarations(target)
            self.upload_resume_once(target)
            leftover = self.required_leftover(target)
            if leftover and not progress:
                self.log_unknown_questions(jid, leftover)
                return ("needs_you", "needs your input: " + "; ".join(leftover[:4]),
                        self.safe_shot(page, f"stuck_{jid}"))
            if leftover and progress:
                stall += 1
                if stall > 2:
                    self.log_unknown_questions(jid, leftover)
                    return ("needs_you", "partial: " + "; ".join(leftover[:3]),
                            self.safe_shot(page, f"stall_{jid}"))
            if progress:
                quiet = 0
            self.human_pause()
            clicked = self.click_matching(target, self.NEXT_PATTERNS)
            if not clicked:
                clicked = self.click_matching(target, self.SUBMIT_PATTERNS)
            if not clicked:
                # a chat-style panel may have opened late; hand it over now
                if self.chatbot_present(page):
                    return self.chatbot_flow(page, jid)
                ph = (self._confirmation_phrase(page)
                      or self._confirmation_phrase_safe(target))
                if ph or self.applied_signal(page):
                    return ("applied", f"confirmed: {ph or 'applied state'}",
                            self.safe_shot(page, f"app_{jid}"))
                if self.external_apply_signal(page):
                    return ("needs_you", "external apply flow (company website)",
                            self.safe_shot(page, f"external_{jid}"))
                # smartapply-style forms keep modules in nested frames and show
                # transient screens ("Preparing review") — sweep every frame,
                # then give slow states a few quiet retries before deciding.
                swept = False
                try:
                    for fr in page.frames:
                        if fr is target:
                            continue
                        if (self.click_matching(fr, self.NEXT_PATTERNS)
                                or self.click_matching(fr, self.SUBMIT_PATTERNS)):
                            swept = True
                            break
                except Exception:
                    pass
                if swept:
                    page.wait_for_timeout(random.randint(1500, 3500))
                    quiet = 0
                    continue
                allow = 8 if self._looks_loading(page) else 2
                if quiet < allow:
                    quiet += 1
                    page.wait_for_timeout(5000)
                    continue
                if not leftover and not self._form_present(target):
                    # small-ATS job pages host the form behind an entry button
                    # ("APPLY FOR THIS JOB" — lever, live 2026-10-23); click
                    # it via the apply-entry sweep and keep looping.
                    opened = False
                    try:
                        opened = bool(self.click_matching(target, self.APPLY_PATTERNS))
                        if not opened:
                            for fr in page.frames:
                                if fr is target:
                                    continue
                                if self.click_matching(fr, self.APPLY_PATTERNS):
                                    opened = True
                                    break
                    except Exception:
                        pass
                    if opened:
                        page.wait_for_timeout(random.randint(1500, 3500))
                        quiet = 0
                        continue
                    return ("needs_you",
                            "form closed without confirmation — verify manually",
                            self.safe_shot(page, f"verify_{jid}"))
                dis = self._disabled_submit_probe(page)
                if dis:
                    # SmartApply review screens keep Submit disabled until a
                    # human reCAPTCHA tick / required acknowledgment — one
                    # user click finishes the application; wait for it
                    if self.await_manual_fix(
                            page, jid, "submit needs a human check — tick "
                            "the reCAPTCHA box / acknowledgment then click "
                            "Submit",
                            lambda p: not self._disabled_submit_probe(p)):
                        try:
                            page.wait_for_timeout(2000)
                        except Exception:
                            pass
                        continue   # form now submitable OR already submitted
                    why = ("needs your input: submit button is disabled"
                           + (" — reCAPTCHA/human check or required "
                              "acknowledgment pending" if dis.get("captcha") else "")
                           + " — click Submit in the browser to finish")
                    return ("needs_you", why,
                            self.safe_shot(page, f"nobtn_{jid}"))
                return ("needs_you", "no next/submit button found",
                        self.safe_shot(page, f"nobtn_{jid}"))
            quiet = 0
            # a fast redirect (SmartApply -> back to the board) can erase the
            # confirmation phrase within seconds; sample the form text the
            # instant after the click and keep scanning it below
            sample = ""
            try:
                sample = (target.inner_text("body") or "")[:4000]
            except Exception:
                pass
            page.wait_for_timeout(random.randint(1500, 3500))
            ph = (self._phrase_in(sample)
                  or self._confirmation_phrase(page)
                  or self._confirmation_phrase_safe(target))
            if ph or self.applied_signal(page):
                return ("applied", f"confirmed: {ph or 'applied state'}",
                        self.safe_shot(page, f"app_{jid}"))
            if "submit" in str(clicked).lower():
                # a slow confirmation may still be rendering; re-check briefly
                for _ in range(3):
                    page.wait_for_timeout(3000)
                    t2 = self._resolve_form(page)
                    ph = (self._phrase_in(sample)
                          or self._confirmation_phrase(page)
                          or self._confirmation_phrase_safe(t2))
                    if ph or self.applied_signal(page):
                        break
                if ph or self.applied_signal(page):
                    return ("applied", f"confirmed: {ph or 'applied state'}",
                            self.safe_shot(page, f"app_{jid}"))
                if not self._form_present(self._resolve_form(page)) \
                        and not self.required_leftover(self._resolve_form(page)):
                    return ("needs_you", "submit clicked; no confirmation yet — "
                            "verify manually", self.safe_shot(page, f"verify_{jid}"))
                return ("needs_you", "verify submission manually",
                        self.safe_shot(page, f"verify_{jid}"))
        return ("needs_you", f"wizard exceeded {max_steps} steps",
                self.safe_shot(page, f"long_{jid}"))

    def _confirmation_phrase_safe(self, target) -> str:
        try:
            content = (target.inner_text("body") or "").lower()
        except Exception:
            return ""
        for h in self.CONFIRM_HINTS:
            if h in content:
                return h
        return ""

    def _at_confirmation_safe(self, target) -> bool:
        return bool(self._confirmation_phrase_safe(target))

    def _form_present(self, page: Page) -> bool:
        try:
            return page.locator("input, select, textarea").count() >= 2
        except Exception:
            return False

    LOADING_HINTS = ("preparing review", "loading", "please wait", "just a moment",
                     "one moment", "hang tight", "preparing your")

    def _looks_loading(self, page: Page) -> bool:
        """Transient loading screens (smartapply "Preparing review") have no
        form but are NOT a finished flow — they deserve a longer quiet wait."""
        try:
            t = page.inner_text("body").lower()
        except Exception:
            return False
        if self._form_present(page):
            return False
        return any(h in t for h in self.LOADING_HINTS)

    # ========================================================= to subclass
    def fetch_new_jobs(self, page: Page) -> int:
        raise NotImplementedError

    def rescore_existing(self) -> int:
        """Re-evaluate every pending row against the CURRENT targets.yaml.

        Delegates to scorer.rescore_pending (shared with the `rescore` CLI
        command so both paths behave identically).
        """
        from ..scorer import rescore_pending
        return rescore_pending(self.tracker, self.targets, self.settings)

    def fetch_and_rescore(self, page: Page) -> int:
        n = self.fetch_new_jobs(page)
        changed = self.rescore_existing()
        self.notify.send(f"[{self.name}] rescore: {changed} rows re-classified "
                         "against current targets")
        return n

    # ------------------------------------------------- pre-apply detail gate
    def _page_text(self, page: Page) -> str:
        try:
            return page.evaluate(
                "() => { const el = document.querySelector('#jobDescriptionText');"
                " const t = (el && el.innerText) || (document.body && document.body.innerText) || '';"
                " return t.slice(0, 15000); }") or ""
        except Exception:
            return ""

    def detail_gate(self, page: Page, job) -> tuple[str, str, str] | None:
        """Final check on the job page for verify_on_detail sites.

        Those sites' listing cards hide experience and skills, so the hard
        rules (band years, must-have skills) are re-run against the full
        posting here, right before any application is submitted. Returns
        None when the site doesn't need the gate (or everything checks out).
        """
        if not self.targets.get("verify_on_detail"):
            return None
        text = ""
        # Cloudflare sometimes answers a job page with an "Additional
        # Verification Required" interstitial; a short wait + reload usually
        # lets it pass — but a "Verify you are human" checkbox needs a click,
        # so hand that over to the (watching) user before giving up.
        for attempt in range(3):
            text = self._page_text(page)
            if len((text or "").strip()) >= 300:
                break
            if self._cf_challenge(page):
                if self.await_manual_captcha(page, job):
                    continue  # solved -> re-read the rendered page
                return ("needs_you", "Cloudflare verification not solved (manual)",
                        self.safe_shot(page, f"captcha_{job['id']}"))
            if attempt == 2:
                break
            try:
                page.wait_for_timeout(5500)
                page.reload(wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3000)
            except Exception:
                break
        if len((text or "").strip()) < 300:
            return ("needs_you", "job page did not render (details unverifiable)",
                    self.safe_shot(page, f"blank_{job['id']}"))
        # dead/expired listings must not be judged by their 404 chrome
        dead = self._dead_listing(page, text)
        if dead:
            return ("skipped", dead, self.gate_shot(page, f"dead_{job['id']}"))
        from ..scorer import detail_verdict
        ok, why = detail_verdict(text, self.targets)
        if not ok:
            return ("skipped", why, self.gate_shot(page, f"exp_{job['id']}"))
        return None

    def apply_job(self, page: Page, job) -> tuple[str, str, str]:
        raise NotImplementedError
