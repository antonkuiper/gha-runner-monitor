#!/usr/bin/env python3
"""Actions minutes history: a 6-hourly collector into SQLite, and the numbers
the dashboard's /minutes page shows.

  python3 minutes_db.py collect      # one collection pass (the systemd timer runs this)
  python3 minutes_db.py show         # print this month's forecast from the database

Sources, combined per day:
  - billed minutes: GitHub's billing usage API for the organization (per day,
    per repository, per SKU), read with your gh login;
  - home-runner minutes: the home-runner monitor's own measurement
    (http://127.0.0.1:8787/api/stats, its daily table), since GitHub does not
    bill self-hosted minutes and so its billing API has none.

Environment: ORG (default amfeltlabs), MINUTES_DB (default ./minutes.db next to
this file), BUDGET_MINUTES (included minutes a month, default 50000),
MONITOR_URL (default http://127.0.0.1:8787/api/stats).
"""
import calendar
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ORG = os.environ.get("ORG", "amfeltlabs").strip() or "amfeltlabs"
DB_PATH = os.environ.get("MINUTES_DB", os.path.join(HERE, "minutes.db"))
QUOTA = int(os.environ.get("BUDGET_MINUTES", "50000"))
MONITOR_URL = os.environ.get("MONITOR_URL", "http://127.0.0.1:8787/api/stats")
LINUX_RATE_DEFAULT = 0.006    # USD per Linux 2-core minute, used until GitHub reports a price

GOALS = [("Okay: run-out after day 28", 28), ("Good: run-out after day 31", 31),
         ("Good with a 10% buffer: day 34", 34)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  ts INTEGER PRIMARY KEY,            -- unix seconds of the collection
  month TEXT NOT NULL,               -- YYYY-MM
  billed_minutes REAL NOT NULL,      -- billed Actions minutes this month so far (all SKUs)
  linux_minutes REAL, macos_minutes REAL, other_minutes REAL,
  gross_usd REAL, net_usd REAL,      -- this month's Actions minutes, before and after the included quota
  home_minutes REAL,                 -- home-runner minutes this month so far (NULL if the monitor was down)
  quota INTEGER NOT NULL,
  per_day_last7 REAL, runout_last7 REAL, per_day_month REAL, runout_month REAL
);
CREATE TABLE IF NOT EXISTS daily (
  month TEXT NOT NULL, day INTEGER NOT NULL,
  billed_minutes REAL NOT NULL,
  home_minutes REAL,                 -- NULL until the monitor has measured every repository that day
  complete INTEGER NOT NULL,         -- 1 once the UTC day is over
  updated_ts INTEGER NOT NULL,
  PRIMARY KEY (month, day)
);
CREATE TABLE IF NOT EXISTS repo_daily (
  month TEXT NOT NULL, day INTEGER NOT NULL, repo TEXT NOT NULL,
  billed_minutes REAL NOT NULL,
  updated_ts INTEGER NOT NULL,
  PRIMARY KEY (month, day, repo)
);
"""


def connect(path=DB_PATH):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def gh_json(path):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout)


def _sku_kind(sku):
    s = (sku or "").lower()
    return "linux" if "linux" in s else "macos" if "macos" in s else "other"


def billing_month(year, month):
    """Per-day and per-repo billed minutes, SKU totals, dollars and the Linux price."""
    data = gh_json(f"organizations/{ORG}/settings/billing/usage?year={year}&month={month}")
    prefix = f"{year:04d}-{month:02d}"
    days, repos, kinds = {}, {}, {"linux": 0.0, "macos": 0.0, "other": 0.0}
    gross = net = 0.0
    linux_rate = None
    for it in data.get("usageItems", []):
        if str(it.get("unitType", "")).lower() != "minutes":
            continue
        date = str(it.get("date", ""))
        if not date.startswith(prefix):
            continue
        d, q = int(date[8:10]), float(it.get("quantity") or 0)
        days[d] = days.get(d, 0.0) + q
        repo = str(it.get("repositoryName") or "?")
        repos[(d, repo)] = repos.get((d, repo), 0.0) + q
        kind = _sku_kind(it.get("sku"))
        kinds[kind] += q
        gross += float(it.get("grossAmount") or 0)
        net += float(it.get("netAmount") or 0)
        if kind == "linux" and it.get("pricePerUnit"):
            linux_rate = float(it["pricePerUnit"])
    return {"days": days, "repos": repos, "kinds": kinds, "gross": gross, "net": net,
            "linux_rate": linux_rate}


def monitor_home(month):
    """Home-runner minutes per day from the monitor's daily table, or {} if it is unreachable."""
    try:
        with urllib.request.urlopen(MONITOR_URL, timeout=30) as resp:
            stats = json.load(resp)
    except Exception:
        return {}
    table = ((stats.get("billing") or {}).get("table") or {})
    if table.get("month") != month:
        return {}
    out = {}
    for row in table.get("rows") or []:
        # [day, cloud, cloud cumulative, home (None until measured), home cumulative]
        if len(row) >= 4 and row[3] is not None:
            out[int(row[0])] = float(row[3])
    return out


