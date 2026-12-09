"""Checks and read tools never see a row dated after the simulated clock."""

import json

import checks
import replay
import stub_agent
import tools
from db import config

# Columns that say when a row happened. Deadlines (due_at, nudge_at) may lie in the future.
DATED = {"timestamp", "mql_timestamp", "assigned_at", "sent_at", "changed_at", "valid_from",
         "effective_date", "end_date", "date", "day", "submitted_at"}
# Columns that hold today's state rather than the state at the time.
HINDSIGHT = ("status_today", "current_owner", "lifecycle_stage")


class Guarded:
    """Wraps a connection and fails when a query returns a row dated after `now`."""

    def __init__(self, db):
        self.db, self.now = db, None

    def execute(self, sql, params=()):
        assert not any(column in sql for column in HINDSIGHT), sql
        rows = self.db.execute(sql, params).fetchall()
        for row in rows:
            for column in row.keys():
                if column in DATED and row[column] is not None:
                    assert str(row[column]) <= self.now, f"{column}={row[column]} read at {self.now}: {sql}"
        return Rows(rows)


class Rows(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return list(self)


def test_checks_read_nothing_after_the_clock(db):
    guard = Guarded(db)
    grace = config["grace"]["alert_minutes"]
    for mql in db.execute("SELECT lead_id, trigger_submission_id AS submission_id, mql_id, contact_id,"
                          " mql_timestamp FROM mql_events").fetchall():
        # At creation (routing and alert not there yet) and again once the grace period is over.
        for guard.now in (mql["mql_timestamp"], checks.plus(mql["mql_timestamp"], minutes=grace)):
            checks.run_all(guard, dict(mql), guard.now)
    for sub in db.execute("SELECT submission_id, contact_id, timestamp FROM form_submissions").fetchall():
        guard.now = sub["timestamp"]
        checks.missing_mql(guard, dict(lead_id=sub["submission_id"], submission_id=sub["submission_id"],
                                       mql_id=None, contact_id=sub["contact_id"]), guard.now)


def test_read_tools_read_nothing_after_the_clock(db):
    guard = Guarded(db)
    for guard.now in ("2026-05-19T10:05:00Z", "2026-08-18T09:00:00Z", "2026-08-31T12:00:00Z"):
        leads = db.execute("SELECT lead_id FROM mql_events WHERE mql_timestamp <= ?"
                           " ORDER BY mql_timestamp DESC LIMIT 40", (guard.now,)).fetchall()
        for lead in leads:
            out = tools.run("get_lead", {"lead_id": lead["lead_id"]}, guard, guard.now)
            assert "error" not in out
        assert "error" in tools.run("get_lead", {"lead_id": "S01110"}, guard, guard.now)   # not yet submitted
        for region in ("NA", "EMEA", "APAC", "LATAM"):
            tools.run("get_team", {"region": region}, guard, guard.now)
        tools.run("search_accounts", {"query": "labs"}, guard, guard.now)
        tools.run("get_territory", {"account_id": "A1384"}, guard, guard.now)
        entries = tools.run("get_changelog", {"start": "2026-04-01", "end": "2026-12-31"}, guard, guard.now)
        assert all(entry["date"] <= guard.now[:10] for entry in entries["entries"])
        for segment, metric in (("channel:#mql-emea", "delivery"), ("form:Newsletter sign-up", "worked"),
                                ("form:Request a demo", "mql_created"), ("region:EMEA", "worked")):
            rates = tools.run("get_segment_rates", {"segment": segment, "metric": metric,
                                                    "start": "2026-04-01", "end": "2026-12-31"}, guard, guard.now)
            assert all(day["day"] <= guard.now[:10] for day in rates["days"])


def test_departed_ad_is_still_active_the_day_before(db):
    assert checks.is_active(db, "AD-NA-02", "2026-08-31T23:59:59Z")
    assert not checks.is_active(db, "AD-NA-02", "2026-09-01T00:00:00Z")
    assert checks.territory_owner(db, "A1384", "2026-08-31T23:59:59Z") == "AD-NA-02"
    assert checks.territory_owner(db, "A1384", "2026-09-01T00:00:00Z") == "AD-NA-01"


def run(db, start, end):
    run_id = replay.new_run(db, start, end, live=False)
    replay.run_period(run_id, start, end, speed="fast", agent=stub_agent, db=db)
    return run_id


def emea_incident(db, run_id):
    return db.execute("SELECT opened_at FROM incidents WHERE run_id = ? AND segment = 'channel:#mql-emea'"
                      " AND metric = 'delivery'", (run_id,)).fetchone()


def failed_alert_rows(db, run_id, until):
    rows = db.execute("SELECT detail_json FROM log WHERE run_id = ? AND kind = 'check_failed'"
                      " AND sim_time <= ?", (run_id, until)).fetchall()
    return [r for r in rows if json.loads(r["detail_json"])["primary"] == "alert_failed"]


def test_nothing_about_emea_the_day_before(db):
    run_id = run(db, "2026-08-10", "2026-08-17")
    assert not failed_alert_rows(db, run_id, "2026-08-17T23:59:59Z")
    assert emea_incident(db, run_id) is None


def test_emea_failure_is_flagged_on_the_day(db):
    run_id = run(db, "2026-08-10", "2026-08-18")
    assert len(failed_alert_rows(db, run_id, "2026-08-18T09:00:00Z")) == 1
    assert emea_incident(db, run_id)["opened_at"].startswith("2026-08-18")
