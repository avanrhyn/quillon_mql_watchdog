"""FastAPI routes. One process serves the API and the single-page UI.

    uvicorn app:app --port 8000
"""

import json
import os
import secrets
from calendar import monthrange
from contextlib import closing

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from db import RAW_TABLES, config, connect, create_tables, load_env

load_env()          # before anything reads the API key or the password

import outcomes      # noqa: E402
import repairs       # noqa: E402
import replay        # noqa: E402
import tools         # noqa: E402

basic = HTTPBasic(auto_error=False)


def check_password(credentials: HTTPBasicCredentials | None = Depends(basic)):
    """One shared password, any username. Off when APP_PASSWORD is not set."""
    password = os.environ.get("APP_PASSWORD")
    if password and not (credentials and secrets.compare_digest(credentials.password, password)):
        raise HTTPException(401, "Password required", {"WWW-Authenticate": "Basic"})


app = FastAPI(title="Handoff Watchdog", dependencies=[Depends(check_password)])

with closing(connect()) as _db:
    create_tables(_db)
    # A run cannot survive a restart: mark any left over as stopped.
    _db.execute("UPDATE runs SET status = 'stopped' WHERE status = 'running'")
    _db.commit()


def parsed(row, *json_columns):
    """A row as a dict, with its JSON columns decoded and the _json suffix dropped."""
    out = dict(row)
    for column in json_columns:
        out[column.removesuffix("_json")] = json.loads(out.pop(column) or "null")
    return out


def run_json(db, run):
    if not run:
        return None
    p = (run["id"],)
    counts = {
        "leads_seen": run["leads_seen"],
        "checks_failed": db.execute("SELECT count(*) FROM log WHERE run_id = ? AND kind = 'check_failed'", p).fetchone()[0],
        "repaired": db.execute("SELECT count(DISTINCT lead_id) FROM actions WHERE run_id = ?"
                               " AND decided_by = 'rule' AND verified = 1", p).fetchone()[0],
        "awaiting_approval": db.execute("SELECT count(*) FROM approvals WHERE run_id = ?"
                                        " AND status = 'pending'", p).fetchone()[0],
        "incidents_open": db.execute("SELECT count(*) FROM incidents WHERE run_id = ?"
                                     " AND parent_incident_id IS NULL", p).fetchone()[0],
    }
    return dict(run, counts=counts)


def get_run(db, run_id):
    run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if not run:
        raise HTTPException(404, "No such run")
    return run


@app.get("/")
def page():
    return FileResponse("static/index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/periods")
def periods():
    """Months and quarters in the data, plus the scenario presets."""
    with closing(connect()) as db:
        first, last = replay.data_range(db)
    months, quarters = [], {}
    year, month = int(first[:4]), int(first[5:7])
    while (year, month) <= (int(last[:4]), int(last[5:7])):
        start = f"{year}-{month:02}-01"
        end = f"{year}-{month:02}-{monthrange(year, month)[1]}"
        months.append({"name": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                "Nov", "Dec"][month - 1], "period_start": start, "period_end": end})
        quarter = quarters.setdefault(f"Q{(month + 2) // 3}", {"name": f"Q{(month + 2) // 3}", "period_start": start})
        quarter["period_end"] = end
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    full = {"name": "Full", "period_start": first, "period_end": last}
    return {"quarters": [full] + list(quarters.values()), "months": months, "presets": config["presets"]}


@app.post("/api/runs")
def start_run(period_start: str = Body(), period_end: str = Body(), live: bool = Body(False),
              speed: str = Body("normal")):
    if period_end < period_start:
        raise HTTPException(400, "The period ends before it starts")
    with closing(connect()) as db:
        return {"run_id": replay.start(db, period_start, period_end, live, speed)}


@app.get("/api/runs/latest")
def latest_run():
    with closing(connect()) as db:
        return run_json(db, db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone())


@app.post("/api/runs/{run_id}/stop")
def stop_run(run_id: int):
    replay.stop_current()
    with closing(connect()) as db:
        return {"status": get_run(db, run_id)["status"]}


@app.get("/api/runs/{run_id}")
def run_status(run_id: int):
    with closing(connect()) as db:
        return run_json(db, get_run(db, run_id))


@app.get("/api/runs/{run_id}/log")
def run_log(run_id: int, after: int = 0, limit: int = 200):
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM log WHERE run_id = ? AND id > ? ORDER BY id LIMIT ?",
                          (run_id, after, min(limit, 1000))).fetchall()
        return {"rows": [parsed(row, "detail_json") for row in rows]}


