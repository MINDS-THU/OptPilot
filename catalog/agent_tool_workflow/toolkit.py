"""Read-only tools for a synthetic usage ledger."""

from collections import Counter
import csv
from pathlib import Path
import sqlite3


ALIASES = {
    "blue-team": "blue",
    "blue": "blue",
    "green-team": "green",
    "green": "green",
    "amber-team": "amber",
    "amber": "amber",
}


def rows(path=None):
    if path is None:
        path = Path(__file__).with_name("usage.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        return [(row["account"], row["day"], int(row["units"])) for row in csv.DictReader(stream)]


class Tools:
    def __init__(self, usage):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            "CREATE TABLE accounts (alias TEXT PRIMARY KEY, account TEXT NOT NULL);"
            "CREATE TABLE usage (account TEXT NOT NULL, day TEXT NOT NULL, units INTEGER NOT NULL);"
            "CREATE INDEX usage_account_day ON usage(account, day);"
        )
        self.db.executemany("INSERT INTO accounts VALUES (?, ?)", ALIASES.items())
        self.db.executemany("INSERT INTO usage VALUES (?, ?, ?)", usage)
        self.db.execute("PRAGMA query_only = ON")
        self.executions = Counter()

    def close(self):
        self.db.close()

    def resolve(self, alias):
        self.executions["resolve"] += 1
        row = self.db.execute("SELECT account FROM accounts WHERE alias = ?", (alias,)).fetchone()
        return row[0] if row else None

    def aggregate(self, account, start, end):
        self.executions["aggregate"] += 1
        count, total = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(units), 0) FROM usage WHERE account = ? AND day >= ? AND day < ?",
            (account, start, end),
        ).fetchone()
        return {"account": account, "rows": count, "units": total}

    def combined(self, alias, start, end):
        self.executions["combined"] += 1
        row = self.db.execute(
            """SELECT a.account, COUNT(u.units), COALESCE(SUM(u.units), 0)
               FROM accounts a LEFT JOIN usage u ON u.account = a.account AND u.day >= ? AND u.day < ?
               WHERE a.alias = ? GROUP BY a.account""",
            (start, end, alias),
        ).fetchone()
        return {"account": row[0], "rows": row[1], "units": row[2]} if row else None
