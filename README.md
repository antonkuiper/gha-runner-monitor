# gha-runner-monitor

A single-file, dependency-free live dashboard for a machine that runs
**self-hosted GitHub Actions runners**. It fuses two views into one browser page:

- **System & GPU load** — per-core CPU, memory, network, disk I/O, load average,
  and (if present) NVIDIA GPU utilization / VRAM / temperature. The btop/nvtop part.
- **Runner activity** — a tile per runner slot (idle / **busy** / offline), the jobs
  running *right now* with live elapsed time, today's job count with pass/fail, the
  build-minutes run on your own hardware, and a jobs-per-hour sparkline.

It is one Python file using only the standard library — no `pip install`, no build
step, no database. The web page (HTML/CSS/JS) is inlined in the same file.

## Requirements

- **Python 3.8+** (standard library only)
- **Linux** — system metrics are read from `/proc` (`/proc/stat`, `/proc/meminfo`,
  `/proc/net/dev`, `/proc/diskstats`, `/proc/loadavg`)
- *Optional:* `nvidia-smi` on `PATH` — the GPU panel appears only when it's available
- *Optional:* the [`gh` CLI](https://cli.github.com/), authenticated — needed only for
  the runner/job panels

## Quick start

```bash
# pure system + GPU monitor (no GitHub needed)
python3 dashboard.py

# light up the runner panels
ORG=my-org REPOS="my-org/repo-a,my-org/repo-b" python3 dashboard.py
```

Then open **http://localhost:8787**. `Ctrl-C` to stop.

Without `ORG`/`REPOS` it runs as a plain system/GPU monitor. Set them to pull runner
and job data via `gh` (so you must be signed in with `gh auth login`, with a token that
can read the org's runners and the repos' Actions runs).

## Configuration

All configuration is via environment variables:

| Variable | Default | Meaning |
|----------|---------|---------|
| `PORT` | `8787` | Port to serve on |
| `HOST` | `127.0.0.1` | Bind address (keep it local unless you know what you're doing) |
| `ORG` | *(unset)* | GitHub org whose self-hosted runners to show |
| `REPOS` | *(unset)* | Comma-separated `owner/repo` list to count jobs for; if unset, all non-archived repos in `ORG` are tracked |
| `RUNNERS_TTL` | `15` | Seconds between runner-status polls |
| `RUNS_TTL` | `45` | Seconds between workflow-run polls |
| `BILLING_TTL` | `300` | Seconds between cloud-billing polls (GitHub-hosted minutes and spend) |
| `BUDGET_MINUTES` | `50000` | Included runner minutes your plan provides per month (the pace target) |
| `PUSHOVER_DIR` | `pushover/` next to `dashboard.py` | Directory with `app-token` and `user-key` files for alerting |
| `ALERT_LABEL` | `anton-kvm` | Host label prefixed into alert titles and messages |
| `ALERT_REALERT_SECONDS` | `21600` (6 h) | Re-send a still-down check's alert after this long |

### Why two refresh cadences

System and GPU stats are read locally and cheaply, so the page refreshes them every
1.5 s. GitHub data goes through the `gh` CLI, so it's **cached** and refreshed at most
every `RUNNERS_TTL` / `RUNS_TTL` seconds. This keeps the dashboard lively without
burning through your GitHub API rate limit, no matter how many browser tabs watch it.

## Cloud minutes & spend

The **Cloud minutes** panel compares what ran on your self-hosted runners (free)
against **GitHub-hosted** runners, where your plan's included minutes and your
wallet apply:

- **This month** comes from the org's billing usage endpoints
  (`organizations/{org}/settings/billing/usage[summary]`, polled every `BILLING_TTL`,
  default 5 min). It shows cloud minutes per OS (already multiplier-adjusted:
  Linux ×1, Windows ×2, macOS ×10), how many of them your included quota absorbed,
  the overage minutes, and the money: gross cloud value, what the plan absorbed,
  and the **net amount you pay**. Storage (GB-hours) is metered separately. The
  per-repo usage rows name where the minutes went — the panel lists the top three
  repos of the month.
- **Today: home vs cloud** attributes today's completed jobs by their runner
  labels (one jobs call per run per day, cached), so you see the split of
  compute that cost nothing against compute billed against the quota. A
  background queue drains the attribution off the scan path, so the split
  fills in within a minute or two of startup while page loads stay fast.

Self-hosted minutes never appear in GitHub's billing: they are free, which is why
the home side is measured from job data instead.

**Subscription pace** answers "will we fit the plan?": past days are read once
per day from the billing API's daily rows and cached in `billing-history.json`;
today is the live month-to-date total. Each day is drawn against the linear
allowance (`BUDGET_MINUTES × day / days-in-month`): green while under the pace,
red once over. The budget is env-configurable because the right number lives in
your GitHub billing settings, not in this repo — if a month shows an overage
bill, compare `included_minutes` used with the quota shown there and adjust
`BUDGET_MINUTES` to match.

The **Daily minutes** table underneath lists every day of the month with its
cloud minutes, running cloud total, home-runner minutes, and running home
total — it lives on a dedicated **/details** page (linked from a *daily
minutes* button in the panel) so the numbers stay readable, and refreshes
itself every minute with a month-totals row. Cloud days come from the billing
backfill; home days are backfilled job-by-job (runs created that day, completed
jobs on home labels) with the same math as the live today split — so the two
columns measure the same thing. Both backfills run on a background thread
(publishing the fast cloud numbers first), so page loads never wait on them; a
cold start fills the home column newest-first over roughly half an hour, one
resumable day at a time, and after that only each new yesterday costs a few
minutes.

## Run it as a service (systemd user unit)

```ini
# ~/.config/systemd/user/gha-runner-monitor.service
[Unit]
Description=GitHub Actions runner monitor
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /path/to/gha-runner-monitor/dashboard.py
Restart=on-failure
RestartSec=3
Environment=PORT=8787
Environment=ORG=my-org
Environment=REPOS=my-org/repo-a,my-org/repo-b

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now gha-runner-monitor
# to survive reboots without logging in:  sudo loginctl enable-linger "$USER"
```

A ready-to-edit copy lives at [`contrib/gha-runner-monitor.service`](contrib/gha-runner-monitor.service).

## Health blocks

List URLs to probe in `checks.json` (next to `dashboard.py`, or set `CHECKS_FILE`). Each entry becomes a
block in the **Health** panel, grouped by `group`. Edits are picked up within a second, no restart needed.

```json
[
  {"name": "API", "group": "Production", "url": "https://api.amfelt.com/healthz"},
  {"name": "Site", "group": "Production", "url": "https://amfelt.com/", "expect": [200, 401]}
]
```

| Field | Default | Meaning |
|---|---|---|
| `url` | *(required)* | `http(s)://` URL to GET |
| `name`, `group` | url, none | label and section heading |
| `expect` | any 2xx/3xx | status code or list of codes that count as up |
| `contains` | *(none)* | text that must appear in the first 64 KB of the body |
| `timeout` | `5` | seconds |
| `interval` | `30` | seconds between probes |
| `fails` | `2` | consecutive failures before a block turns DOWN (one failure shows FAILING) |
| `page` | *(off)* | `true` sends Pushover alerts when the block turns DOWN and a recovery note when it is UP again |

Probes run on a background thread, from this machine, and cost no GitHub API quota.

## Pushover alerts (optional)

Checks are silent by default. A check with `"page": true` pages when it turns DOWN
(only after its own `fails` threshold, so one dropped request never pages), re-sends
the alert every `ALERT_REALERT_SECONDS` while it stays down, and sends one recovery
note when it passes again. Alerts go out at Pushover priority 1 (high), recoveries at
priority 0.

Credentials live in `PUSHOVER_DIR` as two files, `app-token` and `user-key`, each a
single 30-character line — the same Pushover application token and group (or user) key
the home-runner controller's `install-pushover` installs. Keep them `chmod 600`; the
directory is gitignored. Missing or malformed credentials send nothing and never fail
a check — the startup line and the service log state whether alerting is configured.

```bash
printf '%s' 'APP_TOKEN' > pushover/app-token
printf '%s' 'GROUP_OR_USER_KEY' > pushover/user-key
chmod 600 pushover/app-token pushover/user-key
python3 dashboard.py --test-alert   # one test push to every group member's phone
```

Which checks page is a policy choice made in `checks.json`, not in code: this
deployment pages the five Production blocks and deliberately not Acceptance, so a
powered-down acc environment shows red on the dashboard without waking anyone. Flip
`"page": true` on an acc block if it must always be up.

## Security notes

- Binds to `127.0.0.1` by default — it is not exposed to your network.
- Contains **no credentials** unless alerting is enabled, and then only the two
  Pushover files in `PUSHOVER_DIR` (gitignored, keep them `chmod 600`). GitHub access
  is delegated entirely to your local `gh` CLI session.
- Runs read-only: it only *reads* metrics and the GitHub API; it never mutates anything.

## License

[MIT](LICENSE)

## Actions minutes forecast (`/minutes`)

`minutes_db.py` collects, every 6 hours, how many Actions minutes GitHub has billed this month
(per day and per repository, from the organization's billing usage API, read with your `gh` login)
together with the home-runner minutes this monitor measures (GitHub does not bill those). It
stores them in SQLite (`minutes.db`, next to the script) with one snapshot row per collection.

The monitor serves the result at <http://localhost:8787/minutes>: the day of the month the included
minutes run out at the last 7 full days' pace (above 31 good, 28–31 okay, 25–28 tight, below 25
bad, below 20 very bad), the month curve against the quota, minutes per day billed and at home,
how the forecast moved with each collection, how many minutes a day to move to home runners, and
which repositories use the billed minutes. The page is laid out for phones too.

```bash
python3 minutes_db.py collect     # one collection now
python3 minutes_db.py show        # print the current forecast
cp contrib/gha-minutes-collect.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now gha-minutes-collect.timer
```

Settings: `BUDGET_MINUTES` (included minutes a month, default 50000), `MINUTES_DB`, `ORG`,
`MONITOR_URL`. Overage is priced with the Linux per-minute price GitHub reports.

To reach the page from another device (VPN, Home Assistant), the monitor must listen on the LAN
(`HOST=0.0.0.0`) and the firewall must admit that device's subnet.
