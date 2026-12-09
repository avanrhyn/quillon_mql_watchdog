"""The numbers for the Outcomes tab, for one run.

Figures cover the MQLs created in the run's period up to its clock. What later
happened to those MQLs (status changes, seller activity) is read from the whole
data set, as the weekly report does.

Wording rules: say "would have reached an active owner", never "recovered" or
"worked"; show the reported worked rate and verified engagement side by side;
no dollar figures. The replay cannot show what a seller would have done.
"""

import json
from datetime import date

from db import config

DELIVERY = ("no_alert", "alert_failed", "owner_inactive", "unowned_queue")
LANE = ("existing_customer", "no_account", "repeat_mql")
REPAIRS = ("send_direct_message", "reassign_owner", "hand_to_customer_success", "copy_account_owner",
           "attach_to_open_followup", "create_mql", "set_lane", "notify_marketing_ops")
MQLS_IN_RUN = "FROM mql_events m WHERE m.mql_timestamp >= :start AND m.mql_timestamp <= :clock"


def number(n):
    return f"{n or 0:,}"


def share(part, whole):
    return f"{part / whole:.0%}" if whole else "n/a"


def figure(label, value, note=None):
    return {"label": label, "value": value if isinstance(value, str) else number(value), "note": note}


def one(db, sql, params):
    return db.execute(sql, params).fetchone()[0] or 0


def outcomes(db, run_id):
    run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    p = {"run": run_id, "start": run["period_start"] + "T00:00:00Z",
         "clock": min(run["clock"], run["period_end"] + "T23:59:59Z")}
    weeks = report_check(db)
    return {
        "groups": [reported(db, p), found(db, p), did(db, p),
                   {"title": "Speed of detection", "figures": []}, agent_health(db, p)],
        "detection": detection(db, p),
        "states": [dict(row) for row in db.execute(
            "SELECT state, count(*) AS count, sum(simulated) AS simulated FROM leads"
            " WHERE run_id = :run AND created_at >= :start GROUP BY state ORDER BY count DESC", p)],
        "report_matches": all(week["match"] for week in weeks),
    }


def reported(db, p):
    created = one(db, f"SELECT count(*) {MQLS_IN_RUN}", p)
    worked = one(db, f"SELECT sum(m.worked_reported) {MQLS_IN_RUN}", p)
    engaged = one(db, f"SELECT count(*) {MQLS_IN_RUN} AND EXISTS (SELECT 1 FROM ad_activity a"
                      " WHERE a.contact_id = m.contact_id AND a.timestamp >= m.mql_timestamp"
                      " AND a.timestamp <= m.due_at)", p)
    return {"title": "The reported view", "figures": [
        figure("MQLs created", created),
        figure("MQLs worked, as the weekly report counts them", worked,
               "status moved off MQL within the response window, by anyone"),
        figure("Reported worked rate", share(worked, created)),
        figure("Verified engagement rate", share(engaged, created),
               f"{number(engaged)} MQLs with seller activity logged inside the response window"),
    ]}


