"""Each check returns the count the spec expects over the full two quarters."""

from collections import Counter

import pytest

import checks
from db import config

GRACE = config["grace"]["alert_minutes"]


@pytest.fixture(scope="module")
def found(db):
    """Run every check on every lead, each at the moment the replay would run it."""
    per_mql, missing = {}, []
    for mql in db.execute("SELECT lead_id, trigger_submission_id AS submission_id, mql_id,"
                          " contact_id, mql_timestamp FROM mql_events").fetchall():
        now = checks.plus(mql["mql_timestamp"], minutes=GRACE)
        per_mql[mql["mql_id"]] = checks.run_all(db, dict(mql), now)
    for sub in db.execute("SELECT submission_id, contact_id, timestamp FROM form_submissions").fetchall():
        lead = dict(lead_id=sub["submission_id"], submission_id=sub["submission_id"],
                    mql_id=None, contact_id=sub["contact_id"])
        finding = checks.missing_mql(db, lead, checks.plus(sub["timestamp"], minutes=GRACE))
        if finding:
            missing.append(finding)
    return per_mql, missing


def test_counts_per_check(found):
    per_mql, missing = found
    counts = Counter(f.check for findings in per_mql.values() for f in findings)
    assert counts == {
        "no_alert": 77, "alert_failed": 61, "unowned_queue": 102, "owner_inactive": 28,
        "owner_mismatch": 28, "existing_customer": 71, "repeat_mql": 27, "no_account": 139,
    }
    assert len(missing) == 80


def test_first_seen(found):
    per_mql, missing = found
    first = {}
    for findings in per_mql.values():
        for f in findings:
            first[f.check] = min(first.get(f.check, "9"), f.evidence.get("sent_at") or f.at)
    assert first["alert_failed"] == "2026-08-18T08:32:40Z"
    assert first["owner_inactive"].startswith("2026-09-01")
    assert first["repeat_mql"].startswith("2026-07-22")
    assert min(f.evidence["timestamp"] for f in missing).startswith("2026-07-13")


def test_inactive_and_mismatch_are_the_same_rows(found):
    per_mql, _ = found
    inactive = {m for m, fs in per_mql.items() if any(f.check == "owner_inactive" for f in fs)}
    mismatch = {m for m, fs in per_mql.items() if any(f.check == "owner_mismatch" for f in fs)}
    assert inactive == mismatch


def test_primary_finding_table(db, found):
    per_mql, _ = found
    rows = {r["mql_id"]: r for r in db.execute(
        "SELECT m.mql_id, m.worked_reported, m.mql_timestamp, m.trigger_form_id FROM mql_events m")}
    table = Counter()
    worked = Counter()
    for mql_id, findings in per_mql.items():
        key = checks.primary(findings) or "none"
        row = rows[mql_id]
        if key == "none" and row["trigger_form_id"] == "frm_newsletter" and row["mql_timestamp"] >= "2026-07-01":
            key = "newsletter_from_july"
        table[key] += 1
        worked[key] += row["worked_reported"]
    assert table == {
        "no_alert": 77, "alert_failed": 61, "owner_inactive": 28, "unowned_queue": 80,
        "existing_customer": 71, "no_account": 41, "repeat_mql": 27,
        "newsletter_from_july": 59, "none": 663,
    }
    # Every MQL with a finding went unworked; all 347 worked MQLs had none.
    assert +worked == {"none": 347}


def test_reference_figures(found):
    per_mql, _ = found
    primary = Counter(checks.primary(fs) for fs in per_mql.values())
    assert sum(primary[c] for c in ["no_alert", "alert_failed", "owner_inactive", "unowned_queue"]) == 246
    assert sum(primary[c] for c in ["existing_customer", "no_account", "repeat_mql"]) == 139


def test_departed_owners_have_an_active_replacement(db, found):
    per_mql, _ = found
    for findings in per_mql.values():
        for f in findings:
            if f.check == "owner_mismatch":
                new_owner = f.evidence["territory_owner"]
                change = db.execute("SELECT new_ad FROM territory_changes WHERE account_id = ?",
                                    (f.evidence["account_id"],)).fetchone()
                assert change["new_ad"] == new_owner
                assert checks.is_active(db, new_owner, f.at)


def test_existing_customers_have_a_cs_owner(found):
    per_mql, _ = found
    customers = [f for fs in per_mql.values() for f in fs if f.check == "existing_customer"]
    assert len(customers) == 71 and all(f.evidence["cs_owner"] for f in customers)


def test_missing_mql_by_form(found):
    _, missing = found
    assert Counter(f.evidence["form_id"] for f in missing) == {
        "frm_demo_v2": 28, "frm_contact_v2": 20, "frm_newsletter": 20, "frm_gated_buyers_guide": 12}


def test_hand_raisers(db):
    assert db.execute("SELECT sum(is_hand_raiser) FROM mql_events").fetchone()[0] == 112


def test_status_changes_by_who(db):
    by_tool = db.execute("SELECT count(*) FROM mql_status_history WHERE new_status = 'Converted'"
                         " AND changed_by NOT IN ('ad', 'ae')").fetchone()[0]
    no_note = db.execute("SELECT count(*) FROM mql_status_history WHERE new_status = 'Disqualified'"
                         " AND changed_by IN ('ad', 'ae') AND note IS NULL").fetchone()[0]
    assert (by_tool, no_note) == (14, 19)
