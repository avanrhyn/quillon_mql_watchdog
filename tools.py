"""What the agent can see and do.

  specs_for(job)             the tool definitions sent to the model
  run(name, input, db, now)  run one tool the model asked for
  ACTIONS                    the tools that end a job

Read tools see only the raw historical tables, as they stood at `now` (which
comes from the run, never from the model). Action tools write nothing: they
check the model's input and hand it back as a proposal, which replay.py passes
to the repair functions and so through policy.allowed().
"""

import anomalies
import checks
import repairs

ACTIONS = {"reassign_owner", "request_approval", "insufficient_evidence", "open_incident"}


# ---- read tools ----

def get_lead(db, now, lead_id):
    row = db.execute("SELECT lead_id FROM mql_events WHERE mql_id = ? AND mql_timestamp <= ?",
                     (lead_id, now)).fetchone()
    lead = repairs.lead_info(db, row["lead_id"] if row else lead_id, now)
    if not lead:
        return {"error": f"No lead {lead_id} at this time"}
    account = lead["account"]
    if account:
        account["ad_owner"] = checks.territory_owner(db, account["account_id"], now)
        account["account_owner_region"] = repairs.region_of(db, account["account_owner"])
    out = {"lead_id": lead["lead_id"], "mql_id": lead["mql_id"], "contact": lead["contact"],
           "account": account, "hand_raiser": lead["hand_raiser"], "due_at": lead["due_at"],
           "form": {"form_id": lead["form_id"], "form_name": lead["form_name"],
                    "submitted_at": lead["created_at"]} if lead["form_name"] else None}
    if lead["mql_id"]:
        routing = checks.routing_of(db, lead["mql_id"], now)
        out["routing"] = dict(routing) if routing else None
        out["alerts"] = [dict(r) for r in db.execute(
            "SELECT channel, recipient, sent_at, delivered, error FROM notifications_log"
            " WHERE mql_id = ? AND sent_at <= ? ORDER BY sent_at", (lead["mql_id"], now))]
        out["status_history"] = [dict(r) for r in db.execute(
            "SELECT changed_at, old_status, new_status, changed_by, note FROM mql_status_history"
            " WHERE mql_id = ? AND changed_at <= ? ORDER BY changed_at", (lead["mql_id"], now))]
        out["seller_activity"] = [dict(r) for r in db.execute(
            "SELECT timestamp, type, user_id FROM ad_activity WHERE contact_id = ? AND timestamp <= ?"
            " ORDER BY timestamp", (lead["contact_id"], now))]
    return out


def search_accounts(db, now, query):
    like = f"%{query.strip().lower()}%"
    rows = db.execute(
        "SELECT account_id, account_name, domain, region, country, customer_status, account_owner, cs_owner"
        " FROM accounts WHERE lower(account_name) LIKE ? OR lower(domain) LIKE ?"
        " ORDER BY account_id LIMIT 5", (like, like)).fetchall()
    return {"accounts": [dict(r, ad_owner=checks.territory_owner(db, r["account_id"], now),
                              account_owner_region=repairs.region_of(db, r["account_owner"]))
                         for r in rows]}


def get_territory(db, now, account_id=None, country=None):
    if account_id:
        row = db.execute("SELECT account_id, region, country FROM accounts WHERE account_id = ?",
                         (account_id,)).fetchone()
        if not row:
            return {"error": f"No account {account_id}"}
        owner = checks.territory_owner(db, account_id, now)
        return dict(row, ad_owner=owner, territory_record=bool(owner))
    if country:
        row = db.execute("SELECT region FROM country_region WHERE country = ?", (country,)).fetchone()
        return {"country": country, "region": row["region"] if row else None,
                "territory_record": False,
                "note": "Region comes from where accounts in this country sit. Territories are per account."}
    return {"error": "Give account_id or country"}


def get_team(db, now, region, role="AD"):
    if role == "AD":
        return {"people": [dict(r) for r in repairs.active_ads(db, region, now)]}
    rows = db.execute(
        "SELECT user_id, name, region FROM team WHERE role = ? AND (region = ? OR region IS NULL)"
        " AND (end_date IS NULL OR end_date > ?) ORDER BY user_id", (role, region, now[:10])).fetchall()
    return {"people": [dict(r) for r in rows]}


def get_changelog(db, now, start, end):
    rows = db.execute(
        "SELECT date, owner, change FROM marketing_ops_changelog"
        " WHERE date >= ? AND date <= ? AND date <= ? ORDER BY date", (start[:10], end[:10], now[:10])).fetchall()
    return {"entries": [dict(r) for r in rows],
            "note": "Kept informally by marketing ops. May be incomplete."}


def get_segment_rates(db, now, segment, metric, start, end):
    return anomalies.daily(db, segment, metric, start, end, now)


# ---- action tools: check the input and return it as a proposal ----

def reassign_owner(db, now, mql_id, user_id, confidence, reasoning):
    proposal = {"action": "reassign_owner", "mql_id": mql_id, "user_id": user_id,
                "confidence": confidence, "reasoning": reasoning}
    person = db.execute("SELECT role FROM team WHERE user_id = ?", (user_id,)).fetchone()
    if not person or person["role"] != "AD" or not checks.is_active(db, user_id, now):
        proposal["error"] = f"{user_id} is not an active account director"
    return proposal


