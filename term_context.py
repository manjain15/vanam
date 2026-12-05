"""
Jarvis — Term Context Module
==============================
Reads term_context.json and produces structured summaries
for injection into the morning brief, weekly review, and
weekly intelligence report.

Tracks:
  - Academic: subjects, upcoming assessments, week of term
  - Internships: pipeline status, pending actions, stale applications
  - Mentor: last contact, awaiting response, follow-up nudges
    (optional mentor.email enables auto Gmail drafts via followups.py)
  - Extracurriculars / portfolio: active projects, goals
  - US Exchange: savings progress reminder

USAGE:
  from term_context import get_term_summary, get_flags

  summary = get_term_summary()   # dict — for injecting into briefs
  flags   = get_flags()          # list of urgent nudges for today

UPDATE WORKFLOW:
  - Add assessment due dates as soon as they appear on Moodle
    (or POST /assessments, which calls add_assessment)
  - Mark spec_released true once the spec is out (/spec or PATCH /assessments).
    Assignments and projects omit the field until then, and the planner
    does not schedule them. Exams, quizzes, and in-class tests are treated
    as released when the field is missing (there is no spec to wait for).
  - Update internship statuses after each touchpoint
  - Update mentor.last_contact after every conversation
  - Bump term.week each Monday (or automate via start_date)

Validated writers (patch_mentor, patch_internship, add_internship,
add_assessment) share
mutate_context with the CLI helpers. The agent API uses those writers so
external corrections hit the same locked, atomic file the flags read.
"""

import json
import datetime
import os
import re
import tempfile
from pathlib import Path

import pytz
import config
from json_store import file_lock, atomic_write_json

SCRIPT_DIR   = Path(__file__).parent
CONTEXT_FILE = SCRIPT_DIR / "term_context.json"
TIMEZONE     = pytz.timezone(config.TIMEZONE)

# Statuses the term-update prompt and internship flags already understand.
# offer / rejected / withdrawn stop stale nudges; OA_completed always nudges.
INTERNSHIP_STATUSES = (
    "applied",
    "OA_completed",
    "interview",
    "offer",
    "rejected",
    "withdrawn",
)

MENTOR_WRITABLE_FIELDS = (
    "last_contact",
    "last_topic",
    "awaiting_response",
    "next_action",
    "notes",
    "paused",  # true: no follow-up flags or drafts (e.g. "leave her alone for now")
)
INTERNSHIP_WRITABLE_FIELDS = (
    "status",
    "last_update",
    "next_action",
    "notes",
)

