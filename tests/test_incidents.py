"""Incidents: one per fault, in a full run and in a run that starts mid-failure."""

import json

import replay
import stub_agent


def run(db, start, end):
    run_id = replay.new_run(db, start, end, live=False)
    replay.run_period(run_id, start, end, speed="fast", agent=stub_agent, db=db)
    return run_id


def incidents(db, run_id):
    return {(row["segment"], row["metric"]): row for row in db.execute(
        "SELECT * FROM incidents WHERE run_id = ?", (run_id,))}


def test_full_run(db):
    run_id = run(db, "2026-04-01", "2026-09-30")
    found = incidents(db, run_id)
    # One incident per finding type, alert failures by channel, and the newsletter collapse.
    assert {key for key, row in found.items() if row["parent_incident_id"] is None} == {
        ("no_account", "findings"), ("existing_customer", "findings"), ("repeat_mql", "findings"),
        ("unowned_queue", "findings"), ("no_alert", "findings"), ("owner_inactive", "findings"),
        ("missing_mql", "findings"), ("channel:#mql-emea", "delivery"),
        ("form:Newsletter sign-up", "worked")}
    assert found[("missing_mql", "findings")]["opened_at"].startswith("2026-08-06")
    assert set(json.loads(found[("missing_mql", "findings")]["evidence_json"])["shared"]["form_id"]) == {
        "frm_demo_v2", "frm_contact_v2"}
    assert found[("channel:#mql-emea", "delivery")]["affected_leads"] == 61
    # Lane-type incidents use the fixed recommendation and no investigator.
    assert found[("repeat_mql", "findings")]["confidence"] is None
    jobs = [json.loads(row[0])["job"] for row in db.execute(
        "SELECT detail_json FROM log WHERE run_id = ? AND kind = 'model_call'", (run_id,))]
    assert jobs.count("resolver") == 52 and jobs.count("investigator") == 6
    assert db.execute("SELECT count(*) FROM approvals WHERE run_id = ?", (run_id,)).fetchone()[0] == 25
    assert db.execute("SELECT count(*) FROM actions WHERE run_id = ? AND action = 'reassign_owner'"
                      " AND decided_by = 'rule' AND verified = 1", (run_id,)).fetchone()[0] == 28
    assert db.execute("SELECT count(*) FROM actions WHERE run_id = ? AND action = 'notify_marketing_ops'",
                      (run_id,)).fetchone()[0] == 3


def test_run_that_starts_mid_failure_links_the_same_fault(db):
    """September starts with the EMEA channel already broken. It is still one fault, not four."""
    run_id = run(db, "2026-09-01", "2026-09-30")
    emea = [row for (segment, _), row in incidents(db, run_id).items() if "emea" in segment.lower()]
    assert len(emea) > 1
    assert sum(1 for row in emea if row["parent_incident_id"] is None) == 1