@app.get("/api/runs/{run_id}/approvals")
def run_approvals(run_id: int, status: str | None = None):
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM approvals WHERE run_id = ? AND (? IS NULL OR status = ?) ORDER BY id",
                          (run_id, status, status)).fetchall()
        return {"approvals": [approval_json(row) for row in rows]}


def approval_json(row):
    out = parsed(row, "lead_ids_json", "options_json")
    out.pop("action_json")
    return out


@app.post("/api/approvals/{approval_id}")
def decide(approval_id: int, decision: str = Body(), choice: str | None = Body(None),
           note: str | None = Body(None)):
    """Apply a person's decision. Works after the run has finished too."""
    with closing(connect()) as db:
        try:
            applied = repairs.decide(db, approval_id, decision, choice, note)
        except ValueError as error:
            db.rollback()
            raise HTTPException(400, str(error))
        row = db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return {"approval": approval_json(row), "applied": applied}


@app.get("/api/runs/{run_id}/incidents")
def run_incidents(run_id: int):
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM incidents WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        return {"incidents": [parsed(row, "evidence_json") for row in rows]}


@app.get("/api/runs/{run_id}/outcomes")
def run_outcomes(run_id: int):
    with closing(connect()) as db:
        get_run(db, run_id)
        return outcomes.outcomes(db, run_id)


@app.get("/api/leads/{lead_id}")
def lead_detail(lead_id: str, run_id: int, brief: int = 0):
    """Everything known about one lead in a run, with what the watchdog did and a brief."""
    with closing(connect()) as db:
        now = get_run(db, run_id)["clock"]
        lead = repairs.lead_info(db, lead_id, now)
        if not lead:
            raise HTTPException(404, "No such lead at this point in the run")
        state = db.execute("SELECT state, simulated, findings_json FROM leads WHERE run_id = ? AND lead_id = ?",
                           (run_id, lead_id)).fetchone()
        actions = db.execute("SELECT sim_time, action, decided_by, verified, args_json FROM actions"
                             " WHERE run_id = ? AND lead_id = ? ORDER BY id", (run_id, lead_id)).fetchall()
        contact = lead["contact"]
        out = {
            "lead_id": lead_id, "mql_id": lead["mql_id"],
            "contact": {"name": f"{contact['first_name']} {contact['last_name']}", "title": contact["title"],
                        "email": contact["email"], "country": contact["country"]},
            "account": lead["account"],
            "form": {"form_name": lead["form_name"], "timestamp": lead["created_at"]} if lead["form_name"] else None,
            "mql": {"mql_timestamp": lead["created_at"], "priority": "P1" if lead["hand_raiser"] else "P2",
                    "due_at": lead["due_at"]} if lead["mql_id"] else None,
            "state": state["state"] if state else None, "simulated": state["simulated"] if state else 0,
            "findings": json.loads(state["findings_json"] or "[]") if state else [],
            "actions": [action_json(row) for row in actions],
            "brief": repairs.message_text(lead, "shown here only; nothing was sent"), "brief_source": "template",
        }
        for row in actions:              # the message that was sent, if one was
            args = json.loads(row["args_json"])
            if "text" in args:
                out["brief"], out["brief_source"] = args["text"], args.get("brief_source", "template")
        if brief:                        # on demand: ask the model, through the cache
            try:
                import agent
                out["brief"] = agent.write_brief(db, tools.get_lead(db, now, lead_id), False)
                out["brief_source"] = "model"
            except Exception as error:
                out["brief_error"] = f"{type(error).__name__}: {error}"[:200]
        return out


def action_json(row):
    args = json.loads(row["args_json"])
    parts = [f"{name.replace('_', ' ')}: {args[name]}" for name in ("to", "user_id", "lane", "earlier_mql", "reason", "source")
             if args.get(name)]
    return {"sim_time": row["sim_time"], "action": row["action"], "decided_by": row["decided_by"],
            "verified": row["verified"], "summary": "; ".join(parts)}


@app.get("/api/report-check")
def report_check():
    with closing(connect()) as db:
        weeks = outcomes.report_check(db)
        return {"all_match": all(week["match"] for week in weeks), "weeks": weeks}


@app.get("/api/health")
def health():
    with closing(connect()) as db:
        try:
            tables = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in RAW_TABLES}
        except Exception as error:
            return {"ok": False, "tables": {}, "cache_size": 0, "last_run": None,
                    "last_error": f"Data not loaded. Run: python load.py data/  ({error})"}
        run = db.execute("SELECT id, status, error FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return {
            "ok": not (run and run["status"] == "failed"), "tables": tables,
            "cache_size": db.execute("SELECT count(*) FROM model_calls").fetchone()[0],
            "last_run": {"id": run["id"], "status": run["status"]} if run else None,
            "last_error": run["error"] if run else None,
        }
