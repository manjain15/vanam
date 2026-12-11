# Vanam agent API

A small HTTP API so an external assistant can query Vanam and correct stale
mentor or internship records. It is a separate process from the localhost
dashboard (`dashboard.py`, port 5555, no auth) and from the iPhone spend
logger (`live_spend.py`, port 5556, its own token).

The agent API reuses existing code:

- `POST /ask` uses the Telegram conversational brain (`chat_with_claude`),
  without the tools that queue profile edits or start remote-work sessions.
- `GET /flags` uses `term_context.get_flags` and `study_tracker.get_academic_alerts`.
- `GET /context` uses the term summary, upcoming assessments, and Google Calendar.
- `GET /memory/search` uses Mem0 (`jarvis_mem0.search_memories`).
- `GET /brief` returns the last morning brief or Sunday weekly review saved by
  those jobs.
- `GET /finance` and the `/finance/*` routes read the existing finance code:
  St. George spending (`finance_tracker`), the savings goal against
  `exchange_target` (`term_context` / `us_exchange`, every fund in
  `breakdown`), recurring charges (`subscription_audit`),
  and reselling cashflow plus the sheet P&L (`analyse_reselling`,
  `reselling_tracker`). They do not return raw account numbers.
- `POST /spend` calls `live_spend.log_spend` (the Back Tap path is unchanged).
- `PATCH /mentor`, `PATCH /internships`, `POST /internships`,
  `PATCH /assessments`, and `POST /assessments` write `term_context.json`
  through `term_context.mutate_context`, the same locked atomic update the
  flags read on the next request. Both `/assessments` routes are owner-only.
- `POST /events` and `GET /today` use the daily ledger (`ledger.py`,
  `data/ledger/YYYY-MM-DD.json`). See `docs/REWORK.md`.
- `GET /checkin/today` and `POST /checkin` run the coach's evening check-in
  (`evening_checkin.today_checkin` / `submit_checkin`). `GET /areas` and
  `PATCH /areas/<name>` use `areas.py`. The bot instructions are in `docs/grok_bots.md`.

## Auth

Every route, including `/health`, requires:

```
Authorization: Bearer <token>
```

`JARVIS_API_TOKEN` is the legacy owner token. It can call every route. The audit
log records actor `owner`. A field named `actor` in a JSON body is ignored.

`JARVIS_API_TOKENS` is optional per-bot access:

```
JARVIS_API_TOKENS=career:<token>,study:<token>,money:<token>,coach:<token>,phone:<token>
```

The name before the colon is the audit actor. Each name needs an entry in
`BOT_ROUTE_ALLOWLIST` in `agent_api.py` (edit that dict to change what a bot
can call):

| Actor | Routes |
| --- | --- |
| `career` | `/health`, `/flags`, `/context`, `/mentor`, `/internships`, `/today`, `/areas` |
| `study` | `/health`, `/flags`, `/context`, `/today` |
| `money` | `/health`, `/flags`, `/spend`, `/finance` and `/finance/*`, `/today` |
| `coach` | `/health`, `/flags`, `/context`, `/today`, `/checkin`, `/areas`, `/schedule` |
| `phone` | `/health`, `/events` |
| `owner` (`JARVIS_API_TOKEN`) | every route |

`/ask`, `/memory/search`, `/brief`, and `/assessments` (PATCH and POST) stay on the owner
token unless you add them to a bot's tuple in `BOT_ROUTE_ALLOWLIST`. A known
route outside the caller's list is `403 {"error": "forbidden"}`.

Generate a token with:

```
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Every configured token must be at least 32 characters. The process refuses to
start, with that length in the error, if `JARVIS_API_TOKEN` or any bot token
is shorter, if none are set, or if two entries share one secret. Comparison
is constant-time. A missing or wrong token gets `401 {"error": "unauthorized"}`.
An unknown path with a valid token is `404`. The wrong method on an allowed
path is `405`. Five failed auths in a minute from one client IP get
`429 {"error": "too many attempts"}`.

Behind Tailscale Funnel the client IP is the `X-Forwarded-For` value
tailscaled sets (from `Tailscale-Ingress-Src`). That header is trusted only
from a loopback peer. Funnel does not send `Tailscale-User-*` on public
traffic.

`/ask` is capped at 30 calls per Sydney day and `/memory/search` at 100.
Past the cap the response is `429 {"error": "daily limit reached"}`. The
counter is `data/agent_api_usage.json`. Request bodies larger than 16384
bytes get `413 {"error": "request body too large"}`.

The three bots can keep using `JARVIS_API_TOKEN` until per-bot tokens are set.
After they are set, give each bot only its own token.

## Binding and how to expose it

`agent_api.py --serve` listens on **127.0.0.1:5557** only (`JARVIS_API_PORT` overrides
the port), using **waitress**. If waitress is not installed the process says so
and falls back to the Werkzeug development server. That fallback's access log
drops the query string, so `?q=` does not land in the journal. Install waitress
in the VPS venv (`venv/bin/pip install -r requirements-vps.txt`, which pins
`waitress==3.0.2`) before relying on the process. Nothing on the public
internet can reach it until you put TLS in front.

Pick one:

- **Cloudflare Tunnel.** Run `cloudflared` on the VPS and point the public
  hostname at `http://127.0.0.1:5557`. Cloudflare terminates TLS.
