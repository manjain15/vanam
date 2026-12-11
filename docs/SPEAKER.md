# Bedroom speaker (Google Home Mini)

The wake sequence on Telegram is easy to sleep through. This puts it on the
Google Home Mini in the bedroom: a spoken line and a chime that get louder each
round until you reply `up` on Telegram.

## How it works

```
VPS: enforcer (gym sequence) ──> speaker.py ──> GET /speaker (agent API)
                                                     │  polled every 10 s
Home (Pi or Mac): speaker_bridge.py ── Cast over Wi-Fi ──> Google Home Mini
```

The VPS can't reach the Mini on the home network, and the Mini can't run our
code, so a small bridge at home polls the agent API and casts audio to the
Mini. The ledger stays the record: the bridge only plays what `/speaker` says.

**Alarm.** On while the gym sequence is at stage `up`, until leave-by.
- Phone wake event (you stopped the phone alarm): starts 3 minutes later, if
  you still haven't replied `up`, the same time as the Telegram reminder.
- No wake event (you slept through the phone): starts at the clock start,
  slot minus 30 minutes, straight away.
- Each round: "Good morning. It's 6:47. Pull today. Leave by 7:05. Reply up
  on Telegram." then 25 seconds of chime. Volume starts at 35% and goes up
  10% a round, to 100%.
- Tapping the Mini or "Hey Google, stop" snoozes it for 60 seconds. Only `up`
  on Telegram ends it, so you have to pick up the phone.
- The Mini's volume is put back afterwards.

**Spoken lines.** "Leave now.", "No arrival", and the late start are also said
on the Mini, once, at its current volume.

No Anthropic calls. The bridge makes one small authenticated GET every 10 s.

## Setup

On the VPS:
1. Add a `speaker` token (32+ characters) to `JARVIS_API_TOKENS` in `.env`,
   e.g. `...,phone:<token>,speaker:<token>`, and restart `jarvis-agent-api`.
   The token can only call `/health` and `/speaker`.

At home, on an always-on Raspberry Pi (recommended; a Pi Zero 2 W is enough):
1. Raspberry Pi OS Lite, on the home Wi-Fi. Clone the repo to `~/jarvis`.
2. `python3 -m venv venv && venv/bin/pip install -r requirements-speaker.txt`
   (the bridge needs nothing else from the repo).
3. Put the three `JARVIS_SPEAKER_*` lines below in `~/jarvis/.env`.
4. `venv/bin/python speaker_bridge.py --test`, then install
   `deploy/pi/jarvis-speaker.service` (steps at the top of the file).

Or on the Mac (only works while it's awake):
1. `pip install -r requirements.txt` (adds PyChromecast).
2. In the Mac's `.env`:
   ```
   JARVIS_SPEAKER_API=https://<agent API funnel host>
   JARVIS_SPEAKER_TOKEN=<the speaker token>
   JARVIS_SPEAKER_NAME=<the Mini's name in the Google Home app>
   ```
3. `python speaker_bridge.py --test` from Terminal. The Mini should say a test
   line and chime. macOS asks to allow Python on the local network and to
   accept incoming connections (the Mini fetches the audio from the Mac on
   port 8765). Allow both.
4. Install the launchd agent (instructions at the top of
   `deploy/launchd/com.jarvis.speaker.plist`). It runs the bridge under
   `caffeinate -s`, which keeps the Mac awake while it's plugged in.

## Limits

- The bridge machine must be on and on the home Wi-Fi at alarm time. On a
  Mac that means awake: a MacBook with its lid closed still sleeps. Use the Pi.
- If the Mini is unreachable, the bridge retries on every poll.
  Telegram still runs the sequence as before.
- If the API is unreachable mid-alarm, the bridge keeps ringing until
  leave-by.
- Google Cast audio from third-party apps has had flaky spells (April 2026).
  Run `--test` again if it goes quiet.