def request_approval(db, now, lead_id, question, options, recommendation, confidence, reasoning):
    return {"action": "request_approval", "lead_id": lead_id, "question": question, "options": options,
            "recommendation": recommendation, "confidence": confidence, "reasoning": reasoning}


def insufficient_evidence(db, now, lead_id, reasoning):
    return {"action": "insufficient_evidence", "lead_id": lead_id, "reasoning": reasoning}


def open_incident(db, now, segment, title, suspected_cause, matched_changelog, confidence, recommended_fix):
    proposal = {"action": "open_incident", "segment": segment, "title": title,
                "suspected_cause": suspected_cause, "matched_changelog": None,
                "confidence": confidence, "recommended_fix": recommended_fix}
    if matched_changelog:
        # Keep the match only if it names a real entry; store it in one fixed form.
        for entry in db.execute("SELECT date, owner, change FROM marketing_ops_changelog"
                                " WHERE date <= ? ORDER BY date", (now[:10],)):
            if entry["date"] in matched_changelog or entry["change"].lower() in matched_changelog.lower():
                proposal["matched_changelog"] = f"{entry['date']} {entry['owner']}: {entry['change']}"
        if not proposal["matched_changelog"]:
            proposal["note"] = "The model cited a changelog entry that does not exist; it was dropped."
    return proposal


# ---- definitions sent to the model ----

def spec(name, description, required, **properties):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": properties,
                             "required": required, "additionalProperties": False}}


TEXT = {"type": "string"}
CONFIDENCE = {"type": "number", "minimum": 0, "maximum": 1}

SPECS = {s["name"]: s for s in [
    spec("get_lead", "Everything known about one lead right now: contact, account (with the account"
         " owner's region), form, MQL, routing, alerts, status history and seller activity.",
         ["lead_id"], lead_id=dict(TEXT, description="A submission id (S...) or an MQL id (M...).")),
    spec("search_accounts", "Find accounts by company name or email domain. Up to 5 matches.",
         ["query"], query=TEXT),
    spec("get_territory", "The account director who owns an account today, or the region a country"
         " falls in. Give account_id or country.", [], account_id=TEXT, country=TEXT),
    spec("get_team", "Active people in a region, with their open MQL counts. Fewest open MQLs first.",
         ["region"], region=dict(TEXT, enum=["NA", "EMEA", "APAC", "LATAM"]),
         role=dict(TEXT, enum=["AD", "AE", "CSM"])),
    spec("get_changelog", "Marketing ops changelog entries between two dates (YYYY-MM-DD).",
         ["start", "end"], start=TEXT, end=TEXT),
    spec("get_segment_rates", "Daily counts and rates for one segment between two dates (YYYY-MM-DD)."
         " Segments: 'form:<form name>', 'channel:<channel>', 'region:<region>'. Metrics: 'delivery'"
         " (alerts delivered), 'worked' (worked within the response window), and for forms"
         " 'mql_created' (form fills that became an MQL).",
         ["segment", "metric", "start", "end"], segment=TEXT,
         metric=dict(TEXT, enum=["delivery", "worked", "mql_created"]), start=TEXT, end=TEXT),
    spec("reassign_owner", "Propose an account director as the owner. Ends the job.",
         ["mql_id", "user_id", "confidence", "reasoning"],
         mql_id=TEXT, user_id=TEXT, confidence=CONFIDENCE, reasoning=TEXT),
    spec("request_approval", "Ask a human to decide, naming the likely owner. Ends the job.",
         ["lead_id", "question", "options", "recommendation", "confidence", "reasoning"],
         lead_id=TEXT, question=TEXT,
         options=dict(type="array", items=TEXT, description="User ids of the possible owners."),
         recommendation=dict(TEXT, description="The user id you would choose."),
         confidence=CONFIDENCE, reasoning=TEXT),
    spec("insufficient_evidence", "Say that nothing points to a region for this lead. Ends the job.",
         ["lead_id", "reasoning"], lead_id=TEXT, reasoning=TEXT),
    spec("open_incident", "Report the likely cause of the pattern and the fix. Ends the job.",
         ["segment", "title", "suspected_cause", "matched_changelog", "confidence", "recommended_fix"],
         segment=TEXT, title=TEXT, suspected_cause=TEXT,
         matched_changelog={"type": ["string", "null"],
                            "description": "The date and text of the matching changelog entry, or null."},
         confidence=CONFIDENCE, recommended_fix=TEXT),
]}

READ = ["get_lead", "search_accounts", "get_territory", "get_team", "get_changelog", "get_segment_rates"]
JOBS = {
    "resolver": READ + ["reassign_owner", "request_approval", "insufficient_evidence"],
    "investigator": READ + ["open_incident"],
}
FUNCTIONS = {
    "get_lead": get_lead, "search_accounts": search_accounts, "get_territory": get_territory,
    "get_team": get_team, "get_changelog": get_changelog, "get_segment_rates": get_segment_rates,
    "reassign_owner": reassign_owner, "request_approval": request_approval,
    "insufficient_evidence": insufficient_evidence, "open_incident": open_incident,
}


def specs_for(job):
    return [SPECS[name] for name in JOBS[job]]


def run(name, input, db, now):
    """Run one tool. A bad call returns an error for the model to read; it never raises."""
    if name not in FUNCTIONS:
        return {"error": f"Unknown tool {name}"}
    try:
        return FUNCTIONS[name](db, now, **input)
    except TypeError as error:
        return {"error": f"Bad arguments for {name}: {error}"}