- **Tailscale Serve.** `tailscale serve` HTTPS to `http://127.0.0.1:5557`, so
  only your tailnet can connect.
- **Reverse proxy.** Caddy or nginx on 443 with a real certificate, proxying
  to `http://127.0.0.1:5557`.

Do not open TCP 5557 in the GCP firewall, and do not change the bind address
to a public interface. The token is a shared secret, not a substitute for TLS.

## Install on the VPS

```
sudo cp deploy/systemd/jarvis-agent-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-agent-api.service
```

Deploys restart the unit only after it is enabled. Confirm:

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" http://127.0.0.1:5557/health
```

`jarvis-agent-api` is in `ALWAYS_ON` in `watchdog.py` (and in Telegram `/status`).
The watchdog also GETs `http://127.0.0.1:5557/health` with the API token, so a
process that is active but not answering still alerts. The same problem set
alerts once; a later run stays quiet until the set changes. `--daily` always
sends. A dead process raises a Telegram alert on the next watchdog run.

`deploy/vps-deploy.sh` restarts this service when sudo allows it, and it
tries to copy changed unit files. Unit installs stay manual. Do not grant
the deploy user `sudo cp`: that user can edit the unit files, and a wildcard
copy rule is root access. The sudoers file to install with
`sudo visudo -f /etc/sudoers.d/jarvis-deploy` should only allow
`systemctl restart jarvis-agent-api.service` and `systemctl daemon-reload`.
If sudo denies a step, the script logs the manual command and keeps going.
The unit enables
`NoNewPrivileges`, `ProtectSystem=strict`, and `PrivateTmp`, and it can still
write `data/`, `term_context.json` (and its `.tmp` / `.lock` / `.bak`
siblings), `token.json` (Google refresh), and `memory/mem0_db`.

## Endpoints

Replace `https://<your-host>` with the tunnel or proxy hostname.

### Health

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  https://<your-host>/health
```

`{"ok": true, "service": "jarvis-agent-api"}`

### Ask

One Claude call. Same cost band as a Telegram message. Do not poll.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question": "What should I prioritise today?"}' \
  https://<your-host>/ask
```

`{"ok": true, "answer": "..."}`

### Flags

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  https://<your-host>/flags
```

`{"flags": [...], "academic_alerts": [...], "unavailable": []}`

### Deadlines, calendar, term context

`days` is optional, 1–120, default 21.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/context?days=21"
```

`term` is the term summary (subjects, assessments inside the summary's own
window, internships, mentor, portfolio). `deadlines` is every non-submitted
assessment due inside `days`. Each assessment includes `spec_released`.
When the stored field is missing, exams, quizzes, midterms, and in-class
tests are reported released, and assignments, projects, and anything else
are reported not released. The planner does not schedule an assessment
until `spec_released` is true and the due date is inside its weight-scaled
lead window (21 days at 25% or more, 14 days at 10% or more, 7 days below
that, 10 days when the weight is missing). `calendar` is Google Calendar
events from now through `days`. If Calendar auth fails, `calendar` is `[]`
and `calendar_error` is `"calendar unavailable"`; term data is still returned.

### Memory search

One Mem0 / embedding call. `limit` is optional, 1–10, default 5.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/memory/search?q=mentor+follow+up&limit=5"
```

`{"query": "...", "limit": 5, "text": "..."}` — `text` is empty when nothing
relevant is stored.

### Latest brief

Populated the next time the morning brief or Sunday weekly review runs.
Until then this returns `404 {"error": "no brief saved yet"}`.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  https://<your-host>/brief
```

`kind` is `morning` or `weekly`. `html` is the body that was emailed. `text`
is the same content with tags removed.

### Finance

For the weekly Money check. No Anthropic call. `GET /finance` returns every
section below in one response; a section that throws is
`{"available": false, "error": "..."}` and its name is listed in `unavailable`.
A missing CSV is `available: false` inside that section and is not an error.