_TEXT_LIMITS = {
    "last_topic": 300,
    "next_action": 300,
    "notes": 2000,
}
_NAME_LIMITS = {
    "company": 80,
    "role": 120,
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_ASSESSMENT_NAME_LIMIT = 200
_ASSESSMENT_TYPE_LIMIT = 40


class TermRecordNotFound(LookupError):
    """No mentor, internship, or assessment record matched the request."""


class TermRecordConflict(Exception):
    """The match is ambiguous, or that application already exists.

    ``candidates`` is set when several assessments match a spec update.
    Internship conflicts leave it empty.
    """

    def __init__(self, message, candidates=None):
        super().__init__(message)
        self.candidates = list(candidates or [])


class TermContextUnreadable(Exception):
    """term_context.json is present but cannot be read as a JSON object.

    Writers must raise this and leave the file untouched. Treating a
    truncated file as ``{}`` and saving it drops every record except the
    one the caller just added.
    """


# ── Loader ────────────────────────────────────────────────────────────────────

def load_context() -> dict:
    """Return term context. A missing file is an empty document.

    A file that exists but cannot be parsed, or that is not a JSON object,
    raises TermContextUnreadable. Callers that only display data may catch
    that and continue; mutate_context does not.
    """
    try:
        raw = CONTEXT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise TermContextUnreadable(
            "term_context.json exists but could not be read; refusing to overwrite"
        ) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TermContextUnreadable(
            "term_context.json exists but could not be parsed; refusing to overwrite"
        ) from exc
    if not isinstance(data, dict):
        raise TermContextUnreadable(
            "term_context.json exists but is not a JSON object; refusing to overwrite"
        )
    return data


def _backup_context_file():
    """Copy term_context.json to term_context.json.bak before it is replaced."""
    if not CONTEXT_FILE.exists():
        return
    dest = CONTEXT_FILE.parent / (CONTEXT_FILE.name + ".bak")
    payload = CONTEXT_FILE.read_bytes()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=dest.parent,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def mutate_context(mutate_fn):
    """
    Race-safe read-modify-write for term_context.json: holds a lock across
    the full load -> mutate -> save cycle so a concurrent cron job or
    Telegram command can't clobber this write. `mutate_fn(ctx)` mutates
    the loaded dict in place.

    A missing file is created. A file that exists but will not parse raises
    TermContextUnreadable and is not written. The previous bytes are copied
    to term_context.json.bak before each successful replace.
    """
    with file_lock(CONTEXT_FILE):
        ctx = load_context()
        mutate_fn(ctx)
        _backup_context_file()
        atomic_write_json(CONTEXT_FILE, ctx)
        return ctx


# ── Workout split ─────────────────────────────────────────────────────────────
# Single source of truth for the PPLRUL training split, keyed by weekday name.
# hevy.py, google_health.py, and evening_checkin.py all read this instead of
# each keeping their own hardcoded copy.

VALID_SPLIT_LABELS = {"Push", "Pull", "Legs", "Rest", "Upper", "Sharms"}

DEFAULT_WORKOUT_SCHEDULE = {
    "Sunday":    "Push",
    "Monday":    "Pull",
    "Tuesday":   "Legs",
    "Wednesday": "Rest",
    "Thursday":  "Upper",
    "Friday":    "Sharms",
    "Saturday":  "Rest",
}


def get_workout_schedule() -> dict:
    """Returns the weekday -> split-label mapping, falling back to the default if unset."""
    ctx = load_context()
    return ctx.get("workout_schedule") or DEFAULT_WORKOUT_SCHEDULE


def get_pplrul_day(date=None) -> str:
    """Returns the training split label (Push/Pull/Legs/Rest/Upper/Sharms) for a date's weekday."""
    date = date or datetime.datetime.now(TIMEZONE).date()
    return get_workout_schedule()[date.strftime("%A")]


_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def week_start(date=None) -> datetime.date:
    """
    First day of the training week containing date. The week starts on the
    first day listed in the workout schedule (Sunday by default), so moving
    where the split starts moves every weekly boundary with it: day_plan's
    study targets, the weekly review, and Hevy's "this week" count.
    """
    date = date or datetime.datetime.now(TIMEZONE).date()
    first = next(iter(get_workout_schedule()), "Monday")
    offset = (date.weekday() - _WEEKDAY_NAMES.index(first)) % 7
    return date - datetime.timedelta(days=offset)


def update_workout_schedule(schedule: dict):
    """
    Overwrites the full 7-day workout schedule. `schedule` must map every
    weekday name to a known split label.
    """
    missing = DEFAULT_WORKOUT_SCHEDULE.keys() - schedule.keys()
    if missing:
        raise ValueError(f"workout schedule missing weekday(s): {sorted(missing)}")
    invalid = set(schedule.values()) - VALID_SPLIT_LABELS
    if invalid:
        raise ValueError(f"unknown split label(s): {sorted(invalid)}")

    def _mutate(ctx):
        ctx["workout_schedule"] = schedule

    mutate_context(_mutate)


# ── Study plan ────────────────────────────────────────────────────────────────
# Weekly hour targets per course, fixed weekly commitments the calendar doesn't
# know about (work, travel), and daily study caps. Read by day_plan.py.
#   targets:  {"COMP3121": {"study": 8, "lectures": 4}, ...}   hours / training week (week_start)
#   routine:  {"Monday": [{"start": "09:30", "end": "17:30", "label": "Work"}], ...}
#   daily_cap_hours: {"Monday": 1.5, ...}
#   ignore_busy: ["Lecture"]   title words that don't block study time
#   weekly_checks: [{"id", "label", "day", "ask", "followup", "requires_class"}]
#   no_lecture_weeks: [6, 11]   term weeks with no lectures (flexibility, study week)
#   last_teaching_week: 10      weeks after this have no lectures; overrides the
#                               end inferred from a course schedule
#   study_styles: how a study block is worded (lecture blocks ignore this)
#       default:  "notes" (review/read that week's notes) or "practice"
#       courses:  exact code overrides, e.g. {"COMP3121": "notes"}
#       prefixes: subject prefixes, longest match wins, e.g. {"COMP": "practice"}

# COMP study is practice problems on the week's topic. Every other course
# reviews notes. Override per course or prefix in term_context.json; a missing
# study_styles section keeps these defaults (nothing has to be written to the file).
DEFAULT_STUDY_STYLES = {
    "default": "notes",
    "courses": {},
    "prefixes": {"COMP": "practice"},
}

DEFAULT_STUDY_PLAN = {
    "targets": {},
    "routine": {},
    "ignore_busy": [],
    "weekly_checks": [],
    "no_lecture_weeks": [],
    "last_teaching_week": None,
    "study_styles": DEFAULT_STUDY_STYLES,
    "daily_cap_hours": {
        "Monday": 4, "Tuesday": 4, "Wednesday": 4, "Thursday": 4,
        "Friday": 4, "Saturday": 5, "Sunday": 5,
    },
}


def resolve_study_styles(stored=None) -> dict:
    """Merge a stored study_styles object over DEFAULT_STUDY_STYLES.

    Exact courses and prefixes are uppercased. Style names are lowercased.
    An empty or partial stored object keeps the COMP practice default.
    """
    styles = {
        "default": DEFAULT_STUDY_STYLES["default"],
        "courses": dict(DEFAULT_STUDY_STYLES["courses"]),
        "prefixes": dict(DEFAULT_STUDY_STYLES["prefixes"]),
    }
    raw = stored if isinstance(stored, dict) else {}
    default = raw.get("default")
    if isinstance(default, str) and default.strip():
        styles["default"] = default.strip().lower()
    for key in ("courses", "prefixes"):
        extra = raw.get(key)
        if not isinstance(extra, dict):
            continue
        for name, value in extra.items():
            if isinstance(name, str) and isinstance(value, str) and name.strip() and value.strip():
                styles[key][name.strip().upper()] = value.strip().lower()
    return styles


def study_style(course, plan=None) -> str:
    """Study-block style for a course code: 'practice' or 'notes' (or a custom label).

    Exact codes in study_styles.courses win, then the longest matching prefix,
    then the default. A missing plan uses get_study_plan(); a plan with no
    study_styles uses DEFAULT_STUDY_STYLES, so COMP courses are practice.
    Lecture blocks do not consult this.
    """
    if plan is None:
        styles = get_study_plan().get("study_styles") or DEFAULT_STUDY_STYLES
    else:
        styles = resolve_study_styles(plan.get("study_styles") if isinstance(plan, dict) else None)
    code = re.sub(r"[^A-Z0-9]", "", str(course or "").upper())
    courses = styles.get("courses") or {}
    if code in courses:
        return courses[code]
    chosen = styles.get("default") or "notes"
    best = ""
    for prefix, value in (styles.get("prefixes") or {}).items():
        name = str(prefix).upper()
        if code.startswith(name) and len(name) > len(best):
            best, chosen = name, value
    return chosen


def get_study_plan() -> dict:
    """Returns the study plan, with any missing section filled from DEFAULT_STUDY_PLAN."""
    stored = load_context().get("study_plan") or {}
    plan = {key: stored.get(key) or value for key, value in DEFAULT_STUDY_PLAN.items()}
    caps = dict(DEFAULT_STUDY_PLAN["daily_cap_hours"])
    caps.update(stored.get("daily_cap_hours") or {})
    plan["daily_cap_hours"] = caps
    plan["study_styles"] = resolve_study_styles(stored.get("study_styles"))
    return plan


# ── Finance goals ─────────────────────────────────────────────────────────────
# Single source of truth for savings/budget targets, stored under the
# pre-existing "us_exchange" key (was already live with savings_target/
# target_date before this — extended here rather than duplicated under a
# new name). finance_tracker.py and every brief/report that mentions these
# reads from here instead of each keeping its own hardcoded copy.

DEFAULT_FINANCE_GOALS = {
    "savings_goal":     35000.00,
    "savings_deadline": "2027-01-01",
    "monthly_income":   2800.00,
    "monthly_budget":   300.00,
    "weekly_budget":    75.00,
}

# Moves between the owner's own accounts. finance_tracker uses this so the
# weekly budget ignores self-transfers (Osko to yourself, Revolut top-ups).
# Override in term_context.json under "own_accounts"; missing fields keep these.
# Put your own name (and a masked card such as "revolut**1234") there: the
# defaults hold no personal data, so no Osko/Sct is treated as self until
# owner_names is set.
DEFAULT_OWN_ACCOUNT_RULES = {
    "owner_names": [],
    "withdrawal_markers": [
        "osko withdrawal",
        "internet withdrawal",
        "sct withdrawal",
    ],
    "card_patterns": ["revolut"],
    "card_rails": ["visa purchase", "eftpos", "top-up", "topup"],
    # Your own account numbers as they appear in bank descriptions. The
    # weekly intelligence trend leaves out debits that mention one.
    "account_numbers": [],
}

# How long after a purchase a matching credit can still offset it.
# Override with spending.refund_window_days in term_context.json (1–60).
DEFAULT_REFUND_WINDOW_DAYS = 14



def _normalise_deadline(raw) -> str:
    """Parses an ISO date or a human 'January 2027'-style string into an ISO date string."""
    raw = str(raw).strip()
    try:
        return datetime.date.fromisoformat(raw).isoformat()
    except ValueError:
        pass
    for fmt in ("%B %Y", "%b %Y"):
        try:
            return datetime.datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date format: {raw!r}")


def get_finance_goals() -> dict:
    """
    Returns the savings/budget goals from ctx["us_exchange"], falling back to
    defaults for any missing field. Transparently upgrades the legacy
    savings_target/target_date field names and free-text dates this key
    already held, so no manual migration is needed.
    """
    raw = load_context().get("us_exchange") or {}

    savings_goal = raw.get("savings_goal", raw.get("savings_target", DEFAULT_FINANCE_GOALS["savings_goal"]))
    deadline_raw = raw.get("savings_deadline", raw.get("target_date", DEFAULT_FINANCE_GOALS["savings_deadline"]))
    try:
        savings_deadline = _normalise_deadline(deadline_raw)
    except ValueError:
        savings_deadline = DEFAULT_FINANCE_GOALS["savings_deadline"]

    return {
        "savings_goal":     savings_goal,
        "savings_deadline": savings_deadline,
        "monthly_income":   raw.get("monthly_income", DEFAULT_FINANCE_GOALS["monthly_income"]),
        "monthly_budget":   raw.get("monthly_budget", DEFAULT_FINANCE_GOALS["monthly_budget"]),
        "weekly_budget":    raw.get("weekly_budget", DEFAULT_FINANCE_GOALS["weekly_budget"]),
    }


def get_own_account_rules() -> dict:
    """
    Patterns for money moving between the owner's own accounts.

    Reads ctx["own_accounts"] when present. Missing or empty fields fall back
    to DEFAULT_OWN_ACCOUNT_RULES. Every entry is a lowercase substring.
    owner_names match a payee anywhere in an Osko/internet/Sct withdrawal.
    card_patterns match top-ups of an account he already holds (Revolut).
    account_numbers are his own accounts, for the weekly intelligence trend.
    """
    raw = load_context().get("own_accounts") or {}
    if not isinstance(raw, dict):
        raw = {}

    def _strings(key):
        value = raw.get(key, DEFAULT_OWN_ACCOUNT_RULES[key])
        if not isinstance(value, (list, tuple)):
            value = DEFAULT_OWN_ACCOUNT_RULES[key]
        cleaned = [str(item).strip().lower() for item in value if str(item).strip()]
        return cleaned or list(DEFAULT_OWN_ACCOUNT_RULES[key])

    return {key: _strings(key) for key in DEFAULT_OWN_ACCOUNT_RULES}


def get_refund_window_days() -> int:
    """
    Days after a debit that a matching credit can still count as its refund.

    Reads spending.refund_window_days from term_context.json. Missing or
    out-of-range values fall back to DEFAULT_REFUND_WINDOW_DAYS (14).
    """
    raw = load_context().get("spending") or {}
    if not isinstance(raw, dict):
        return DEFAULT_REFUND_WINDOW_DAYS
    value = raw.get("refund_window_days", DEFAULT_REFUND_WINDOW_DAYS)
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REFUND_WINDOW_DAYS
    if days < 1 or days > 60:
        return DEFAULT_REFUND_WINDOW_DAYS
    return days


def get_income_payers() -> list:
    """
    Phrases that mark a transfer in as income, such as wages paid by Osko.

    Reads spending.income_payers from term_context.json: a list of strings
    matched case-insensitively against the bank description. Missing or
    malformed values give an empty list, so no transfer counts as income.
    """
    raw = load_context().get("spending") or {}
    if not isinstance(raw, dict):
        return []
    payers = raw.get("income_payers") or []
    if not isinstance(payers, list):
        return []
    return [" ".join(str(p).lower().split()) for p in payers if str(p).strip()]


def update_finance_goals(goals: dict):
    """
    Overwrites the finance goals under ctx["us_exchange"]. `goals` must include
    every key in DEFAULT_FINANCE_GOALS: the four dollar amounts as positive
    numbers, and savings_deadline as an ISO date string (YYYY-MM-DD).
    """
    missing = DEFAULT_FINANCE_GOALS.keys() - goals.keys()
    if missing:
        raise ValueError(f"finance goals missing key(s): {sorted(missing)}")
    for key in ("savings_goal", "monthly_income", "monthly_budget", "weekly_budget"):
        if not isinstance(goals[key], (int, float)) or goals[key] <= 0:
            raise ValueError(f"{key} must be a positive number")
    try:
        datetime.date.fromisoformat(goals["savings_deadline"])
    except Exception:
        raise ValueError("savings_deadline must be an ISO date string (YYYY-MM-DD)")

    def _mutate(ctx):
        existing = dict(ctx.get("us_exchange") or {})
        existing.pop("savings_target", None)  # legacy field names, superseded below
        existing.pop("target_date", None)
        existing.update(goals)
        ctx["us_exchange"] = existing

    mutate_context(_mutate)


# ── Term rollover ─────────────────────────────────────────────────────────────

def get_term_history() -> list:
    """Returns archived past terms, each as {"term": {...}, "subjects": [...]}."""
    return load_context().get("term_history", [])


def archive_term():
    """
    Snapshots the current ctx["term"] + ctx["subjects"] into ctx["term_history"]
    and clears ctx["subjects"]. No-op if there's no current term set.
    """
    def _mutate(ctx):
        if not ctx.get("term"):
            return
        ctx.setdefault("term_history", []).append({
            "term":     ctx["term"],
            "subjects": ctx.get("subjects", []),
        })
        ctx["subjects"] = []

    mutate_context(_mutate)


def start_new_term(name: str, start_date: str, subjects: list = None):
    """
    Archives the current term (if any) into term_history, then sets ctx["term"]
    and ctx["subjects"] to the new term. `start_date` must be an ISO date string
    (YYYY-MM-DD). `subjects` is a list of subject dicts (each needs at least
    "code"); defaults to an empty list if not given.
    """
    try:
        datetime.date.fromisoformat(start_date)
    except ValueError:
        raise ValueError("start_date must be an ISO date string (YYYY-MM-DD)")

    archive_term()

    def _mutate(ctx):
        ctx["term"] = {"name": name, "week": 1, "start_date": start_date}
        ctx["subjects"] = subjects or []

    mutate_context(_mutate)
    print(f"✅ Started new term: {name}")


def add_subject(code: str, name: str, assessments: list = None):
    """
    Adds a new subject to the current term if it's not already there.
    Usage: add_subject("MATH2931", "Higher Linear Models")
    """
    def _mutate(ctx):
        subjects = ctx.setdefault("subjects", [])
        if any(s["code"].upper() == code.upper() for s in subjects):
            return
        subjects.append({
            "code": code.upper(),
            "name": name,
            "assessments": assessments or [],
        })

    mutate_context(_mutate)
    print(f"✅ Added subject {code.upper()}")


# ── Week calculator ───────────────────────────────────────────────────────────

def term_week_on(date, ctx=None):
    """Term week containing ``date``, counted from ``term.start_date``.

    Week 1 is the week of the start date. A date before the start is week 0.
    Returns None when the start date is missing or not an ISO date. Does not
    fall back to a stored week number; ``current_term_week`` does that.
    """
    try:
        if ctx is None:
            ctx = load_context()
        start = datetime.date.fromisoformat(ctx["term"]["start_date"])
    except Exception:
        return None
    if date < start:
        return 0
    return ((date - start).days // 7) + 1


def current_term_week(ctx: dict) -> int:
    """Calculates current week of term from start_date."""
    week = term_week_on(datetime.date.today(), ctx)
    if week is None:
        return ctx.get("term", {}).get("week", 1)
    return week


# ── When a course is finished ─────────────────────────────────────────────────
# The day plan stops writing study and lecture blocks the day after a course
# ends. A final exam sets that date. With no final on file, the last dated
# assessment does. A final that has no due date yet does not end the course:
# earlier coursework passing is not the exam.

_FINAL_NAME = re.compile(r"\bfinal\b", re.I)
_NOT_FINAL_NAME = re.compile(
    r"\b(?:mid-?\s*terms?|mid-?\s*semesters?|quizzes|quiz|class\s+tests?|in-?\s*class)\b",
    re.I,
)
_NOT_FINAL_TYPES = {
    "quiz", "midterm", "mid_term", "midsemester", "mid_semester",
    "test", "class_test", "in_class", "in_class_test", "classtest",
}


def is_final_exam(assessment) -> bool:
    """True when this assessment is the course's final exam.

    A name containing "final" counts, as does type ``final`` or ``exam``,
    unless the name is a midterm, quiz, or class test. An in-class test
    typed as ``test`` is not a final.
    """
    if not isinstance(assessment, dict):
        return False
    kind = _norm_type(assessment.get("type"))
    name = str(assessment.get("name") or "")
    if kind in {"final", "final_exam"}:
        return True
    if _FINAL_NAME.search(name) and not _NOT_FINAL_NAME.search(name):
        return True
    if _NOT_FINAL_NAME.search(name) or kind in _NOT_FINAL_TYPES:
        return False
    return kind in {"exam", "examination"}


def _assessment_due(assessment):
    """The assessment's due date, or None when it has no ISO date."""
    if not isinstance(assessment, dict):
        return None
    raw = str(assessment.get("due") or "").strip()
    if len(raw) < 10:
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except Exception:
        return None


def course_end_date(subject):
    """The day the course ends, or None when that day is not known yet.

    The end is the later of the final exam and any other dated assessment.
    A final with no due date leaves the end unknown, so study continues
    until the exam date is added. With no final at all, the end is the
    latest dated assessment. No dated assessments means unknown.
    """
    if not isinstance(subject, dict):
        return None
    assessments = [a for a in (subject.get("assessments") or []) if isinstance(a, dict)]
    finals = [a for a in assessments if is_final_exam(a)]
    if finals:
        final_dates = []
        for record in finals:
            due = _assessment_due(record)
            if due is None:
                return None
            final_dates.append(due)
        other_dates = [_assessment_due(a) for a in assessments if a not in finals]
        other_dates = [d for d in other_dates if d is not None]
        return max(final_dates + other_dates)
    dates = [d for d in (_assessment_due(a) for a in assessments) if d is not None]
    return max(dates) if dates else None


def term_subject_codes(ctx=None):
    """Uppercased course codes enrolled in the current term.

    Empty when the term has no subjects. Archived terms are not included.
    """
    if ctx is None:
        try:
            ctx = load_context()
        except Exception:
            return set()
    codes = set()
    for subject in ctx.get("subjects") or []:
        if not isinstance(subject, dict):
            continue
        code = str(subject.get("code") or "").strip().upper()
        if code:
            codes.add(code)
    return codes


def finished_courses(date, ctx=None):
    """Course codes whose final exam, or last assessment, is before ``date``.

    The course is finished starting the day after that date. A course with
    no known end date stays active. Returns an empty set when the term
    cannot be read.
    """
    if ctx is None:
        try:
            ctx = load_context()
        except Exception:
            return set()
    finished = set()
    for subject in ctx.get("subjects") or []:
        if not isinstance(subject, dict):
            continue
        code = str(subject.get("code") or "").strip().upper()
        if not code:
            continue
        end = course_end_date(subject)
        if end is not None and end < date:
            finished.add(code)
    return finished


# ── Assessment spec ───────────────────────────────────────────────────────────
# spec_released is optional on each assessment. Missing on older
# term_context.json rows: exams, quizzes, midterms, and in-class tests are
# treated as released (nothing separate to wait for). Assignments, projects,
# and anything else stay unreleased until the owner sets the flag. The
# planner, boosts, and start-now alerts all read the resolved value.

_SPEC_TOKEN = re.compile(r"[a-z0-9]+")
_RELEASED_NAME = re.compile(
    r"\b(?:exams?|examinations?|quizzes|quiz|mid-?terms?|tests?|in-class|finals?)\b",
    re.I,
)
_RELEASED_TYPES = {
    "exam", "examination", "final", "final_exam", "quiz", "midterm", "mid_term",
    "test", "class_test", "in_class", "in_class_test", "classtest",
}
_HELD_TYPES = {
    "assignment", "project", "lab", "report", "essay", "homework", "coursework",
}


def _norm_type(value):
    """Lower-case assessment type with spaces and hyphens as underscores."""
    return re.sub(r"[\s-]+", "_", str(value or "").strip().lower())


def spec_is_released(assessment):
    """Whether the owner can start this assessment.

    An explicit boolean ``spec_released`` wins. When the key is missing
    (or is not a boolean), the type and then the name are used:

    - released: exam, quiz, midterm, test, in-class test, final
    - held: assignment, project, lab, report, essay, homework, or anything
      else that is not one of the released kinds

    A non-boolean value is ignored so a bad entry still loads.
    """
    if not isinstance(assessment, dict):
        return False
    if isinstance(assessment.get("spec_released"), bool):
        return assessment["spec_released"]
    kind = _norm_type(assessment.get("type"))
    if kind in _RELEASED_TYPES:
        return True
    if kind in _HELD_TYPES:
        return False
    if _RELEASED_NAME.search(str(assessment.get("name") or "")):
        return True
    return False


def _spec_tokens(text):
    """Lower-case alphanumeric tokens from a course code or assessment name."""
    return _SPEC_TOKEN.findall(str(text or "").casefold())


def _token_hits(query_token, haystack):
    """True when query_token equals a haystack token, or prefixes one of length >= 3."""
    for tok in haystack:
        if query_token == tok:
            return True
        if len(query_token) >= 3 and tok.startswith(query_token):
            return True
    return False


def _name_rank(query, name):
    """2 exact token match, 1 every query token hits, 0 no match."""
    q = _spec_tokens(query)
    n = _spec_tokens(name)
    if not q or not n:
        return 0
    if q == n:
        return 2
    if all(_token_hits(tok, n) for tok in q):
        return 1
    return 0


def _course_rank(code, token):
    """2 exact course code, 1 prefix of 3+ characters, 0 otherwise."""
    course = str(code or "").casefold()
    query = str(token or "").casefold()
    if not course or not query:
        return 0
    if course == query:
        return 2
    if len(query) >= 3 and course.startswith(query):
        return 1
    return 0


def _iter_assessments(ctx):
    """Yield (course code, assessment dict) for every named assessment."""
    for subject in ctx.get("subjects") or []:
        if not isinstance(subject, dict):
            continue
        code = str(subject.get("code") or "").strip()
        if not code:
            continue
        for record in subject.get("assessments") or []:
            if isinstance(record, dict) and str(record.get("name") or "").strip():
                yield code, record


def _assessment_public(code, record):
    """JSON-safe view of one assessment. Does not include the live dict."""
    return {
        "subject": code,
        "name": record.get("name"),
        "due": record.get("due"),
        "weight": record.get("weight"),
        "status": record.get("status", "pending"),
        "spec_released": spec_is_released(record),
    }


def find_assessment_matches(ctx, subject, name):
    """Assessments matching a course fragment and a name fragment.

    ``subject`` empty searches every course, and ``name`` may then include
    the course code ("MATH2931 Assignment 2"). Exact course and exact name
    beat a prefix. Several remaining hits is ambiguous. Each item has
    subject, name, due, weight, status, spec_released, and record (the
    live dict inside ``ctx``).
    """
    subject = (subject or "").strip()
    name = (name or "").strip()
    rows = list(_iter_assessments(ctx))
    if subject:
        ranked = [(_course_rank(code, subject), code, record) for code, record in rows]
        ranked = [item for item in ranked if item[0]]
        if not ranked:
            return []
        best = max(item[0] for item in ranked)
        rows = [(code, record) for rank, code, record in ranked if rank == best]

    scored = []
    if name:
        for code, record in rows:
            rank = _name_rank(name, record.get("name"))
            if rank:
                scored.append((rank, code, record))
        if not scored and not subject:
            query_tokens = _spec_tokens(name)
            for code, record in rows:
                hay = _spec_tokens(code) + _spec_tokens(record.get("name"))
                if query_tokens and all(_token_hits(tok, hay) for tok in query_tokens):
                    exact = (
                        _spec_tokens(record.get("name")) == query_tokens
                        or hay == query_tokens
                    )
                    scored.append((2 if exact else 1, code, record))
    if not scored:
        return []
    best = max(rank for rank, _code, _record in scored)
    chosen = [(code, record) for rank, code, record in scored if rank == best]
    out = []
    seen = set()
    for code, record in chosen:
        key = (code.casefold(), str(record.get("name")).casefold())
        if key in seen:
            continue
        seen.add(key)
        packed = _assessment_public(code, record)
        packed["record"] = record
        out.append(packed)
    return out


def split_spec_args(ctx, args):
    """Split ``/spec`` arguments into ``(subject, name)``.

    A unique course code, or a unique 3+ character prefix, as the first
    token is the subject and the rest is the name. A course token with no
    name returns ``(code, "")`` so the caller can ask for the name.
    Otherwise the whole line is the name and the subject is empty.
    """
    args = [str(part) for part in (args or []) if str(part).strip()]
    if not args:
        return "", ""
    codes = []
    for subject in ctx.get("subjects") or []:
        if isinstance(subject, dict) and subject.get("code"):
            codes.append(str(subject["code"]))
    ranks = [(_course_rank(code, args[0]), code) for code in codes]
    best = max((rank for rank, _code in ranks), default=0)
    winners = [code for rank, code in ranks if rank == best and rank > 0]
    if len(winners) == 1 and len(args) == 1:
        return winners[0], ""
    if len(winners) == 1 and len(args) > 1:
        return winners[0], " ".join(args[1:]).strip()
    return "", " ".join(args).strip()


def _clean_spec_query(subject, name, released):
    """Validate a spec update. Returns stripped subject, name, and the bool."""
    if not isinstance(released, bool):
        raise ValueError("spec_released must be a boolean")
    if not isinstance(subject, str) or not isinstance(name, str):
        raise ValueError("subject and name must be strings")
    subject = subject.strip()
    name = name.strip()
    if not name:
        raise ValueError("name is required")
    if len(subject) > 40:
        raise ValueError("subject must be 40 characters or fewer")
    if len(name) > 200:
        raise ValueError("name must be 200 characters or fewer")
    for field, text in (("subject", subject), ("name", name)):
        if any(ord(ch) < 32 for ch in text):
            raise ValueError(f"{field} contains control characters")
    return subject, name, released


# ── Upcoming assessments ──────────────────────────────────────────────────────

def get_upcoming_assessments(ctx: dict, days_ahead: int = 21) -> list:
    """Returns assessments due within the next N days, sorted by due date.

    Each row includes the resolved ``spec_released`` flag. The stored JSON
    is not modified; a missing field is inferred by spec_is_released.
    """
    today     = datetime.date.today()
    cutoff    = today + datetime.timedelta(days=days_ahead)
    upcoming  = []

    for subject in ctx.get("subjects", []):
        for a in subject.get("assessments", []):
            if a.get("status") == "submitted":
                continue
            due_raw = a.get("due")
            if not due_raw:
                continue
            try:
                due = datetime.date.fromisoformat(due_raw)
            except Exception:
                continue
            if today <= due <= cutoff:
                days_left = (due - today).days
                upcoming.append({
                    "subject":       subject["code"],
                    "name":          a["name"],
                    "due":           due_raw,
                    "days_left":     days_left,
                    "weight":        a.get("weight"),
                    "status":        a.get("status", "pending"),
                    "spec_released": spec_is_released(a),
                })

    return sorted(upcoming, key=lambda x: x["days_left"])


# ── Internship flags ──────────────────────────────────────────────────────────

def get_internship_flags(ctx: dict) -> list:
    """
    Returns nudges for stale applications or pending actions.
    Stale = no update in 14+ days and status is applied/OA_completed.
    """
    today = datetime.date.today()
    flags = []

    for app in ctx.get("internships", []):
        status = app.get("status", "")
        if status in ("offer", "rejected", "withdrawn"):
            continue

        last_raw = app.get("last_update")
        if last_raw:
            try:
                last = datetime.date.fromisoformat(last_raw)
                days_since = (today - last).days
                if days_since >= 14:
                    flags.append(
                        f"{app['company']} ({app['role']}) — no update in {days_since} days. "
                        f"Next action: {app.get('next_action', 'check status')}"
                    )
            except Exception:
                pass

        # Always surface OA completed waiting for interview
        if status == "OA_completed":
            flags.append(
                f"{app['company']} — OA completed, awaiting interview invite. "
                f"{app.get('next_action', '')}"
            )

    return flags


# ── Mentor flags ──────────────────────────────────────────────────────────────

def get_mentor_flags(ctx: dict) -> list:
    """Nudges for mentor follow-up."""
    today  = datetime.date.today()
    mentor = ctx.get("mentor", {})
    flags  = []

    if mentor.get("paused"):
        return flags
    if mentor.get("awaiting_response"):
        last_raw = mentor.get("last_contact")
        if last_raw:
            try:
                last      = datetime.date.fromisoformat(last_raw)
                days_since = (today - last).days
                if days_since >= 7:
                    flags.append(
                        f"Google Mentor — sent message {days_since} days ago (no reply yet). "
                        f"Consider following up. Last topic: {mentor.get('last_topic', '')}"
                    )
            except Exception:
                pass

    return flags


# ── Main summary ──────────────────────────────────────────────────────────────

def get_term_summary() -> dict:
    """
    Returns a structured dict for injection into morning brief / weekly review.
    """
    ctx  = load_context()
    week = current_term_week(ctx)

    return {
        "term_name":     ctx.get("term", {}).get("name", ""),
        "term_week":     week,
        "subjects":      [s["code"] for s in ctx.get("subjects", [])],
        "assessments":   get_upcoming_assessments(ctx, days_ahead=21),
        "internships":   ctx.get("internships", []),
        "mentor":        ctx.get("mentor", {}),
        "extracurriculars": ctx.get("extracurriculars", []),
        "portfolio_targets": ctx.get("portfolio_targets", []),
        "exchange_target": get_finance_goals(),
    }


def get_flags() -> list:
    """
    Returns all urgent nudges for today's brief.
    These get injected as action items into the morning brief.
    """
    ctx   = load_context()
    flags = []
    flags += get_internship_flags(ctx)
    flags += get_mentor_flags(ctx)

    # Assessment warnings (7 days). No spec yet: stay quiet. The weekly
    # review is the place that may say "spec not out yet".
    for a in get_upcoming_assessments(ctx, days_ahead=7):
        if not a.get("spec_released"):
            continue
        flags.append(
            f"{a['subject']} — {a['name']} due in {a['days_left']} day(s)"
            + (f" ({a['weight']}%)" if a.get('weight') else "")
        )

    return flags


# ── Updaters ──────────────────────────────────────────────────────────────────

def update_internship(company: str, **kwargs):
    """
    Update an internship entry by company name.
    Usage: update_internship("Canva", status="interview", next_action="Prep system design")
    """
    today = datetime.date.today().isoformat()

    def _mutate(ctx):
        for app in ctx.get("internships", []):
            if app["company"].lower() == company.lower():
                app.update(kwargs)
                app["last_update"] = today
                break

    mutate_context(_mutate)
    print(f"✅ Updated {company}")


def update_mentor(last_topic: str, awaiting: bool = True):
    """
    Log a mentor touchpoint.
    Usage: update_mentor("Discussed startup ideas", awaiting=True)
    """
    today = datetime.date.today().isoformat()

    def _mutate(ctx):
        ctx["mentor"]["last_contact"]      = today
        ctx["mentor"]["last_topic"]        = last_topic
        ctx["mentor"]["awaiting_response"] = awaiting

    mutate_context(_mutate)
    print(f"✅ Mentor updated — {last_topic}")


def mark_assessment_done(subject_code: str, assessment_name: str):
    """
    Mark an assessment as submitted. Returns the matched assessment's name,
    or None when nothing matched (the file is left as it was).
    Usage: mark_assessment_done("COMP2511", "Assignment 1")
    """
    matched = {}

    def _mutate(ctx):
        for subject in ctx.get("subjects", []):
            if subject["code"].upper() == subject_code.upper():
                for a in subject["assessments"]:
                    if assessment_name.lower() in a["name"].lower():
                        a["status"] = "submitted"
                        matched["name"] = a["name"]
                        return

    mutate_context(_mutate)
    if matched:
        print(f"✅ Marked {subject_code} — {matched['name']} as submitted")
    else:
        print("❌ Assessment not found")
    return matched.get("name")


def set_spec_released(subject, name, released=True, audit_fn=None):
    """Set ``spec_released`` on one assessment and return the public row.

    ``subject`` is a course code or a prefix. ``name`` is the assessment
    name or a fragment; with an empty subject it may include the course
    code. One match is updated. None raises TermRecordNotFound. Several
    raise TermRecordConflict with ``candidates`` and do not write.

    A stored boolean that already equals ``released`` is not audited.
    A missing field is a change, including when inference would already
    say the same thing, so the owner's confirmation is what gets stored.
    ``audit_fn(old, new, record)`` runs inside the context lock before the
    file is replaced. If it raises, term_context.json stays as it was.
    """
    subject, name, released = _clean_spec_query(subject, name, released)
    result = {}

    def _mutate(ctx):
        matches = find_assessment_matches(ctx, subject, name)
        label = f"{subject} {name}".strip()
        if not matches:
            raise TermRecordNotFound(f"no assessment matching {label}")
        if len(matches) > 1:
            raise TermRecordConflict(
                "multiple assessments match",
                candidates=[{k: v for k, v in match.items() if k != "record"} for match in matches],
            )
        match = matches[0]
        record = match["record"]
        if isinstance(record.get("spec_released"), bool) and record["spec_released"] is released:
            public = _assessment_public(match["subject"], record)
            result["changed"] = False
            result["changes"] = {}
            result["assessment"] = public
            return
        old_value = record["spec_released"] if "spec_released" in record else None
        record["spec_released"] = released
        public = _assessment_public(match["subject"], record)
        old = {"spec_released": old_value}
        new = {"spec_released": released}
        if audit_fn is not None:
            audit_fn(old, new, public)
        result["changed"] = True
        result["changes"] = {"spec_released": {"old": old_value, "new": released}}
        result["assessment"] = public

    mutate_context(_mutate)
    if result.get("changed"):
        print(f"✅ {result['assessment']['subject']} — {result['assessment']['name']}: spec_released={released}")
    return result


def _parse_iso_date(value, field):
    """Return a YYYY-MM-DD date that is not in the future (Australia/Sydney)."""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    raw = value.strip()
    try:
        parsed = datetime.date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    today = datetime.datetime.now(TIMEZONE).date()
    if parsed > today:
        raise ValueError(f"{field} cannot be in the future")
    if parsed.year < 2000:
        raise ValueError(f"{field} is unreasonably old")
    return parsed.isoformat()


def _parse_text(value, field, max_len):
    """Strip a text field. Empty is allowed. Rejects non-strings and control chars."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    text = value.strip()
    if len(text) > max_len:
        raise ValueError(f"{field} must be {max_len} characters or fewer")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise ValueError(f"{field} contains control characters")
    return text


def _parse_name(value, field):
    """Strip a single-line company or role name. Empty is rejected."""
    text = _parse_text(value, field, _NAME_LIMITS[field])
    if not text:
        raise ValueError(f"{field} is required")
    if any(ch in text for ch in "\n\t"):
        raise ValueError(f"{field} must be a single line")
    return text


def _parse_status(value):
    """Return a known internship status. Matching is exact after stripping."""
    if not isinstance(value, str):
        raise ValueError("status must be a string")
    status = value.strip()
    if status not in INTERNSHIP_STATUSES:
        allowed = ", ".join(INTERNSHIP_STATUSES)
        raise ValueError(f"status must be one of: {allowed}")
    return status


def _clean_mentor_updates(updates):
    """Validate allowlisted mentor fields. Unknown keys and bad types raise ValueError."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("at least one mentor field is required")
    unknown = sorted(set(updates) - set(MENTOR_WRITABLE_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    cleaned = {}
    if "last_contact" in updates:
        cleaned["last_contact"] = _parse_iso_date(updates["last_contact"], "last_contact")
    if "last_topic" in updates:
        cleaned["last_topic"] = _parse_text(updates["last_topic"], "last_topic", _TEXT_LIMITS["last_topic"])
    for flag in ("awaiting_response", "paused"):
        if flag in updates:
            if not isinstance(updates[flag], bool):
                raise ValueError(f"{flag} must be a boolean")
            cleaned[flag] = updates[flag]
    if "next_action" in updates:
        cleaned["next_action"] = _parse_text(updates["next_action"], "next_action", _TEXT_LIMITS["next_action"])
    if "notes" in updates:
        cleaned["notes"] = _parse_text(updates["notes"], "notes", _TEXT_LIMITS["notes"])
    return cleaned


def _clean_internship_updates(updates):
    """Validate allowlisted internship fields. Unknown keys and bad types raise ValueError."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("at least one internship field is required")
    unknown = sorted(set(updates) - set(INTERNSHIP_WRITABLE_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    cleaned = {}
    if "status" in updates:
        cleaned["status"] = _parse_status(updates["status"])
    if "last_update" in updates:
        cleaned["last_update"] = _parse_iso_date(updates["last_update"], "last_update")
    if "next_action" in updates:
        cleaned["next_action"] = _parse_text(updates["next_action"], "next_action", _TEXT_LIMITS["next_action"])
    if "notes" in updates:
        cleaned["notes"] = _parse_text(updates["notes"], "notes", _TEXT_LIMITS["notes"])
    return cleaned


def _internship_rows(ctx):
    """Return the internships list, or raise if the stored value is the wrong type."""
    rows = ctx.get("internships", [])
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("internships must be a list")
    return rows


def _select_internship(rows, company, role):
    """
    Find one internship by company, optionally disambiguated by role.

    Comparison is case-insensitive. Zero matches raise TermRecordNotFound.
    More than one match raises TermRecordConflict.
    """
    company_norm = company.casefold()
    role_norm = role.casefold() if role is not None else None
    matches = []
    for app in rows:
        if not isinstance(app, dict):
            continue
        if str(app.get("company") or "").strip().casefold() != company_norm:
            continue
        if role_norm is not None and str(app.get("role") or "").strip().casefold() != role_norm:
            continue
        matches.append(app)
    label = company if role is None else f"{company} ({role})"
    if not matches:
        raise TermRecordNotFound(f"internship not found: {label}")
    if len(matches) > 1:
        roles = ", ".join(sorted({str(app.get("role") or "").strip() or "(no role)" for app in matches}))
        raise TermRecordConflict(f"multiple internships match {company}; pass role ({roles})")
    return matches[0]


def patch_mentor(updates, audit_fn=None):
    """
    Update allowlisted mentor fields in term_context.json.

    Writes through mutate_context (locked, atomic). Only keys in
    MENTOR_WRITABLE_FIELDS are accepted. A missing mentor record raises
    TermRecordNotFound. When a value actually changes and audit_fn is set,
    audit_fn(old, new, record) runs inside the lock before the file is replaced;
    if it raises, the file is left unchanged.
    """
    cleaned = _clean_mentor_updates(updates)
    result = {}

    def _mutate(ctx):
        mentor = ctx.get("mentor")
        if not isinstance(mentor, dict):
            raise TermRecordNotFound("mentor record not found")
        old, new = {}, {}
        for key, value in cleaned.items():
            previous = mentor.get(key)
            if previous != value:
                old[key] = previous
                new[key] = value
                mentor[key] = value
        if old and audit_fn is not None:
            audit_fn(old, new, dict(mentor))
        result["changed"] = bool(old)
        result["changes"] = {key: {"old": old[key], "new": new[key]} for key in old}
        result["record"] = dict(mentor)

    mutate_context(_mutate)
    return result


def patch_internship(company, updates, role=None, audit_fn=None):
    """
    Update one internship's allowlisted fields in term_context.json.

    `company` is required. Pass `role` when more than one row shares that
    company. `last_update` is stored as sent. audit_fn(old, new, record)
    behaves the same as in patch_mentor.
    """
    company_name = _parse_name(company, "company")
    role_name = _parse_name(role, "role") if role is not None else None
    cleaned = _clean_internship_updates(updates)
    result = {}

    def _mutate(ctx):
        app = _select_internship(_internship_rows(ctx), company_name, role_name)
        old, new = {}, {}
        for key, value in cleaned.items():
            previous = app.get(key)
            if previous != value:
                old[key] = previous
                new[key] = value
                app[key] = value
        if old and audit_fn is not None:
            audit_fn(old, new, dict(app))
        result["changed"] = bool(old)
        result["changes"] = {key: {"old": old[key], "new": new[key]} for key in old}
        result["record"] = dict(app)
        result["target"] = {
            "company": app.get("company", company_name),
            "role": app.get("role", ""),
        }

    mutate_context(_mutate)
    return result


def add_internship(company, role, status, last_update=None, next_action="", notes="", audit_fn=None):
    """
    Append one internship application to term_context.json.

    Required: company, role, and a known status. last_update defaults to today
    in Australia/Sydney. A company+role pair that already exists raises
    TermRecordConflict. audit_fn(None, record, record) runs inside the lock
    before the file is replaced when provided.
    """
    record = {
        "company": _parse_name(company, "company"),
        "role": _parse_name(role, "role"),
        "status": _parse_status(status),
        "last_update": (
            _parse_iso_date(last_update, "last_update")
            if last_update is not None
            else datetime.datetime.now(TIMEZONE).date().isoformat()
        ),
        "next_action": _parse_text(next_action if next_action is not None else "", "next_action", _TEXT_LIMITS["next_action"]),
        "notes": _parse_text(notes if notes is not None else "", "notes", _TEXT_LIMITS["notes"]),
    }
    result = {}

    def _mutate(ctx):
        rows = ctx.get("internships")
        if rows is None:
            rows = []
            ctx["internships"] = rows
        if not isinstance(rows, list):
            raise ValueError("internships must be a list")
        for app in rows:
            if not isinstance(app, dict):
                continue
            same_company = str(app.get("company") or "").strip().casefold() == record["company"].casefold()
            same_role = str(app.get("role") or "").strip().casefold() == record["role"].casefold()
            if same_company and same_role:
                raise TermRecordConflict(
                    f"internship already exists: {record['company']} ({record['role']})"
                )
        if audit_fn is not None:
            audit_fn(None, dict(record), dict(record))
        rows.append(record)
        result["record"] = dict(record)
        result["target"] = {"company": record["company"], "role": record["role"]}

    mutate_context(_mutate)
    return result


def _parse_due(value):
    """Return a valid YYYY-MM-DD due date. Past dates are allowed; no time part."""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError("due must be an ISO date (YYYY-MM-DD)")
    try:
        parsed = datetime.date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError("due must be an ISO date (YYYY-MM-DD)")
    if parsed.year < 2000:
        raise ValueError("due is unreasonably old")
    return parsed.isoformat()


def _parse_weight(value):
    """Percent weight 0-100, or None when unknown. Whole numbers are stored as int."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("weight must be a number or null")
    if not 0 <= value <= 100:
        raise ValueError("weight must be between 0 and 100")
    return int(value) if float(value).is_integer() else float(value)


def _parse_line(value, field, max_len):
    """Strip a required single-line string. Empty, multi-line, or too long raise ValueError."""
    text = _parse_text(value, field, max_len)
    if not text:
        raise ValueError(f"{field} is required")
    if any(ch in text for ch in "\n\t"):
        raise ValueError(f"{field} must be a single line")
    return text


def add_assessment(subject, name, due, weight=None, kind=None, time=None,
                   notes=None, spec_released=None, audit_fn=None):
    """
    Append one assessment to an existing subject in term_context.json.

    ``subject`` must equal a stored course code (case-insensitive). An
    unknown subject raises TermRecordNotFound, and a name already used in
    that subject (case-insensitive) raises TermRecordConflict. ``due`` is
    date-only; an optional ``time`` (HH:MM) is stored beside it. ``weight``
    may be None. ``kind`` is stored as ``type``. When ``spec_released`` is
    omitted it is resolved from the type and name the same way spec_is_released does, so exams start
    released and assignments start parked until /spec. audit_fn(None,
    record, public) runs inside the lock before the file is replaced.
    """
    code = _parse_line(subject, "subject", 20)
    record = {
        "name": _parse_line(name, "name", _ASSESSMENT_NAME_LIMIT),
        "due": _parse_due(due),
        "weight": _parse_weight(weight),
        "status": "pending",
    }
    if kind is not None:
        record["type"] = _parse_line(kind, "type", _ASSESSMENT_TYPE_LIMIT)
    if time is not None:
        if not isinstance(time, str) or not _TIME_RE.match(time.strip()):
            raise ValueError("time must be HH:MM (24-hour)")
        record["time"] = time.strip()
    if notes is not None:
        text = _parse_text(notes, "notes", _TEXT_LIMITS["notes"])
        if text:
            record["notes"] = text
    if spec_released is not None and not isinstance(spec_released, bool):
        raise ValueError("spec_released must be a boolean")
    record["spec_released"] = (
        spec_released if spec_released is not None else spec_is_released(record)
    )
    result = {}

    def _mutate(ctx):
        target = None
        for row in ctx.get("subjects") or []:
            if isinstance(row, dict) and str(row.get("code") or "").strip().casefold() == code.casefold():
                target = row
                break
        if target is None:
            raise TermRecordNotFound(f"subject not found: {code}")
        rows = target.get("assessments")
        if rows is None:
            rows = []
            target["assessments"] = rows
        if not isinstance(rows, list):
            raise ValueError("assessments must be a list")
        for existing in rows:
            if isinstance(existing, dict) and str(existing.get("name") or "").strip().casefold() == record["name"].casefold():
                raise TermRecordConflict(
                    f"assessment already exists: {target['code']} {existing.get('name')}"
                )
        public = {"subject": target["code"], **record}
        if audit_fn is not None:
            audit_fn(None, dict(record), dict(public))
        rows.append(record)
        result["assessment"] = public

    mutate_context(_mutate)
    return result


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        cmd = sys.argv[1]

        if cmd == "--flags":
            flags = get_flags()
            if flags:
                print("🚩 Today's flags:")
                for f in flags:
                    print(f"   • {f}")
            else:
                print("✅ No flags today")

        elif cmd == "--summary":
            import pprint
            pprint.pprint(get_term_summary())

        elif cmd == "--update-internship":
            # python term_context.py --update-internship Canva status=interview
            company = sys.argv[2]
            kwargs  = {}
            for arg in sys.argv[3:]:
                k, v = arg.split("=", 1)
                kwargs[k] = v
            update_internship(company, **kwargs)

        elif cmd == "--update-mentor":
            topic   = sys.argv[2]
            waiting = sys.argv[3].lower() == "true" if len(sys.argv) > 3 else True
            update_mentor(topic, waiting)

        elif cmd == "--done":
            subject = sys.argv[2]
            name    = sys.argv[3]
            mark_assessment_done(subject, name)

    else:
        # Default: show flags + upcoming assessments
        ctx  = load_context()
        week = current_term_week(ctx)
        print(f"\n📚 {ctx.get('term', {}).get('name', 'Term')} — Week {week}")

        upcoming = get_upcoming_assessments(ctx, days_ahead=21)
        if upcoming:
            print("\n📅 Upcoming assessments (21 days):")
            for a in upcoming:
                weight = f" [{a['weight']}%]" if a.get("weight") else ""
                print(f"   • {a['subject']} — {a['name']}{weight} → {a['due']} ({a['days_left']}d)")
        else:
            print("\n📅 No assessments due in the next 21 days (add dates to term_context.json)")

        flags = get_flags()
        if flags:
            print("\n🚩 Flags:")
            for f in flags:
                print(f"   • {f}")
