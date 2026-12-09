"""Simulated repairs. Nothing here leaves the app.

Every repair asks policy.allowed() first, writes one row to `actions`
(idempotent: a second call for the same lead does nothing), writes log rows,
then checks the condition it was meant to create and logs the verification.
When policy says 'approval', the repair writes an approval card instead.

A lead is the dict returned by lead_info(). `run` is the run id and `now` the
simulated time. Nothing here commits; the caller does.
"""

import json

import checks
import policy
from db import config, write_log


# ---- reading what a repair needs ----

def lead_info(db, lead_id, now):
    """What is known about a lead at `now`. Works for form fills and list imports."""
    mql = db.execute(
        "SELECT mql_id, contact_id, trigger_submission_id, mql_timestamp, is_hand_raiser, due_at,"
        " nudge_at, source FROM mql_events WHERE lead_id = ? AND mql_timestamp <= ?",
        (lead_id, now)).fetchone()
    sub = db.execute(
        "SELECT submission_id, contact_id, form_id, form_name, timestamp FROM form_submissions"
        " WHERE submission_id = ? AND timestamp <= ?", (lead_id, now)).fetchone()
    if not mql and not sub:
        return None
    contact_id = (mql or sub)["contact_id"]
    contact = db.execute("SELECT first_name, last_name, title, email, country FROM contacts"
                         " WHERE contact_id = ?", (contact_id,)).fetchone()
    account = checks.account_of(db, contact_id)
    form_name = sub["form_name"] if sub else None
    if mql:
        hand_raiser, due_at = bool(mql["is_hand_raiser"]), mql["due_at"]
    else:  # no MQL exists: work out the priority the form should have had
        hand_raiser = form_name in config["hand_raiser_forms"]
        hours = config["response_window"]["hand_raiser_hours"]
        due_at = checks.plus(sub["timestamp"], hours=hours) if hand_raiser else None
    return {
        "lead_id": lead_id, "mql_id": mql["mql_id"] if mql else None,
        "submission_id": sub["submission_id"] if sub else None, "contact_id": contact_id,
        "created_at": sub["timestamp"] if sub else mql["mql_timestamp"],
        "form_id": sub["form_id"] if sub else None, "form_name": form_name,
        "source": mql["source"] if mql else "form",
        "hand_raiser": hand_raiser, "due_at": due_at, "nudge_at": mql["nudge_at"] if mql else None,
        "contact": dict(contact), "account": dict(account) if account else None,
    }


def person(db, user_id):
    row = db.execute("SELECT name FROM team WHERE user_id = ?", (user_id,)).fetchone()
    return f"{user_id} ({row['name']})" if row else str(user_id)


def region_of(db, user_id):
    row = db.execute("SELECT region FROM team WHERE user_id = ?", (user_id,)).fetchone()
    return row["region"] if row else None


def active_ads(db, region, now):
    """Active ADs in a region, fewest open MQLs first, ties on user_id. Raw data only."""
    return db.execute(
        "SELECT t.user_id, t.name, t.region,"
        " (SELECT count(*) FROM routing_log r WHERE r.assigned_to = t.user_id AND r.assigned_at <= :now"
        "   AND NOT EXISTS (SELECT 1 FROM mql_status_history h WHERE h.mql_id = r.mql_id"
        "                   AND h.old_status = 'MQL' AND h.changed_at <= :now)) AS open_mqls"
        " FROM team t WHERE t.role = 'AD' AND t.region = :region"
        " AND (t.end_date IS NULL OR t.end_date > :day)"
        " ORDER BY open_mqls, t.user_id", {"now": now, "day": now[:10], "region": region}).fetchall()


# ---- small writers ----

def say(db, run, now, kind, title, lead=None, detail=None, simulated=0):
    detail = dict(detail or {})
    if lead and lead["hand_raiser"]:
        detail["urgent"] = True
    return write_log(db, run, now, kind, title, lead["lead_id"] if lead else None,
                     lead["mql_id"] if lead else None, detail, simulated)