Sensitive text in bank descriptions is replaced with `[redacted]` before the
response is sent, and only then shortened. That covers a run of 8 or more
digits, the same run with spaces or dashes (card numbers, spaced account
numbers, phone numbers), a masked last-4 such as `xx1234` or `**9999`, and
email addresses (PayID). On an Osko, Sct, or PayID line the trailing payee
name is removed as well. Dollar amounts, ISO dates (`2026-09-28`), and
category names are unchanged. `flagged[].description` is capped at 80
characters and subscription `sample` at 45 after that redaction, so a number
that crosses the cap cannot leave a short digit fragment.

`start` and `end` are optional `YYYY-MM-DD` dates, inclusive, Australia/Sydney.
Send both or neither. The default window is the last 7 days ending today.
`end` cannot be in the future, and the window cannot be longer than 366 days.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/finance?start=2026-09-22&end=2026-09-28"
```

#### Spending

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/finance/spending?start=2026-09-22&end=2026-09-28"
```

`by_category` is everyday-account spending. Own-account moves are left out:
internet withdrawal and deposit, transfer to or from savings, Osko/Sct to
an owner name, and a Revolut card top-up (a masked card such as
`Revolut**1234`, or a bare `revolut` on a card rail). The bare word
`transfer` is not enough. Set your own name and card under `own_accounts`
in `term_context.json`; the defaults have no owner name (so no Osko or
Sct counts as a self-transfer until you add one) and only the bare
`revolut` card pattern:

```
"own_accounts": {"owner_names": ["your name"], "card_patterns": ["revolut**1234", "revolut"]}
```

The weekly rule:

1. Card, BPAY, and direct debit lines count, in their category. So do
   other debits that are not transfers, such as bank fees. A card refund
   (Visa refund, reversal, chargeback, Visa or EFTPOS credit) reduces an
   earlier card purchase at the same merchant inside
   `spending.refund_window_days` (default 14). The amounts do not have to
   match. A refund cannot push spending below zero, cannot reduce a later
   purchase, and is never income.
2. Transfers (Osko, Sct, PayID, NPP, or a line that says `transfer`, in
   or out) never count as spending. A transfer in is income only when its
   description contains a phrase listed under `spending.income_payers` in
   `term_context.json` (wages paid by Osko or Sct, e.g. `["acme tutoring pay"]`).
   No other transfer is ever income.
3. Spends logged with the Back Tap shortcut (`POST /spend`, stored in
   `data/live_spend.jsonl`) count in full, in the category given, when
   their date is inside the window. They are transfer purchases, which
   never appear as card lines, so there is no duplicate check. Only
   `kind: "spend"` entries count here; an entry with no `kind` is a spend.