def forecast(daily_rows, quota=QUOTA, days_in_month=None, today=None):
    """Run-out day and month projection from the complete days.

    daily_rows: iterable of (day, billed_minutes, complete). Returns a dict with
    'last7' and 'month' bases, or None when there is no complete day yet.
    """
    full = sorted((int(d), float(b)) for d, b, c in daily_rows if c)
    if not full:
        return None
    used = sum(b for _, b in full)
    last_day = full[-1][0]
    if days_in_month is None:
        now = today or datetime.now(timezone.utc)
        days_in_month = calendar.monthrange(now.year, now.month)[1]
    last7 = [b for _, b in full[-7:]]

    def basis(per_day):
        runout = last_day + (quota - used) / per_day if per_day > 0 else float("inf")
        total = used + per_day * (days_in_month - last_day)
        return {"per_day": round(per_day), "runout_day": round(runout, 1),
                "month_total": round(total), "over_minutes": max(0, round(total - quota))}

    out = {"used": round(used), "last_day": last_day, "days_in_month": days_in_month,
           "quota": quota, "last7": basis(sum(last7) / len(last7)), "month": basis(used / last_day)}
    out["targets"] = [{"goal": g, "max_per_day": round(quota / d),
                       "move_per_day": max(0, out["last7"]["per_day"] - round(quota / d))} for g, d in GOALS]
    return out


def band(runout_day):
    """The owner's bands: after day 31 good, 28-31 okay, 25-28 tight, 20-25 bad, before 20 very bad."""
    if runout_day > 31:
        return "good", "fine: the month ends first"
    if runout_day >= 28:
        return "ok", "okay"
    if runout_day >= 25:
        return "tight", "tight"
    if runout_day >= 20:
        return "bad", "bad"
    return "verybad", "very bad"


def collect(db=None, now=None):
    db = db or connect()
    now = now or datetime.now(timezone.utc)
    ts = int(now.timestamp())
    months = [(now.year, now.month)]
    if now.day <= 2:   # finish last month's last days, which GitHub reports with a delay
        months.insert(0, (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1))
    result = None
    for year, month in months:
        key = f"{year:04d}-{month:02d}"
        b = billing_month(year, month)
        home = monitor_home(key)
        current = (year, month) == (now.year, now.month)
        dim = calendar.monthrange(year, month)[1]
        with db:
            for d in range(1, (now.day if current else dim) + 1):
                complete = 0 if current and d == now.day else 1
                db.execute(
                    "INSERT INTO daily(month, day, billed_minutes, home_minutes, complete, updated_ts) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(month, day) DO UPDATE SET "
                    "billed_minutes=excluded.billed_minutes, "
                    "home_minutes=COALESCE(excluded.home_minutes, daily.home_minutes), "
                    "complete=excluded.complete, updated_ts=excluded.updated_ts",
                    (key, d, round(b["days"].get(d, 0.0), 1), home.get(d), complete, ts))
            for (d, repo), q in b["repos"].items():
                db.execute(
                    "INSERT INTO repo_daily(month, day, repo, billed_minutes, updated_ts) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(month, day, repo) DO UPDATE SET billed_minutes=excluded.billed_minutes, "
                    "updated_ts=excluded.updated_ts", (key, d, repo, round(q, 1), ts))
            if current:
                rows = db.execute("SELECT day, billed_minutes, complete FROM daily WHERE month=?", (key,)).fetchall()
                f = forecast([(r[0], r[1], r[2]) for r in rows], days_in_month=dim)
                home_sum = db.execute("SELECT SUM(home_minutes) FROM daily WHERE month=?", (key,)).fetchone()[0]
                k = b["kinds"]
                db.execute(
                    "INSERT OR REPLACE INTO snapshots(ts, month, billed_minutes, linux_minutes, macos_minutes, "
                    "other_minutes, gross_usd, net_usd, home_minutes, quota, per_day_last7, runout_last7, "
                    "per_day_month, runout_month) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, key, round(sum(k.values()), 1), round(k["linux"], 1), round(k["macos"], 1),
                     round(k["other"], 1), round(b["gross"], 2), round(b["net"], 2),
                     None if home_sum is None else round(home_sum, 1), QUOTA,
                     f and f["last7"]["per_day"], f and f["last7"]["runout_day"],
                     f and f["month"]["per_day"], f and f["month"]["runout_day"]))
                result = {"month": key, "forecast": f, "billed": round(sum(k.values())),
                          "home_days": len(home), "linux_rate": b["linux_rate"]}
                db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
                if b["linux_rate"]:
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('linux_rate', ?)", (str(b["linux_rate"]),))
    return result