def record(db, run, now, action, lead, args, decided_by):
    """Write the action once. Returns its id, or None when it already exists."""
    cursor = db.execute(
        "INSERT OR IGNORE INTO actions (run_id, sim_time, action, lead_id, mql_id, args_json, decided_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run, now, action, lead["lead_id"], lead["mql_id"], json.dumps(args, sort_keys=True), decided_by))
    return cursor.lastrowid if cursor.rowcount else None


def confirm(db, run, now, lead, action_id, ok, what):
    """Log the verification of a repair. A failed one is escalated, not retried."""
    db.execute("UPDATE actions SET verified = ? WHERE id = ?", (int(ok), action_id))
    say(db, run, now, "verify", ("Verified: " if ok else "Verification failed: ") + what,
        lead, {"verified": bool(ok), "action_id": action_id})
    if not ok:
        escalate_failed_repair(db, run, now, lead, what)
    return ok


def set_state(db, run, lead_id, state, simulated=1):
    db.execute("UPDATE leads SET state = ?, simulated = ? WHERE run_id = ? AND lead_id = ?",
               (state, simulated, run, lead_id))


def message_text(lead, reason, brief=None):
    """The alert a seller would get: the model's brief for hand-raisers, else a plain template."""
    contact, account = lead["contact"], lead["account"] or {}
    why = f"Why you are getting this directly: {reason}"
    if brief:
        return f"{brief}\n{why}"
    due = lead["due_at"] or f"{config['response_window']['default_business_days']} business days"
    return (
        f"New lead: {contact['first_name']} {contact['last_name']}, {contact['title'] or 'no title'}"
        f" at {account.get('account_name') or 'no matched account'} ({contact['country'] or 'country unknown'})\n"
        f"Form: {lead['form_name'] or 'list import'} on {lead['created_at'][:10]}."
        f" Fit tier {account.get('fit_tier') or 'not scored'}. Respond by {due}.\n{why}")


# ---- repairs ----

def send_direct_message(db, run, now, lead, to, reason, decided_by="rule", brief=None):
    args = {"to": to, "reason": reason, "text": message_text(lead, reason, brief),
            "brief_source": "model" if brief else "template"}
    policy.allowed("send_direct_message", args, decided_by)   # always auto
    action_id = record(db, run, now, "send_direct_message", lead, args, decided_by)
    if not action_id:
        return {"status": "exists"}
    say(db, run, now, "repair", f"Direct message to {person(db, to)}: {reason}", lead, args, simulated=1)
    active = checks.is_active(db, to, now)
    ok = confirm(db, run, now, lead, action_id, active,
                 f"{to} is active on {now[:10]}; alert marked delivered" if active
                 else f"{to} is not active on {now[:10]}")
    if ok:
        set_state(db, run, lead["lead_id"], "delivered")
    return {"status": "done", "verified": ok}


def reassign_owner(db, run, now, lead, new_owner, decided_by, source, why,
                   confidence=None, reasoning=None, group_key=None, brief=None):
    """Change the owner, then alert the new owner. An agent proposal usually needs approval."""
    account = lead["account"]
    territory = bool(account) and checks.territory_owner(db, account["account_id"], now) == new_owner
    args = {"user_id": new_owner, "source": source, "territory_record": territory,
            "confidence": confidence, "reasoning": reasoning}
    if policy.allowed("reassign_owner", args, decided_by) == "approval":
        return ask_about_owner(db, run, now, lead, new_owner, confidence, reasoning, group_key)
    action_id = record(db, run, now, "reassign_owner", lead, args, decided_by)
    if not action_id:
        return {"status": "exists"}
    routing = checks.routing_of(db, lead["mql_id"], now) if lead["mql_id"] else None
    old = routing["assigned_to"] if routing else "nobody"
    say(db, run, now, "repair", f"Owner changed from {old} to {person(db, new_owner)} ({source})",
        lead, args, simulated=1)
    active = checks.is_active(db, new_owner, now)
    ok = confirm(db, run, now, lead, action_id, active,
                 f"new owner {new_owner} is active on {now[:10]}" if active
                 else f"new owner {new_owner} is not active on {now[:10]}")
    if ok:
        send_direct_message(db, run, now, lead, new_owner, why, decided_by, brief)
    return {"status": "done", "verified": ok}


def hand_to_customer_success(db, run, now, lead, reason, brief=None):
    """An existing customer's lead goes to the account's CS owner, not to an AD."""
    account = lead["account"]
    cs_owner = account["cs_owner"]
    args = {"to": cs_owner, "account_id": account["account_id"],
            "text": message_text(lead, reason, brief)}
    policy.allowed("hand_to_customer_success", args, "rule")   # always auto
    action_id = record(db, run, now, "hand_to_customer_success", lead, args, "rule")
    if not action_id:
        return {"status": "exists"}
    say(db, run, now, "repair",
        f"Handed to customer success {person(db, cs_owner)}: {account['account_name']} is a customer",
        lead, args, simulated=1)
    active = bool(cs_owner) and checks.is_active(db, cs_owner, now)
    ok = confirm(db, run, now, lead, action_id, active,
                 f"CS owner {cs_owner} exists and is active" if active
                 else f"account {account['account_id']} has no active CS owner")
    if ok:
        set_state(db, run, lead["lead_id"], "rerouted")
    if lead["hand_raiser"] and account["account_owner"]:
        copy = {"to": account["account_owner"]}
        if record(db, run, now, "copy_account_owner", lead, copy, "rule"):
            say(db, run, now, "repair",
                f"Copied to account owner {person(db, account['account_owner'])}: hand-raiser on a customer account",
                lead, copy, simulated=1)
    return {"status": "done", "verified": ok}


def attach_to_open_followup(db, run, now, lead):
    """A repeat sign-up joins the contact's earlier open MQL instead of starting a new thread."""
    this = db.execute("SELECT mql_timestamp FROM mql_events WHERE mql_id = ?", (lead["mql_id"],)).fetchone()
    earlier = db.execute(
        "SELECT mql_id FROM mql_events WHERE contact_id = ? AND mql_timestamp < ?"
        " ORDER BY mql_timestamp DESC LIMIT 1", (lead["contact_id"], this["mql_timestamp"])).fetchone()
    closed = earlier and db.execute(
        "SELECT 1 FROM mql_status_history WHERE mql_id = ? AND new_status = 'Disqualified'"
        " AND changed_by IN ('ad', 'ae') AND changed_at <= ?", (earlier["mql_id"], now)).fetchone()
    args = {"earlier_mql": earlier["mql_id"] if earlier else None, "priority": "raised"}
    policy.allowed("attach_to_open_followup", args, "rule")   # always auto
    action_id = record(db, run, now, "attach_to_open_followup", lead, args, "rule")
    if not action_id:
        return {"status": "exists"}
    say(db, run, now, "repair",
        f"Repeat sign-up attached to open follow-up {args['earlier_mql']}; priority raised",
        lead, args, simulated=1)
    ok = confirm(db, run, now, lead, action_id, bool(earlier) and not closed,
                 f"earlier MQL {args['earlier_mql']} is still open" if earlier and not closed
                 else "no earlier open MQL for this contact")
    if ok:
        set_state(db, run, lead["lead_id"], "rerouted")
    return {"status": "done", "verified": ok}


def create_mql(db, run, now, lead, decided_by="rule", brief=None):
    """A qualifying form fill never became an MQL. Create it, then route it like any other."""
    args = {"form_name": lead["form_name"], "submission_id": lead["submission_id"]}
    if policy.allowed("create_mql", args, decided_by) == "approval":
        return ask_human(
            db, run, now, f"missing_mql:lead:{lead['lead_id']}", lead,
            question=f"A '{lead['form_name']}' form fill produced no MQL. Create one?",
            recommendation="Create the MQL", action={"action": "create_mql"},
            options=[{"label": "Leave it: no MQL", "action": {"action": "none"}}])
    action_id = record(db, run, now, "create_mql", lead, args, decided_by)
    if not action_id:
        return {"status": "exists"}
    say(db, run, now, "repair", f"MQL created for '{lead['form_name']}' form fill", lead, args, simulated=1)
    reason = "this form fill never became an MQL, so no alert was sent"
    account = lead["account"]
    owner = checks.territory_owner(db, account["account_id"], now) if account else None
    confirm(db, run, now, lead, action_id, True, "the MQL row would now exist")
    set_state(db, run, lead["lead_id"], "created")
    # The normal lane and owner checks, on the MQL that now exists.
    if account and account["customer_status"] == "Customer":
        return hand_to_customer_success(db, run, now, lead, reason, brief)
    if not account:
        return group_card(db, run, now, "no_account", f"no_account:{lead['form_id']}", lead)
    if owner and checks.is_active(db, owner, now):
        return send_direct_message(db, run, now, lead, owner, reason, decided_by, brief)
    return ask_human(
        db, run, now, f"missing_mql:owner:{lead['lead_id']}", lead,
        question=f"The new MQL for {account['account_name']} has no active territory owner. Who takes it?",
        recommendation="Leave with marketing ops", action={"action": "set_lane", "lane": "marketing_ops"},
        options=[{"label": "Send to nurture", "action": {"action": "set_lane", "lane": "nurture"}}])


LANES = {
    "nurture": ("Sent to nurture", "rerouted"),
    "marketing_ops": ("Left with marketing ops", "rerouted"),
    "ad": ("Left with the assigned AD", "delivered"),
}


def set_lane(db, run, now, lead, lane, decided_by):
    """A qualification decision. Only a human makes these."""
    args = {"lane": lane}
    if policy.allowed("set_lane", args, decided_by) == "approval":
        return ask_human(
            db, run, now, f"lane:{lead['lead_id']}", lead,
            question=f"Should this lead go to {lane}?", recommendation=LANES[lane][0],
            action={"action": "set_lane", "lane": lane},
            options=[{"label": "Leave with the assigned AD", "action": {"action": "set_lane", "lane": "ad"}}])
    if not record(db, run, now, "set_lane", lead, args, decided_by):
        return {"status": "exists"}
    title, state = LANES[lane]
    say(db, run, now, "repair", f"{title} (decided by {decided_by})", lead, args, simulated=1)
    set_state(db, run, lead["lead_id"], state)
    return {"status": "done", "verified": True}


def notify_marketing_ops(db, run, now, lead, reason):
    args = {"to": config["marketing_ops_contact"], "reason": reason}
    policy.allowed("notify_marketing_ops", args, "rule")   # always auto
    if record(db, run, now, "notify_marketing_ops", lead, args, "rule"):
        say(db, run, now, "repair", f"Marketing ops notified ({args['to']}): {reason}", lead, args, simulated=1)


def nudge(db, run, now, lead, owner):
    """Send-only reminder before the deadline. Nothing records an answer in the replay."""
    text = (f"No outcome is recorded yet for {lead['contact']['first_name']} {lead['contact']['last_name']}"
            f" ({lead['form_name'] or 'list import'}), due {lead['due_at']}."
            " One click: Contacted / Not a fit / Already in contact / Wrong owner.")
    args = {"to": owner, "text": text, "due_at": lead["due_at"]}
    policy.allowed("nudge", args, "rule")   # always auto
    if record(db, run, now, "nudge", lead, args, "rule"):
        say(db, run, now, "nudge", f"Nudge to {person(db, owner)}: no outcome yet, due {lead['due_at']}",
            lead, args, simulated=1)


def escalate_deadline(db, run, now, lead, owner):
    """The deadline passed with no outcome: tell the region's sales lead."""
    region = region_of(db, owner)
    contact = config["escalation_contacts"].get(region, config["marketing_ops_contact"])
    args = {"to": contact, "owner": owner, "due_at": lead["due_at"]}
    policy.allowed("escalate_deadline", args, "rule")   # always auto
    if record(db, run, now, "escalate_deadline", lead, args, "rule"):
        say(db, run, now, "escalation",
            f"Escalated to {contact}: no outcome from {person(db, owner)} by the deadline",
            lead, args, simulated=1)
        set_state(db, run, lead["lead_id"], "escalated", simulated=0)


def escalate_failed_repair(db, run, now, lead, what):
    args = {"to": config["marketing_ops_contact"], "what": what}
    policy.allowed("escalate_failed_repair", args, "rule")   # always auto
    if record(db, run, now, "escalate_failed_repair", lead, args, "rule"):
        say(db, run, now, "escalation", f"Escalated to {args['to']}: repair could not be verified ({what})",
            lead, args, simulated=1)


# ---- approvals ----

def decision_for(db, run, group_key):
    """A human decision made earlier in this run for this kind of case, or None."""
    row = db.execute("SELECT action_json FROM decisions WHERE run_id = ? AND group_key = ?",
                     (run, group_key)).fetchone()
    return json.loads(row["action_json"]) if row else None


def join_card(db, run, now, group_key, lead, text=None):
    """Follow what already exists for this key: a decision, or a pending card to join.

    Returns None when there is neither, so the caller knows to open a new card.
    `text` is (question, reasoning, recommendation) for cards whose wording counts leads.
    """
    decided = decision_for(db, run, group_key)
    if decided:
        return apply_action(db, run, now, lead, decided, "human")
    card = db.execute("SELECT * FROM approvals WHERE run_id = ? AND group_key = ?",
                      (run, group_key)).fetchone()
    if not card:
        return None
    lead_ids = json.loads(card["lead_ids_json"])
    if lead["lead_id"] not in lead_ids:
        question, reasoning, recommendation = text or (card["question"], card["reasoning"], card["recommendation"])
        changed = db.execute(
            "UPDATE approvals SET lead_ids_json = ?, question = ?, reasoning = ?, recommendation = ?,"
            " urgent = max(urgent, ?) WHERE id = ? AND status = 'pending'",
            (json.dumps(lead_ids + [lead["lead_id"]]), question, reasoning, recommendation,
             int(lead["hand_raiser"]), card["id"]))
        if not changed.rowcount:      # decided a moment ago, in the other thread
            return apply_action(db, run, now, lead, decision_for(db, run, group_key), "human")
    return {"status": "awaiting approval"}


def ask_human(db, run, now, group_key, lead, question, recommendation, action, options,
              confidence=None, reasoning=None, urgent=False, grouped=False):
    """Write an approval card, or add the lead to the pending card with the same key.

    If a human already decided this key, the decision is applied by rule instead.
    `lead` is None for a card that is not about particular leads (a failed investigation).
    """
    if lead:
        joined = join_card(db, run, now, group_key, lead, (question, reasoning, recommendation))
        if joined:
            return joined
    single = lead and not grouped        # a card about one lead carries that lead's id
    urgent = urgent or bool(lead and lead["hand_raiser"])
    cursor = db.execute(
        "INSERT OR IGNORE INTO approvals (run_id, sim_time, group_key, lead_id, lead_ids_json, question,"
        " options_json, recommendation, confidence, reasoning, action_json, urgent, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (run, now, group_key, lead["lead_id"] if single else None,
         json.dumps([lead["lead_id"]] if lead else []), question, json.dumps(options),
         recommendation, confidence, reasoning, json.dumps(action), int(urgent)))
    if cursor.rowcount:
        write_log(db, run, now, "approval_needed", question, lead["lead_id"] if single else None,
                  lead["mql_id"] if single else None,
                  {"approval_id": cursor.lastrowid, "group_key": group_key, "urgent": urgent})
    return {"status": "awaiting approval"}