4. A logged `fronted` entry (the others' share of something you paid for)
   comes off spending: first its own category, then the largest other
   categories, never below zero. Log it alongside the purchase that counts
   (the card line, or a logged spend for the full amount).
5. A logged `repaid` entry is never spending. It is paired with one
   transfer in of exactly the same amount dated within 7 days of it
   (nearest first). That transfer is tagged `repaid: true` under
   `transfers`, and is not income even when its payer is listed under
   `spending.income_payers`. A repayment with no matching transfer still
   reduces `outstanding`.

`transfers` lists the transfers in the window for reference: `counted`
(always false), `count`, `total_in`, `total_out`, and `items` (`date`,
`amount`, `direction`, redacted `description`). Own-account moves are not
on it. `logged` is how much of `total_spend` came from Back Tap entries
(`count`, `total`). `income` is direct credits, other credits that are not
transfers or card refunds, and transfers in from a listed income payer
(`source` is the matching phrase), less any paired with a logged repayment.

`reimbursements` covers money fronted for other people:

```
"reimbursements": {
  "fronted_total": 60.0,
  "repaid_total": 25.0,
  "outstanding": 35.0,
  "not_deducted": 0.0,
  "items": [
    {"date": "2030-03-05", "kind": "fronted", "amount": 60.0, "category": "Food & dining", "note": "dinner"},
    {"date": "2030-03-07", "kind": "repaid", "amount": 25.0, "category": "Other", "note": ""}
  ],
  "open": [
    {"date": "2030-03-05", "kind": "fronted", "amount": 60.0, "category": "Food & dining", "note": "dinner", "remaining": 35.0}
  ]
}
```

`fronted_total`, `repaid_total`, and `items` cover entries dated inside the
window. `outstanding` is a running balance: every fronted entry dated on or
before `end` minus every repaid one, so a repayment next week clears this
week's fronted amount. It can therefore differ from `fronted_total -
repaid_total`, and it is negative if more came back than was fronted.
`open` lists fronted entries not yet fully repaid, with `remaining`. Each
repayment pays off a fronted entry of the same amount first, then the
oldest. `not_deducted` is fronted money that had no spending left in the
window to come off (usually a fronted entry logged without its purchase).

`commission` is the reselling sheet (`manj`, tab `general`): sold rows
whose name contains "commission" and whose sale date is inside the window.
`total` is their Net P/L summed, or null when the sheet could not be read.
`rows` gives each row's `name`, `category`, `amount`, `sold`, `due`
(sold minus commission), and `party`. A row with no sale date is not tied
to any week and is left out. Bank transfers are never the commission. The
same commission is omitted from `reselling.inventory.net_pl`, which
reports it once as `commission`.

`flagged` lists up to four spending lines of $80 or more (`date`,
`amount`, `category`, redacted `description`). `weekly_budget` is the
`exchange_target` weekly budget ($75 unless `term_context.json` says
otherwise). `budget_for_range` prorates that budget by `days / 7`.
`weekly_equivalent` is spend scaled to a 7-day week. `over_budget`
compares `total_spend` with `budget_for_range`.

Subscriptions are known names (Spotify, Netflix, iCloud, and so on) on
card, BPAY, or direct debit lines. A transfer to a person is never a
subscription, however often it repeats.

#### Savings

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  https://<your-host>/finance/savings
```

`exchange_target` is the goal block (`savings_goal`, `savings_deadline`,
`weekly_budget`, `monthly_budget`, `monthly_income`). `balance` is the total
that counts toward that goal, and `remaining`, `pct`, `on_track`,
`projected_date`, and `monthly_savings` use the same total
(`finance_tracker.analyse_savings`).

`breakdown` shows what went into the total. A null component was not read
and is left out of the sums (it is not treated as $0).

- `savings` — latest `finance/savings1.csv` balance.
- `revolut_balance` — the reselling cashflow balance (`analyse_reselling`:
  `finance/revolut.csv` when that file exists, otherwise `finance/investing.csv`).
  `revolut_source` is `revolut`, `investing`, or `none`.
- `friend_share` — `JARVIS_REVOLUT_FRIEND_SHARE` (dollars of that Revolut
  balance held for someone else). Unset, blank, or not a number is 0, so
  the whole Revolut balance counts until it is set. It is subtracted only
  when `revolut_source` is `revolut` (`friend_share_applied`). His share
  (`revolut_own`) is never negative.
- `everyday` — balance that counts from `finance/everyday.csv`. This is
  the available balance when the export states one (an Available / Avail
  column, or an `Available Balance` line before the header). Otherwise it
  is the posted ledger balance minus pending debits that have not posted
  yet. Pending credits are not added. With neither signal it is the posted
  ledger balance, same as before. Null when that export is missing or
  unreadable, and then left out of the sums.
- `everyday_ledger` — posted ledger balance from that file. Null when it
  was not read.
- `everyday_source` — `available` (the export stated one), `pending`
  (derived by subtracting unmatched pending debits), `ledger` (no
  available figure and no unmatched pending debits), or `none`.
- `stock`, `pending_shipping`, `deposits_paid` — reselling capital already
  paid: in-stock cost, paid-pending-shipping cost, and `deposit_paid` on
  deposit-paid rows. The unpaid deposit owing is not included. Every
  category counts, including Membership. A sold membership stays in the
  reselling P&L and is not capital still tied up.
  `reselling.inventory.capital_pending` still counts the full cost of a
  deposit-paid row when that cost is filled in; the goal does not.
- `cash` — savings + `revolut_own` + everyday.
- `capital` — stock + pending shipping + deposits paid. Null when the
  reselling sheet could not be read.
- `total` — cash + capital. This is `balance`.

With the friend share set to 2000 and no everyday export, the 17 Oct 2026
figures are savings 5120.40 + Revolut own 5480.25 (7480.25 − 2000) =
cash 10600.65, plus stock 1500 + pending shipping 980.75 + deposits paid
400 = capital 2880.75, total 13481.40 (38.5% of 35000).

The goal block is still returned when nothing could be read (`available:
false`, `balance: 0`). `available` is true when the savings CSV exists or
any other component was read.

#### Subscriptions

`months` is optional, 1–12, default 3.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/finance/subscriptions?months=3"
```

`known` is recurring merchants already listed in `subscription_audit.KNOWN_SUBS`.
`review` is everything else that showed up in at least two months. Each row has
`merchant`, `avg_amount`, `count`, `months`, `last_date`, and a short `sample`.
`monthly_known`, `monthly_review`, and `monthly_total` are the sums of those
averages.

#### Reselling

`days` is optional, 1–120, default 7 (the weekly cashflow window).

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  "https://<your-host>/finance/reselling?days=7"
```

`cashflow` is `analyse_reselling`: `deployed`, `returned`, `net`, `balance`,
`transaction_count`, and `source` (`revolut`, `investing`, or `none`).
`inventory` is the sheet P&L (revenue, COGS, fees, `net_pl`, margin, capital
tied up, category totals, best/worst flip). Sold rows in every category
count, including Membership (store memberships and bot subscriptions). A
blank category is reported as Other. Average margin and best/worst flip
use sold rows with a sale price above zero, so a membership sold at $0
(margin -100%) stays in the totals and the Membership category without
becoming the worst flip. Item notes are not included. If the sheet
cannot be read, `inventory` is `null` and `inventory_error` is
`"reselling sheet unavailable"`; cashflow is still returned.

### Log a spend

Same categories and validation as the Back Tap logger. The audit actor is
the bearer token (`owner` for `JARVIS_API_TOKEN`, or the bot name). A body
`actor` is accepted and ignored, including when it is missing or malformed.
Optional `reason` is stored in the audit log only. A successful call appends
`data/agent_api_audit.jsonl` with `action: "spend"`.

Optional `kind` says what the money was. It is the same on `POST /spend`
and on the Back Tap logger (port 5556). Leave it out to keep the old
behaviour.

| `kind` | Meaning | Effect |
| --- | --- | --- |
| `spend` (default) | My own purchase | Counts in full in `category` |
| `fronted` | I paid for others; `amount` is their share | Comes off my spending; adds to `outstanding` |
| `repaid` | Money paid back to me | Never spending or income; reduces `outstanding` |

`category` is required for `spend` and `fronted` (use the category of the
purchase). It is optional for `repaid` and stored as `Other`. Any other
`kind`, or `null`, is 400. Lines in `data/live_spend.jsonl` written before
this field existed have no `kind` and are spends.

Send `Idempotency-Key` to make a retry return the original JSON instead of
logging a second spend. Reusing that key for a different amount, category,
note, or kind returns 409. A retry that omits the header is still collapsed
when amount, category, note, and kind match a spend from the last 60
seconds. A different key is a new spend even inside that window.

`POST /ask`, `POST /spend`, and the term-context writes require a JSON
object. An array, string, number, or invalid body is 400.

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: coffee-2026-09-28" \
  -d '{"amount": 14.50, "category": "Food & dining", "note": "coffee"}' \
  https://<your-host>/spend
```

`{"ok": true, "logged": "$14.50 Food & dining", "week_total": "$14.50", "entry": {...}}`

A spend reply is the same as before `kind` existed, plus `entry.kind`.
`week_total` is logged spends only (kind `spend`, last 7 days). Fronted and
repaid replies add `kind` and `outstanding`:

```
curl -sS -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"amount": 60, "category": "Food & dining", "note": "dinner, two others", "kind": "fronted"}' \
  https://<your-host>/spend
