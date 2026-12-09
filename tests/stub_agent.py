"""A stand-in for agent.py that never calls the model.

It follows the resolver's rules by hand, so the replay, the tests and the UI
can be exercised without a key or a network. Same three functions as agent.py.
"""

import tools


def resolve(db, finding, now, live, log):
    lead = tools.get_lead(db, now, finding["lead_id"])
    log("resolver", "stub", "cached", "get_lead", {"lead_id": finding["lead_id"]}, lead)
    account, country = lead["account"], lead["contact"]["country"]
    if account and account.get("account_owner_region"):
        region, confidence, why = account["account_owner_region"], 0.9, (
            f"Account {account['account_id']} has no region; its account owner is in "
            f"{account['account_owner_region']}.")
    elif country and tools.get_territory(db, now, country=country)["region"]:
        region = tools.get_territory(db, now, country=country)["region"]
        confidence, why = 0.5, f"No account; the contact's country ({country}) is in {region}."
    else:
        return tools.run("insufficient_evidence", {
            "lead_id": finding["lead_id"],
            "reasoning": "No account, no country and no matching domain."}, db, now)
    team = tools.get_team(db, now, region)
    log("resolver", "stub", "cached", "get_team", {"region": region}, team)
    return tools.run("reassign_owner", {"mql_id": lead["mql_id"], "user_id": team["people"][0]["user_id"],
                                        "confidence": confidence, "reasoning": why}, db, now)


def investigate(db, candidate, now, live, log):
    return tools.run("open_incident", {
        "segment": candidate["segment"], "title": f"Stub investigation of {candidate['segment']}",
        "suspected_cause": "Cause unknown (stub agent).", "matched_changelog": None,
        "confidence": 0.3, "recommended_fix": "Ask marketing ops what changed."}, db, now)


def write_brief(db, lead, live):
    contact = lead["contact"]
    return f"{contact['first_name']} {contact['last_name']}, {contact['title']}.\nAsked for a conversation.\nHello."