def payload(db=None, month=None):
    """Everything the /minutes page draws, as JSON-ready data."""
    db = db or connect()
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    if month is None:
        row = db.execute("SELECT month FROM daily ORDER BY month DESC LIMIT 1").fetchone()
        if row is None:
            return {"empty": True, "quota": QUOTA}
        month = row[0]
    year, mon = int(month[:4]), int(month[5:7])
    dim = calendar.monthrange(year, mon)[1]
    days = [dict(r) for r in db.execute(
        "SELECT day, billed_minutes, home_minutes, complete, updated_ts FROM daily WHERE month=? ORDER BY day", (month,))]
    f = forecast([(d["day"], d["billed_minutes"], d["complete"]) for d in days], days_in_month=dim)
    rate_row = db.execute("SELECT v FROM meta WHERE k='linux_rate'").fetchone()
    rate = float(rate_row[0]) if rate_row else LINUX_RATE_DEFAULT
    if f:
        for k in ("last7", "month"):
            f[k]["over_usd"] = round(f[k]["over_minutes"] * rate, 2)
            f[k]["band"], f[k]["word"] = band(f[k]["runout_day"])
    snaps = [dict(r) for r in db.execute(
        "SELECT ts, billed_minutes, home_minutes, gross_usd, net_usd, per_day_last7, runout_last7, per_day_month, "
        "runout_month FROM snapshots WHERE month=? ORDER BY ts", (month,))]
    repos = [dict(r) for r in db.execute(
        "SELECT repo, ROUND(SUM(billed_minutes)) AS billed_minutes FROM repo_daily WHERE month=? "
        "GROUP BY repo ORDER BY 2 DESC LIMIT 10", (month,))]
    last7_from = (f["last_day"] - 6) if f else 0
    repos7 = {r[0]: r[1] for r in db.execute(
        "SELECT repo, ROUND(SUM(billed_minutes)/7.0) FROM repo_daily WHERE month=? AND day BETWEEN ? AND ? "
        "GROUP BY repo", (month, last7_from, f["last_day"] if f else 0))}
    for r in repos:
        r["per_day_last7"] = repos7.get(r["repo"], 0)
    return {"month": month, "days_in_month": dim, "quota": QUOTA, "linux_rate": rate, "days": days,
            "forecast": f, "snapshots": snaps, "repos": repos,
            "collected": snaps[-1]["ts"] if snaps else None}


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "collect"
    if cmd == "collect":
        r = collect()
        f = r and r["forecast"]
        if f:
            print(f"{r['month']}: billed {r['billed']} min; last 7 days {f['last7']['per_day']}/day, "
                  f"run-out day {f['last7']['runout_day']}; home-runner days measured: {r['home_days']}")
        else:
            print(f"{r and r['month']}: no complete day yet")
        return 0
    if cmd == "show":
        print(json.dumps(payload()["forecast"], indent=2))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