```

`{"ok": true, "logged": "$60.00 Food & dining (fronted)", "week_total": "$14.50", "kind": "fronted", "outstanding": "$60.00", "entry": {...}}`

A repayment: `{"amount": 60, "kind": "repaid", "note": "dinner"}` replies
`"logged": "$60.00 paid back"` and the new `outstanding`.

#### iPhone Shortcut

The existing Back Tap shortcut keeps working unchanged: it sends no `kind`.
To log reimbursements, add a menu before the amount prompt:

1. **Choose from Menu**: `Spend`, `Fronted for others`, `Paid back`.
2. In each branch, set a variable `kind` to `spend`, `fronted`, or
   `repaid`.
3. Ask for the amount. For `Fronted for others`, ask for the others' share,
   not the whole bill.
4. Ask for the category in the `Spend` and `Fronted for others` branches
   (use the purchase's category). `Paid back` can skip it.
5. Add `kind` to the JSON body of the existing **Get Contents of URL**
   step (POST, `X-Jarvis-Token` header unchanged):
   `{"amount": …, "category": …, "note": …, "kind": kind}`.
6. Show `logged` and, when present, `outstanding` in the notification.

For a card purchase you split, log only the others' share as `fronted`: the
card line already counts the full amount. For a transfer purchase (no card
line), log the full amount as `spend` and the others' share as `fronted`.

### Phone events

The iOS Shortcuts send evidence here with the `phone` token. The event is
stored in today's ledger with the server's time (Sydney). Repeats are safe:
wake and gym arrival keep the first time, steps keep the highest count
(the shortcut reading or that day's Google Health total, whichever is
higher), and sleep keeps the latest report. Unknown fields are 400. A Health
failure leaves the shortcut count.

| Body | Sent by |
| --- | --- |
| `{"type": "wake"}` | Alarm stopped |
| `{"type": "gym_arrive"}` | Arrive at the gym (location) |
| `{"type": "steps", "count": 4210}` | 10:00, 13:00, 16:00, 19:00, 21:00 |
| `{"type": "sleep", "hours": 7.1}` | Morning, optional |

```
curl -sS -H "Authorization: Bearer $PHONE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"type": "steps", "count": 4210}' \
  https://<your-host>/events
