"""Repairs run once per lead, however often the checks fire."""

import replay
import repairs
import stub_agent

PERIOD = ("2026-08-17", "2026-08-23")


def count(db, run_id, table="actions"):
    return db.execute(f"SELECT count(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0]


def test_same_period_twice_adds_no_actions(db):
    run_id = replay.new_run(db, *PERIOD, live=False)
    replay.run_period(run_id, *PERIOD, speed="fast", agent=stub_agent, db=db)
    first = count(db, run_id)
    assert first > 0
    replay.run_period(run_id, *PERIOD, speed="fast", agent=stub_agent, db=db)
    assert count(db, run_id) == first
    assert count(db, run_id, "approvals") == len(set(
        row[0] for row in db.execute("SELECT group_key FROM approvals WHERE run_id = ?", (run_id,))))


def test_refiring_a_repair_returns_early(db):
    run_id = replay.new_run(db, *PERIOD, live=False)
    now = "2026-08-18T09:00:00Z"
    lead = repairs.lead_info(db, "S00901", now) or repairs.lead_info(
        db, db.execute("SELECT lead_id FROM mql_events WHERE mql_timestamp < ? ORDER BY mql_timestamp DESC",
                       (now,)).fetchone()[0], now)
    db.execute("INSERT OR IGNORE INTO leads (run_id, lead_id, state) VALUES (?, ?, 'created')",
               (run_id, lead["lead_id"]))
    first = repairs.send_direct_message(db, run_id, now, lead, "AD-EMEA-02", "test")
    rows = count(db, run_id, "log")
    second = repairs.send_direct_message(db, run_id, now, lead, "AD-EMEA-02", "test")
    assert first == {"status": "done", "verified": True}
    assert second == {"status": "exists"}
    assert count(db, run_id) == 1 and count(db, run_id, "log") == rows
