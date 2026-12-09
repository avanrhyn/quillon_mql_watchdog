"""Connection helper, settings, and the schema for the tables the watchdog writes.

The raw tables (one per CSV) are created by load.py and never changed after that.
"""

import json
import os
import sqlite3

import yaml

DB_PATH = os.environ.get("WATCHDOG_DB", "watchdog.db")

config = yaml.safe_load(open("config.yaml"))

RAW_TABLES = [
    "accounts", "contacts", "form_submissions", "mql_events", "mql_status_history",
    "routing_log", "notifications_log", "ad_activity", "campaigns", "opportunities",
    "team", "territory_changes", "marketing_ops_changelog", "weekly_report",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT, period_start TEXT, period_end TEXT,
  live INTEGER, status TEXT,             -- running | done | stopped | failed
  clock TEXT,                            -- simulated time the run has reached
  leads_seen INTEGER DEFAULT 0, live_jobs INTEGER DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT, kind TEXT,
  lead_id TEXT, mql_id TEXT, title TEXT, detail_json TEXT, simulated INTEGER
);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT, action TEXT,
  lead_id TEXT, mql_id TEXT, args_json TEXT, decided_by TEXT,   -- rule | agent | human
  verified INTEGER, simulated INTEGER DEFAULT 1,
  UNIQUE (run_id, action, lead_id)       -- idempotency
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT,
  group_key TEXT,                        -- what the card is about
  lead_id TEXT,                          -- NULL on grouped cards
  lead_ids_json TEXT,                    -- every lead the card covers
  question TEXT, options_json TEXT,      -- each option: {label, action}
  recommendation TEXT, confidence REAL, reasoning TEXT,
  action_json TEXT,                      -- the action applied on approve
  urgent INTEGER DEFAULT 0,
  status TEXT,                           -- pending | approved | overruled
  decision TEXT, decided_at TEXT, note TEXT,
  UNIQUE (run_id, group_key)
);
CREATE TABLE IF NOT EXISTS decisions (   -- human decisions that later leads follow by rule
  id INTEGER PRIMARY KEY, run_id INTEGER, approval_id INTEGER,
  group_key TEXT, action_json TEXT, decided_at TEXT,
  UNIQUE (run_id, group_key)
);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY, run_id INTEGER, opened_at TEXT,
  source TEXT,                           -- anomaly | third_case
  segment TEXT, metric TEXT,
  title TEXT, evidence_json TEXT, suspected_cause TEXT, confidence REAL,
  matched_changelog TEXT, recommended_fix TEXT,
  parent_incident_id INTEGER,
  affected_leads INTEGER, status TEXT,
  UNIQUE (run_id, segment, metric)
);
CREATE TABLE IF NOT EXISTS leads (       -- where each lead stands in a run
  run_id INTEGER, lead_id TEXT, mql_id TEXT, contact_id TEXT, created_at TEXT,
  state TEXT, simulated INTEGER DEFAULT 0,   -- simulated = the state comes from a watchdog repair
  primary_finding TEXT, findings_json TEXT,
  PRIMARY KEY (run_id, lead_id)
);
CREATE TABLE IF NOT EXISTS model_calls (
  cache_key TEXT PRIMARY KEY, job TEXT, model TEXT,
  request_json TEXT, response_json TEXT, created_at TEXT,
  input_tokens INTEGER, output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS log_run ON log (run_id, id);
CREATE INDEX IF NOT EXISTS log_lead ON log (run_id, lead_id);
"""


def connect(path=None):
    """Open a connection. Use one per thread."""
    db = sqlite3.connect(path or DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def create_tables(db):
    db.executescript(SCHEMA)
    db.commit()


def load_env(path=".env"):
    """Read KEY=VALUE lines from .env. Real environment variables win."""
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))
    # .env may call the key ANTHROPIC_KEY; the Anthropic client reads ANTHROPIC_API_KEY.
    if os.environ.get("ANTHROPIC_KEY") and not os.environ.get("ANTHROPIC_API_KEY"):
        os.environ["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_KEY"]


def write_log(db, run_id, sim_time, kind, title, lead_id=None, mql_id=None, detail=None, simulated=0):
    """Write one log row and return its id."""
    cursor = db.execute(
        "INSERT INTO log (run_id, sim_time, kind, lead_id, mql_id, title, detail_json, simulated)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, sim_time, kind, lead_id, mql_id, title,
         json.dumps(detail or {}, sort_keys=True), simulated),
    )
    return cursor.lastrowid
