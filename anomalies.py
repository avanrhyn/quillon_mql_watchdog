"""Rolling segment rates and the zero-rate detector.

A segment is one form, one notification channel or one owner region, written
"form:Newsletter sign-up", "channel:#mql-emea", "region:EMEA". Two metrics:

  delivery  share of MQLs created in the window whose alert was delivered
            (an MQL with no alert counts as not delivered)
  worked    share of MQLs whose deadline fell in the window that the weekly
            report counts as worked

Everything filters on `now`, the simulated clock.
"""

import checks
from db import config

# One row per MQL that exists at :now, with the three things a segment can be.
MQLS = """
    SELECT m.mql_id, m.lead_id, m.mql_timestamp, m.due_at, m.worked_reported,
           s.form_name AS form, n.channel AS channel, t.region AS region,
           coalesce(n.delivered, 0) AS delivered
    FROM mql_events m
    LEFT JOIN form_submissions s ON s.submission_id = m.trigger_submission_id
    LEFT JOIN notifications_log n ON n.mql_id = m.mql_id AND n.sent_at <= :now
    LEFT JOIN routing_log r ON r.mql_id = m.mql_id AND r.assigned_at <= :now
    LEFT JOIN team t ON t.user_id = r.assigned_to
    WHERE m.mql_timestamp <= :now
"""
KINDS = ("form", "channel", "region")
# metric -> (the date that places an MQL in a window, the column that counts as good)
METRICS = {"delivery": ("mql_timestamp", "delivered"), "worked": ("due_at", "worked_reported")}


def rate(db, segment, metric, start, end, now):
    """(MQLs, good ones) for one segment with the metric's date in (start, end]."""
    kind, value = segment.split(":", 1)
    date, good = METRICS[metric]
    assert kind in KINDS
    row = db.execute(
        f"SELECT count(*) AS n, coalesce(sum({good}), 0) AS good FROM ({MQLS})"
        f" WHERE {kind} = :value AND {date} > :start AND {date} <= :end AND {date} <= :now",
        {"now": now, "value": value, "start": start, "end": end}).fetchone()
    return row["n"], row["good"]


def streak_start(db, segment, metric, now):
    """When the current run of failures began: the first MQL created after the last good one."""
    kind, value = segment.split(":", 1)
    date, good = METRICS[metric]
    return db.execute(
        f"SELECT min(mql_timestamp) FROM ({MQLS}) WHERE {kind} = :value AND {date} <= :now"
        f" AND mql_timestamp > coalesce((SELECT max(mql_timestamp) FROM ({MQLS})"
        f"   WHERE {kind} = :value AND {date} <= :now AND {good} = 1), '')",
        {"now": now, "value": value}).fetchone()[0]


def affected(db, segment, metric, began, now):
    """The leads caught in a run of failures that began at `began`, oldest first."""
    kind, value = segment.split(":", 1)
    date, good = METRICS[metric]
    return [row["lead_id"] for row in db.execute(
        f"SELECT lead_id FROM ({MQLS}) WHERE {kind} = :value AND mql_timestamp >= :began"
        f" AND {date} <= :now AND {good} = 0 ORDER BY mql_timestamp",
        {"now": now, "value": value, "began": began})]


def detect(db, now):
    """Segments whose rate is zero over the trailing window and was above zero in the one before."""
    days = config["anomaly"]["window_days"]
    start, before = checks.plus(now, days=-days), checks.plus(now, days=-2 * days)
    candidates = []
    for metric, (date, good) in METRICS.items():
        for kind in KINDS:
            zero = db.execute(
                f"SELECT {kind} AS value, count(*) AS n FROM ({MQLS})"
                f" WHERE {kind} IS NOT NULL AND {date} > :start AND {date} <= :now"
                f" GROUP BY {kind} HAVING count(*) >= :min AND sum({good}) = 0 ORDER BY {kind}",
                {"now": now, "start": start, "min": config["anomaly"]["min_volume"]}).fetchall()
            for row in zero:
                segment = f"{kind}:{row['value']}"
                prior_n, prior_good = rate(db, segment, metric, before, start, now)
                if prior_good > 0:
                    candidates.append({
                        "segment": segment, "metric": metric,
                        "began": streak_start(db, segment, metric, now),
                        "window_start": start, "window_end": now, "mqls_in_window": row["n"],
                        "rate_in_window": 0.0, "mqls_in_prior_window": prior_n,
                        "rate_in_prior_window": round(prior_good / prior_n, 3),
                    })
    return candidates


def daily(db, segment, metric, start, end, now):
    """Daily counts and rates for a segment, for the investigator. Days with no MQLs are left out."""
    kind, value = segment.split(":", 1)
    if kind not in KINDS:
        return {"error": f"segment must start with one of {', '.join(k + ':' for k in KINDS)}"}
    params = {"now": now, "value": value, "start": start, "end": end + "T23:59:59Z" if len(end) == 10 else end}
    if metric == "mql_created" and kind == "form":
        # Share of form fills that became an MQL. Catches a form that stopped creating MQLs.
        rows = db.execute(
            "SELECT substr(s.timestamp, 1, 10) AS day, count(*) AS n,"
            " sum(EXISTS (SELECT 1 FROM mql_events m WHERE m.trigger_submission_id = s.submission_id"
            "             AND m.mql_timestamp <= :now)) AS good"
            " FROM form_submissions s WHERE s.form_name = :value AND s.timestamp >= :start"
            " AND s.timestamp <= :end AND s.timestamp <= :now GROUP BY day ORDER BY day", params).fetchall()
    elif metric in METRICS:
        date, good = METRICS[metric]
        rows = db.execute(
            f"SELECT substr({date}, 1, 10) AS day, count(*) AS n, sum({good}) AS good FROM ({MQLS})"
            f" WHERE {kind} = :value AND {date} >= :start AND {date} <= :end AND {date} <= :now"
            " GROUP BY day ORDER BY day", params).fetchall()
    else:
        return {"error": "metric must be delivery, worked, or mql_created (forms only)"}
    return {"segment": segment, "metric": metric,
            "days": [{"day": r["day"], "n": r["n"], "good": r["good"], "rate": round(r["good"] / r["n"], 2)}
                     for r in rows]}