def ask_about_owner(db, run, now, lead, new_owner, confidence, reasoning, group_key=None):
    """The card for an owner the agent proposed. Alternatives: the other active ADs in that region."""
    account = lead["account"]
    for_account = bool(group_key) and group_key.startswith("unowned_queue:account:")
    subject = (f"account {account['account_name']} ({account['account_id']}), which has no region,"
               if for_account else f"queue lead {lead['contact']['first_name']} {lead['contact']['last_name']}")
    others = [ad for ad in active_ads(db, region_of(db, new_owner), now) if ad["user_id"] != new_owner]
    options = [{"label": f"{ad['user_id']} ({ad['name']})",
                "action": {"action": "reassign_owner", "user_id": ad["user_id"]}} for ad in others]
    options.append({"label": "Leave with marketing ops", "action": {"action": "set_lane", "lane": "marketing_ops"}})
    return ask_human(
        db, run, now, group_key or f"unowned_queue:lead:{lead['lead_id']}", lead,
        question=f"Assign {subject} to {person(db, new_owner)}?",
        recommendation=person(db, new_owner), action={"action": "reassign_owner", "user_id": new_owner},
        options=options, confidence=confidence, reasoning=reasoning, grouped=for_account)


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def card_text(db, kind, lead_ids, lead):
    """Question, recommendation, action and overrule choices for a grouped card."""
    marks = ",".join("?" * len(lead_ids))
    n = len(lead_ids)
    if kind == "import":
        rows = db.execute(
            "SELECT c.account_id, a.fit_tier FROM mql_events m JOIN contacts c ON c.contact_id = m.contact_id"
            f" LEFT JOIN accounts a ON a.account_id = c.account_id WHERE m.lead_id IN ({marks})", lead_ids).fetchall()
        with_account = [r for r in rows if r["account_id"]]
        fit = [r for r in with_account if r["fit_tier"] in ("A", "B", "C")]
        tiers = ", ".join(f"{sum(1 for r in rows if r['fit_tier'] == t)} fit {t}" for t in "ABCD"
                          if any(r["fit_tier"] == t for r in rows))
        unscored = sum(1 for r in rows if not r["fit_tier"])
        return dict(
            question=f"{plural(n, 'MQL')} arrived from a list import with no alert to anyone. Route them?",
            reasoning=f"{len(with_account)} have an account, {n - len(with_account)} have none."
                      f" By fit tier: {tiers or 'none scored'}, {unscored} unscored."
                      " No individual alerts were sent.",
            recommendation=f"Route the {len(fit)} with an account and fit A to C to their account's AD;"
                           f" send the other {n - len(fit)} to nurture",
            action={"action": "route_import", "rule": "fit_abc"},
            options=[{"label": "Send all to nurture", "action": {"action": "route_import", "rule": "nurture_all"}},
                     {"label": "Route every MQL that has an account",
                      "action": {"action": "route_import", "rule": "all_with_account"}}])
    if kind == "insufficient":
        return dict(
            question=f"{plural(n, 'queue lead')} with no account, no country and no matching domain. Send to nurture?",
            reasoning="The resolver found nothing that points to a region for these leads, so it proposed no owner.",
            recommendation="Send to nurture", action={"action": "set_lane", "lane": "nurture"},
            options=[{"label": "Leave with marketing ops", "action": {"action": "set_lane", "lane": "marketing_ops"}}])
    emails = db.execute(
        "SELECT c.email FROM form_submissions s JOIN contacts c ON c.contact_id = s.contact_id"
        f" WHERE s.submission_id IN ({marks})", lead_ids).fetchall()
    personal = sum(1 for e in emails if e["email"].split("@")[-1] in config["personal_domains"])
    who = (f"{plural(n, 'sign-up')} from personal addresses with no account" if personal == n
           else f"{plural(n, 'sign-up')} with no account, {personal} of them from personal addresses")
    if kind == "no_account":
        return dict(
            question=f"'{lead['form_name']}': {who}; recommend nurture.",
            reasoning="These were routed to an AD by country alone. Nothing else is wrong with them.",
            recommendation="Send to nurture", action={"action": "set_lane", "lane": "nurture"},
            options=[{"label": "Leave with the AD", "action": {"action": "set_lane", "lane": "ad"}}])
    if kind == "suppressed":
        return dict(
            question=f"'{lead['form_name']}': {who} produced no MQL. Is this suppression intended?",
            reasoning="The form qualifies for an MQL, but these fills never became one. It looks like a"
                      " deliberate filter; no logged change explains it.",
            recommendation="Intended: record the suppression and stop flagging it",
            action={"action": "suppress"},
            options=[{"label": "Not intended: create the missing MQLs", "action": {"action": "create_mql"}}])
    raise ValueError(kind)