def found(db, p):
    by_check = db.execute(
        "SELECT json_extract(f.value, '$.check') AS name, count(*) AS n FROM leads l, json_each(l.findings_json) f"
        " WHERE l.run_id = :run AND l.created_at >= :start GROUP BY name ORDER BY n DESC", p).fetchall()
    primary = dict(db.execute("SELECT primary_finding, count(*) FROM leads WHERE run_id = :run"
                              " AND created_at >= :start AND primary_finding IS NOT NULL GROUP BY 1", p).fetchall())
    auto_forms = db.execute(
        "SELECT s.form_name FROM leads l JOIN form_submissions s ON s.submission_id = l.lead_id"
        " WHERE l.run_id = :run AND l.created_at >= :start AND l.primary_finding = 'missing_mql'", p).fetchall()
    claimed = (f"FROM mql_status_history h JOIN mql_events m ON m.mql_id = h.mql_id"
               " WHERE h.new_status IN ('Accepted', 'Working') AND h.changed_by IN ('ad', 'ae')"
               " AND m.mql_timestamp >= :start AND m.mql_timestamp <= :clock")
    claimed_all = one(db, f"SELECT count(*) {claimed}", p)
    claimed_idle = one(db, f"SELECT count(*) {claimed} AND NOT EXISTS (SELECT 1 FROM ad_activity a"
                           " WHERE a.contact_id = m.contact_id AND a.timestamp >= m.mql_timestamp)", p)
    disqualified = ("FROM mql_status_history h JOIN mql_events m ON m.mql_id = h.mql_id"
                    " WHERE h.new_status = 'Disqualified' AND h.changed_by IN ('ad', 'ae')"
                    " AND m.mql_timestamp >= :start AND m.mql_timestamp <= :clock")
    by_tool = one(db, "SELECT count(*) FROM mql_status_history h JOIN mql_events m ON m.mql_id = h.mql_id"
                      " WHERE h.old_status = 'MQL' AND h.changed_by NOT IN ('ad', 'ae')"
                      " AND m.mql_timestamp >= :start AND m.mql_timestamp <= :clock", p)
    requests = sum(1 for r in auto_forms if r["form_name"] in config["auto_create_forms"])
    figures = [figure(f"Finding: {row['name']}", row["n"]) for row in by_check]
    figures += [
        figure("Missing: leads that reached no one", sum(primary.get(c, 0) for c in DELIVERY),
               "no alert, failed alert, inactive owner or unowned queue"),
        figure("Misrouted, excluding newsletter", sum(primary.get(c, 0) for c in LANE),
               "reached an AD but belonged elsewhere: customer, no account, repeat"),
        figure("Demo, contact and partner requests that never became MQLs", requests),
        figure("Other sign-ups with no MQL", primary.get("missing_mql", 0) - requests,
               "personal addresses with no account; looks like a deliberate filter"),
        figure("Marked Accepted or Working with no logged activity", f"{claimed_idle} of {claimed_all}"),
        figure("Disqualified, no reason recorded",
               f"{one(db, f'SELECT count(*) {disqualified} AND h.note IS NULL', p)}"
               f" of {one(db, f'SELECT count(*) {disqualified}', p)}"),
        figure("Status moved by a tool, not by a person", by_tool, "never counted as an outcome"),
    ]
    # A segment whose worked rate collapsed with no delivery fault behind it.
    for incident in db.execute(
            "SELECT segment, evidence_json FROM incidents WHERE run_id = :run AND source = 'anomaly'"
            " AND metric = 'worked' AND parent_incident_id IS NULL", p).fetchall():
        kind, value = incident["segment"].split(":", 1)
        began = json.loads(incident["evidence_json"])["began"]
        if kind == "form":
            clean = one(db, "SELECT count(*) FROM leads l JOIN form_submissions s ON s.submission_id = l.lead_id"
                            " WHERE l.run_id = :run AND s.form_name = :form AND l.created_at >= :began"
                            " AND l.mql_id IS NOT NULL AND l.primary_finding IS NULL",
                        dict(p, form=value, began=max(began, p["start"])))
            figures.append(figure(f"'{value}' MQLs since the last one anyone worked ({began[:10]})", clean,
                                  "none worked since; counted here when nothing else is wrong with them"))
    return {"title": "What the watchdog found", "figures": figures}


