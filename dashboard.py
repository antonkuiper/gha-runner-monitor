#!/usr/bin/env python3
"""Home-runner productivity dashboard.

A single-file, stdlib-only local web GUI that fuses live system/GPU load
(btop/nvtop style) with GitHub self-hosted runner job activity.

Data sources, all without sudo:
  - CPU / memory / network : /proc/stat, /proc/meminfo, /proc/net/dev
  - GPU                    : nvidia-smi (if present)
  - Runner slots & jobs    : GitHub REST with ETag conditional requests (a 304
                             is free), token from `gh auth token`; /api/stats
                             reports calls, 304s and the core quota left
  - Cloud minutes & spend  : gh api org billing usage (cached, default every 5 min)

Usage:
  python3 dashboard.py                       # system + GPU monitor on :8787
  ORG=my-org REPOS="my-org/repo-a,my-org/repo-b" python3 dashboard.py

Health blocks: list URLs to probe in checks.json (see README); edits are
picked up without a restart. Checks with "page": true alert through
Pushover once down (after their own `fails` threshold), re-alert every
ALERT_REALERT_SECONDS while down, and send a recovery note; credentials
come from PUSHOVER_DIR (app-token, user-key). Test with:

  python3 dashboard.py --test-alert

Without ORG/REPOS it runs as a pure system/GPU monitor; set them to light up
the runner-slot and job panels (requires the `gh` CLI, authenticated).
Open http://localhost:8787 in a browser. Ctrl-C to stop.
"""
import calendar
import json
import os
import queue
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---- config -----------------------------------------------------------------
PORT = int(os.environ.get("PORT", "8787"))
HOST = os.environ.get("HOST", "127.0.0.1")
ORG = os.environ.get("ORG", "").strip()
REPOS = [r.strip() for r in os.environ.get("REPOS", "").split(",") if r.strip()]
RUNNERS_TTL = float(os.environ.get("RUNNERS_TTL", "10"))   # seconds between runner polls
RUNS_TTL = float(os.environ.get("RUNS_TTL", "60"))         # seconds between polls of repos with live runs
CHECKS_FILE = os.environ.get("CHECKS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "checks.json"))
FULL_TTL = float(os.environ.get("FULL_TTL", "600"))       # seconds between sweeps of ALL repos
BILLING_TTL = float(os.environ.get("BILLING_TTL", "300"))  # seconds between cloud-billing polls
BUDGET_MINUTES = int(os.environ.get("BUDGET_MINUTES", "50000"))  # included plan minutes per month
LIVE_RESERVE = int(os.environ.get("LIVE_RESERVE", "1000"))        # live scans pause below this many core calls left
BACKFILL_RESERVE = int(os.environ.get("BACKFILL_RESERVE", "2500"))  # history backfill pauses below this
HOME_MATH_VERSION = 2     # bump when the home-minutes math changes: stored days are measured again
FORCE_MIN_INTERVAL = float(os.environ.get("FORCE_MIN_INTERVAL", "120"))  # seconds between forced full sweeps
BILLING_HISTORY = os.environ.get("BILLING_HISTORY", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "billing-history.json"))
MINUTES_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "minutes_page.html")
PUSHOVER_DIR = os.environ.get("PUSHOVER_DIR",
                              os.path.join(os.path.dirname(os.path.abspath(__file__)), "pushover"))
ALERT_LABEL = os.environ.get("ALERT_LABEL", "anton-kvm")
ALERT_REALERT_SECONDS = float(os.environ.get("ALERT_REALERT_SECONDS", 6 * 3600))
PUSHOVER_TIMEOUT = 10
PUSHOVER_LIMIT = 1024           # Pushover's message limit, in characters
# minutes a job would cost on GitHub-hosted runners is just its wall-clock here.

# ---- shared state -----------------------------------------------------------
_lock = threading.Lock()
_prev_cpu = {}          # cpu name -> (total, idle)
_prev_net = None        # (ts, rx_bytes, tx_bytes)
_prev_disk = None       # (ts, read_sectors, write_sectors)
_scan = {"repos": {}, "full_ts": 0.0}   # per-repo scan results
_rate = {"left": 5000, "ts": 0.0}
_gh_cache = {"runners": None, "runners_ts": 0.0, "runs": None, "runs_ts": 0.0}


# ---- helpers ----------------------------------------------------------------
def _run(cmd, timeout=15):
    """Run a command, return stdout text or None on any failure."""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if out.returncode != 0:
            return None
        return out.stdout
    except Exception:
        return None


def read_cpu():
    """Per-core and overall CPU busy %, computed as delta since last call."""
    try:
        with open("/proc/stat") as fh:
            lines = fh.readlines()
    except Exception:
        return {"overall": 0.0, "cores": []}
    overall = 0.0
    cores = []
    with _lock:
        for ln in lines:
            if not ln.startswith("cpu"):
                continue
            parts = ln.split()
            name = parts[0]
            vals = [int(x) for x in parts[1:]]
            if len(vals) < 5:
                continue
            idle = vals[3] + vals[4]  # idle + iowait
            total = sum(vals)
            prev = _prev_cpu.get(name)
            _prev_cpu[name] = (total, idle)
            busy = 0.0
            if prev:
                dt = total - prev[0]
                di = idle - prev[1]
                if dt > 0:
                    busy = max(0.0, min(100.0, 100.0 * (dt - di) / dt))
            if name == "cpu":
                overall = busy
            else:
                cores.append(round(busy, 1))
    return {"overall": round(overall, 1), "cores": cores}


def read_mem():
    info = {}
    try:
        with open("/proc/meminfo") as fh:
            for ln in fh:
                k, _, v = ln.partition(":")
                info[k] = int(v.strip().split()[0])  # kB
    except Exception:
        return {"used": 0, "total": 0, "pct": 0.0}
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    pct = round(100.0 * used / total, 1) if total else 0.0
    return {"used_mb": round(used / 1024), "total_mb": round(total / 1024), "pct": pct}


def read_net():
    """Aggregate rx/tx byte rate across physical interfaces."""
    global _prev_net
    rx = tx = 0
    try:
        with open("/proc/net/dev") as fh:
            for ln in fh.readlines()[2:]:
                iface, _, rest = ln.partition(":")
                iface = iface.strip()
                if iface in ("lo",) or iface.startswith(("docker", "veth", "br-")):
                    continue
                f = rest.split()
                if len(f) >= 9:
                    rx += int(f[0])
                    tx += int(f[8])
    except Exception:
        return {"rx_bps": 0, "tx_bps": 0}
    now = time.time()
    with _lock:
        prev = _prev_net
        _prev_net = (now, rx, tx)
    if not prev:
        return {"rx_bps": 0, "tx_bps": 0}
    dt = now - prev[0]
    if dt <= 0:
        return {"rx_bps": 0, "tx_bps": 0}
    return {"rx_bps": max(0, int((rx - prev[1]) / dt)),
            "tx_bps": max(0, int((tx - prev[2]) / dt))}


def read_disk():
    """Aggregate read/write byte rate across physical disks (sectors * 512)."""
    global _prev_disk
    rd = wr = 0
    try:
        with open("/proc/diskstats") as fh:
            for ln in fh:
                p = ln.split()
                if len(p) < 10:
                    continue
                if not re.match(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|mmcblk\d+)$", p[2]):
                    continue
                rd += int(p[5])
                wr += int(p[9])
    except Exception:
        return {"read_bps": 0, "write_bps": 0}
    now = time.time()
    with _lock:
        prev = _prev_disk
        _prev_disk = (now, rd, wr)
    if not prev:
        return {"read_bps": 0, "write_bps": 0}
    dt = now - prev[0]
    if dt <= 0:
        return {"read_bps": 0, "write_bps": 0}
    return {"read_bps": max(0, int((rd - prev[1]) * 512 / dt)),
            "write_bps": max(0, int((wr - prev[2]) * 512 / dt))}


def read_load():
    cores = os.cpu_count() or 1
    try:
        with open("/proc/loadavg") as fh:
            a = fh.read().split()
        return {"l1": float(a[0]), "l5": float(a[1]), "l15": float(a[2]), "cores": cores}
    except Exception:
        return {"l1": 0.0, "l5": 0.0, "l15": 0.0, "cores": cores}


def read_gpu():
    out = _run(["nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits"], timeout=5)
    if not out:
        return None
    gpus = []
    for ln in out.strip().splitlines():
        f = [x.strip() for x in ln.split(",")]
        if len(f) < 5:
            continue
        try:
            gpus.append({"name": f[0], "util": float(f[1]),
                         "mem_used": float(f[2]), "mem_total": float(f[3]),
                         "temp": float(f[4])})
        except ValueError:
            continue
    return gpus or None


