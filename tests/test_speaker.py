"""Bedroom speaker: alarm state from the gym sequence, the say queue, /speaker, and the bridge loop."""

import datetime
import os
import threading

os.environ.setdefault("YOUR_EMAIL", "test@example.com")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("OPENAI_API_KEY", "test")
os.environ.setdefault("HEVY_API_KEY", "test")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")

import pytest

import agent_api
import enforcer
import ledger
import speaker
import speaker_bridge

MONDAY = datetime.date(2026, 10, 12)   # Pull, slot 07:15, leave by 07:05
TOKEN = "test-token"
SPEAKER_TOKEN = "k" * 40


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    """Temp ledger and say queue, a fixed split, the same slot as test_enforcer."""
    monkeypatch.setattr(ledger, "LEDGER_DIR", tmp_path / "ledger")
    monkeypatch.setattr(ledger, "_split_label", lambda d: "Pull" if d == MONDAY else "Rest")
    monkeypatch.setattr(ledger, "DEFAULT_GYM_SLOT", "07:15")
    monkeypatch.setattr(enforcer, "_last_close_attempt", {})
    monkeypatch.setattr(enforcer, "TRAVEL_MINUTES", 10)
    monkeypatch.setattr(speaker, "SAY_FILE", tmp_path / "speaker_queue.json")
    return tmp_path


def at(hour, minute=0, date=MONDAY):
    return ledger.TIMEZONE.localize(datetime.datetime.combine(date, datetime.time(hour, minute)))


def no_hevy(date):
    if date != MONDAY:
        return 0
    raise AssertionError("Hevy should not be called yet")


def alarm(now):
    return speaker.payload(now=now)["alarm"]


# ── Alarm state ─────────────────────────────────────────────────────────────

def test_slept_through_phone_alarm_rings_straight_away_until_up():
    assert alarm(at(6, 30)) is None
    enforcer.tick(at(6, 45), fetch=no_hevy)  # no wake event: clock start
    a = alarm(at(6, 45))
    assert a and "Pull today. Leave by 7:05" in a["line"]
    assert a["until"].startswith("2026-10-12T07:05")
    enforcer.handle_text("up", now=at(6, 50))
    assert alarm(at(6, 50)) is None


def test_wake_event_gives_three_minutes_first():
    ledger.record_event({"type": "wake"}, now=at(6, 40))
    enforcer.tick(at(6, 40), fetch=no_hevy)
    assert alarm(at(6, 42)) is None
    assert alarm(at(6, 43)) is not None


def test_alarm_stops_at_leave_by():
    enforcer.tick(at(6, 45), fetch=no_hevy)
    assert alarm(at(7, 4)) is not None
    assert alarm(at(7, 5)) is None


def test_no_alarm_on_rest_day_or_without_ledger():
    tuesday = MONDAY + datetime.timedelta(days=1)
    assert alarm(at(6, 45, tuesday)) is None
    enforcer.tick(at(6, 45, tuesday), fetch=lambda d: 0)
    assert alarm(at(6, 45, tuesday)) is None


# ── Say queue ───────────────────────────────────────────────────────────────

def test_mirror_speaks_only_selected_enforcer_messages():
    speaker.mirror(["3 min. Reply up.", "Leave now.", "08:10 · Pull · late. Go now, or skip <reason>."],
                   now=at(7, 5))
    texts = [i["text"] for i in speaker.payload(now=at(7, 6))["say"]]
    assert texts == ["Leave now. Time to go to the gym.", speaker.LATE_LINE]


def test_say_since_and_stale_lines():
    first = speaker.queue_say("one", now=at(7, 0))
    speaker.queue_say("two", now=at(7, 1))
    assert [i["text"] for i in speaker.payload(since=first["id"], now=at(7, 2))["say"]] == ["two"]
    assert speaker.payload(now=at(7, 30))["say"] == []


# ── API ─────────────────────────────────────────────────────────────────────

def _client():
    return agent_api.create_app(token=TOKEN, bot_tokens={"speaker": SPEAKER_TOKEN}).test_client()


