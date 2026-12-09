"""The team's weekly report must reproduce exactly from the raw tables."""

WEEKLY = """
    SELECT week_start, count(*) AS created, sum(worked_reported) AS worked
    FROM mql_events GROUP BY week_start ORDER BY week_start
"""


def test_every_week_matches_the_report(db):
    ours = {row["week_start"]: (row["created"], row["worked"]) for row in db.execute(WEEKLY)}
    theirs = {row["week_start"]: (row["mqls_created"], row["mqls_worked"])
              for row in db.execute("SELECT * FROM weekly_report")}
    assert len(theirs) == 27
    assert ours == theirs


def test_totals(db):
    row = db.execute("SELECT count(*), sum(worked_reported) FROM mql_events").fetchone()
    assert tuple(row) == (1107, 347)


def test_quarters(db):
    quarter = ("SELECT count(*), sum(worked_reported) FROM mql_events"
               " WHERE mql_timestamp >= ? AND mql_timestamp < ?")
    assert tuple(db.execute(quarter, ("2026-04-01", "2026-07-01")).fetchone()) == (640, 230)
    assert tuple(db.execute(quarter, ("2026-07-01", "2026-10-01")).fetchone()) == (467, 117)


def test_spot_check_week(db):
    row = db.execute("SELECT count(*), sum(worked_reported) FROM mql_events"
                     " WHERE week_start = '2026-05-18'").fetchone()
    assert tuple(row) == (124, 19)


def test_region_na_is_not_missing(db):
    assert db.execute("SELECT count(*) FROM accounts WHERE region = 'NA'").fetchone()[0] > 0