def did(db, p):
    actions = db.execute(
        "SELECT action, count(*) AS n, sum(verified) AS verified FROM actions WHERE run_id = :run"
        f" AND decided_by <> 'human' AND action IN {REPAIRS} GROUP BY action ORDER BY n DESC", p).fetchall()
    reached = one(db, "SELECT count(DISTINCT lead_id) FROM actions WHERE run_id = :run"
                      " AND action = 'send_direct_message' AND verified = 1", p)
    approvals = dict(db.execute("SELECT status, count(*) FROM approvals WHERE run_id = :run GROUP BY 1", p).fetchall())
    counts = dict(db.execute("SELECT action, count(*) FROM actions WHERE run_id = :run GROUP BY 1", p).fetchall())
    incidents = db.execute("SELECT count(*) AS n, count(parent_incident_id) AS linked FROM incidents"
                           " WHERE run_id = :run", p).fetchone()
    waiting = one(db, "SELECT count(*) FROM leads WHERE run_id = :run AND created_at >= :start"
                      f" AND state = 'created' AND primary_finding IN {DELIVERY}", p)
    figures = [figure("Leads that would have reached an active owner", reached,
                      f"plus {number(waiting)} missing leads awaiting a human decision")]
    figures += [figure(f"Automatic repair: {row['action']}", row["n"],
                       f"{row['verified']} verified" if row["verified"] is not None else None) for row in actions]
    figures += [
        figure("Approvals requested", sum(approvals.values()),
               f"{approvals.get('approved', 0)} approved, {approvals.get('overruled', 0)} overruled,"
               f" {approvals.get('pending', 0)} pending"),
        figure("Applied after a human decision",
               one(db, "SELECT count(*) FROM actions WHERE run_id = :run AND decided_by = 'human'", p)),
        figure("Nudges sent", counts.get("nudge", 0), "send-only; the replay records no answers"),
        figure("Escalations sent", counts.get("escalate_deadline", 0) + counts.get("escalate_failed_repair", 0)),
        figure("Incidents opened", incidents["n"] - incidents["linked"],
               f"plus {incidents['linked']} linked to an open incident as the same fault"),
    ]
    return {"title": "What the watchdog did", "figures": figures}


def detection(db, p):
    """For each investigated incident: when the failure began, when it was flagged, how long it ran."""
    rows = []
    for incident in db.execute(
            "SELECT title, opened_at, evidence_json FROM incidents WHERE run_id = :run"
            " AND parent_incident_id IS NULL AND confidence IS NOT NULL ORDER BY opened_at", p).fetchall():
        evidence = json.loads(incident["evidence_json"])
        began, latest = evidence["began"][:10], evidence.get("latest", incident["opened_at"])[:10]
        rows.append({"incident": incident["title"], "began": began, "flagged": incident["opened_at"][:10],
                     "days_unfixed": (date.fromisoformat(latest) - date.fromisoformat(began)).days})
    return rows


def agent_health(db, p):
    jobs = [json.loads(row["detail_json"]) for row in db.execute(
        "SELECT detail_json FROM log WHERE run_id = :run AND kind = 'model_call'", p)]
    by_job = {name: sum(1 for j in jobs if j["job"] == name) for name in ("resolver", "investigator", "writer")}
    tokens = db.execute("SELECT count(*), sum(input_tokens), sum(output_tokens) FROM model_calls").fetchone()
    proposals = dict(db.execute(
        "SELECT status, count(*) FROM approvals WHERE run_id = :run AND confidence IS NOT NULL GROUP BY 1", p).fetchall())
    decided = proposals.get("approved", 0) + proposals.get("overruled", 0)
    return {"title": "Agent health", "figures": [
        figure("Model jobs", len(jobs), ", ".join(f"{n} {name}" for name, n in by_job.items())),
        figure("Answered from the cache", sum(1 for j in jobs if j["source"] == "cached")),
        figure("Called live", sum(1 for j in jobs if j["source"] == "live")),
        figure("Failed or skipped, sent to a person", sum(1 for j in jobs if "error" in j)),
        figure("Tokens used by this run's jobs",
               f"{number(sum(j.get('input_tokens', 0) for j in jobs))} in,"
               f" {number(sum(j.get('output_tokens', 0) for j in jobs))} out",
               "a cached job shows the tokens its original call used"),
        figure("Requests stored in the cache", tokens[0],
               f"{number(tokens[1])} input and {number(tokens[2])} output tokens, all runs"),
        figure("Agent proposals a human overruled",
               f"{proposals.get('overruled', 0)} of {decided} decided" if decided else "none decided yet"),
    ]}


def report_check(db):
    """The weekly report recomputed from the raw tables, next to weekly_report.csv."""
    rows = db.execute(
        "SELECT w.week_start, w.mqls_created AS report_created, w.mqls_worked AS report_worked,"
        " count(m.mql_id) AS created, coalesce(sum(m.worked_reported), 0) AS worked"
        " FROM weekly_report w LEFT JOIN mql_events m ON m.week_start = w.week_start"
        " GROUP BY w.week_start ORDER BY w.week_start").fetchall()
    return [dict(row, match=(row["created"], row["worked"]) == (row["report_created"], row["report_worked"]))
            for row in rows]