```

`{"ok": true, "date": "2026-10-12", "type": "steps"}`

### Today

`GET /today` returns today's ledger, creating it if it does not exist:
the split, wake time, sleep, each commitment (gym, steps) with its status,
the carried debt, and `event_count`. The raw event log is not returned.

A gym item on a newly built day looks like:

```json
{"id": "gym", "kind": "gym", "title": "Legs", "slot": "06:30",
 "base_minutes": 45, "minutes": 45, "status": "pending"}
```

`base_minutes` and `minutes` start at 45 (`ledger.DEFAULT_GYM_MINUTES`).
Carried `debt.gym_minutes` is added to `minutes` only. A miss schedules a
make-up of `base_minutes` + 10. A day file that already exists keeps the
target it was planned with.

### Speaker

`GET /speaker[?since=<say id>]` is polled by `speaker_bridge.py` on the home
Mac (token actor `speaker`). It returns what the bedroom Google Home Mini
should play, from `speaker.py`:

```json
{"now": "2026-10-12T06:45:00+11:00",
 "alarm": {"id": "2026-10-12T06:45:00+11:00", "line": "Pull today. Leave by 7:05. Reply up on Telegram.",
           "until": "2026-10-12T07:05:00+11:00"},
 "say": [{"id": "20261012T070500-1a2b3c", "ts": "2026-10-12T07:05:00+11:00",
          "text": "Leave now. Time to go to the gym."}]}
```

`alarm` is null unless the gym sequence is waiting for `up`. `say` holds
lines newer than `since` and under 10 minutes old. See `docs/SPEAKER.md`.

### Evening check-in

`GET /checkin/today` returns `facts` (gym, steps, study blocks, weekly checks,
the area block, debt, tomorrow, areas) and `questions`. Each question is
`{"id", "kind": "text"|"number", "text", "optional"?}`. Ask them in order.

`POST /checkin` takes `{"answers": {"<id>": "<answer>"}, "notes": "..."}`.
Unknown ids are 400. A blank or `skip` answer is dropped. `weight` must be
40–150 kg. The handler:
- stores what's left on partial blocks, which carries into tomorrow's tasks
- sets area next actions (one Claude call, which also writes tomorrow's handoff summary)
- writes `data/checkin_<date>.json` and `data/summary_<date>.txt`

It returns `{"ok", "date", "summary", "actions"}`.

### Schedule changes

`POST /schedule` (coach) takes `{"date", "add": [{"start", "end", "label"}],
"remove": ["<routine label>"], "reason"}` for today or up to 60 days ahead.
- Adds block extra time.
- Removes drop routine entries whose label contains the text.
- The change is stored in `data/schedule_overrides.json` and audited.
- A change for today re-plans the rest of today: blocks that have started or
  been answered stay, and only Vanam's future calendar events are replaced.
  The response then has `"replanned": true` and the new `blocks`.

`GET /schedule` returns the weekly routine and the upcoming changes. The
evening check-in also stores changes Manav mentions ("work moved to tomorrow").

### Areas

`GET /areas` returns each area (`project`, `portfolio`, `career`,
`networking`, `weight`) with `next_action`, `last_touched`, `days_since`,
`this_week`, `target_per_week` and `paused`, plus `most_neglected`.

`PATCH /areas/<name>` takes any of `next_action`, `paused`, `paused_reason`,
`notes`, `target_per_week` (0–7), and `touched` (`YYYY-MM-DD`, not in the
future). It records the actor in the audit log. An unknown area is 404.

### Correct the mentor record

`PATCH /mentor`. Partial update. At least one of these fields is required:

| Field | Rule |
| --- | --- |
| `last_contact` | `YYYY-MM-DD`, not in the future (Australia/Sydney), year ≥ 2000 |
| `last_topic` | string, ≤ 300 characters |
| `awaiting_response` | JSON boolean |
| `next_action` | string, ≤ 300 characters |
| `notes` | string, ≤ 2000 characters |

The audit `actor` is the token (`owner`, or the bot name from `JARVIS_API_TOKENS`). A body field named `actor` is accepted and ignored, including when it is missing or malformed. Optional `reason` (≤ 300 characters) is stored in the audit log only. Any other key is rejected. JSON `null` is rejected; send `""` to clear a text field. The body must be a JSON object.

If `term_context.json` exists but cannot be parsed, the write returns 409 and does not replace the file. Each successful write copies the previous file to `term_context.json.bak` first.

`GET /flags` nags about the mentor only when `awaiting_response` is true and `last_contact` is 7 or more days ago. A check-in dated today clears that nag even if a reply is still outstanding.

```
curl -sS -X PATCH \
  -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "reason": "Emailed on 7 Sep and sent a check-in on 28 Sep",
    "last_contact": "2026-09-28",
    "last_topic": "Check-in after the 7 Sep email",
    "awaiting_response": true,
    "next_action": "Wait for a reply to the 28 Sep check-in",
    "notes": "Original note 7 Sep; check-in sent 28 Sep"
  }' \
  https://<your-host>/mentor
