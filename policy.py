"""Bounded autonomy: which actions run automatically and which need a human.

Every repair calls allowed() before it writes. The agent cannot bypass this:
its proposals reach the world only through the repair functions.
"""

from db import config

# Messages, handoffs and follow-ups that never change who owns a lead or whether it is a lead.
ALWAYS_AUTO = {
    "send_direct_message", "attach_to_open_followup", "hand_to_customer_success",
    "copy_account_owner", "notify_marketing_ops", "nudge", "escalate_deadline",
    "escalate_failed_repair",
}


def allowed(action, args, decided_by):
    """Return 'auto' or 'approval'.

    args may carry: territory_record (the new owner comes from a territory record),
    confidence (the agent's), form_name (for create_mql).
    """
    if decided_by == "human":           # a person decided, now or earlier in this run
        return "auto"
    if action in ALWAYS_AUTO:
        return "auto"
    if action == "reassign_owner":
        if decided_by == "rule" and args.get("territory_record"):
            return "auto"
        if (decided_by == "agent" and args.get("territory_record")
                and (args.get("confidence") or 0) >= config["auto_confidence"]):
            return "auto"
        return "approval"
    if action == "create_mql":
        return "auto" if args.get("form_name") in config["auto_create_forms"] else "approval"
    # Qualification decisions (set_lane), configuration changes, and anything unknown.
    return "approval"
