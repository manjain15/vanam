"""
Jarvis — Home speaker bridge (Google Home Mini)
===============================================
Runs at home on the same Wi-Fi as the Mini: a Raspberry Pi (always on), or the Mac. Polls GET /speaker on
the agent API (speaker.py decides what should play) and casts it to the Mini.

WAKE ALARM
  While the gym sequence waits for "up", the Mini plays a spoken line and then
  a chime, round after round, a little louder each round. Tapping the Mini or
  saying "Hey Google, stop" only snoozes it for SNOOZE seconds. It ends when
  you reply "up" on Telegram (the API stops reporting the alarm) or at
  leave-by. The Mini's volume is put back afterwards.

SAY
  One-off lines ("Leave now.") are spoken once, at the current volume.

SETUP  (see docs/SPEAKER.md)
  pip install pychromecast edge-tts requests python-dotenv
  .env on the Mac:
    JARVIS_SPEAKER_API=https://<your funnel host>       (the agent API)
    JARVIS_SPEAKER_TOKEN=<the speaker token from JARVIS_API_TOKENS>
    JARVIS_SPEAKER_NAME=Bedroom speaker                 (name in Google Home)
    JARVIS_SPEAKER_HOST=192.168.1.40                    (optional, skips discovery)
  python speaker_bridge.py            run
  python speaker_bridge.py --test     speak one line and play one chime, then exit

No Anthropic calls. One small authenticated GET every POLL_SECONDS.
"""

import argparse
import asyncio
import datetime
import json
import math
import os
import re
import socket
import struct
import tempfile
import threading
import time
import uuid
import wave
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except Exception:
    pass

SCRIPT_DIR    = Path(__file__).parent
STATE_FILE    = SCRIPT_DIR / "data" / "speaker_bridge_state.json"
VOICE         = os.environ.get("JARVIS_SPEAKER_VOICE", "en-GB-RyanNeural")
HTTP_PORT     = int(os.environ.get("JARVIS_SPEAKER_HTTP_PORT", "8765"))
POLL_SECONDS  = int(os.environ.get("JARVIS_SPEAKER_POLL", "10"))
START_VOLUME  = float(os.environ.get("JARVIS_SPEAKER_START_VOLUME", "0.35"))
MAX_VOLUME    = float(os.environ.get("JARVIS_SPEAKER_MAX_VOLUME", "1.0"))
VOLUME_STEP   = 0.1
CHIME_SECONDS = 25      # chime track between spoken lines
SNOOZE        = 60      # seconds of quiet after a tap / "Hey Google, stop"
MAX_ALARM_MIN = 45      # local safety cap if the API stops answering


# ── Audio files ──────────────────────────────────────────────────────────────