```

`{"ok": true, "changed": true, "audit_logged": true, "changes": {"last_contact": {"old": "...", "new": "2026-09-28"}}, "mentor": {...}}`

`changed` is false when every supplied value already matches. That response is not audited. `name` and `email` on the mentor record are left as they are.

### Correct an internship

`PATCH /internships`. `company` is required (matched case-insensitively). `role` is required only when that company has more than one application. At least one of `status`, `last_update`, `next_action`, `notes`.

`status` must be exactly one of: `applied`, `OA_completed`, `interview`, `offer`, `rejected`, `withdrawn`.

`last_update` uses the same date rules as `last_contact`. The stored value is the date you send.

Stale nag: a row whose status is not `offer`, `rejected`, or `withdrawn`, and whose `last_update` is 14 or more days ago. `OA_completed` also nags on every brief until the status changes, including when `last_update` is recent. `offer`, `rejected`, and `withdrawn` stop the nag.

```
curl -sS -X PATCH \
  -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "company": "Canva",
    "reason": "Application already handled",
    "status": "rejected",
    "last_update": "2026-09-28",
    "next_action": "No further action",
    "notes": "Closed out from email"
  }' \
  https://<your-host>/internships
```

`{"ok": true, "changed": true, "audit_logged": true, "changes": {...}, "internship": {...}}`

Unknown company is `404`. Two rows for the same company, with no `role`, is `409` and the file is not modified. Other fields already on the row (for example a careers URL) are preserved.

### Add an internship application

`POST /internships`. Required: `company`, `role`, `status`. Optional: `last_update` (defaults to today in Australia/Sydney), `next_action`, `notes`. Optional `reason` follows the mentor rules. The audit actor is the token. A duplicate company and role (case-insensitive) is `409`.

```
curl -sS -X POST \
  -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "company": "Atlassian",
    "role": "Software Engineering Intern",
    "status": "applied",
    "last_update": "2026-09-28",
    "next_action": "Wait for OA",
    "notes": "Applied via the careers site"
  }' \
  https://<your-host>/internships
```

`201 {"ok": true, "changed": true, "audit_logged": true, "internship": {...}}`

The new row is what `GET /flags` and `GET /context` read on the next request. No process restart.

### Add an assessment

`POST /assessments`. Owner token only (it is not on a bot allowlist). Appends one entry to `subjects[].assessments[]` for an existing subject, for example a final exam once the exam timetable is out.

Required: `subject`, `name`, `due`. Optional: `weight`, `type`, `time`, `notes`, `spec_released`, and `reason` (audit only, mentor rules). A body field named `actor` is ignored, and any other field is `400`.

- `subject` must equal a stored course code (case-insensitive). A prefix is not enough. An unknown subject is `404`; this route does not create subjects.
- `name` is one line, 200 characters or fewer. A name already used in that subject (case-insensitive, ignoring surrounding spaces) is `409`.
- `due` is a date only, `YYYY-MM-DD`. Past dates are accepted. Put a start time in `time` (`HH:MM`, 24-hour), not in `due`.
- `weight` is a percentage from 0 to 100, or `null` (or omitted) when it is not known yet. A null weight uses the 10-day default lead window, and briefs show the assessment without a percentage.
- `type` is a short label such as `exam`, `quiz`, `assignment`, or `project`.
- `status` is always `pending`. Use Telegram `/done` to mark it submitted.
- `spec_released` is a JSON boolean. When omitted it is resolved the same way as a missing field (see below) and stored: exams, quizzes, midterms, tests, and finals start released, and assignments, projects, and anything else start not released until `PATCH /assessments` or `/spec`.

Every field except `weight` rejects `null`. Bad input is `400` and the file is not modified.

```
curl -sS -X POST \
  -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "subject": "COMP1000",
    "name": "Final Exam",
    "due": "2030-06-14",
    "time": "09:00",
    "type": "exam",
    "weight": null,
    "notes": "Closed book",
    "reason": "Exam timetable released"
  }' \
  https://<your-host>/assessments
