"""Deterministic checks. One short function per rule; each returns a Finding or None.

No check calls a model. Every query filters on `now`, the simulated clock, so a
check can never see something that had not happened yet. A lead is a dict with
lead_id, submission_id, mql_id and contact_id (mql_id is None until an MQL exists).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from db import config

TIME = "%Y-%m-%dT%H:%M:%SZ"
QUEUE = "SYS-QUEUE"


@dataclass
class Finding:
    check: str          # e.g. "alert_failed"
    lead_id: str        # submission_id, or mql_id for list imports
    mql_id: str | None
    at: str             # simulated time, ISO UTC
    evidence: dict      # the rows that triggered it


# ---- small helpers shared with repairs.py and tools.py ----

def plus(time, **delta):
    """Add a timedelta to an ISO timestamp."""
    return (datetime.strptime(time, TIME) + timedelta(**delta)).strftime(TIME)


def qualifies(form_name, forms=None):
    """Is this a form whose submissions should become MQLs? 'Gated:*' matches a prefix."""
    for pattern in forms or config["qualifying_forms"]:
        if form_name == pattern or (pattern.endswith("*") and form_name.startswith(pattern[:-1])):
            return True
    return False


def is_active(db, user_id, now):
    """Is this person on the team on the day of `now`? Uses end_date, never the active flag."""
    return db.execute(
        "SELECT 1 FROM team WHERE user_id = ? AND (end_date IS NULL OR end_date > ?)",
        (user_id, now[:10])).fetchone() is not None


def territory_owner(db, account_id, now):
    """The AD who owns the account on the day of `now`, or None."""
    row = db.execute(
        "SELECT ad_owner FROM territory WHERE account_id = ? AND valid_from <= ?"
        " AND (valid_to IS NULL OR valid_to > ?)", (account_id, now[:10], now[:10])).fetchone()
    return row["ad_owner"] if row else None


def account_of(db, contact_id):
    return db.execute(
        "SELECT a.account_id, a.account_name, a.region, a.country, a.fit_tier, a.customer_status,"
        " a.account_owner, a.cs_owner FROM contacts c JOIN accounts a ON a.account_id = c.account_id"
        " WHERE c.contact_id = ?", (contact_id,)).fetchone()


def routing_of(db, mql_id, now):
    return db.execute(
        "SELECT assigned_to, assigned_at, reason FROM routing_log"
        " WHERE mql_id = ? AND assigned_at <= ?", (mql_id, now)).fetchone()


def finding(check, lead, now, **evidence):
    return Finding(check, lead["lead_id"], lead["mql_id"], now, evidence)


# ---- the checks ----

def missing_mql(db, lead, now):
    """A qualifying form was submitted and no MQL references it after the grace period."""
    sub = db.execute(
        "SELECT submission_id, form_id, form_name, timestamp FROM form_submissions"
        " WHERE submission_id = ? AND timestamp <= ?", (lead["submission_id"], now)).fetchone()
    if not sub or not qualifies(sub["form_name"]):
        return None
    mql = db.execute(
        "SELECT 1 FROM mql_events WHERE trigger_submission_id = ? AND mql_timestamp <= ?",
        (sub["submission_id"], now)).fetchone()
    if not mql:
        return finding("missing_mql", lead, now, **dict(sub))


def no_alert(db, lead, now):
    """The MQL has no row in notifications_log after the grace period."""
    alert = db.execute(
        "SELECT 1 FROM notifications_log WHERE mql_id = ? AND sent_at <= ?",
        (lead["mql_id"], now)).fetchone()
    if not alert:
        source = db.execute("SELECT source, mql_timestamp FROM mql_events WHERE mql_id = ?",
                            (lead["mql_id"],)).fetchone()
        return finding("no_alert", lead, now, **dict(source))


def alert_failed(db, lead, now):
    """The MQL's alert was sent and not delivered."""
    alert = db.execute(
        "SELECT channel, recipient, sent_at, error FROM notifications_log"
        " WHERE mql_id = ? AND sent_at <= ? AND delivered = 0", (lead["mql_id"], now)).fetchone()
    if alert:
        return finding("alert_failed", lead, now, **dict(alert))


def unowned_queue(db, lead, now):
    """Routing gave the MQL to the queue, not to a person."""
    routing = routing_of(db, lead["mql_id"], now)
    if routing and routing["assigned_to"] == QUEUE:
        account = account_of(db, lead["contact_id"])
        return finding("unowned_queue", lead, now, reason=routing["reason"],
                       account_id=account["account_id"] if account else None)


def owner_inactive(db, lead, now):
    """The assigned owner's end date is on or before today."""
    routing = routing_of(db, lead["mql_id"], now)
    if not routing:
        return None
    gone = db.execute("SELECT end_date FROM team WHERE user_id = ? AND end_date <= ?",
                      (routing["assigned_to"], now[:10])).fetchone()
    if gone:
        return finding("owner_inactive", lead, now, owner=routing["assigned_to"],
                       end_date=gone["end_date"])


def owner_mismatch(db, lead, now):
    """Routed from the territory table, but to someone who does not own the account today."""
    routing = routing_of(db, lead["mql_id"], now)
    account = account_of(db, lead["contact_id"])
    if not routing or not account or routing["reason"] != "territory_table":
        return None
    owner = territory_owner(db, account["account_id"], now)
    if owner and owner != routing["assigned_to"]:
        return finding("owner_mismatch", lead, now, assigned_to=routing["assigned_to"],
                       territory_owner=owner, account_id=account["account_id"])


def existing_customer(db, lead, now):
    """The contact's account is already a customer."""
    account = account_of(db, lead["contact_id"])
    if account and account["customer_status"] == "Customer":
        return finding("existing_customer", lead, now, account_id=account["account_id"],
                       cs_owner=account["cs_owner"])


def repeat_mql(db, lead, now):
    """This is not the contact's first MQL."""
    row = db.execute("SELECT nth_for_contact FROM mql_events WHERE mql_id = ? AND mql_timestamp <= ?",
                     (lead["mql_id"], now)).fetchone()
    if row and row["nth_for_contact"] > 1:
        return finding("repeat_mql", lead, now, nth_for_contact=row["nth_for_contact"])


def no_account(db, lead, now):
    """The contact is not matched to an account."""
    row = db.execute("SELECT email FROM contacts WHERE contact_id = ? AND account_id IS NULL",
                     (lead["contact_id"],)).fetchone()
    if row:
        return finding("no_account", lead, now, email_domain=row["email"].split("@")[-1])


# Checks that run once an MQL exists and its alert has arrived or the grace period has passed.
MQL_CHECKS = [no_alert, alert_failed, owner_inactive, owner_mismatch, unowned_queue,
              existing_customer, no_account, repeat_mql]

# For reporting, a lead's primary finding is the first of these it has.
PRIMARY_ORDER = ["no_alert", "alert_failed", "owner_inactive", "unowned_queue",
                 "existing_customer", "no_account", "repeat_mql"]

DELIVERY = {"no_alert", "alert_failed", "owner_inactive", "owner_mismatch", "unowned_queue", "missing_mql"}


def run_all(db, lead, now):
    """Every finding for a lead that has an MQL."""
    return [found for found in (check(db, lead, now) for check in MQL_CHECKS) if found]


def primary(findings):
    names = {found.check for found in findings}
    for check in PRIMARY_ORDER:
        if check in names:
            return check
    return "missing_mql" if "missing_mql" in names else None
