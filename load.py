"""Load the CSVs into watchdog.db.

    python load.py data/              build the raw tables, add the derived columns
    python load.py --export-cache     write the model-call cache to cache.json

The CSVs stay the source of truth. Raw tables are rebuilt on every load; the
watchdog's own tables (runs, log, model_calls, ...) are kept.
"""

import glob
import json
import os
import sys

import pandas as pd
from pandas.tseries.offsets import BDay

import db as dbm

TABLES = dbm.RAW_TABLES
INDEXES = {
    "accounts": ["account_id"], "contacts": ["contact_id"],
    "form_submissions": ["submission_id", "timestamp"],
    "mql_events": ["mql_id", "contact_id", "trigger_submission_id", "lead_id", "mql_timestamp"],
    "mql_status_history": ["mql_id"], "routing_log": ["mql_id", "assigned_to"],
    "notifications_log": ["mql_id"], "ad_activity": ["contact_id"],
    "territory_changes": ["account_id"], "team": ["user_id"], "territory": ["account_id"],
}
TIME = "%Y-%m-%dT%H:%M:%SZ"


def read_csv(folder, table):
    """Find <table>.csv, with or without a prefix such as 2d1d6207-accounts.csv."""
    matches = [p for p in glob.glob(os.path.join(folder, "*.csv"))
               if os.path.basename(p) == table + ".csv" or os.path.basename(p).endswith("-" + table + ".csv")]
    if len(matches) != 1:
        raise SystemExit(f"Expected one CSV for {table} in {folder}, found {len(matches)}")
    # The region NA (North America) must not be read as missing.
    return pd.read_csv(matches[0], dtype=str, keep_default_na=False, na_values=[""])


def add_derived_columns(mqls, history, config):
    """The derived columns on mql_events described in the spec."""
    created = pd.to_datetime(mqls["mql_timestamp"], format=TIME)
    hand_raiser = mqls["priority"] == "P1"
    window, nudge = config["response_window"], config["nudge_lead"]

    due = created + BDay(window["default_business_days"])
    due[hand_raiser] = created[hand_raiser] + pd.Timedelta(hours=window["hand_raiser_hours"])
    nudge_at = due - BDay(nudge["default_business_days"])
    nudge_at[hand_raiser] = due[hand_raiser] - pd.Timedelta(hours=nudge["hand_raiser_hours"])

    mqls["lead_id"] = mqls["trigger_submission_id"].fillna(mqls["mql_id"])
    mqls["is_hand_raiser"] = hand_raiser.astype(int)
    mqls["due_at"] = due.dt.strftime(TIME)
    mqls["nudge_at"] = nudge_at.dt.strftime(TIME)
    mqls["week_start"] = (created - pd.to_timedelta(created.dt.day_of_week, unit="D")).dt.strftime("%Y-%m-%d")
    mqls["nth_for_contact"] = created.groupby(mqls["contact_id"]).rank(method="first").astype(int)

    # Worked, as the weekly report counts it: the status moved off "MQL"
    # within the response window, done by anyone.
    first_move = (history[history["old_status"] == "MQL"]
                  .sort_values("changed_at").groupby("mql_id")["changed_at"].first())
    moved_at = mqls["mql_id"].map(first_move)
    mqls["worked_reported"] = (moved_at.notna() & (moved_at <= mqls["due_at"])).astype(int)
    return mqls


def territory_history(accounts, changes):
    """Who owned each account, and from when to when.

    accounts.ad_owner holds today's owner. Before a territory change took
    effect the owner was old_ad; on or after it, new_ad.
    """
    rows = []
    changed = changes.set_index("account_id")
    for account in accounts.itertuples():
        if account.account_id in changed.index:
            change = changed.loc[account.account_id]
            rows.append((account.account_id, change.old_ad, "0000-00-00", change.effective_date))
            rows.append((account.account_id, change.new_ad, change.effective_date, None))
        elif pd.notna(account.ad_owner):
            rows.append((account.account_id, account.ad_owner, "0000-00-00", None))
    return pd.DataFrame(rows, columns=["account_id", "ad_owner", "valid_from", "valid_to"])


def load(folder, path=None):
    config = dbm.config
    frames = {table: read_csv(folder, table) for table in TABLES}

    subs = frames["form_submissions"]
    subs.loc[~subs["product_interest"].isin(["Sentinel", "Beacon"]), "product_interest"] = None
    frames["notifications_log"]["delivered"] = (frames["notifications_log"]["delivered"] == "true").astype(int)
    frames["team"]["active"] = (frames["team"]["active"] == "true").astype(int)
    for table, column in [("campaigns", "spend_usd"), ("opportunities", "amount"),
                          ("weekly_report", "mqls_created"), ("weekly_report", "mqls_worked"),
                          ("weekly_report", "worked_pct")]:
        frames[table][column] = pd.to_numeric(frames[table][column])
    frames["mql_events"] = add_derived_columns(
        frames["mql_events"], frames["mql_status_history"], config)

    # Country to region, from the accounts themselves. Nothing hardcoded.
    accounts = frames["accounts"].dropna(subset=["country", "region"])
    frames["country_region"] = (accounts.groupby("country")["region"]
                                .agg(lambda regions: regions.mode()[0]).reset_index())

    frames["territory"] = territory_history(frames["accounts"], frames["territory_changes"])

    db = dbm.connect(path)
    for table, frame in frames.items():
        frame.to_sql(table, db, if_exists="replace", index=False)
        for column in INDEXES.get(table, []):
            db.execute(f"CREATE INDEX IF NOT EXISTS {table}_{column} ON {table} ({column})")
    dbm.create_tables(db)
    import_cache(db)
    db.commit()
    return db


def import_cache(db, path="cache.json"):
    if not os.path.exists(path):
        return 0
    rows = json.load(open(path))
    for row in rows:
        db.execute(
            "INSERT OR IGNORE INTO model_calls (cache_key, job, model, request_json,"
            " response_json, created_at, input_tokens, output_tokens)"
            " VALUES (:cache_key, :job, :model, :request_json, :response_json,"
            " :created_at, :input_tokens, :output_tokens)", row)
    return len(rows)


def export_cache(path="cache.json"):
    db = dbm.connect()
    rows = [dict(row) for row in db.execute("SELECT * FROM model_calls ORDER BY cache_key")]
    json.dump(rows, open(path, "w"), indent=1)
    print(f"Wrote {len(rows)} model calls to {path}")


if __name__ == "__main__":
    if "--export-cache" in sys.argv:
        export_cache()
    else:
        folder = sys.argv[1] if len(sys.argv) > 1 else "data/"
        db = load(folder)
        for table in TABLES:
            print(f"{table:26}{db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]:>6}")
        print(f"{'model_calls (cache)':26}{db.execute('SELECT count(*) FROM model_calls').fetchone()[0]:>6}")
