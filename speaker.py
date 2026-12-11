"""
Jarvis — Bedroom speaker feed
=============================
What the Google Home Mini should be doing right now. The VPS can't reach the
Mini on the home network, so speaker_bridge.py (on the Mac at home) polls
GET /speaker on the agent API and plays it. See docs/SPEAKER.md.

ALARM
  On while the gym sequence waits for "up" (enforcer stage "up"), until
  leave-by. When the sequence was started by the phone's wake event, the
  alarm waits UP_REMIND_AFTER minutes first (you stopped the phone alarm, so
  you get the same 3 minutes as the Telegram reminder). When the sequence
  started on the clock (no wake event, so you slept through the phone), it
  goes off straight away. Replying "up" on Telegram ends it.

SAY
  One-off lines queued by the Telegram daemon (data/speaker_queue.json):
  "Leave now.", "No arrival", and the late start. Lines older than
  SAY_MAX_AGE are dropped, so a bridge that was offline doesn't replay them.

No Anthropic calls. Reads the ledger; writes only the say queue.
"""

import datetime
import json
import uuid
from pathlib import Path

import ledger
from json_store import atomic_write_json, file_lock

SCRIPT_DIR   = Path(__file__).parent
SAY_FILE     = SCRIPT_DIR / "data" / "speaker_queue.json"
SAY_MAX_AGE  = datetime.timedelta(minutes=10)
SAY_KEEP     = 20

# Enforcer messages worth saying out loud, by prefix or fragment -> spoken line.
SPOKEN_PREFIX = (
    ("Leave now.", "Leave now. Time to go to the gym."),
    ("No arrival.", "You haven't arrived at the gym. Give a reason on Telegram, or go."),
)
LATE_FRAGMENT = " · late. Go now"
LATE_LINE = "You're late for the gym. Go now, or skip with a reason on Telegram."


def _iso(dt):
    """ISO timestamp to the second."""
    return dt.isoformat(timespec="seconds")


def alarm_state(day, now):
    """The alarm the Mini should be playing, or None."""
    import enforcer
    gym = enforcer._active_gym(day)
    if gym is None:
        return None
    seq = gym.get("seq") or {}
    if seq.get("stage") != "up" or not seq.get("started"):
        return None
    started = enforcer._parse(seq["started"])
    leave = enforcer.leave_by(day, gym, now)
    woke = day.get("woke_at") is not None and not seq.get("moved")
    begins = started + datetime.timedelta(minutes=enforcer.UP_REMIND_AFTER) if woke else started
    if now < begins or now >= leave:
        return None
    return {
        "id": seq["started"],
        "line": f"{gym['title']} today. Leave by {leave:%-I:%M}. Reply up on Telegram.",
        "until": _iso(leave),
    }


def _load_queue():
    """Queued say lines, oldest first."""
    if not SAY_FILE.exists():
        return []
    try:
        data = json.loads(SAY_FILE.read_text())
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def queue_say(text, now=None):
    """Queue one line for the Mini. Returns the queued item."""
    now = now or ledger.now_local()
    item = {"id": f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}", "ts": _iso(now), "text": text}
    with file_lock(SAY_FILE):
        items = _load_queue() + [item]
        atomic_write_json(SAY_FILE, items[-SAY_KEEP:])
    return item


def spoken_line(message):
    """The spoken version of an enforcer message, or None if it isn't for the speaker."""
    for prefix, line in SPOKEN_PREFIX:
        if message.startswith(prefix):
            return line
    if LATE_FRAGMENT in message:
        return LATE_LINE
    return None


def mirror(messages, now=None):
    """Queue the spoken version of any enforcer messages that should be said aloud."""
    for message in messages:
        line = spoken_line(message)
        if line:
            queue_say(line, now)


def payload(since=None, now=None):
    """GET /speaker body: the alarm (or None) and say lines newer than `since`."""
    now = now or ledger.now_local()
    day = ledger.load_day(now.date())
    alarm = alarm_state(day, now) if day else None
    say = []
    for item in _load_queue():
        if since and item["id"] <= since:
            continue
        try:
            ts = datetime.datetime.fromisoformat(item["ts"])
        except (KeyError, ValueError):
            continue
        if now - ts <= SAY_MAX_AGE:
            say.append(item)
    return {"now": _iso(now), "alarm": alarm, "say": say}