# ---- GitHub REST client -------------------------------------------------------
# Direct HTTPS with conditional requests: every GET remembers its ETag, and a
# 304 Not Modified answer is served from memory. GitHub does not count a 304
# against the primary rate limit, so polling a list that has not changed is
# free. The quota left comes from each response's X-RateLimit-Remaining header.
API_ROOT = "https://api.github.com/"
ETAG_CACHE_MAX = int(os.environ.get("ETAG_CACHE_MAX", "4000"))
_token = {"value": None}
_etags = {}                 # path -> (etag, parsed body, next-page url)
_etag_lock = threading.Lock()
_api_stats = {"since": time.time(), "calls": 0, "not_modified": 0, "errors": 0}


def _gh_token(refresh=False):
    if refresh or not _token["value"]:
        _token["value"] = (_run(["gh", "auth", "token"], timeout=10) or "").strip() or None
    return _token["value"]


def _next_link(link_header):
    for part in (link_header or "").split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def _gh_get(url_or_path, _retry=True):
    """(parsed body, next-page url) for one GET, or (None, None) on failure."""
    url = url_or_path if url_or_path.startswith("https://") else API_ROOT + url_or_path.lstrip("/")
    token = _gh_token()
    if not token:
        return None, None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gha-runner-monitor"}
    with _etag_lock:
        cached = _etags.get(url)
    if cached:
        headers["If-None-Match"] = cached[0]
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8") or "null")
            left = resp.headers.get("X-RateLimit-Remaining")
            etag = resp.headers.get("ETag")
            nxt = _next_link(resp.headers.get("Link"))
        _api_stats["calls"] += 1
        if left is not None and resp.headers.get("X-RateLimit-Resource", "core") == "core":
            _rate["left"], _rate["ts"] = int(left), time.time()
        if etag:
            with _etag_lock:
                if len(_etags) >= ETAG_CACHE_MAX:
                    for k in list(_etags)[:ETAG_CACHE_MAX // 4]:   # drop the oldest quarter
                        del _etags[k]
                _etags[url] = (etag, body, nxt)
        return body, nxt
    except urllib.error.HTTPError as e:
        if e.code == 304 and cached:
            _api_stats["not_modified"] += 1
            return cached[1], cached[2]
        if e.code == 401 and _retry:
            _gh_token(refresh=True)
            return _gh_get(url, _retry=False)
        left = e.headers.get("X-RateLimit-Remaining") if e.headers else None
        if left is not None:
            _rate["left"], _rate["ts"] = int(left), time.time()
        _api_stats["errors"] += 1
        return None, None
    except Exception:
        _api_stats["errors"] += 1
        return None, None


def gh_json(path):
    return _gh_get(path)[0]


def gh_pages(path, key, max_pages=10):
    """Concatenate `key` over up to max_pages pages; None when the first page fails.
    Older pages rarely change, so after the first pass they come back as free 304s."""
    body, nxt = _gh_get(path)
    if not isinstance(body, dict) or not isinstance(body.get(key), list):
        return None
    items = list(body[key])
    pages = 1
    while nxt and pages < max_pages:
        more, nxt = _gh_get(nxt)
        if not isinstance(more, dict) or not isinstance(more.get(key), list):
            return None          # a partial list would undercount: treat the read as failed
        items.extend(more[key])
        pages += 1
    return items


_repo_cache = {"list": [], "ts": 0.0}


def get_repos():
    """REPOS if given, else every non-archived repo in ORG (cached 10 min)."""
    if REPOS or not ORG:
        return REPOS
    now = time.time()
    if _repo_cache["list"] and now - _repo_cache["ts"] < 600:
        return _repo_cache["list"]
    data = gh_json(f"orgs/{ORG}/repos?per_page=100&type=all")
    if isinstance(data, list):
        _repo_cache["list"] = [r["full_name"] for r in data if not r.get("archived")]
        _repo_cache["ts"] = now
    return _repo_cache["list"]


def get_runners():
    if not ORG:
        return {"online": 0, "busy": 0, "list": []}
    now = time.time()
    with _lock:
        if _gh_cache["runners"] and now - _gh_cache["runners_ts"] < RUNNERS_TTL:
            return _gh_cache["runners"]
    data = gh_json(f"orgs/{ORG}/actions/runners?per_page=100")
    result = {"online": 0, "busy": 0, "list": []}
    if data and isinstance(data.get("runners"), list):
        for r in data["runners"]:
            online = r.get("status") == "online"
            busy = bool(r.get("busy"))
            result["list"].append({"name": r.get("name", "?"),
                                    "status": r.get("status", "?"), "busy": busy})
            if online:
                result["online"] += 1
            if busy:
                result["busy"] += 1
        result["list"].sort(key=lambda x: x["name"])
    with _lock:
        _gh_cache["runners"] = result
        _gh_cache["runners_ts"] = now
    return result


def _parse_iso(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _pr_number(run):
    """PR number for a run: the API link for PR runs, else parse the merge-queue branch."""
    prs = run.get("pull_requests") or []
    if prs and prs[0].get("number"):
        return prs[0]["number"]
    m = re.search(r"gh-readonly-queue/.+/pr-(\d+)-", run.get("head_branch") or "")
    return int(m.group(1)) if m else None


def _current_step(job):
    """'7/12 Run tests' for the step now running, or ''."""
    steps = job.get("steps") or []
    for s in steps:
        if s.get("status") == "in_progress":
            return f"{s.get('number', '?')}/{len(steps)} {s.get('name', '')}"
    return ""


_minute_cache = {"day": "", "runs": {}}   # run id -> (home_min, hosted_min) | None, per UTC day
_attr_queue = queue.Queue()               # (repo, run_id) waiting for job-level attribution
_attr_pending = set()                     # run ids in the queue, so scans don't re-add them


def _job_minutes(job):
    """('home'|'hosted', minutes) for a completed job that actually ran, else None.

    A job cancelled while it waited for a runner still gets started_at and
    completed_at, so its queue time would read as runner time; it has no
    runner_name, and that is how it is told apart."""
    if job.get("status") != "completed" or not job.get("runner_name"):
        return None
    st, cp = _parse_iso(job.get("started_at") or ""), _parse_iso(job.get("completed_at") or "")
    if not st or not cp or cp <= st:
        return None
    labels = job.get("labels", []) or []
    home = "self-hosted" in labels or job.get("runner_group_name") == "home"
    return ("home" if home else "hosted"), (cp - st).total_seconds() / 60.0


def _attributed_minutes(run_id):
    """Cached home/hosted split for a completed run; (0, 0) while it is still pending."""
    if run_id is None:
        return 0.0, 0.0
    return _minute_cache["runs"].get(run_id) or (0.0, 0.0)


def _fetch_job_minutes(repo, run_id):
    """One jobs call per run per day; on failure the run is marked un-attributed
    so neither side is inflated by a guess."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _minute_cache["day"] != day:
        _minute_cache.update(day=day, runs={})
        _attr_pending.clear()
    jobs = gh_pages(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", "jobs")
    home = hosted = 0.0
    ok = jobs is not None
    for j in jobs or []:
        m = _job_minutes(j)
        if m is None:
            continue
        if m[0] == "home":
            home += m[1]
        else:
            hosted += m[1]
    _minute_cache["runs"][run_id] = (home, hosted) if ok else None
    _attr_pending.discard(run_id)


def _attribute_loop():
    """Drain the attribution queue off the scan path: page loads never wait on it."""
    while True:
        repo, run_id = _attr_queue.get()
        try:
            if _budget_low():
                _attr_pending.discard(run_id)   # let a later scan re-queue it
            else:
                _fetch_job_minutes(repo, run_id)
        except Exception:
            _attr_pending.discard(run_id)
        finally:
            _attr_queue.task_done()


def _scan_repo(repo):
    """Today's runs for one repo: live jobs plus counters. Costs 1 + (active runs) calls."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    in_progress, per_hour = [], [0] * 24
    count = success = failure = 0
    minutes = home_minutes = hosted_minutes = 0.0
    runs = gh_pages(f"repos/{repo}/actions/runs?per_page=100&created=%3E%3D{today}", "workflow_runs")
    if runs is None:
        return None
    for run in runs:
        status = run.get("status")
        started = _parse_iso(run.get("run_started_at") or run.get("created_at") or "")
        if status in ("in_progress", "queued"):
            now_dt = datetime.now(timezone.utc)
            short = repo.split("/")[-1]
            run_id = run.get("id")
            pr = _pr_number(run)
            merging = run.get("event") == "merge_group"
            # Expand into jobs so we can show WHERE each one runs: a run can
            # be "in progress" while its remaining jobs sit on GitHub-hosted
            # runners, which never touch your self-hosted slots.
            jobs_data = gh_json(
                f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=50") if run_id else None
            active = [j for j in (jobs_data or {}).get("jobs", [])
                      if j.get("status") in ("in_progress", "queued")]
            if active:
                for j in active:
                    st = _parse_iso(j.get("started_at") or "")
                    el = int((now_dt - st).total_seconds()) if st else 0
                    labels = j.get("labels", []) or []
                    home = ("self-hosted" in labels) or (j.get("runner_group_name") == "home")
                    in_progress.append({"name": run.get("name", "?"), "job": j.get("name", ""),
                                        "repo": short, "status": j.get("status", status),
                                        "elapsed": el, "since": st.timestamp() if st else None,
                                        "branch": run.get("head_branch", ""),
                                        "home": home, "pr": pr, "merging": merging,
                                        "step": _current_step(j), "full_repo": repo,
                                        "runner": j.get("runner_name") or ("hosted" if not home else "")})
            else:
                elapsed = int((now_dt - started).total_seconds()) if started else 0
                in_progress.append({"name": run.get("name", "?"), "job": "",
                                    "repo": short, "status": status, "elapsed": elapsed,
                                    "since": started.timestamp() if started else None,
                                    "branch": run.get("head_branch", ""),
                                    "home": None, "runner": "", "pr": pr,
                                    "merging": merging, "step": "", "full_repo": repo})
        created = _parse_iso(run.get("created_at") or "")
        if created:
            per_hour[created.hour] += 1
        if status == "completed":
            count += 1
            concl = run.get("conclusion")
            if concl == "success":
                success += 1
            elif concl in ("failure", "timed_out", "cancelled"):
                failure += 1
            updated = _parse_iso(run.get("updated_at") or "")
            if started and updated and updated > started:
                minutes += (updated - started).total_seconds() / 60.0
                rid = run.get("id")
                if rid is not None and rid not in _minute_cache["runs"] and rid not in _attr_pending:
                    _attr_pending.add(rid)
                    _attr_queue.put((repo, rid))
                home_m, hosted_m = _attributed_minutes(rid)
                home_minutes += home_m
                hosted_minutes += hosted_m
    return {"in_progress": in_progress, "per_hour": per_hour, "count": count,
            "success": success, "failure": failure, "minutes": minutes,
            "home_minutes": home_minutes, "hosted_minutes": hosted_minutes,
            "active": bool(in_progress)}


def _budget_low(reserve=None):
    """True when the core API quota left is under `reserve` (default LIVE_RESERVE).

    Every response refreshes the count from its headers; the rate_limit call
    (itself free) only runs when no response has been seen for a minute. The
    quota is shared with every other gh user on the account, so the backfill
    stops at a much higher reserve than the live view."""
    now = time.time()
    if now - _rate["ts"] > 60:
        try:
            _rate["left"] = int(_run(["gh", "api", "rate_limit", "--jq", ".resources.core.remaining"]) or 5000)
        except ValueError:
            _rate["left"] = 5000
        _rate["ts"] = now
    return _rate["left"] < (LIVE_RESERVE if reserve is None else reserve)


def get_runs(force_full=False):
    now = time.time()
    with _lock:
        if not force_full and _gh_cache["runs"] and now - _gh_cache["runs_ts"] < RUNS_TTL:
            return _gh_cache["runs"]
    # Full sweep of every repo is slow-cadence; between sweeps only repos that
    # had live runs are re-checked, which keeps us well under the 5000/h quota.
    full = force_full or now - _scan["full_ts"] >= FULL_TTL
    if _budget_low() and _gh_cache["runs"]:
        full = False
    repos = get_repos() if full else [r for r, st in _scan["repos"].items() if st["active"]]
    for repo in repos:
        st = _scan_repo(repo)
        if st is not None:
            _scan["repos"][repo] = st
    if full:
        _scan["full_ts"] = now
    states = [_scan["repos"][r] for r in get_repos() if r in _scan["repos"]]
    in_progress = sorted((j for st in states for j in st["in_progress"]), key=lambda x: -x["elapsed"])
    per_hour = [sum(st["per_hour"][h] for st in states) for h in range(24)]
    result = {"in_progress": in_progress, "per_hour": per_hour,
              "today": {"count": sum(st["count"] for st in states),
                        "success": sum(st["success"] for st in states),
                        "failure": sum(st["failure"] for st in states),
                        "minutes": round(sum(st["minutes"] for st in states), 1),
                        "home_minutes": round(sum(st["home_minutes"] for st in states), 1),
                        "hosted_minutes": round(sum(st["hosted_minutes"] for st in states), 1)}}
    with _lock:
        _gh_cache["runs"] = result
        _gh_cache["runs_ts"] = now
    return result


# ---- cloud billing ----------------------------------------------------------
# GitHub-hosted (cloud) Actions minutes and spend from the org billing usage
# endpoints, polled at BILLING_TTL. Self-hosted runners never appear here:
# they are free. The usage rows are per repository, so we learn *where* the
# cloud minutes went; the summary rolls the month up per SKU.
_billing = {"ts": 0.0, "data": None}


def _home_repo_day(repo, day):
    """Home minutes for one repo on one UTC day: runs created that day,
    completed jobs on home labels — same math as the live today split.
    None when any call failed (the repo-day is retried next pass)."""
    total = 0.0
    runs = gh_pages(f"repos/{repo}/actions/runs?per_page=100&created={day}..{day}", "workflow_runs")
    if runs is None:
        return None
    for run in runs:
        if run.get("status") != "completed":
            continue
        if _budget_low(BACKFILL_RESERVE):
            return None          # finish this repo-day on a later pass, not half-measured
        jobs = gh_pages(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100", "jobs")
        if jobs is None:
            return None
        for j in jobs:
            m = _job_minutes(j)
            if m is not None and m[0] == "home":
                total += m[1]
    return round(total, 1)


def _home_total(home_days, d, repos):
    """A day counts only once every repo has been measured; partial sums never show."""
    slot = home_days.get(d) or {}
    if isinstance(slot, (int, float)):   # old whole-day format
        return round(float(slot), 1)
    if "_total" in slot:                 # migrated old whole-day measurement
        return round(slot["_total"], 1)
    if not repos or not all(r in slot for r in repos):
        return None
    return round(sum(slot.values()), 1)


def _load_history():
    try:
        with open(BILLING_HISTORY) as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
    except (OSError, ValueError):
        return {}
    for entry in data.values():          # JSON turns int day-keys into strings
        if isinstance(entry, dict):
            for key in ("days", "home"):
                if isinstance(entry.get(key), dict):
                    entry[key] = {int(k) if str(k).isdigit() else k: v for k, v in entry[key].items()}
                    for dk, dv in list(entry[key].items()):
                        if key == "home" and isinstance(dv, (int, float)):
                            entry[key][dk] = {"_total": float(dv)}   # old whole-day format
    return data


def _save_history(data):
    try:
        tmp = BILLING_HISTORY + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, BILLING_HISTORY)
    except OSError:
        pass


def _backfill_days(month, year):
    """Per-day cloud minutes and per-repo home minutes for past days of this
    month. Progress persists per repo-day in BILLING_HISTORY and each pass
    stops when the API quota runs low, so it converges over hours without
    ever starving the dashboard's own scanning."""
    history = _load_history()
    entry = history.setdefault(month, {"days": {}, "home": {}, "home_v": HOME_MATH_VERSION})
    if entry.get("home_v") != HOME_MATH_VERSION:
        # Measured with the old math, which counted the queue time of jobs
        # cancelled before they got a runner: measure those days again.
        entry["home"], entry["home_v"] = {}, HOME_MATH_VERSION
        _save_history(history)
    days, home = entry["days"], entry.setdefault("home", {})
    today = datetime.now(timezone.utc).day
    repos = get_repos()
    for d in sorted(range(1, today), reverse=True):   # newest first: recent days land early
        # GitHub's billing usage for a day keeps filling in for a while after
        # it ends; a value frozen too early pushes the rest onto "today".
        if d not in days or d >= today - 2:
            data = gh_json(f"organizations/{ORG}/settings/billing/usage?year={year}&month={int(month[5:])}&day={d}")
            if isinstance(data, dict):
                days[d] = round(sum(float(i.get("quantity") or 0)
                                    for i in data.get("usageItems", [])
                                    if str(i.get("unitType", "")).lower() == "minutes"), 1)
                _save_history(history)
        slot = home.setdefault(d, {})
        if isinstance(slot, (int, float)):
            slot = home[d] = {"_total": float(slot)}   # migrated: already fully measured
        todo = [] if "_total" in slot else [r for r in repos if r not in slot]
        if todo and not _budget_low(BACKFILL_RESERVE):
            day = f"{month}-{d:02d}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(zip(todo, pool.map(lambda r: _home_repo_day(r, day), todo)))
            for repo, mins in results:
                if mins is not None:
                    slot[repo] = mins
            _save_history(history)
        if _budget_low(BACKFILL_RESERVE):
            break
    now = datetime.now(timezone.utc)
    prev = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    for old in [k for k in history
                if (int(k[:4]), int(k[5:])) not in ((now.year, now.month), prev)]:
        del history[old]          # keep this month and the previous one only
    _save_history(history)
    return days, home


def _budget_block(total_cloud, days, home_days, today_home, repos):
    """Subscription pacing and the daily table: linear allowance vs actuals.
    A past day's home cell stays None until every repo has been measured."""
    now = datetime.now(timezone.utc)
    dim = calendar.monthrange(now.year, now.month)[1]
    series, cum = [], 0.0
    past_cloud = sum(days.get(d, 0.0) for d in range(1, now.day))
    rows, cc, hc = [], 0.0, 0.0
    for d in range(1, now.day + 1):
        cloud = float(total_cloud) - past_cloud if d == now.day else days.get(d, 0.0)
        cloud = max(0.0, cloud)          # a revised-down total beats a negative day
        home = float(today_home) if d == now.day else _home_total(home_days, d, repos)
        cum += cloud
        series.append(round(cum))
        cc += cloud
        hc += home or 0.0
        rows.append([d, round(cloud), round(cc),
                     None if home is None else round(home, 1), round(hc, 1)])
    pace = BUDGET_MINUTES * now.day / dim
    return {"included": BUDGET_MINUTES, "days_in_month": dim, "day": now.day,
            "pace": round(pace), "used": round(cum),
            "state": "under" if cum <= pace else "over",
            "series": series}, rows


def _sku_key(sku):
    s = (sku or "").lower()
    for needle, key in (("linux", "linux"), ("windows", "windows"), ("macos", "macos")):
        if needle in s:
            return key
    return "other"


def _cached_days(month):
    entry = _load_history().get(month, {})
    return entry.get("days", {}), entry.get("home", {})


def get_billing(backfill=False):
    """This calendar month's cloud minutes, included-quota absorption and spend.
    Pure fetch — the background loop owns caching; backfill fills missing days."""
    if not ORG:
        return None
    now = time.time()
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    minute_skus, storage_skus = {}, {}
    gross = inc_usd = net_usd = inc_min = 0.0
    summary = gh_json(f"organizations/{ORG}/settings/billing/usage/summary")
    if isinstance(summary, dict):
        for it in summary.get("usageItems", []):
            gross += float(it.get("grossAmount") or 0)
            inc_usd += float(it.get("discountAmount") or 0)
            net_usd += float(it.get("netAmount") or 0)
            if str(it.get("unitType", "")).lower() == "minutes":
                key = _sku_key(it.get("sku"))
                minute_skus[key] = minute_skus.get(key, 0.0) + float(it.get("grossQuantity") or 0)
                inc_min += float(it.get("discountQuantity") or 0)
            else:
                sku = str(it.get("sku", "?"))
                storage_skus[sku] = storage_skus.get(sku, 0.0) + float(it.get("grossQuantity") or 0)
    per_repo = {}
    usage = gh_json(f"organizations/{ORG}/settings/billing/usage?year={month[:4]}&month={int(month[5:])}")
    if isinstance(usage, dict):
        for it in usage.get("usageItems", []):
            if str(it.get("unitType", "")).lower() != "minutes":
                continue
            if not str(it.get("date", "")).startswith(month):    # params are a hint; filter for real
                continue
            repo = str(it.get("repositoryName") or "?")
            per_repo[repo] = per_repo.get(repo, 0.0) + float(it.get("quantity") or 0)
    data = {"month": month, "fetched": now,
            "minutes": {k: round(v, 1) for k, v in minute_skus.items()},
            "included_minutes": round(inc_min, 1),
            "gross_usd": round(gross, 2), "included_usd": round(inc_usd, 2),
            "net_usd": round(net_usd, 2),
            "storage": {k: round(v, 1) for k, v in storage_skus.items()},
            "top": [[repo, round(m, 1)] for repo, m in sorted(per_repo.items(), key=lambda kv: -kv[1])[:3]]}
    if backfill:
        days, home_days = _backfill_days(month, int(month[:4]))
    else:
        days, home_days = _cached_days(month)
    with _lock:
        today_home = float((_gh_cache["runs"] or {}).get("today", {}).get("home_minutes", 0))
    budget, rows = _budget_block(sum(minute_skus.values()), days, home_days, today_home, get_repos())
    data["budget"], data["table"] = budget, {"month": month, "rows": rows}
    return data


def _publish_billing():
    data = get_billing()
    if data is None:
        return
    with _lock:
        if _billing["data"] is not None and not data["minutes"] and _billing["data"].get("minutes"):
            return                       # failed refresh: keep the last good numbers
        _billing["data"], _billing["ts"] = data, time.time()


def _billing_loop():
    """Refresh billing off the page-request path; the day-by-day backfill is
    slow (hundreds of gh calls once), so publish the fast numbers first. When
    the API quota runs low, slow right down instead of joining the stampede."""
    while True:
        try:
            _publish_billing()
            if not _budget_low():
                get_billing(backfill=True)
                _publish_billing()
                time.sleep(BILLING_TTL)
            else:
                time.sleep(1800)
        except Exception:
            time.sleep(BILLING_TTL)


_sys = {"ts": 0.0, "data": None}
_forced = set()   # busy slots we already did an on-demand sweep for
_force_ts = {"ts": 0.0}


def _align(runners, runs):
    """Make the slot list and the job list describe the same moment.

    The runner list is the truth for which slots are busy; jobs come from a
    slower scan. Returns (runners with their job attached, jobs to display,
    busy slots that no job could be found for)."""
    now = time.time()
    busy = {r["name"] for r in runners["list"] if r["busy"]}
    jobs = []
    for j in runs["in_progress"]:
        # A home job whose slot is idle has just finished: scan data is stale.
        if j.get("home") and j.get("runner") and j["status"] == "in_progress" and j["runner"] not in busy:
            continue
        since = j.get("since")
        jobs.append({**j, "elapsed": int(now - since) if since else j["elapsed"]})
    by_runner = {j["runner"]: j for j in jobs if j.get("home") and j.get("runner")}
    lst = [{**r, "job": by_runner.get(r["name"])} for r in runners["list"]]
    missing = {r["name"] for r in lst if r["busy"] and not r["job"]}
    return {**runners, "list": lst}, jobs, missing


def collect():
    runners, runs = get_runners(), get_runs()
    runners, jobs, missing = _align(runners, runs)
    busy = {r["name"] for r in runners["list"] if r["busy"]}
    _forced.intersection_update(busy)           # slot went idle: allow a future retry
    if missing - _forced and time.time() - _force_ts["ts"] >= FORCE_MIN_INTERVAL:
        # A slot is busy but its job is not in our scan (new job in a repo we
        # consider quiet): sweep every repo once now instead of waiting. Home
        # runners get a new name for every job, so without the interval this
        # fired on nearly every job start.
        _forced.update(missing)
        _force_ts["ts"] = time.time()
        runs = get_runs(force_full=True)
        runners, jobs, missing = _align(get_runners(), runs)
    runs = {**runs, "in_progress": jobs}
    cloud_now = [j for j in jobs if j.get("home") is False]
    runs["cloud_now"] = {"jobs": len(cloud_now),
                         "minutes": round(sum(j.get("elapsed", 0) for j in cloud_now) / 60.0, 1)}
    now = time.time()
    if _sys["data"] is None or now - _sys["ts"] >= 1.0:   # >=1s between samples keeps rate deltas stable with several tabs
        _sys["data"] = {"cpu": read_cpu(), "mem": read_mem(), "net": read_net(),
                        "disk": read_disk(), "load": read_load(), "gpu": read_gpu()}
        _sys["ts"] = now
    return {"ts": now, **_sys["data"], "runners": runners, "runs": runs,
            "unmatched": sorted(missing), "health": get_health(), "billing": _billing["data"],
            "api": {**_api_stats, "core_left": _rate["left"]},
            "org": ORG, "repos": get_repos()}


# ---- health checks ----------------------------------------------------------
# checks.json is a list of {name, url, group?, expect?, contains?, timeout?,
# interval?, fails?, page?}. A check is "down" after `fails` consecutive failures so a
# single dropped request does not flap the block; "page": true also sends Pushover
# alerts for that check (see alerting below). The file is re-read when it
# changes. Probing runs on its own thread: never on a page request, no GitHub quota.
_health = {"cfg": [], "mtime": None, "state": {}}


def _load_checks():
    try:
        mt = os.stat(CHECKS_FILE).st_mtime
    except OSError:
        _health["cfg"], _health["mtime"] = [], None
        return
    if mt == _health["mtime"]:
        return
    try:
        with open(CHECKS_FILE) as fh:
            raw = json.load(fh)
        cfg = [c for c in raw if isinstance(c, dict) and str(c.get("url", "")).startswith(("http://", "https://"))]
    except (OSError, ValueError):
        return                                   # keep the last good config
    _health["cfg"], _health["mtime"] = cfg, mt
    keep = {_check_id(c) for c in cfg}
    for k in list(_health["state"]):
        if k not in keep:
            del _health["state"][k]


def _check_id(c):
    return f'{c.get("group", "")}|{c.get("name", c["url"])}|{c["url"]}'


def _probe(c):
    """One request -> (ok, http_code, ms, error)."""
    expect = c.get("expect")
    expect = [expect] if isinstance(expect, int) else expect
    t0 = time.time()
    req = urllib.request.Request(c["url"], headers={"User-Agent": "gha-runner-monitor/health"})
    code, body, err = None, "", ""
    try:
        with urllib.request.urlopen(req, timeout=float(c.get("timeout", 5)),
                                    context=ssl.create_default_context()) as r:
            code = r.status
            if c.get("contains"):
                body = r.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code = e.code
        if c.get("contains"):
            body = e.read(65536).decode("utf-8", "replace")
    except Exception as e:                       # DNS, refused, TLS, timeout
        err = str(getattr(e, "reason", e))[:80] or type(e).__name__
    ms = int((time.time() - t0) * 1000)
    if code is None:
        return False, None, ms, err or "unreachable"
    ok = code in expect if expect else 200 <= code < 400
    if ok and c.get("contains") and c["contains"] not in body:
        return False, code, ms, f'missing "{c["contains"]}"'
    return ok, code, ms, "" if ok else f"HTTP {code}"


def _run_check(c):
    ok, code, ms, err = _probe(c)
    now = time.time()
    st = _health["state"].setdefault(_check_id(c), {"status": "pending", "since": now, "fails": 0})
    st["fails"] = 0 if ok else st["fails"] + 1
    new = "up" if ok else ("down" if st["fails"] >= int(c.get("fails", 2)) else st["status"])
    if new == "pending":
        new = "degraded"                         # failed once, not yet confirmed
    if new != st["status"]:
        st["since"] = now
        _maybe_page(c, new, err)
    st.update(status=new, code=code, ms=ms, error=err, checked=now)


def _health_loop():
    with ThreadPoolExecutor(max_workers=8) as pool:
        while True:
            _load_checks()
            now = time.time()
            due = [c for c in _health["cfg"]
                   if now - _health["state"].get(_check_id(c), {}).get("checked", 0) >= float(c.get("interval", 30))]
            list(pool.map(_run_check, due))
            for c in due:
                st = _health["state"].get(_check_id(c))
                if st and (st["status"] == "down" or _alert.get(_check_id(c), {}).get("last_page") is not None):
                    _maybe_page(c, st["status"], st.get("error", ""))
            time.sleep(1)


def get_health():
    out = []
    for c in _health["cfg"]:
        st = _health["state"].get(_check_id(c))
        out.append({"name": c.get("name", c["url"]), "group": c.get("group", ""), "url": c["url"],
                    "status": st["status"] if st else "pending", "code": st and st.get("code"),
                    "ms": st and st.get("ms"), "error": st and st.get("error"),
                    "since": st and st["since"], "checked": st and st.get("checked")})
    return out


# ---- alerting ---------------------------------------------------------------
# Optional Pushover paging for checks that opt in with "page": true in
# checks.json. Credentials live in PUSHOVER_DIR as app-token and user-key
# (chmod 600), the same two values the controller's install-pushover takes;
# a missing or malformed dir sends nothing and never fails a check.
_alert = {}             # check id -> {"last_page": ts|None} for paged checks


def _alert_credentials():
    try:
        with open(os.path.join(PUSHOVER_DIR, "app-token")) as fh:
            token = fh.read(256).strip()
        with open(os.path.join(PUSHOVER_DIR, "user-key")) as fh:
            user = fh.read(256).strip()
    except OSError:
        return None
    if re.fullmatch(r"[A-Za-z0-9]{30}", token) is None or re.fullmatch(r"[A-Za-z0-9]{30}", user) is None:
        return None
    return token, user


def _send_pushover(token, user, title, message, priority):
    """True only when Pushover answers 200 with status 1. Never raises, never logs a value."""
    form = urllib.parse.urlencode({"token": token, "user": user, "title": title[:250],
                                   "message": message[:PUSHOVER_LIMIT], "priority": str(priority)})
    request = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                     data=form.encode("ascii"), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=PUSHOVER_TIMEOUT) as answer:
            return answer.status == 200 and json.loads(answer.read(4096)).get("status") == 1
    except Exception:
        return False


def _maybe_page(c, status, error):
    """Page on a paged check's transition to down, re-page while it stays down,
    and send one recovery note on the way back up. Alerting never raises."""
    if not c.get("page"):
        return
    state = _alert.setdefault(_check_id(c), {"last_page": None})
    who = f'{c.get("group", "")} {c.get("name", c["url"])}'.strip()
    creds = _alert_credentials()
    if status == "down":
        now = time.time()
        if state["last_page"] is None or now - state["last_page"] >= ALERT_REALERT_SECONDS:
            if creds and _send_pushover(creds[0], creds[1], f"apps {ALERT_LABEL}: {who} down",
                                        f"{ALERT_LABEL}: {who} ({c['url']}) is down: {error or 'no response'}. "
                                        "On the host: journalctl --user -u home-runner-dash.service", 1):
                state["last_page"] = now
    elif state["last_page"] is not None:
        if creds:
            _send_pushover(creds[0], creds[1], f"apps {ALERT_LABEL}: {who} up",
                           f"{ALERT_LABEL}: {who} passes again.", 0)
        state["last_page"] = None


# ---- web --------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Home Runner</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --line:#21262d; --fg:#e6edf3; --dim:#8b949e;
    --accent:#2f81f7; --ok:#3fb950; --busy:#d29922; --bad:#f85149; --gpu:#a371f7;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
    font:14px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:16px}
  h1{font-size:16px;margin:0 0 2px;letter-spacing:.5px}
  .sub{color:var(--dim);font-size:12px;margin-bottom:14px}
  .grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px}
  .panel h2{font-size:12px;text-transform:uppercase;letter-spacing:1px;
    color:var(--dim);margin:0 0 10px;font-weight:600}
  .row{display:flex;justify-content:space-between;align-items:center;margin:6px 0}
  .big{font-size:30px;font-weight:700;line-height:1}
  .bar{height:8px;border-radius:5px;background:var(--line);overflow:hidden;margin-top:4px}
  .bar>i{display:block;height:100%;border-radius:5px;transition:width .4s ease}
  .cores{display:grid;grid-template-columns:repeat(auto-fill,minmax(26px,1fr));gap:4px}
  .tbl{width:100%;border-collapse:collapse;font-size:12px;margin-top:2px}
  .tbl th{color:var(--dim);font-weight:600;text-align:right;padding:2px 4px;border-bottom:1px solid var(--line)}
  .tbl th:first-child{text-align:left}
  .tbl td{padding:2px 4px;text-align:right;border-bottom:1px solid var(--line)}
  .tbl td:first-child{text-align:left;color:var(--dim)}
  .btn{display:inline-block;padding:4px 12px;border:1px solid var(--line);border-radius:6px;
       color:var(--fg);text-decoration:none;font-size:12px}
  .btn:hover{border-color:var(--accent);color:var(--accent)}
  .core{height:34px;background:var(--line);border-radius:3px;position:relative;overflow:hidden}
  .core>i{position:absolute;bottom:0;left:0;right:0;transition:height .4s ease}
  .slots{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px}
  .slot{border:1px solid var(--line);border-radius:7px;padding:8px}
  .slot .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
  .idle .dot{background:var(--dim)} .onl .dot{background:var(--ok)} .bz .dot{background:var(--busy);box-shadow:0 0 8px var(--busy)}
  .slot .nm{font-size:11px;color:var(--dim);word-break:break-all;margin-top:4px}
  .job{border-left:3px solid var(--busy);padding:4px 0 4px 8px;margin:6px 0}
  .job .t{font-size:11px;color:var(--dim)}
  .hgroup{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:1px;margin:10px 0 6px}
  .hblocks{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px}
  .hb{border:1px solid var(--line);border-left:4px solid var(--dim);border-radius:7px;padding:8px}
  .hb.up{border-left-color:var(--ok)} .hb.down{border-left-color:var(--bad)} .hb.degraded{border-left-color:var(--busy)}
  .hb .t{font-size:11px;color:var(--dim)} .hb b.up{color:var(--ok)} .hb b.down{color:var(--bad)} .hb b.degraded{color:var(--busy)}
  .stat{display:flex;gap:16px;flex-wrap:wrap}
  .stat .k{color:var(--dim);font-size:11px;text-transform:uppercase}
  .stat .v{font-size:22px;font-weight:700}
  .v.ok{color:var(--ok)} .v.bad{color:var(--bad)}
  canvas{width:100%;height:46px;display:block}
  #budget{height:110px;cursor:zoom-in}
  #zoom{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;align-items:center;justify-content:center;z-index:50;padding:16px;cursor:zoom-out}
  #zoom.on{display:flex}
  #zoom .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;width:min(1100px,100%)}
  #zoom canvas{height:auto;aspect-ratio:1200/520}
  .pulse{animation:p 1.4s infinite} @keyframes p{50%{opacity:.4}}
  .off{opacity:.5} .foot{color:var(--dim);font-size:11px;margin-top:12px}
  @media (prefers-color-scheme:light){:root:not([data-theme]){
    --bg:#f6f8fa;--panel:#fff;--line:#d0d7de;--fg:#1f2328;--dim:#656d76}}
</style></head>
<body>
  <h1>⚙ HOME RUNNER <span id="pool" class="sub"></span></h1>
  <div class="sub" id="head">connecting…</div>
  <div class="grid">
    <div class="panel"><h2>Runner slots <span id="busycount"></span></h2>
      <div class="slots" id="slots"></div>
      <div class="foot" id="runnerfoot"></div></div>

    <div class="panel"><h2>Today</h2>
      <div class="stat">
        <div><div class="k">jobs</div><div class="v" id="jobs">–</div></div>
        <div><div class="k">ok</div><div class="v ok" id="ok">–</div></div>
        <div><div class="k">failed</div><div class="v bad" id="fail">–</div></div>
        <div><div class="k">min saved</div><div class="v" id="min">–</div></div>
      </div>
      <h2 style="margin-top:14px">Jobs / hour (UTC)</h2>
      <canvas id="spark" width="600" height="46"></canvas></div>

    <div class="panel" id="billingpanel" style="display:none"><h2>Cloud minutes <span id="billmonth" class="sub"></span></h2>
      <div class="row"><span>cloud minutes</span><span class="big" id="cloudmin">–</span></div>
      <div class="row"><span>included quota absorbed</span><span id="incmin">–</span></div>
      <div class="row"><span>overage minutes</span><span id="overmin">–</span></div>
      <div class="row" style="margin-top:10px"><span>spend this month</span><span class="big" id="netusd">–</span></div>
      <div class="row"><span>of gross cloud value</span><span id="billusd">–</span></div>
      <div id="skurows"></div>
      <h2 style="margin-top:14px">Today: home vs cloud</h2>
      <div class="row"><span>home (free)</span><span id="homemin">–</span></div>
      <div class="row"><span>cloud (billed)</span><span id="hostedmin">–</span></div>
      <div class="row"><span>on cloud right now</span><span id="cloudnow">–</span></div>
      <div class="bar"><i id="homebar" style="width:0;background:var(--accent)"></i></div>
      <h2 style="margin-top:14px">Subscription pace</h2>
      <canvas id="budget" width="600" height="120" title="click to enlarge"></canvas>
      <div id="zoom"><div class="box"><h2>Subscription pace · daily and cumulative</h2><canvas id="budgetBig" width="1200" height="520"></canvas><div class="foot">green = under budget that day, red = over · line = cumulative stand around zero · click or Esc to close</div></div></div>
      <div class="foot" id="budgettxt"></div>
      <div class="row" style="margin-top:12px"><a class="btn" href="/details">daily minutes &#8594;</a><a class="btn" href="/minutes">forecast &#8594;</a></div>
      <div class="foot" id="toprepo"></div></div>

    <div class="panel"><h2>Running now</h2>
      <div id="running"><div class="sub">idle — nothing building</div></div>
      <div class="foot"><span style="color:var(--ok)">●</span> home runner &nbsp; ☁ GitHub-hosted (doesn't use your slots)</div></div>

    <div class="panel" id="healthpanel" style="display:none"><h2>Health <span id="healthcount"></span></h2>
      <div id="health"></div></div>
    <div class="panel"><h2>CPU</h2>
      <div class="row"><span>overall</span><span class="big" id="cpupct">–</span></div>
      <div class="cores" id="cores"></div></div>

    <div class="panel"><h2>Memory &amp; Network</h2>
      <div class="row"><span id="memtxt">memory</span><span id="mempct">–</span></div>
      <div class="bar"><i id="membar" style="width:0;background:var(--accent)"></i></div>
      <div class="row" style="margin-top:12px"><span>net ↓</span><span id="rx">–</span></div>
      <div class="row"><span>net ↑</span><span id="tx">–</span></div></div>

    <div class="panel"><h2>Load &amp; Disk I/O</h2>
      <div class="row"><span id="loadtxt">load avg (1·5·15)</span><span id="load">–</span></div>
      <div class="bar"><i id="loadbar" style="width:0;background:var(--accent)"></i></div>
      <div class="row" style="margin-top:12px"><span>disk read</span><span id="dr">–</span></div>
      <div class="bar"><i id="drbar" style="width:0;background:var(--ok)"></i></div>
      <div class="row" style="margin-top:8px"><span>disk write</span><span id="dw">–</span></div>
      <div class="bar"><i id="dwbar" style="width:0;background:var(--busy)"></i></div></div>

    <div class="panel" id="gpupanel"><h2>GPU</h2><div id="gpus"></div></div>
  </div>
  <div class="foot" id="foot"></div>

<script>
const $=id=>document.getElementById(id);
function col(p){return p<50?'var(--ok)':p<85?'var(--busy)':'var(--bad)';}
function human(b){b*=1;const u=['B','K','M','G'];let i=0;while(b>=1024&&i<3){b/=1024;i++;}return b.toFixed(b<10&&i?1:0)+u[i]+'/s';}
function dur(s){s|=0;const m=(s/60)|0;return m?m+'m'+String(s%60).padStart(2,'0')+'s':s+'s';}
function fmtMin(m){m=Math.round(m||0);return m>=60?(m/60).toFixed(1)+'h':m+'m';}

function drawSpark(data){
  const c=$('spark'),x=c.getContext('2d'),W=c.width,H=c.height;
  x.clearRect(0,0,W,H);const n=data.length,max=Math.max(1,...data),bw=W/n;
  for(let i=0;i<n;i++){const h=data[i]/max*(H-4);
    x.fillStyle=data[i]?'var(--accent)':'#30363d';
    x.fillStyle=data[i]?getComputedStyle(document.body).getPropertyValue('--accent'):'#30363d';
    x.fillRect(i*bw+1,H-h,bw-2,h||1);}
}

let budgetData=null;
function drawBudget(b,id='budget'){
  if(id==='budget')budgetData=b;
  const c=$(id);if(!c)return;const x=c.getContext('2d'),W=c.width,H=c.height;
  x.clearRect(0,0,W,H);
  if(!b||!b.series||!b.series.length)return;
  const css=n=>getComputedStyle(document.body).getPropertyValue(n).trim();
  const ok=css('--ok')||'#3fb950', bad=css('--bad')||'#f85149', fg=css('--fg')||'#e6edf3', dimv=css('--dim')||'#8b949e';
  // per day: budget minus what was spent that day (green = under, red = over);
  // the stand is the running sum of those daily deltas, drawn around a horizontal zero line
  const bpd=b.included/b.days_in_month, bw=W/b.days_in_month;
  const daily=[], stand=[];
  let prev=0, st=0;
  b.series.forEach((v)=>{const d=bpd-(v-prev); prev=v; st+=d; daily.push(d); stand.push(st);});
  const amp=Math.max(1,...daily.map(Math.abs),...stand.map(Math.abs));
  const mid=H/2, scale=(H/2-4)/amp, yOf=v=>mid-v*scale;
  x.strokeStyle=dimv;x.lineWidth=1;x.beginPath();x.moveTo(0,mid);x.lineTo(W,mid);x.stroke();
  x.globalAlpha=0.55;
  daily.forEach((d,i)=>{const y0=yOf(0), y1=yOf(d);
    x.fillStyle=d>=0?ok:bad;
    x.fillRect(i*bw+1,Math.min(y0,y1),bw-2,Math.max(1,Math.abs(y1-y0)));});
  x.globalAlpha=1;
  x.strokeStyle=fg;x.lineWidth=1.8;x.beginPath();
  stand.forEach((v,i)=>{const px=i*bw+bw/2, py=yOf(v); i?x.lineTo(px,py):x.moveTo(px,py);});
  x.stroke();
  const last=stand[stand.length-1];
  x.fillStyle=last>=0?ok:bad;x.beginPath();
  x.arc((stand.length-1)*bw+bw/2,yOf(last),3,0,2*Math.PI);x.fill();
}
function openBudgetZoom(){
  if(!budgetData)return;
  $('zoom').classList.add('on');drawBudget(budgetData,'budgetBig');
}
function closeBudgetZoom(){$('zoom').classList.remove('on');}
$('budget').addEventListener('click',openBudgetZoom);
$('zoom').addEventListener('click',closeBudgetZoom);
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeBudgetZoom();});

async function tick(){
  let d;try{d=await (await fetch('/api/stats')).json();}catch(e){$('head').textContent='server unreachable';return;}
  $('pool').textContent=d.org?('· '+d.org+' · '+(d.repos.length>3?d.repos.length+' repos':d.repos.join(', '))):'· system monitor';
  const rn=d.runners;
  const t0=new Date(d.ts*1000).toLocaleTimeString();
  $('head').textContent=d.org?(rn.busy+' of '+rn.online+' runners busy · '+t0)
    :('system & GPU monitor · '+t0);
  $('busycount').textContent='('+rn.busy+'/'+rn.online+')';
  // slots
  $('slots').innerHTML=rn.list.map(s=>{
    const cls=s.busy?'bz':(s.status==='online'?'onl':'idle');
    const lbl=s.busy?'BUSY':(s.status==='online'?'idle':s.status);
    const j=s.job;
    const info=j?`<div class="nm" style="color:var(--fg)">${j.repo}${j.pr?` <a href="https://github.com/${j.full_repo}/pull/${j.pr}" target="_blank" rel="noopener" style="color:var(--accent)">#${j.pr}</a>`:''}${j.merging?' <b style="color:var(--busy)">merging</b>':''}<br>${j.job||j.name}${j.step?`<br>▸ ${j.step}`:''}</div>`
      :(s.busy?'<div class="nm">job not in tracked repos</div>':'');
    return `<div class="slot ${cls}"><span class="dot"></span><b>${lbl}</b>${info}<div class="nm">${s.name}</div></div>`;}).join('')
    || '<div class="sub">'+(d.org?'no runners registered':'set ORG + REPOS env to track runners')+'</div>';
  $('runnerfoot').textContent=(d.org&&!rn.online)?'(cannot reach gh api — check `gh auth status`)':'';
  // health
  const hs=d.health||[];
  $('healthpanel').style.display=hs.length?'':'none';
  if(hs.length){
    const up=hs.filter(h=>h.status==='up').length;
    $('healthcount').textContent='('+up+'/'+hs.length+' up)';
    const groups={};hs.forEach(h=>(groups[h.group]=groups[h.group]||[]).push(h));
    const lbl={up:'UP',down:'DOWN',degraded:'FAILING',pending:'…'};
    $('health').innerHTML=Object.keys(groups).map(g=>`${g?`<div class="hgroup">${g}</div>`:''}<div class="hblocks">`
      +groups[g].map(h=>`<div class="hb ${h.status}" title="${h.url}"><b class="${h.status}">${lbl[h.status]||h.status}</b> ${h.name}
        <div class="t">${h.status==='up'?(h.ms+' ms · '+h.code):(h.error||'checking')}</div>
        <div class="t">${h.since&&h.status!=='pending'?(h.status==='up'?'up ':'down ')+dur(Math.floor(Date.now()/1000-h.since)):''}</div></div>`).join('')
      +'</div>').join('');}
  // today
  const t=d.runs.today;
  $('jobs').textContent=t.count;$('ok').textContent=t.success;$('fail').textContent=t.failure;
  $('min').textContent=t.minutes;
  drawSpark(d.runs.per_hour);
  // cloud billing
  const b=d.billing;
  $('billingpanel').style.display=b?'':'none';
  if(b){
    const mins=b.minutes||{};
    const total=Math.round((mins.linux||0)+(mins.windows||0)+(mins.macos||0));
    $('billmonth').textContent='· '+b.month;
    $('cloudmin').textContent=total.toLocaleString();
    $('incmin').textContent=Math.round(b.included_minutes).toLocaleString()+' min';
    $('overmin').textContent=Math.max(0,Math.round(total-b.included_minutes)).toLocaleString()+' min';
    $('netusd').textContent='$'+b.net_usd.toFixed(2);
    $('netusd').style.color=b.net_usd>0?'var(--bad)':'var(--ok)';
    $('billusd').textContent='$'+b.gross_usd.toFixed(2)+' gross · $'+b.included_usd.toFixed(2)+' absorbed';
    const skuNames={linux:'Linux ×1',windows:'Windows ×2',macos:'macOS ×10'};
    $('skurows').innerHTML=['linux','windows','macos'].filter(k=>mins[k]).map(k=>
      `<div class="row"><span>${skuNames[k]}</span><span>${Math.round(mins[k]).toLocaleString()} min</span></div>`).join('');
    const th=t.home_minutes||0,tc=t.hosted_minutes||0;
    $('homemin').textContent=fmtMin(th);
    $('hostedmin').textContent=fmtMin(tc)+(tc>0?' (cloud)':'');
    const cn=d.runs.cloud_now||{jobs:0,minutes:0};
    $('cloudnow').textContent=cn.jobs?(cn.jobs+' job'+(cn.jobs>1?'s':'')+' · '+Math.round(cn.minutes).toLocaleString()+' min burning'):'none';
    $('homebar').style.width=(100*th/Math.max(1,th+tc))+'%';
    $('homebar').style.background=th+tc?'var(--accent)':'var(--line)';
    drawBudget(b.budget);
    const bg=b.budget;
    if(bg){
      $('budgettxt').textContent='day '+bg.day+'/'+bg.days_in_month+' · '
        +bg.used.toLocaleString()+' of '+bg.included.toLocaleString()+' min used ('
        +Math.round(100*bg.used/bg.included)+'%) · pace '+bg.pace.toLocaleString()+' min ('
        +Math.round(100*bg.used/bg.pace)+'%)';
      $('budgettxt').style.color=bg.state==='under'?'var(--ok)':'var(--bad)';
    }
    $('toprepo').textContent=b.top&&b.top.length?('cloud minutes by repo: '+b.top.map(r=>r[0]+' '+Math.round(r[1]).toLocaleString()).join(' · ')):'';
  }
  // running
  const ip=d.runs.in_progress;
  const hosted=ip.filter(j=>j.home===false), mine=ip.filter(j=>j.home!==false);
  const prLink=j=>j.pr?`<a href="https://github.com/${j.full_repo}/pull/${j.pr}" target="_blank" rel="noopener" style="color:var(--accent)">#${j.pr}</a>`:'';
  const hostedHtml=hosted.length?`<div class="t" style="margin-top:10px">☁ ${hosted.length} GitHub-hosted (no slot used)</div>`
    +hosted.slice(0,6).map(j=>`<div class="t" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${j.repo} ${prLink(j)} · ${j.job||j.name} · ${dur(j.elapsed)}</div>`).join('')
    +(hosted.length>6?`<div class="t">+${hosted.length-6} more</div>`:''):'';
  $('running').innerHTML=(mine.length?mine.map(j=>{
    const loc = j.home===true
      ? `<span style="color:var(--ok)">● ${j.runner||'home'}</span>`
      : j.home===false
        ? `<span style="color:var(--dim)">☁ ${j.runner||'hosted'}</span>` : '';
    const pr = j.pr ? `<a href="https://github.com/${j.full_repo}/pull/${j.pr}" target="_blank" rel="noopener" style="color:var(--accent);font-weight:700">#${j.pr}</a>` : '<span class="t">(no PR)</span>';
    const mg = j.merging ? ' <b style="color:var(--busy)">merging</b>' : '';
    const step = j.step ? `<div class="t">▸ ${j.step}</div>` : '';
    const bc = j.home===true ? 'var(--ok)' : j.home===false ? 'var(--dim)' : 'var(--busy)';
    const br = j.branch.length>40 ? j.branch.slice(0,40)+'…' : j.branch;
    return `<div class="job" style="border-left-color:${bc}">
       <b>${j.repo}</b> ${pr}${mg} · ${j.job||j.name}
       <div class="t">${j.name} · ${br}</div>
       <div class="t">${j.status} · ${dur(j.elapsed)}${loc?(' · '+loc):''}</div>${step}</div>`;}).join('')
    :'<div class="sub">no jobs on your runners</div>')+hostedHtml;
  // cpu
  $('cpupct').textContent=d.cpu.overall.toFixed(0)+'%';
  $('cpupct').style.color=col(d.cpu.overall);
  $('cores').innerHTML=d.cpu.cores.map(p=>
    `<div class="core" title="${p}%"><i style="height:${p}%;background:${col(p)}"></i></div>`).join('');
  // mem
  const m=d.mem;$('memtxt').textContent=`memory ${(m.used_mb/1024).toFixed(1)}/${(m.total_mb/1024).toFixed(1)} GB`;
  $('mempct').textContent=m.pct+'%';$('membar').style.width=m.pct+'%';$('membar').style.background=col(m.pct);
  $('rx').textContent=human(d.net.rx_bps);$('tx').textContent=human(d.net.tx_bps);
  // load & disk
  const L=d.load;
  $('load').textContent=L.l1.toFixed(2)+' · '+L.l5.toFixed(2)+' · '+L.l15.toFixed(2);
  const lp=Math.min(100,100*L.l1/L.cores);
  $('loadbar').style.width=lp+'%';$('loadbar').style.background=col(lp);
  // disk bars scale to a rolling 200 MB/s ceiling so movement is visible
  const cap=200*1048576;
  $('dr').textContent=human(d.disk.read_bps);$('dw').textContent=human(d.disk.write_bps);
  $('drbar').style.width=Math.min(100,100*d.disk.read_bps/cap)+'%';
  $('dwbar').style.width=Math.min(100,100*d.disk.write_bps/cap)+'%';
  // gpu
  if(d.gpu){$('gpupanel').style.display='';
    $('gpus').innerHTML=d.gpu.map(g=>{const mp=g.mem_total?100*g.mem_used/g.mem_total:0;return`
      <div class="row"><span>${g.name}</span><span>${g.temp}°C</span></div>
      <div class="row"><span>util</span><span>${g.util}%</span></div>
      <div class="bar"><i style="width:${g.util}%;background:var(--gpu)"></i></div>
      <div class="row" style="margin-top:8px"><span>vram ${(g.mem_used/1024).toFixed(1)}/${(g.mem_total/1024).toFixed(1)} GB</span><span>${mp.toFixed(0)}%</span></div>
      <div class="bar"><i style="width:${mp}%;background:var(--gpu)"></i></div>`;}).join('');
  }else{$('gpupanel').style.display='none';}
  $('foot').textContent='refresh 1.5s · gh cached · :'+location.port;
}
tick();setInterval(tick,1500);
</script>
</body></html>"""

DETAILS = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cloud minutes — daily details</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --line:#21262d; --fg:#e6edf3; --dim:#8b949e;
    --accent:#2f81f7; --ok:#3fb950; --busy:#d29922; --bad:#f85149;
  }
  *{box-sizing:border-box}
  body{margin:0 auto;max-width:720px;background:var(--bg);color:var(--fg);
    font:14px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:20px 16px}
  h1{font-size:16px;margin:0 0 2px;letter-spacing:.5px}
  a{color:var(--accent);text-decoration:none}
  .sub{color:var(--dim);font-size:12px;margin-bottom:14px}
  .tbl{width:100%;border-collapse:collapse;font-size:13px}
  .tbl th{color:var(--dim);font-weight:600;text-align:right;padding:4px 6px;border-bottom:1px solid var(--line)}
  .tbl th:first-child{text-align:left}
  .tbl td{padding:4px 6px;text-align:right;border-bottom:1px solid var(--line)}
  .tbl td:first-child{text-align:left;color:var(--dim)}
  .foot{color:var(--dim);font-size:12px;margin-top:14px}
  @media (prefers-color-scheme:light){:root:not([data-theme]){
    --bg:#f6f8fa;--panel:#fff;--line:#d0d7de;--fg:#1f2328;--dim:#656d76}}
</style></head>
<body>
  <h1>CLOUD MINUTES <span id="head" class="sub"></span></h1>
  <div class="sub"><a href="/">&#8592; dashboard</a> &nbsp;<span id="sub"></span></div>
  <table class="tbl" id="t"></table>
  <div class="foot" id="foot"></div>
<script>
const $=id=>document.getElementById(id);
async function tick(){
  let d;try{d=await (await fetch('/api/stats')).json();}catch(e){$('head').textContent='server unreachable';return;}
  const b=d.billing;
  if(!b||!b.table){$('t').innerHTML='<tr><td style="text-align:left">no billing data yet — the background fetch has not landed</td></tr>';return;}
  const tb=b.table, bg=b.budget||{}, mins=b.minutes||{};
  const total=Math.round((mins.linux||0)+(mins.windows||0)+(mins.macos||0));
  const cn=d.runs&&d.runs.cloud_now;
  $('head').textContent='· '+tb.month;
  $('sub').textContent=total.toLocaleString()+' cloud min · $'+(b.net_usd||0).toFixed(2)+' spend'
    +(bg.included?' · '+Math.round(100*(bg.used||0)/bg.included)+'% of '+bg.included.toLocaleString()+' included':'')
    +' · '+(cn&&cn.jobs?cn.jobs+' cloud job'+(cn.jobs>1?'s':'')+' running ('+Math.round(cn.minutes).toLocaleString()+' min now)':'no cloud jobs running now')
    +(bg.state?' · '+(bg.state==='under'?'under':'OVER')+' pace':'');
  $('sub').style.color=bg.state==='over'?'var(--bad)':'var(--dim)';
  let cc=0,hc=0;
  const cell=v=>v==null?'&#8942;':Math.round(v).toLocaleString();   // minutes, same unit as cloud
  const rows=tb.rows.map(r=>{cc=r[2];hc=r[4];
    return '<tr><td>'+r[0]+'</td><td>'+Math.round(r[1]).toLocaleString()+'</td><td>'
      +Math.round(r[2]).toLocaleString()+'</td><td>'+cell(r[3])+'</td><td>'+cell(r[4])+'</td></tr>';
  }).join('');
  const tot='<tr style="border-top:2px solid var(--line)"><td>&#931;</td><td></td><td>'
    +Math.round(cc).toLocaleString()+'</td><td></td><td>'+cell(hc)+'</td></tr>';
  $('t').innerHTML='<tr><th>day</th><th>cloud</th><th>cloud &#931;</th><th>home</th><th>home &#931;</th></tr>'+rows+tot;
  $('foot').textContent='refresh 60s · '+new Date(d.ts*1000).toLocaleTimeString();
}
tick();setInterval(tick,60000);
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass  # quiet

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/stats"):
            try:
                body = json.dumps(collect()).encode()
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode()
            self._send(200, body, "application/json")
        elif self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif self.path in ("/details", "/details.html"):
            self._send(200, DETAILS.encode(), "text/html; charset=utf-8")
        elif self.path.split("?")[0] in ("/minutes", "/minutes.html"):
            try:
                with open(MINUTES_PAGE, "r", encoding="utf-8") as fh:
                    page = fh.read()
            except OSError:
                self._send(404, b"minutes_page.html missing", "text/plain")
                return
            try:   # inline the data so the first paint needs one request; the page still refreshes itself
                import minutes_db
                data = json.dumps(minutes_db.payload()).replace("</", "<\\/")
                page = page.replace("/*__MINUTES_DATA__*/null", data, 1)
            except Exception:
                pass
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif self.path.startswith("/api/minutes"):
            try:
                import minutes_db          # local module: SQLite history written by its 6-hourly timer
                body = json.dumps(minutes_db.payload()).encode()
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode()
            self._send(200, body, "application/json")
        else:
            self._send(404, b"not found", "text/plain")


def main():
    # prime the delta-based readers so the first paint has data
    read_cpu()
    read_net()
    read_disk()
    threading.Thread(target=_health_loop, daemon=True).start()
    threading.Thread(target=_attribute_loop, daemon=True).start()
    threading.Thread(target=_billing_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Home-runner dashboard: http://{HOST}:{PORT}  (org={ORG} repos={','.join(REPOS)})")
    print(f"alerting: {'configured' if _alert_credentials() else 'not configured'} (PUSHOVER_DIR={PUSHOVER_DIR})")
    print("Ctrl-C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    if "--test-alert" in sys.argv:
        creds = _alert_credentials()
        if creds is None:
            print(f"alerting not configured: need 30-char app-token and user-key in {PUSHOVER_DIR}")
            sys.exit(1)
        ok = _send_pushover(creds[0], creds[1], f"apps {ALERT_LABEL}: test",
                            f"{ALERT_LABEL}: test alert from the dashboard health checks.", 0)
        print("test alert delivered" if ok else "test alert not delivered")
        sys.exit(0 if ok else 1)
    main()