def group_card(db, run, now, kind, group_key, lead):
    """Add a lead to a grouped card (one card for many leads), rewriting its text for the new count."""
    card = db.execute("SELECT lead_ids_json FROM approvals WHERE run_id = ? AND group_key = ?",
                      (run, group_key)).fetchone()
    lead_ids = json.loads(card["lead_ids_json"]) if card else []
    if lead["lead_id"] not in lead_ids:
        lead_ids = lead_ids + [lead["lead_id"]]
    return ask_human(db, run, now, group_key, lead, grouped=True, **card_text(db, kind, lead_ids, lead))


def apply_action(db, run, now, lead, action, decided_by):
    """Carry out a decided action for one lead."""
    kind = action["action"]
    if kind == "reassign_owner":
        return reassign_owner(db, run, now, lead, action["user_id"], decided_by, "human decision",
                              why="a person approved you as the owner for this lead")
    if kind == "set_lane":
        return set_lane(db, run, now, lead, action["lane"], decided_by)
    if kind == "create_mql":
        return create_mql(db, run, now, lead, decided_by)
    if kind == "route_import":
        account = lead["account"]
        owner = checks.territory_owner(db, account["account_id"], now) if account else None
        wanted = action["rule"] == "all_with_account" or (
            action["rule"] == "fit_abc" and account and account["fit_tier"] in ("A", "B", "C"))
        if owner and wanted:
            return reassign_owner(db, run, now, lead, owner, decided_by, "human decision",
                                  why="this list-import MQL was never alerted to anyone")
        return set_lane(db, run, now, lead, "nurture", decided_by)
    return {"status": "done"}     # "suppress" and "none": nothing to do for the lead itself