def make_chime(path, seconds=CHIME_SECONDS, rate=22050):
    """Write a WAV that repeats a rising three-note chime every ~5 seconds."""
    notes = (659.25, 783.99, 1046.5)
    note = int(0.28 * rate)
    period = note * len(notes) + int(4.0 * rate)
    frames = bytearray()
    for i in range(int(seconds * rate)):
        pos = i % period
        idx = pos // note
        sample = 0.0
        if idx < len(notes):
            t = (pos - idx * note) / rate
            sample = 0.6 * math.exp(-5 * t) * math.sin(2 * math.pi * notes[idx] * t)
        frames += struct.pack("<h", int(sample * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return Path(path)


def clean_for_speech(text):
    """Drop markdown, bullets and emoji that TTS would read out."""
    text = re.sub(r"[*_`#<>]", "", text)
    text = re.sub(r"[^\w\s.,:;!?'’()%$&/-]", "", text)
    return re.sub(r"\s+", " ", text).strip()


class EdgeTTS:
    """edge-tts to an mp3 in the served directory (same voice as wake.py)."""

    def __init__(self, out_dir, voice=VOICE):
        """out_dir is the directory the file server shares with the Mini."""
        self.out_dir, self.voice = Path(out_dir), voice

    def __call__(self, text):
        """Synthesise text. Returns the mp3 path."""
        import edge_tts
        path = self.out_dir / f"say-{uuid.uuid4().hex}.mp3"
        asyncio.run(edge_tts.Communicate(clean_for_speech(text), self.voice).save(str(path)))
        return path


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        """No per-request logging."""


def serve_directory(directory, port=HTTP_PORT):
    """Serve directory on the LAN so the Mini can fetch audio from it."""
    server = ThreadingHTTPServer(("0.0.0.0", port), partial(_QuietHandler, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def lan_ip_towards(host):
    """This machine's LAN address on the route to host."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 8009))
        return s.getsockname()[0]
    finally:
        s.close()


# ── The Mini ────────────────────────────────────────────────────────────────

class MiniPlayer:
    """Plays files on the Mini over Cast and notices when someone stops them."""

    def __init__(self, name, host=None, port=HTTP_PORT):
        """name is the device name in the Google Home app."""
        self.name, self.host, self.port = name, host, port
        self.cast = None
        self.base_url = ""
        self.user_stopped = threading.Event()
        self._started = threading.Event()
        self._finished = threading.Event()

    def new_media_status(self, status):
        """pychromecast listener: track start, finish, and user pause/stop."""
        state, reason = status.player_state, getattr(status, "idle_reason", None)
        if state in ("PLAYING", "BUFFERING"):
            self._started.set()
        elif self._started.is_set():
            if state == "PAUSED" or (state == "IDLE" and reason in ("CANCELLED", "INTERRUPTED")):
                self.user_stopped.set()
                self._finished.set()
            elif state == "IDLE":
                self._finished.set()

    def load_media_failed(self, queue_item_id, error_code):
        """pychromecast listener: a load failed, so don't wait for it."""
        print(f"⚠️  Mini couldn't load media (error {error_code})")
        self._finished.set()

    def connect(self):
        """Find the Mini (once) and return the Chromecast object."""
        if self.cast is not None and self.cast.socket_client.is_connected:
            return self.cast
        import pychromecast
        kwargs = {"friendly_names": [self.name]}
        if self.host:
            kwargs["known_hosts"] = [self.host]
        casts, browser = pychromecast.get_listed_chromecasts(**kwargs)
        browser.stop_discovery()
        if not casts:
            raise RuntimeError(f"no Cast device named {self.name!r} on this network")
        cast = casts[0]
        cast.wait(timeout=15)
        cast.media_controller.register_status_listener(self)
        self.base_url = f"http://{lan_ip_towards(cast.cast_info.host)}:{self.port}"
        print(f"🔊  Connected to {self.name} ({cast.cast_info.host})")
        self.cast = cast
        return cast

    def reset(self):
        """Drop the connection so the next call reconnects."""
        self.cast = None

    def get_volume(self):
        """Current volume, 0..1."""
        return float(self.connect().status.volume_level)

    def set_volume(self, level):
        """Set volume, clamped to 0..1."""
        self.connect().set_volume(max(0.0, min(1.0, level)))

    def play(self, path, max_wait=300):
        """Play a served file and wait for it to end. False if someone stopped it."""
        cast = self.connect()
        ctype = "audio/wav" if Path(path).suffix == ".wav" else "audio/mpeg"
        self.user_stopped.clear()
        self._started.clear()
        self._finished.clear()
        cast.media_controller.play_media(f"{self.base_url}/{Path(path).name}", ctype, title="Jarvis")
        if self._started.wait(20):
            self._finished.wait(max_wait)
        return not self.user_stopped.is_set()

    def stop(self):
        """Stop whatever we're playing."""
        try:
            self.connect().media_controller.stop()
        except Exception:
            pass


# ── Bridge ──────────────────────────────────────────────────────────────────

class Bridge:
    """Turns /speaker payloads into Mini playback. Player, TTS and sleep are injectable."""

    def __init__(self, player, tts, chime, sleep=time.sleep, clock=time.time):
        """chime is a served WAV file; tts(text) returns a served audio file."""
        self.player, self.tts, self.chime = player, tts, chime
        self.sleep, self.clock = sleep, clock
        self.alarm_id = None          # id the API currently reports, or None
        self._alarm_thread = None
        self._lock = threading.Lock()  # one thing on the speaker at a time

    def alarm_active(self, alarm_id):
        """True while the API still reports this alarm."""
        return self.alarm_id == alarm_id

    def run_alarm(self, alarm):
        """Ring until the API drops the alarm. Restores the Mini's volume afterwards."""
        alarm_id = alarm["id"]
        with self._lock:
            try:
                original = self.player.get_volume()
            except Exception as e:
                print(f"⚠️  Mini unreachable for the alarm: {e}")
                self.player.reset()
                return
            volume = START_VOLUME
            deadline = self.clock() + MAX_ALARM_MIN * 60
            until = _epoch(alarm.get("until"))
            if until:
                deadline = min(deadline, until)
            try:
                while self.alarm_active(alarm_id) and self.clock() < deadline:
                    self.player.set_volume(volume)
                    line = self.tts(f"Good morning. It's {time.strftime('%-I:%M')}. {alarm['line']}")
                    rung = self.player.play(line, max_wait=40) and self.alarm_active(alarm_id) \
                        and self.player.play(self.chime, max_wait=CHIME_SECONDS + 20)
                    if not self.alarm_active(alarm_id):
                        break
                    if not rung:
                        self.player.stop()
                        self._snooze(alarm_id)
                    volume = min(MAX_VOLUME, volume + VOLUME_STEP)
            except Exception as e:
                print(f"⚠️  alarm playback failed: {e}")
                self.player.reset()
            finally:
                try:
                    self.player.stop()
                    self.player.set_volume(original)
                except Exception:
                    self.player.reset()

    def _snooze(self, alarm_id):
        """Quiet for SNOOZE seconds, ending early if the alarm is dropped."""
        end = self.clock() + SNOOZE
        while self.alarm_active(alarm_id) and self.clock() < end:
            self.sleep(1)

    def say(self, text):
        """Speak one line at the current volume."""
        with self._lock:
            try:
                self.player.play(self.tts(text))
            except Exception as e:
                print(f"⚠️  couldn't say {text[:40]!r}: {e}")
                self.player.reset()

    def apply(self, payload):
        """Handle one /speaker payload. Returns the newest say id seen, or None."""
        alarm = payload.get("alarm")
        self.alarm_id = alarm["id"] if alarm else None
        if alarm and (self._alarm_thread is None or not self._alarm_thread.is_alive()):
            self._alarm_thread = threading.Thread(target=self.run_alarm, args=(alarm,), daemon=True)
            self._alarm_thread.start()
        last = None
        for item in payload.get("say") or []:
            last = item["id"]
            threading.Thread(target=self.say, args=(item["text"],), daemon=True).start()
        return last


def _epoch(iso):
    """Seconds since the epoch for an ISO timestamp with offset, or None."""
    if not iso:
        return None
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def _load_since():
    """Last say id handled, so a restart doesn't repeat lines."""
    try:
        return json.loads(STATE_FILE.read_text()).get("since")
    except (OSError, ValueError):
        return None


def _save_since(since):
    """Remember the last say id handled."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps({"since": since}))
    except OSError as e:
        print(f"⚠️  couldn't save speaker state: {e}")


def poll_forever(bridge, api, token):
    """Poll /speaker and hand each payload to the bridge. Never raises."""
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"
    since = _load_since()
    failures = 0
    while True:
        try:
            params = {"since": since} if since else {}
            r = session.get(f"{api.rstrip('/')}/speaker", params=params, timeout=15)
            r.raise_for_status()
            newest = bridge.apply(r.json())
            if newest:
                since = newest
                _save_since(since)
            if failures:
                print("✅  /speaker reachable again")
            failures = 0
        except Exception as e:
            failures += 1
            if failures in (1, 10) or failures % 60 == 0:
                print(f"⚠️  /speaker poll failed ({failures}x): {e}")
        time.sleep(POLL_SECONDS)


def main():
    """Run the bridge, or --test to check the Mini plays audio."""
    parser = argparse.ArgumentParser(description="Cast Jarvis's wake alarm to a Google Home Mini.")
    parser.add_argument("--test", action="store_true", help="say one line and play one chime, then exit")
    args = parser.parse_args()

    name = os.environ.get("JARVIS_SPEAKER_NAME", "")
    if not name:
        raise SystemExit("Set JARVIS_SPEAKER_NAME to the Mini's name in the Google Home app.")
    audio_dir = Path(tempfile.mkdtemp(prefix="jarvis-speaker-"))
    serve_directory(audio_dir)
    chime = make_chime(audio_dir / "chime.wav")
    player = MiniPlayer(name, os.environ.get("JARVIS_SPEAKER_HOST") or None)
    tts = EdgeTTS(audio_dir)

    if args.test:
        player.play(tts("Jarvis speaker test. If you can hear this, the bridge works."))
        player.play(chime, max_wait=CHIME_SECONDS + 20)
        return

    api, token = os.environ.get("JARVIS_SPEAKER_API", ""), os.environ.get("JARVIS_SPEAKER_TOKEN", "")
    if not api or not token:
        raise SystemExit("Set JARVIS_SPEAKER_API and JARVIS_SPEAKER_TOKEN.")
    try:
        player.connect()
    except Exception as e:
        print(f"⚠️  Mini not reachable yet: {e} (will retry)")
    poll_forever(Bridge(player, tts, chime), api, token)


if __name__ == "__main__":
    main()