def test_speaker_token_is_scoped(monkeypatch):
    monkeypatch.setattr(agent_api, "get_speaker_payload", lambda since=None: {"alarm": None, "say": [], "since": since})
    c = _client()
    auth = {"Authorization": f"Bearer {SPEAKER_TOKEN}"}
    r = c.get("/speaker?since=20261012T070000-abc123", headers=auth)
    assert r.status_code == 200 and r.get_json()["since"] == "20261012T070000-abc123"
    assert c.get("/today", headers=auth).status_code == 403
    assert c.get("/speaker?since=../x", headers=auth).status_code == 400
    assert c.get("/speaker", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


# ── Bridge ──────────────────────────────────────────────────────────────────

class FakePlayer:
    """Records plays and volumes. stop_on(n) simulates a tap during play n."""

    def __init__(self, bridge_ref, clear_after, tap_on=()):
        self.user_stopped = threading.Event()
        self.volume = 0.2
        self.volumes, self.plays = [], []
        self.bridge_ref, self.clear_after, self.tap_on = bridge_ref, clear_after, set(tap_on)

    def get_volume(self):
        return self.volume

    def set_volume(self, v):
        self.volume = v
        self.volumes.append(round(v, 2))

    def play(self, path, max_wait=0):
        self.plays.append(str(path))
        if len(self.plays) >= self.clear_after:
            self.bridge_ref[0].alarm_id = None  # "up" replied on Telegram
        return len(self.plays) not in self.tap_on

    def stop(self):
        pass

    def reset(self):
        pass


def _bridge(clear_after, tap_on=()):
    ref = []
    player = FakePlayer(ref, clear_after, tap_on)
    slept = []
    clock = iter(range(0, 10**6, 5))
    b = speaker_bridge.Bridge(player, tts=lambda text: f"tts:{text}", chime="chime.wav",
                              sleep=slept.append, clock=lambda: next(clock))
    ref.append(b)
    return b, player, slept


def test_alarm_gets_louder_each_round_and_restores_volume():
    b, player, _ = _bridge(clear_after=6)
    a = {"id": "x", "line": "Pull today.", "until": None}
    b.alarm_id = "x"
    b.run_alarm(a)
    assert player.plays[1] == "chime.wav" and player.plays[0].startswith("tts:Good morning")
    assert player.volumes[:3] == [0.35, 0.45, 0.55]
    assert player.volume == 0.2  # put back


def test_tap_snoozes_instead_of_ending():
    b, player, slept = _bridge(clear_after=5, tap_on={1})
    b.alarm_id = "x"
    b.run_alarm({"id": "x", "line": "Pull today."})
    assert slept, "a tap should snooze"
    assert len(player.plays) >= 3, "and the alarm should come back afterwards"


def test_apply_starts_one_alarm_and_returns_newest_say_id(monkeypatch):
    b, _, _ = _bridge(clear_after=1)
    started = []
    monkeypatch.setattr(b, "run_alarm", lambda a: started.append(a["id"]))
    monkeypatch.setattr(b, "say", lambda text: None)
    newest = b.apply({"alarm": {"id": "x", "line": "l"}, "say": [{"id": "a", "text": "t"}, {"id": "b", "text": "u"}]})
    assert newest == "b" and b.alarm_id == "x"
    b._alarm_thread.join(1)
    assert started == ["x"]
    assert b.apply({"alarm": None, "say": []}) is None and b.alarm_id is None


def test_clean_for_speech_drops_markdown_and_emoji():
    assert speaker_bridge.clean_for_speech("**Leave now** 🏋️ · go") == "Leave now go"


def test_chime_is_a_valid_wav(tmp_path):
    import wave
    path = speaker_bridge.make_chime(tmp_path / "c.wav", seconds=2)
    with wave.open(str(path)) as w:
        assert w.getframerate() == 22050 and w.getnframes() == 2 * 22050


def test_player_tells_finish_from_a_tap():
    from types import SimpleNamespace as S
    p = speaker_bridge.MiniPlayer("Bedroom")
    p.new_media_status(S(player_state="IDLE", idle_reason="INTERRUPTED"))  # stale, before our load
    assert not p.user_stopped.is_set()
    p.new_media_status(S(player_state="PLAYING", idle_reason=None))
    p.new_media_status(S(player_state="IDLE", idle_reason="FINISHED"))
    assert p._finished.is_set() and not p.user_stopped.is_set()
    p.new_media_status(S(player_state="PAUSED", idle_reason=None))
    assert p.user_stopped.is_set()