def decide(db, approval_id, decision, choice=None, note=None):
    """A person approved or overruled a card. Works whether or not the run is still going."""
    card = db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    if not card:
        raise ValueError("No such approval")
    if card["status"] != "pending":
        raise ValueError("This approval has already been decided")
    if decision == "approve":
        action, label = json.loads(card["action_json"]), card["recommendation"]
    elif decision == "overrule":
        option = next((o for o in json.loads(card["options_json"]) if o["label"] == choice), None)
        if not option:
            raise ValueError("Pick one of the listed alternatives")
        action, label = option["action"], option["label"]
    else:
        raise ValueError("decision must be approve or overrule")

    run = card["run_id"]
    clock = db.execute("SELECT clock FROM runs WHERE id = ?", (run,)).fetchone()
    now = max(clock["clock"] or "", card["sim_time"])
    if action["action"] == "reassign_owner" and not checks.is_active(db, action["user_id"], now):
        raise ValueError(f"{person(db, action['user_id'])} is no longer on the team on {now[:10]}."
                         " Overrule and pick another owner.")
    status = "approved" if decision == "approve" else "overruled"
    db.execute("UPDATE approvals SET status = ?, decision = ?, decided_at = ?, note = ? WHERE id = ?",
               (status, label, now, note, approval_id))
    db.execute("INSERT OR REPLACE INTO decisions (run_id, approval_id, group_key, action_json, decided_at)"
               " VALUES (?, ?, ?, ?, ?)", (run, approval_id, card["group_key"], json.dumps(action), now))
    lead_ids = json.loads(card["lead_ids_json"])
    write_log(db, run, now, "approval_decided",
              f"{status.capitalize()} by human: {label}" + (f" ({note})" if note else ""),
              card["lead_id"], None,
              {"approval_id": approval_id, "decision": decision, "leads": len(lead_ids), "note": note})
    for lead_id in lead_ids:
        apply_action(db, run, now, lead_info(db, lead_id, now), action, "human")
    db.commit()
    return len(lead_ids)
