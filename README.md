# Handoff Watchdog

The Handoff Watchdog follows every marketing lead from form fill to a confirmed outcome, repairs what breaks on the way, and investigates why it broke. It is a demo for a case study: a replay over two quarters of historical CSV data (2026-04-01 to 2026-09-30) with a simulated clock. Every line in its log is something the watchdog did, not a dashboard figure.

## Run it

Python 3.11 or later.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python load.py data/                # builds watchdog.db, imports cache.json if present
pytest                              # must pass before a demo
uvicorn app:app --port 8000         # then open http://localhost:8000
```

The API key is only needed for live model calls or a cold cache. Put it in `.env` as `ANTHROPIC_API_KEY=...` (`ANTHROPIC_KEY` is also accepted) or export it. Set `APP_PASSWORD` to require a password (any username) on every route.

From the terminal, without the web page:

```bash
python replay.py                                        # full two quarters, prints the log
python replay.py --start 2026-08-17 --end 2026-08-30    # one period
```

## What is simulated

All writes are simulated. Slack messages, CRM owner changes, MQL creation, customer success handoffs, nudges and escalations are rows in the `actions` table with `simulated = 1`, and the UI tags each one. Nothing leaves the app. Seller responses are not simulated at all: nudges are send only, because historical data cannot show how a seller would have reacted.

A production version would connect to Slack (direct messages, channel health), the CRM (owner changes, MQL creation, status and activity), the marketing automation platform (form fills, list imports) and the routing tool's territory table.

## Model calls: cached by default

Every model request is stored in the `model_calls` table, keyed by a hash of the request. Runs replay from that cache, so a demo is fast, free to repeat and unaffected by the network. A cache miss makes a real call and stores it.

- Live for one run: tick "Call the model live (next run only)" in the UI, or pass `--live` to `replay.py`. Use a short period.
- A run makes at most `max_live_calls_per_run` (60) live jobs. After that the model is skipped and a person is asked instead.
- Warm the cache before a demo: `python replay.py --live --no-guard` for the full two quarters, then run each shorter period the UI offers once without `--live` (for example `python replay.py --start 2026-08-17 --end 2026-08-30`), which fills only what the full run did not ask. `python load.py --export-cache` then writes `cache.json`, which `load.py` imports on a fresh machine.
- The `cache.json` in this folder covers the full run, both quarters, all six months and the five scenario presets.
- If a model call fails for any reason, the run continues and the decision goes to a human approval.

Cache keys cover the prompt, the tools and every tool result. Changing `prompts.py`, `tools.py` or the data invalidates the affected entries.

## Layout

| File | What it does |
| --- | --- |
| `load.py` | CSVs to `watchdog.db`, plus derived columns and the territory-by-date table |
| `db.py`, `config.yaml` | Connection, schema of the watchdog's own tables, settings |
| `checks.py` | One short function per rule |
| `policy.py`, `repairs.py` | What may run automatically; the simulated repairs, approvals and their verification |
| `agent.py`, `tools.py`, `prompts.py` | The model side: cache and tool loop, what the agent can see and do, the prompts |
| `anomalies.py` | Rolling segment rates and the zero-rate detector |
| `replay.py` | The event stream, the clock, incidents, and the guard around every agent job |
| `outcomes.py`, `app.py`, `static/index.html` | The Outcomes numbers, the API, the page |
| `tests/` | The report reproduces; check counts; idempotency; no hindsight; incidents. None calls the model (`tests/stub_agent.py` stands in) |

Routine changes (a response window, a threshold, an escalation contact, a scenario preset) are one-line edits in `config.yaml`.

## Assumptions

- Escalation contacts are placeholders. `team.csv` has no managers, so `config.yaml` names one contact per region.
- Business days are Monday to Friday. No holiday calendar.
- The collapse in worked newsletter MQLs from the start of July is not explained by any changelog entry. The watchdog reports it as cause unknown.
- `anomaly.min_volume` is 12. At the spec's first value of 8, four small segments (a LATAM channel and region, two gated forms) opened worked-rate incidents on ordinary quiet fortnights. At 12 only the newsletter collapse and the EMEA failure remain.
- An anomaly "began" with the first MQL created after the segment's last good one. For the newsletter that is 2026-06-30, one MQL earlier than the first of July.
- Account fields (customer status, fit tier, owners) have no history in the data and are read as they are today. Ownership by date is rebuilt from `territory_changes`; whether someone is on the team is taken from `end_date`, never from the `active` flag.
- A status change counts as an outcome only when an AD or AE made it. A disqualification with no note is still a decision; a status moved by a tool never is.