```

`201 {"ok": true, "changed": true, "audit_logged": true, "assessment": {"subject": "COMP1000", "name": "Final Exam", "due": "2030-06-14", "weight": null, "status": "pending", "type": "exam", "time": "09:00", "notes": "Closed book", "spec_released": true}}`

The planner, `GET /context`, `GET /flags`, the morning brief, and the weekly review read the new row on their next run. No restart.

### Mark an assessment spec as released

`PATCH /assessments`. Owner token only (it is not on a bot allowlist). `subject` and `name` are required. `spec_released` is optional and defaults to `true`; send `false` to take the spec back. Optional `reason` follows the mentor rules. A body field named `actor` is ignored.

`subject` is a course code or a prefix of at least 3 characters (`MATH` matches `MATH2931` when that is the only MATH course). `name` is the assessment name or a fragment: case-insensitive, and a token of 3 or more characters may be a prefix (`assign` matches `Assignment`). An exact name beats a fragment. With several hits the response is `409` and the file is not modified:

```
{"error": "multiple assessments match", "candidates": [
  {"subject": "MATH2931", "name": "Assignment 1", "due": "2026-10-01", "weight": 20, "status": "pending", "spec_released": false}
]}
```

Unknown assessment is `404`. `spec_released` must be a JSON boolean. `"true"` and `null` are `400`.

An assessment with no `spec_released` field still loads. Assignments and projects are treated as not released until this route (or Telegram `/spec COURSE name`) stores `true`. Exams, quizzes, midterms, and in-class tests are treated as released when the field is missing, because there is no spec to wait for. An explicit boolean always wins over that inference.

Until the flag is true, Vanam does not boost that course for the assessment, does not put a "due" note on study blocks, does not pick it as the fallback task, and does not raise a start-now alert. The Sunday weekly review may mention it once as "spec not out yet". It is not a task.

No migration is required after deploy. A row that omits the field stays omitted, so an assignment such as MATH2931 Assignment 2 remains unreleased until you mark it.

```
curl -sS -X PATCH \
  -H "Authorization: Bearer $JARVIS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "subject": "MATH2931",
    "name": "Assignment 2",
    "reason": "Spec posted on Moodle"
  }' \
  https://<your-host>/assessments
```

`{"ok": true, "changed": true, "audit_logged": true, "changes": {"spec_released": {"old": null, "new": true}}, "assessment": {"subject": "MATH2931", "name": "Assignment 2", "spec_released": true, ...}}`

`changed` is false when the stored boolean already matches. That response is not audited.

Telegram, from the owner chat: `/spec MATH2931 Assignment 2`. Several matches are listed as follow-up commands and nothing is written. `/spec` only sets the flag true.

### Why writes apply immediately

`term_updates.py` and `update_profile.py` queue overnight Claude suggestions until you approve them (`python term_updates.py`, or Telegram `/approve`). `proposal_trust.py` only counts those approve/reject decisions. Nothing reads the score to allow or block a write.

These routes are the external-agent equivalent of `/mentor`, `/internship`, and `/spec` (`POST /assessments` has no Telegram equivalent): the caller already holds `JARVIS_API_TOKEN`. They apply in the same locked `mutate_context` path, with a stricter allowlist than the Telegram command's free-form `key=value` pairs. A queued correction would leave `GET /flags` stale until a manual review, so the write hits `term_context.json` directly. The accountability record is the audit log below.

Bad input returns `400 {"error": "..."}` and leaves `term_context.json` unchanged. A failed audit append also leaves the context file unchanged.

### Audit log

Each real change appends one JSON line to `data/agent_api_audit.jsonl` on the VPS (the `data/` directory is gitignored). The line has `ts`, `actor`, `action` (`mentor_update`, `internship_update`, `internship_add`, `assessment_spec`, or `assessment_add`), `target`, `reason`, `old`, and `new`. There is no HTTP route for the log. `assessment_spec` and `assessment_add` target `{"subject", "name"}`; `assessment_add` has `old: null` and the stored row as `new`. The actor is `owner`, because only the legacy token can call `/assessments`.

## Laptop sync scripts

`deploy/sync-data-down.sh` and `deploy/sync-finance-up.sh` read
`JARVIS_VPS_USER` and `JARVIS_VPS_HOST` from the environment or the laptop
`.env`. Those names are listed in `.env.example`. Put the real values only
in `.env`.
