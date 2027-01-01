#!/usr/bin/env python3
"""Daily fleet health check — verifies every scheduled automation ACTUALLY
produced data (not just green checkmarks — the 2026-07 CarMax incident ran
green for 17 days while writing nothing).

Runs ON THE MAC (launchd com.jalal.fleet-health, daily 5:00 AM with a 6:30 AM
retry slot — everything settled before wake-up) because only the Mac can see
all three worlds: local launchd stamps, GitHub Actions (gh CLI), and the live
sites. Outputs:
  1. The digest — handed SILENTLY to health-hub's Silent digest (the morning
     card's "🛠 Fleet health" button replays it; direct silent Telegram if the
     hand-off fails). ONE line when all is healthy; otherwise a full
     diagnostic block per failure, meant to be pasted verbatim into Claude.
  2. loud_alert() — from 06:25 only, ONE buzzing Telegram naming the rows
     still red after the 06:30 re-check, once per row per day. Rows the
     checker could not look at ("probe error") are listed apart.
  3. health.json committed+pushed — the cloud watchdog (notion_health.py via
     health.yml) stamps Notion and alerts if the Mac goes quiet or the
     morning card stops going out.

Reliability rules (the full reference is AGENTS.md §1):
  - Probes RAISE on infrastructure errors (network blips, gh/aws/launchctl
    failures, 5xx) and those get retried 3x with a pause. A probe that
    RETURNS False is real signal and is never retried.
  - lint_roster() refuses to run (exit 3 + 🚨) on a liveness-only row without
    weak_ok, a marker that matches anything, or a date token the probe
    cannot expand.
  - cli(): any crash or refusal sends a 🚨 and exits 3; run_health.sh alerts
    on any other nonzero exit (e.g. a SyntaxError before cli() exists).
  - --retry-slot (the 06:30 run) re-grades in digest mode (the default), and
    skips only after a direct send with no unbuzzed reds; a lock whose pid is
    alive makes it back off. --force (run_health.sh) re-grades by day.
  - NOT a dry run: `python3 fleet_health.py` sends and pushes. Grade without
    side effects via run_checks() (AGENTS.md §1.5).
  - Failures carry failing_since across days, and the first healthy digest
    after a failure says what recovered.

Stdlib only (+ the gh CLI and git, both already on the Mac).
"""

import ast
import datetime
import json
import os
import re
import html as _html
import tempfile
import glob
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
HEALTH_FILE = os.path.join(REPO_DIR, "health.json")
LOCK_FILE = os.path.join(REPO_DIR, ".fleet_health.lock")
GH_USER = "jalalchowdhury1"
PROBE_ATTEMPTS = 3          # total tries for probes that raise (infra errors)
PROBE_RETRY_PAUSE_S = 20
LOCK_STALE_S = 2 * 3600     # a lock older than this is a crashed run, ignore
TELEGRAM_LIMIT = 4000       # hard cap is 4096; leave headroom for encoding

# Where launchd plists live on this Mac — tests monkeypatch this list to point
# at a temp dir instead of touching the real LaunchAgents folder.
LAUNCHD_PLIST_DIRS = [Path.home() / "Library/LaunchAgents", Path("/Library/LaunchDaemons")]

# ── probe implementations ───────────────────────────────────────────────────
# Contract: return (ok, detail). Raise on infrastructure trouble (gets
# retried); return False only for genuine data-level failure.

def _read(path) -> str:
    """Whole text file, handle closed (bare open().read() leaked one per probe)."""
    with open(path, errors="replace") as f:
        return f.read()


DATE_TOKENS = ("{today}", "{date}", "{weekday}", "{utctoday}", "{utcdate}")
# Probes whose log_grep expands DATE_TOKENS. Any other probe would search for the
# literal text "{date}" and could never match -- lint_roster refuses that.
TOKEN_PROBES = {"gh_run", "log_marker", "cloudwatch_marker"}


def _expand_dates(pattern, today=None):
    """{today} = today only; {date} = today|yesterday; {weekday} = today|the
    previous weekday. One helper for every probe (round 8: each probe used to
    expand its own subset, and {weekday} outside gh_run stayed literal).
    {utctoday} = the UTC date, for jobs that label their output by UTC date: the
    23:00 ET quiet run (3 Oct 2026) is already tomorrow in UTC, so {today} paged a
    healthy financial-dashboard-history. A caller-supplied `today` stands in for it.
    {utcdate} = UTC today|UTC yesterday (JAL-18, 19 Oct 2026): from 00:00 UTC (20:00
    EDT) until that UTC day's first run, the newest slot is still yesterday's, so
    {utctoday} paged financial-dashboard-history red every evening. It also takes
    UTC tomorrow (Watch a8e002bb, 2 Nov 2026): that job labels any run after 20:00 UTC
    as the NEXT UTC day's AM slot, so a cron GitHub ran 8.5 h late (22:30Z) printed
    "slot 2026-11-03-AM" on the 2nd and paged red until midnight UTC. No real run can
    print a tomorrow label before 20:00 UTC, so this adds no false green."""
    utc = today or datetime.datetime.now(datetime.timezone.utc).date()
    utc_yday = utc - datetime.timedelta(days=1)
    utc_tmrw = utc + datetime.timedelta(days=1)
    today = today or datetime.date.today()
    yday = today - datetime.timedelta(days=1)
    return (pattern.replace("{today}", today.isoformat())
            .replace("{utctoday}", utc.isoformat())
            .replace("{utcdate}", f"(?:{utc.isoformat()}|{utc_yday.isoformat()}|{utc_tmrw.isoformat()})")
            .replace("{weekday}", f"(?:{'|'.join(_weekday_dates(today))})")
            .replace("{date}", f"(?:{today.isoformat()}|{yday.isoformat()})"))


def _age_hours(ts: float) -> float:
    return (datetime.datetime.now().timestamp() - ts) / 3600


def _weekday_age_hours(ts: float, now: float = None) -> float:
    """Hours from ts to now that fall on Mon-Fri (local time) -- the age of a
    weekdays-only job's last run, with the weekend it legitimately skips left out.
    10 Oct 2026 audit: a flat 72 h (sized for Fri -> Mon) let a missed Tuesday stay
    green until Thursday evening."""
    now = datetime.datetime.now().timestamp() if now is None else now
    t, end = datetime.datetime.fromtimestamp(ts), datetime.datetime.fromtimestamp(now)
    total = 0.0
    while t < end:
        nxt = min(end, datetime.datetime.combine(t.date() + datetime.timedelta(days=1), datetime.time()))
        if t.weekday() < 5:
            total += (nxt - t).total_seconds()
        t = nxt
    return total / 3600


def _weekday_dates(today: datetime.date) -> list:
    """Today plus the most recent weekday before it — the `{weekday}` log_grep token,
    for weekday-only jobs whose newest output on a Sunday or Monday morning is Friday's."""
    prev = today - datetime.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= datetime.timedelta(days=1)
    return [today.isoformat(), prev.isoformat()]


_ZONED_STAMP = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d(?:\.\d+)?)?)\s*(Z|[+-]\d\d:?\d\d)$")


def _parse_stamp(raw):
    """"YYYY-MM-DD HH:MM" (or the same with a T) — and bare "YYYY-MM-DD".

    A date-only stamp parses as MIDNIGHT, so the age it reports is up to a day
    older than the truth. That is the safe direction (stricter, never laxer),
    but it means max_age_h for a date-only feed must budget an extra ~24 h.

    A stamp that names its zone ("…Z", "…+00:00", "…-0400") is converted to
    Mac-local time. Until 2026-09-26 the zone was cut off, so a UTC stamp read
    as local and every age came out 4-5 h too young (reddit-browser's live row
    said "-4h old"). Stamps without a zone are Mac-local, as before.
    """
    s = str(raw).strip().replace("T", " ")
    m = _ZONED_STAMP.match(s)
    if m:
        zone = m.group(2)
        zone = "+00:00" if zone == "Z" else (zone if ":" in zone else f"{zone[:3]}:{zone[3:]}")
        aware = datetime.datetime.fromisoformat(f"{m.group(1).replace(' ', 'T')}{zone}")
        return aware.astimezone().replace(tzinfo=None)
    for fmt, n in (("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    raise ValueError(f"unparseable timestamp {raw!r}")


def probe_web_fresh(url, json_key, max_age_h, rows_key=None, min_rows=None,
                    fail_key=None, fail_note_key=None, bypass_env=None, **_):
    """Fetch JSON and check a timestamp field is recent (data-level freshness).

    rows_key: grade the OLDEST per-row stamp under data[rows_key] instead of a
    top-level field. Use it whenever the job rewrites its output file on every
    run regardless of outcome — a top-level `updated` then measures only that
    the job WOKE UP, which is exactly how dhaka-hotels published a green row
    through five nights of zero scraped rates (2026-08-11 → 08-16: `updated`
    said today, every row's `checked` said Aug 10). The rule this file already
    states for launchd_exit — never grade a proxy for the thing you care about
    — applies just as much to a timestamp the job stamps unconditionally.

    fail_key (round 8): a top-level stamp of the job's newest FAILURE. Red when it
    is newer than json_key's stamp — the last thing the job tried did not work
    (health-hub: send_error_at vs send_ok_at; a blocked bot kept last_tick fresh).
    fail_note_key names a short reason field to quote.

    bypass_env (2026-09-27): env var holding a Vercel "Protection Bypass for
    Automation" secret, for sites behind Vercel Authentication (dhaka-flights was
    made login-only so the family's trip dates stop being public). Sent as the
    x-vercel-protection-bypass header; the value never appears in a detail line."""
    req = urllib.request.Request(url)
    if bypass_env:
        secret = os.environ.get(bypass_env)
        if not secret:
            return False, f"{bypass_env} not set (see run_health.sh)"
        req.add_header("x-vercel-protection-bypass", secret)
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode())
    if isinstance(data, list):          # a bare JSON array (wayback cal.json): json_key "[-1]" = its last element
        data = {"[-1]": data[-1] if data else None}
    # min_rows {list_key: floor} (red team 2026-09-27): a fresh top-level stamp on
    # a half-empty scrape is still a false green -- dhaka-flights published
    # flights=0 on 2026-08-23 with a brand-new `updated`. Floors sit far below
    # every healthy night, so only a broken scrape trips them.
    short = [f"{k}={len(data.get(k) or [])} (min {n})"
             for k, n in (min_rows or {}).items() if len(data.get(k) or []) < n]
    if short:
        return False, "fresh stamp but a scrape came back short: " + ", ".join(short)
    if rows_key:
        rows = data.get(rows_key) or []
        stamps = [str(row.get(json_key, "")) for row in rows
                  if isinstance(row, dict) and row.get(json_key)]
        if not stamps:
            return False, f"no {json_key!r} stamp on any {rows_key} row"
        raw = min(stamps, key=lambda s: _parse_stamp(s).timestamp())
        label = f"oldest of {len(stamps)} {rows_key}"
    else:
        if not data.get(json_key):      # carry the page's own error up (26 Dec: the Upstash cap hid behind this line)
            err = f": {str(data['error'])[:160]}" if data.get("error") else ""
            return False, f"no {json_key!r} in the response{err}"
        raw = str(data.get(json_key, ""))
        label = "data"
    ts = _parse_stamp(raw).timestamp()
    age = _age_hours(ts)
    if age < -1:        # red team 2026-09-27: a future stamp passed every age check
        return False, f"{label} stamp is {-age:.0f}h in the FUTURE ({json_key}={raw!r}) — clock/zone bug"
    ok = age <= max_age_h
    if ok and fail_key and data.get(fail_key):
        f_raw = str(data[fail_key])
        if _parse_stamp(f_raw).timestamp() > ts:
            why = str(data.get(fail_note_key) or "")[:90] if fail_note_key else ""
            return False, (f"newest attempt FAILED: {fail_key}={f_raw} is after "
                           f"{json_key}={raw}" + (f" ({why})" if why else ""))
    return ok, f"{label} {age:.0f}h old" + ("" if ok else
                                            f" (limit {max_age_h}h, raw {json_key}={raw!r})")


def probe_web_200(url, expect_text=None, bypass_env=None, **_):
    """HTTP 200 from the host we asked, optionally carrying expect_text.

    Red team round 4 (2026-09-12): urlopen FOLLOWS redirects, including to other
    hosts, and reports the final status. Verified: google.com -> www.google.com
    comes back 200. So a site that got Vercel Deployment Protection switched on
    -- a 302 into the vercel.com login page -- read HTTP 200 and stayed green
    while nobody could open it. The final URL must stay on the requested host.
    expect_text proves the right app answered, not a placeholder or a login wall.
    Still liveness: it cannot prove the page RUNS (a runtime JS error serves 200).
    """
    req = urllib.request.Request(url, method="GET")
    if bypass_env:                      # login-only Vercel site: see probe_web_fresh
        secret = os.environ.get(bypass_env)
        if not secret:
            return False, f"{bypass_env} not set (see run_health.sh)"
        req.add_header("x-vercel-protection-bypass", secret)
    try:
        r = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:     # a 4xx is the site's answer (27 Dec 2026): red, not "could not check"
        if e.code >= 500:
            raise
        return False, f"HTTP {e.code}"
    with r:
        want = urllib.parse.urlsplit(url).netloc
        got = urllib.parse.urlsplit(r.url).netloc
        if got != want:
            return False, f"HTTP {r.status} but redirected off-host to {got} (login wall?)"
        if r.status != 200:
            return False, f"HTTP {r.status}"
        if expect_text:
            body = r.read(500_000).decode("utf-8", "replace")
            if expect_text not in body:
                return False, f"HTTP 200 but {expect_text!r} not in page — wrong app or placeholder"
        return True, f"HTTP {r.status}" + (" + app shell" if expect_text else "")


def probe_local_stamp(path, max_age_h, **_):
    """Stamp file contains an ISO date written on success."""
    date = _read(os.path.expanduser(path)).strip()
    ts = datetime.datetime.strptime(date, "%Y-%m-%d").timestamp()
    age = _age_hours(ts)
    if age < -24:       # date-only = midnight, so "today" is 0..24 h old; beyond = future
        return False, f"stamp {date} is in the FUTURE — clock bug"
    ok = age <= max_age_h
    return ok, f"last success {date}" + ("" if ok else f" ({age/24:.1f}d ago)")


def probe_file_mtime(path, max_age_h, **_):
    """Freshness by file mtime, for jobs that write a log rather than a date stamp.
    Complements `launchd_exit`, which cannot see this: a job that exits 0 without
    doing anything (e.g. t7-drive-sync's deliberate `[ -d /Volumes/T7Files ] || exit 0`
    when the drive is unplugged) looks identical to a successful run."""
    p = os.path.expanduser(path)
    if not os.path.exists(p):
        return False, f"{path} missing (volume unmounted?)"
    age = _age_hours(os.path.getmtime(p))
    ok = age <= max_age_h
    return ok, (f"written {age:.0f}h ago" if ok
                else f"stale: last written {age/24:.1f}d ago (limit {max_age_h}h)")


def _plist_state(label) -> str:
    """"live" / "retired" / "missing" for a launchd label's plist on this Mac.

    Retiring a job here is done by `launchctl unload` + renaming its plist to
    `<label>.plist.retired` rather than deleting it (see
    com.jalal.supervisor.plist.retired) — so a label absent from `launchctl
    list` is not automatically a failure. This is what probe_launchd_exit and
    probe_launchd_running check before reporting "not loaded" as broken.
    """
    if any((d / f"{label}.plist").exists() for d in LAUNCHD_PLIST_DIRS):
        return "live"
    if any((d / f"{label}.plist.retired").exists() for d in LAUNCHD_PLIST_DIRS):
        return "retired"
    return "missing"


def _not_loaded_result(label):
    """(ok, detail) for a label missing from `launchctl list` — retired on
    purpose, still installed but not loaded, or actually gone. See
    _plist_state's docstring for the retirement convention."""
    state = _plist_state(label)
    if state == "retired":
        return True, (f"RETIRED — plist is {label}.plist.retired; "
                       "delete this row from fleet_health.py")
    if state == "live":
        found = next((d for d in LAUNCHD_PLIST_DIRS if (d / f"{label}.plist").exists()),
                     LAUNCHD_PLIST_DIRS[0])
        return False, (f"plist present but NOT LOADED — launchctl load "
                        f"{found / (label + '.plist')}")
    return False, (f"no {label}.plist in ~/Library/LaunchAgents — "
                    "job deleted? restore the plist or delete this row")


def probe_launchd_exit(label, **_):
    """launchctl list: second column = last exit status (0 = clean)."""
    p = subprocess.run(["launchctl", "list"], capture_output=True, text=True,
                       timeout=15)
    if p.returncode != 0:
        raise RuntimeError(f"launchctl list failed: {p.stderr.strip()[:120]}")
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == label:
            code = parts[1]
            return code == "0", f"last exit {code}"
    return _not_loaded_result(label)


def probe_launchd_running(label, error_log=None, **_):
    """An always-on daemon is actually ALIVE right now, not merely registered.

    `launchd_exit` is the wrong tool for a KeepAlive daemon: its second column
    is the LAST exit status, which stays "0" long after the process is gone, so
    a dead daemon reads exactly like a healthy one. The first column is the
    live PID, or "-" when nothing is running. That is the only column that
    distinguishes the two, so this probe reads that one.

    Added 2026-09-12. keepawake is the reason: it is a bare `caffeinate -s`
    holding the Mac out of sleep, and if it dies every overnight job in this
    roster silently stops happening. Nothing here noticed that, which made it
    the highest-leverage missing probe in the fleet.

    error_log (24 Dec 2026): the log of a loop that catches its own errors and lives on ('MM-DD HH:MM:SS error ...',
    local time). An error in each of the last three 5-minute stretches is a fault; a shorter blip is not.
    """
    p = subprocess.run(["launchctl", "list"], capture_output=True, text=True,
                       timeout=15)
    if p.returncode != 0:
        raise RuntimeError(f"launchctl list failed: {p.stderr.strip()[:120]}")
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == label:
            pid, code = parts[0], parts[1]
            if pid == "-":
                return False, f"NOT RUNNING (loaded, last exit {code})"
            if error_log:
                errs = {l[:11] for l in _read(os.path.expanduser(error_log)).splitlines() if l[14:21] == " error "}
                ago = lambda m: time.strftime("%m-%d %H:%M", time.localtime(time.time() - m * 60))
                if all(any(ago(m) in errs for m in range(b, b + 5)) for b in (0, 5, 10)):
                    return False, f"alive, pid {pid}, but only logging errors for 10+ min"
            return True, f"alive, pid {pid}"
    return _not_loaded_result(label)


# `--log-failed` keeps the failed job's *housekeeping* steps too, and those run
# last — so a naive tail shows git-credential cleanup instead of the error. This
# bit me on 2026-08-05: the leasehackr digest tailed 8 lines of `git config
# --unset` and hid the RuntimeError that actually explained the failure.
_CLEANUP_MARKER = re.compile(r"Post job cleanup|Cleaning up orphan processes")
_ERROR_SIGNATURE = re.compile(
    r"Traceback|RuntimeError|Exception|AssertionError|\bFAILED\b|fatal:|"
    r"Killed|OOM|No such file|Permission denied|Error:", re.I)
# Always the last line of a failed step and never informative on its own.
_GENERIC_ERROR = re.compile(r"##\[error\]Process completed with exit code")
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s*")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# GitHub renders a step's *echoed source* in cyan-bold. Those lines are the
# script, not its output, so `echo "Error: ..."` in a step that passed must
# never be mistaken for the cause of the failure.
_ECHOED_CMD = re.compile(r"\x1b\[36;1m")


def _failed_log_tail(repo, run_id, max_chars=1200, keep=14):
    """The failed step's real error — bounded, best-effort.

    Drops the post-job cleanup block, strips the ISO timestamp off each line
    (pure noise that ate most of the character budget), and keeps the last
    `keep` lines. If the run's first error signature scrolled off the top of
    that window, it is prepended so the digest never loses the actual cause.
    """
    try:
        p = subprocess.run(
            ["gh", "run", "view", str(run_id), "-R", f"{GH_USER}/{repo}",
             "--log-failed"],
            capture_output=True, text=True, timeout=120)
        # (is_echoed_source, cleaned_text) per line — the flag has to be read
        # off the raw line, before the ANSI colours are stripped for display.
        entries = [(_ECHOED_CMD.search(raw) is not None,
                    _ANSI.sub("", _LOG_TIMESTAMP.sub("", raw)).strip())
                   for raw in (l.split("\t")[-1].strip()
                               for l in p.stdout.splitlines() if l.strip())]
        cut = next((i for i, (_, l) in enumerate(entries)
                    if _CLEANUP_MARKER.search(l)), len(entries))
        entries = entries[:cut] or entries    # all-cleanup log → keep it anyway
        lines = [l for _, l in entries]
        window = lines[-keep:]
        cause = next((l for echoed, l in entries
                      if not echoed and _ERROR_SIGNATURE.search(l)
                      and not _GENERIC_ERROR.search(l)), None)
        if cause and cause not in window:
            window = [cause, "..."] + window
        tail = "\n".join(window)
        return tail[-max_chars:]
    except Exception:                        # noqa: BLE001 — log tail is a bonus
        return ""


GH_LOG_TRIES, GH_LOG_PAUSE_S = 4, 3


def _gh_run_log(repo, run_id):
    """`gh run view --log`, retried: GitHub's jobs API 502'd about half the calls on
    3 Dec 2026, and Watch's re-probe tries once — a single 502 kept a healthy
    ynab-budget-brief row red. Returns the last CompletedProcess."""
    for i in range(GH_LOG_TRIES):
        p = subprocess.run(["gh", "run", "view", str(run_id), "-R",
                            f"{GH_USER}/{repo}", "--log"],
                           capture_output=True, text=True, timeout=120)
        if p.returncode == 0 and p.stdout.strip():
            return p
        if i < GH_LOG_TRIES - 1:
            time.sleep(GH_LOG_PAUSE_S * (i + 1))
    return p


def probe_gh_run(repo, workflow, max_age_h, log_grep=None, expect_event=None,
                 no_rescue=False, rescue_max_failures=None, **_):
    """Latest workflow run: recent + successful; optionally grep the log for
    data-level markers proving real work happened, not just a green exit.

    `log_grep` is one regex or a list of them — ALL must match. Prefer markers
    that stay true on a legitimately quiet day: assert the pipeline ran ("across
    N regions"), not that the count was nonzero, or a slow source hands you a
    false alarm at 5 AM.

    A `{date}` in a pattern expands to today|yesterday, same as
    `probe_log_marker`. Use it whenever the marker carries the date of the data
    it produced: an unpinned `date=\\d{4}-\\d{2}-\\d{2}` proves only that the
    job printed A date, so a pipeline whose cron quietly stopped keeps passing
    on yesterday's marker until the run itself ages out of max_age_h.
    `{weekday}` widens that to today|the previous weekday, for weekday-only jobs.

    `expect_event` (One Clock, 2026-08-29) names the trigger that SHOULD be
    firing this workflow — "workflow_dispatch" for anything whose primary is now
    an AWS EventBridge schedule. Without it, an EventBridge that silently stops
    is INVISIBLE here: GitHub's demoted backstop cron still runs the job, the
    run is recent and green, and this probe reports healthy while the thing we
    migrated to is dead. That is exactly how the financial-telegram-bot Lambda
    stayed broken for two months behind a GHA backstop. A mismatch is reported
    as a WARN-style failure naming both events — the job itself is fine, the
    primary trigger is not.
    """
    p = subprocess.run(
        ["gh", "run", "list", "-R", f"{GH_USER}/{repo}", "--workflow", workflow,
         "--limit", "5", "--json", "status,conclusion,createdAt,databaseId,event"],
        capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh run list failed: {p.stderr.strip()[:150]}")
    runs = json.loads(p.stdout or "[]")
    if not runs:
        return False, "no runs found"
    run = runs[0]
    _rescue_note = None
    ts = datetime.datetime.strptime(run["createdAt"][:16], "%Y-%m-%dT%H:%M")
    age = _age_hours(ts.replace(tzinfo=datetime.timezone.utc).timestamp())
    # A run that started under an hour ago is just RUNNING, not hung. 2026-09-14: a
    # manual 09:30 fleet check landed seconds after One Clock's 09:30 dispatches and
    # paged two healthy repos as "likely HUNG". Grade the newest finished run instead.
    done = [r for r in runs[1:] if r.get("status") == "completed"]
    if run.get("status") != "completed" and age < 1 and done:
        run = done[0]
        ts = datetime.datetime.strptime(run["createdAt"][:16], "%Y-%m-%dT%H:%M")
        age = _age_hours(ts.replace(tzinfo=datetime.timezone.utc).timestamp())
    run_url = f"https://github.com/{GH_USER}/{repo}/actions/runs/{run['databaseId']}"
    # An in-progress run has conclusion "" — without this branch it rendered as
    # "last run  (1h ago)", which reads like a failure and hides the real story.
    # A hang needs the opposite remedy from a failure (cancel + find the wedged
    # step, vs read the log tail), and its log is not fetchable until it ends.
    if run.get("status") != "completed":
        return False, (f"still running {age:.0f}h (normal runs finish in minutes)"
                       f" — likely HUNG; cancel it to release the runner and"
                       f" expose the wedged step's log\nrun: {run_url}")
    if run["conclusion"] != "success":
        # One Clock made a job's newest run and its REAL run two different things.
        # With an AWS primary plus a demoted GitHub backstop, a redundant backstop
        # run can fail on its own (transient API blip) minutes-to-hours AFTER the
        # primary already did the work — newest-run grading then reports red on a
        # pipeline that is fine. Observed 2026-08-29: AWS stamped Notion at 15:27,
        # the 4h-late backstop cron hit a Notion TimeoutError at 17:03, row red.
        #
        # So: a failure is only downgraded when the work provably happened anyway —
        # a SUCCESS inside max_age_h, and (when expect_event is set) via the
        # PRIMARY trigger specifically. A genuinely broken job has no such success
        # and stays red, which is the case this must not soften.
        #
        # no_rescue (2026-09-12, red team). The rescue assumes every run of the
        # workflow does the SAME work. True for a redundant trigger, FALSE for a
        # workflow whose runs are distinct jobs -- financial-dashboard-history
        # takes an AM and a PM snapshot, and a failed PM was greening off the AM
        # run's log. Rows whose runs are not interchangeable must say so.
        rescue = None
        # rescue_max_failures (red team 2026-09-27): for a job whose runs are
        # separate cycles (reddit-backup every 3 h, the 30-min trading signal),
        # "an earlier run succeeded" also describes a job failing every OTHER
        # run. Past this many failed runs in the window it is flapping, not a
        # blip, and no rescue applies.
        if rescue_max_failures is not None:
            in_window = [r for r in runs if r.get("status") == "completed"
                         and _age_hours(datetime.datetime.strptime(r["createdAt"][:16], "%Y-%m-%dT%H:%M")
                                        .replace(tzinfo=datetime.timezone.utc).timestamp()) <= max_age_h]
            fails = sum(1 for r in in_window if r.get("conclusion") != "success")
            if fails > rescue_max_failures:
                tail = _failed_log_tail(repo, run["databaseId"])
                return False, (f"{fails} of the last {len(in_window)} runs failed — flapping, "
                               f"not a one-off blip\nrun: {run_url}"
                               + (f"\n{tail}" if tail else ""))
        if no_rescue:
            tail = _failed_log_tail(repo, run["databaseId"])
            return False, (f"last run {run['conclusion']} ({age:.0f}h ago); no_rescue "
                           f"-- an earlier run does different work here\nrun: {run_url}"
                           + (f"\n{tail}" if tail else ""))
        for r in runs[1:]:
            if r.get("conclusion") != "success":
                continue
            r_age = _age_hours(datetime.datetime.strptime(r["createdAt"][:16], "%Y-%m-%dT%H:%M")
                               .replace(tzinfo=datetime.timezone.utc).timestamp())
            if r_age > max_age_h:
                continue
            if expect_event and r.get("event") != expect_event:
                continue
            rescue = (r, r_age)
            break
        if rescue:
            r, r_age = rescue
            note = (f"newest run ({run.get('event', '?')}) {run['conclusion']} "
                    f"{age:.0f}h ago, but the {r.get('event', '?')} run {r_age:.0f}h "
                    f"ago succeeded — redundant-trigger blip, work was done")
            if log_grep:
                run, run_url, age = r, (f"https://github.com/{GH_USER}/{repo}"
                                        f"/actions/runs/{r['databaseId']}"), r_age
                _rescue_note = note
            else:
                return True, note
        else:
            detail = f"last run {run['conclusion']} ({age:.0f}h ago)\nrun: {run_url}"
            tail = _failed_log_tail(repo, run["databaseId"])
            if tail:
                detail += f"\nlog tail:\n{tail}"
            return False, detail
    if age > max_age_h:
        return False, (f"no run in {age/24:.1f}d (limit {max_age_h}h)"
                       f"\nlast run: {run_url}")
    # Trigger-provenance check. Deliberately placed AFTER age/conclusion: a job
    # that is failing or stale is the bigger story, and this must not mask it.
    #
    # Judge the WINDOW, not just the newest run. GitHub's demoted backstop cron
    # frequently lands hours late, so on a perfectly healthy day the newest run
    # is often the backstop even though EventBridge fired on time (measured
    # 2026-08-29: AWS ran mental-models at 04:10, GitHub's cron straggled in at
    # 11:36). Testing the newest run alone false-alarms constantly. What we
    # actually want to know is: did the primary fire AT ALL inside the window?
    if expect_event:
        seen = [r for r in runs
                if r.get("event") == expect_event
                and r.get("conclusion") == "success"
                and _age_hours(datetime.datetime.strptime(r["createdAt"][:16], "%Y-%m-%dT%H:%M")
                               .replace(tzinfo=datetime.timezone.utc).timestamp()) <= max_age_h]
        if not seen:
            events = ", ".join(sorted({r.get("event", "?") for r in runs})) or "none"
            return False, (
                f"no '{expect_event}' run in {max_age_h}h (saw: {events}) — the job "
                f"itself is fine, but its PRIMARY trigger (AWS EventBridge, One "
                f"Clock) has not fired; GitHub's demoted backstop cron is carrying "
                f"it. Check `aws scheduler get-schedule --name one-clock-*` and the "
                f"gh-dispatcher Lambda logs.\nlatest run: {run_url}")
    if log_grep:
        patterns = [log_grep] if isinstance(log_grep, str) else list(log_grep)
        # {today} pins to today alone, no buffer — same token probe_cloudwatch_marker
        # uses. Added here 2026-09-12 (red team round 3) for rows where the
        # today|yesterday buffer is too loose to mean anything. Safe because this
        # monitor runs at 05:00 ET, when the local date and the UTC date agree;
        # it would NOT be safe if fleet-health ever ran between 20:00 (19:00 once DST
        # ends) and midnight.
        # {weekday} = today|the previous weekday, for weekday-only jobs (hedgelab):
        # {date}'s one-day buffer paged Friday's good plan every Sunday and Monday.
        # No `today` argument (6 Oct 2026): passing the local date overrode
        # {utctoday}, so the 23:00 ET quiet run still graded a UTC-labelled slot
        # against the local date and paged a healthy financial-dashboard-history.
        patterns = [_expand_dates(p) for p in patterns]
        lp = _gh_run_log(repo, run["databaseId"])
        log = lp.stdout
        # A log we could not FETCH is not a log with missing markers. Ignoring the
        # return code turns any GitHub API wobble (5xx, rate limit, logs still
        # finalising, 410 on expired logs) into an empty string, so every pattern
        # "misses" and a perfectly healthy pipeline reports failure — which the
        # digest treats as real signal and never retries. Raise so this takes the
        # infra-retry path (PROBE_ATTEMPTS) instead.
        if lp.returncode != 0 or not log.strip():
            raise RuntimeError(
                f"could not fetch run log (rc={lp.returncode}): "
                f"{(lp.stderr or '').strip()[:120] or 'empty log'}")
        missing = [pat for pat in patterns if not re.search(pat, log)]
        if not missing:
            return True, (f"success {age:.0f}h ago, data confirmed"
                          + (f" ({_rescue_note})" if _rescue_note else ""))
        # The latest run's log lacks the marker, but some workflows (e.g.
        # mental-models) fire more than once a day — a manual dispatch does
        # the real work, then the schedule trigger fires later, sees today's
        # output already committed, and no-ops green with no marker. That's
        # not a failure, so before crying wolf, check whether an EARLIER run
        # from today's same freshness window already proved the work happened.
        # Bounded to max_age_h so this can't reach back into a stale prior day
        # and paper over an actually-broken "latest" run.
        #
        # no_rescue gates THIS path too (red team, 2026-09-12). Same assumption,
        # quieter failure: the newest run is GREEN, so nothing looks wrong -- only
        # its own log lacks the marker, and a sibling run supplies it. hedgelab
        # DEPENDS on this fallback (duplicate guard, see its row) and so does not
        # set no_rescue; dashboard-history's AM/PM runs are distinct and does.
        unfetched = None
        for cand in ([] if no_rescue else runs[1:]):
            if cand.get("status") != "completed" or cand.get("conclusion") != "success":
                continue
            cand_ts = datetime.datetime.strptime(cand["createdAt"][:16], "%Y-%m-%dT%H:%M")
            if _age_hours(cand_ts.replace(tzinfo=datetime.timezone.utc).timestamp()) > max_age_h:
                continue
            clp = _gh_run_log(repo, cand["databaseId"])
            if clp.returncode != 0 or not clp.stdout.strip():
                # 3 Dec 2026 (ynab-budget-brief): the run that DID the work 502'd here
                # and the row went red. Keep looking; if nothing rescues, raise below
                # so PROBE_ATTEMPTS retries instead of calling an unread log "missing".
                unfetched = unfetched or (cand["databaseId"], clp.returncode,
                                          (clp.stderr or "").strip()[:120] or "empty log")
                continue
            cand_missing = [pat for pat in patterns if not re.search(pat, clp.stdout)]
            if not cand_missing:
                cand_url = f"https://github.com/{GH_USER}/{repo}/actions/runs/{cand['databaseId']}"
                return True, (f"success {age:.0f}h ago, data confirmed in earlier "
                              f"same-window run: {cand_url}")
        if unfetched:
            rid, rc, err = unfetched
            raise RuntimeError(f"newest run lacks the marker and earlier same-window run "
                               f"{rid}'s log could not be fetched (rc={rc}): {err}")
        return False, (f"run green but data marker missing "
                       f"({', '.join(repr(m) for m in missing)})"
                       f"\nrun: {run_url}")
    return True, (f"success {age:.0f}h ago"
                  + (f" ({_rescue_note})" if _rescue_note else ""))


def _valid_json(path):
    try:
        json.loads(_read(path))
        return True
    except Exception:                        # noqa: BLE001 — missing/corrupt both mean "not there"
        return False


def probe_planner_backup(dest_dir, names, log_path, live_since=None, **_):
    """Nightly Drive snapshot of the aoifes-schedule KV blobs (schedule +
    plan) — scripts/planner-backup.sh in the "Aoife's Schedule" repo,
    launchd com.jalal.aoife-planner-backup at 3:40 AM, well before this
    5:00 AM check.

    Two independent checks, same "assert the artifact, not the exit code"
    rule as everywhere else in this file: (a) each of `names`' dated JSON
    files under `dest_dir` exists for TODAY or YESTERDAY (a one-day buffer —
    same pattern as dhaka-hotels — for a run that lands late) and parses,
    and (b) the script's own "PLANNER-BACKUP OK <date>" marker for one of
    those two dates appears in `log_path`. The marker only prints when BOTH
    endpoints round-tripped, so a stale file left over from a prior success
    can't pass on its own.

    live_since: /api/plan-get is not deployed on the live site until this
    date — every night before it, the script's plan half legitimately FAILs
    and never prints OK (verified manually 2026-08-17). Alerting on that
    would page for a known, dated, one-sided gap instead of a real failure,
    so this probe reports healthy without checking anything before
    `live_since`.
    """
    today = datetime.date.today()
    if live_since and today.isoformat() < live_since:
        return True, f"pre-launch grace period — alerting starts {live_since}"
    # Today only (red team 2026-09-27): the job runs 03:40, before this check,
    # and a yesterday arm let a failed night pass on the previous snapshot.
    candidates = [today]
    dest = os.path.expanduser(dest_dir)
    missing = [name for name in names
               if not any(_valid_json(os.path.join(dest, f"{d.isoformat()}-{name}.json"))
                          for d in candidates)]
    if missing:
        return False, (f"missing/unparseable snapshot(s): {', '.join(missing)} "
                       f"(checked {today} in {dest_dir})")
    log = os.path.expanduser(log_path)
    try:
        text = _read(log)
    except FileNotFoundError:
        return False, f"{log_path} missing"
    pattern = r"PLANNER-BACKUP OK (" + "|".join(d.isoformat() for d in candidates) + ")"
    if not re.search(pattern, text):
        return False, f"no {pattern!r} match in {log_path}"
    return True, "snapshot files present + OK marker in log"


def probe_log_marker(log_path, log_grep, live_since=None, **_):
    """A local (launchd) log carries the job's own dated success marker for
    TODAY or YESTERDAY.

    The Mac-side twin of `probe_gh_run`'s `log_grep`, and the same rule:
    assert the marker the pipeline PRINTS WHEN IT WORKED, never that the job
    woke up — a job that ran and failed still writes a line, still touches the
    file's mtime, and still exits 0 where the wrapper swallows the status.

    `log_grep` is one regex or a list (ALL must match). A `{date}` in a pattern
    expands to an alternation of today and yesterday — the one-day buffer
    `probe_planner_backup` uses, and load-bearing for any job whose slots do
    not all land before this 5:00 AM check.

    live_since: nothing to grade before the job's first full day; report
    healthy rather than page for a log that does not exist yet.
    """
    today = datetime.date.today()
    if live_since and today.isoformat() < live_since:
        return True, f"pre-launch grace period — alerting starts {live_since}"
    log = os.path.expanduser(log_path)
    try:
        text = _read(log)
    except FileNotFoundError:
        return False, f"{log_path} missing"
    dates = "|".join(d.isoformat() for d in
                     (today, today - datetime.timedelta(days=1)))
    patterns = [log_grep] if isinstance(log_grep, str) else list(log_grep)
    # {today} = today only (red team 2026-09-27): for a job that runs BEFORE this
    # 05:00 check, {date}'s yesterday arm let a job that failed this morning
    # pass on yesterday's marker until the next day's check.
    missing = [p for p in patterns
               if not re.search(_expand_dates(p, today), text)]
    if missing:
        return False, (f"no {', '.join(repr(m) for m in missing)} match "
                       f"in {log_path} (checked {dates})")
    return True, f"marker present in {log_path}"


def probe_telegram_webhook(token_env, expect_url, require_guard=False, **_):
    """A Telegram bot's webhook still points where we think it does.

    Added 2026-08-24 after voices-bot went silently deaf: deactivating the old
    n8n `MAIN` workflow made n8n call deleteWebhook on @MainJ_bot, which wiped
    the Vercel registration. The function was still deployed and still returned
    200 on a GET, so a web_200 probe would have stayed green while every
    message the bot received went nowhere. This is the probe that catches it.

    Also surfaces Telegram's own last_error_message — the earliest warning that
    a deployed-but-erroring function is dropping updates.
    """
    token = os.environ.get(token_env)
    if not token:
        return False, f"{token_env} not set (see run_health.sh)"
    url = f"https://api.telegram.org/bot{token}/getWebhookInfo"
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        # 10 Oct 2026 audit: a revoked/rotated token answers 401/404, which used to
        # raise into "probe error" (= could not check) -- but this bot carries every
        # loud alarm, so a dead token is the outage itself. Other codes stay errors.
        if e.code in (401, 404):
            return False, f"{token_env} rejected by Telegram (HTTP {e.code}) — token revoked or rotated; every loud alert is down"
        raise
    if not body.get("ok"):
        return False, f"getWebhookInfo failed: {str(body)[:120]}"
    info = body.get("result", {})
    got = info.get("url") or ""
    pending = info.get("pending_update_count", 0)
    err = info.get("last_error_message")
    # Compare scheme+host+path ONLY. aoife-milestones-bot and aoife-school-bot
    # guard their webhook with a shared secret in the query string (?s=...) and
    # THIS REPO IS PUBLIC — putting the full URL in the roster would publish the
    # guard. The query is not what we are verifying anyway; that the hook still
    # points at the right function is. Never echo the query back in an error
    # message either, for the same reason.
    g = urllib.parse.urlsplit(got)
    e = urllib.parse.urlsplit(expect_url)
    if (g.scheme, g.netloc, g.path) != (e.scheme, e.netloc, e.path):
        return False, (f"webhook is {got.split('?')[0] or '(EMPTY — bot is deaf)'}, "
                       f"expected {expect_url}")
    # ...but a guard that silently VANISHES leaves the endpoint open to anyone,
    # so prove it still bites: POST one bare update with NO secret (no ?s=, no
    # X-Telegram-Bot-Api-Secret-Token header) and require a 401/403. Until
    # 2026-09-07 this asserted `?s=` was in the registered URL; milestones-bot
    # then moved its secret into Telegram's header (the query form leaked into
    # every Vercel access-log line) and the probe paged for a day on a bot that
    # was MORE locked down, not less. Test the door, not the shape of the key.
    if require_guard:
        status = _unauth_post_status(f"{g.scheme}://{g.netloc}{g.path}")
        if status >= 500:
            # A 5xx says nothing about the guard — the function is erroring or
            # cold. Raise so run_checks() takes the infra-retry path instead of
            # paging "guard is GONE" on a transient.
            raise RuntimeError(f"unauth POST got HTTP {status} — cannot judge the guard")
        if status not in (401, 403):
            return False, (f"webhook guard is GONE — an unauthenticated POST got "
                           f"HTTP {status}, expected 401/403; the endpoint accepts "
                           f"anyone's updates")
    detail = f"webhook registered, {pending} pending"
    # Telegram keeps the LAST error forever, even after later deliveries worked
    # (red team 2026-09-27), so one old blip would pin the row red. Only an error
    # from the last 24 h counts; a missing date is treated as recent.
    err_age_h = (time.time() - info["last_error_date"]) / 3600 if info.get("last_error_date") else 0
    if err and err_age_h <= 24:
        return False, f"{detail}, last_error={err!r} ({err_age_h:.0f}h ago)"
    return True, detail


def _unauth_post_status(url):
    """HTTP status for a secret-less Telegram-shaped POST. Never sends a token."""
    req = urllib.request.Request(url, method="POST", data=b'{"update_id":0}',
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def probe_nuts(url, max_data_age_d=5, max_eval_age_h=96, max_closes_age_d=7,
               tape_since="2026-12-08", read344_since="2026-12-10", **_):
    """NUTS /evaluate — the SIGNAL behind trading-algorithm- and voices-bot /nuts.

    Why this probe has to exist (added 2026-08-25): trading-algorithm- reads this
    endpoint and alerts ONLY on a holding change, so silence is its normal
    output. If NUTS freezes, /evaluate keeps returning HTTP 200 with a stale
    cached body, the consumer sees no change and stays quiet, and its green
    gh_run row proves only that the Action woke up. A frozen signal was
    therefore indistinguishable from a quiet market, on the model behind a live
    ~$178k Composer symphony. `web_200` would have reproduced exactly that blind
    spot, which is why this grades the payload instead.

    Plain GET only. NEVER add ?force=true — a bare GET returns the cached body
    the website shows, at zero cost to NUTS (see reference-nuts-algo).

    Four data-level assertions, most-serious first:
      1. unit_test.pass — NUTS's own RSI self-check. Per reference-nuts-algo,
         if this fails the standing instruction is DO NOT TRADE, so it is a
         hard failure here even when everything else looks fine.
      2. download_errors empty — a partial price fetch silently changes which
         branch wins.
      3. data_quality[*].last_date — the last COMPLETED trading day, which is
         the freshness signal that actually matters: it catches a signal being
         computed on stale prices.
      4. evaluated_at — backstop for a wholly dead EventBridge cron.

    THRESHOLDS (measured 2026-08-25, against a 5 AM check and NUTS's last
    recompute of a session at ~16:35 ET). Both limits are graded on the plain
    calendar rather than a market calendar, so both must absorb the longest
    legitimate quiet stretch:

        scenario                          eval_age_h   data_age_d
        normal weekday (Mon → Tue 5am)          12.4          1.2
        long weekend   (Fri → Mon 5am)          60.4          3.2
        Monday holiday (Fri → Tue 5am)          84.4          4.2
        Good Friday    (Thu → Mon 5am)          84.4          4.2

    The first draft used 4 d / 80 h, which sits BELOW the holiday row — it would
    have false-alarmed on every Monday holiday and Good Friday, ~6 times a year,
    which is how a digest gets ignored. 5 d / 96 h clears the worst legitimate
    case with real slack. The cost is one extra day before a total outage is
    called, and that is cheap: an outage persists, so the next morning catches
    it, while assertions 1 and 2 are time-independent and catch the genuinely
    dangerous silent-corruption cases on the very first run.

    THE RECORD (added 2026-12-06, red team round 2). The Algos page draws its
    scorecard, timeline and tape from three things only a SCHEDULED compute
    writes; a plain GET never does. So a dead schedule leaves a fresh-looking
    answer (assertion 4 passes: any visitor's GET re-evaluates) on a frozen
    record, and the page shows it as a quiet day. Three more assertions:
      5. closes — the newest row's day. A day's row is added by the first
         compute of a LATER day (EventBridge, MON-FRI), so at a 5 AM check the
         newest row is 4.2 d old on a normal Monday and 5.2 d after a Monday
         holiday. 7 d clears that.
      6. tape.date — the last session that recorded a read (same 4.2 d worst
         case as prices, so it shares max_data_age_d). No tape existed before
         the first session after launch: graded from `tape_since`.
      7. at_344 — the 3:44 PM ET read Composer's trade is judged against. The
         cloud schedule cannot make it (claude-ops has no events:* rights); the
         Mac job com.jalal.nuts-compute-344 does. One of the last 3 rows must
         carry it: a 1 PM early close has none by design, and one miss is not
         an outage. Rows lag a session, so this starts at `read344_since`.

    Deliberately NOT graded: final_result's VALUE. Which ticker NUTS holds is a
    trading decision, not a health fact — trading-algorithm- owns alerting on
    that. This only asserts the field is populated at all.
    """
    with urllib.request.urlopen(url, timeout=45) as r:
        if r.status != 200:
            return False, f"HTTP {r.status}"
        data = json.loads(r.read().decode())

    ut = data.get("unit_test") or {}
    if not ut.get("pass"):
        return False, (f"unit_test FAILED (expected {ut.get('expected')!r}, "
                       f"calculated {ut.get('calculated')!r}) — DO NOT TRADE")

    errs = data.get("download_errors")
    if errs:
        return False, f"download_errors: {json.dumps(errs)[:200]}"

    dq = data.get("data_quality") or {}
    dates = {t: v.get("last_date") for t, v in dq.items()
             if isinstance(v, dict) and v.get("last_date")}
    if not dates:
        return False, "no data_quality[*].last_date in payload"
    worst_t = min(dates, key=lambda t: _parse_stamp(dates[t]).timestamp())
    worst = dates[worst_t]
    data_age_d = _age_hours(_parse_stamp(worst).timestamp()) / 24
    if data_age_d > max_data_age_d:
        return False, (f"stale prices: {worst_t} last_date={worst} "
                       f"({data_age_d:.1f}d, limit {max_data_age_d}d)")

    raw_eval = data.get("evaluated_at")
    if not raw_eval:
        return False, "no evaluated_at in payload"
    eval_age_h = _age_hours(_parse_stamp(raw_eval).timestamp())
    if eval_age_h > max_eval_age_h:
        return False, (f"recompute stalled: evaluated_at={raw_eval} "
                       f"({eval_age_h:.0f}h, limit {max_eval_age_h}h)")

    holding = data.get("final_result")
    if not holding:
        return False, f"final_result empty (final_source={data.get('final_source')!r})"

    today = datetime.date.today().isoformat()
    closes = sorted((c for c in (data.get("closes") or [])
                     if isinstance(c, dict) and c.get("d")), key=lambda c: c["d"])
    if not closes:
        return False, "no closes record in payload (the Algos scorecard and timeline read it)"
    last_close = closes[-1]["d"]
    closes_age_d = _age_hours(_parse_stamp(last_close).timestamp()) / 24
    if closes_age_d > max_closes_age_d:
        return False, (f"closes record stalled: newest row {last_close} "
                       f"({closes_age_d:.1f}d, limit {max_closes_age_d}d)")

    tape = data.get("tape")
    tape_date = tape.get("date") if isinstance(tape, dict) else None
    if today >= tape_since:
        if not tape_date:
            return False, "no tape: no scheduled read was ever recorded"
        tape_age_d = _age_hours(_parse_stamp(tape_date).timestamp()) / 24
        if tape_age_d > max_data_age_d:
            return False, (f"tape stalled: last session read {tape_date} "
                           f"({tape_age_d:.1f}d, limit {max_data_age_d}d)")

    if today >= read344_since and not any(c.get("at_344") for c in closes[-3:]):
        return False, (f"no 3:44 PM read in the last 3 closes (to {last_close}): "
                       "the Mac job com.jalal.nuts-compute-344 makes it")

    return True, (f"{holding} via {data.get('final_source')} · unit_test pass · "
                  f"prices {worst} ({data_age_d:.1f}d, {len(dates)} tickers) · "
                  f"eval {eval_age_h:.0f}h old · closes to {last_close} · "
                  f"tape {tape_date or 'not started'}")


NUTS_HEAL_STAMP = os.path.expanduser("~/.local/state/fleet-health/nuts-heal.stamp")


def _nuts_heal():
    """Reload NUTS's prices + recompute when the radar sees price drift. Yahoo books
    bond dividends days late (1 Dec BIL div showed up 9 Dec ~21:30 ET, after NUTS's
    21:00 UTC price run), so without this NUTS sits on the old basis until the 13:05
    UTC catch-up. One try per 6 h (the stamp is the ATTEMPT, so a broken heal stays
    red, never loops on the Lambda). Returns None on success, else why not."""
    if os.path.exists(NUTS_HEAL_STAMP) and time.time() - os.path.getmtime(NUTS_HEAL_STAMP) < 6 * 3600:
        return "already tried <6 h ago"
    os.makedirs(os.path.dirname(NUTS_HEAL_STAMP), exist_ok=True)
    open(NUTS_HEAL_STAMP, "w").close()
    for action in ("update_prices", "compute"):
        try:
            r = subprocess.run(["aws", "lambda", "invoke", "--region", "us-east-1",
                                "--function-name", "nuts-visualizer", "--cli-read-timeout", "300",
                                "--cli-binary-format", "raw-in-base64-out",
                                "--payload", json.dumps({"action": action}), "/dev/stdout"],
                               capture_output=True, text=True, timeout=320)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return f"{action}: {exc}"
        if r.returncode != 0 or '"status": "ok"' not in r.stdout:
            return f"{action}: {(r.stderr or r.stdout).strip()[:150]}"
    return None


def probe_nuts_radar(url, repo_dir, catalysts_url=None, max_cat_age_h=27, **_):
    """nuts-radar — grade the TREE SHAPE, not the page returning 200.

    The radar answers "if this condition crosses, what does the book become?"
    by re-walking a copy of NUTS's tree shape held in `assets/tree.js`. That
    copy is the whole risk: if NUTS's trees are ever edited, a stale shape
    would keep confidently reporting the OLD destinations — the same class of
    silent divergence that had trading-algorithm- reporting BIL (cash) while
    NUTS was TQQQ (3x long). The page defends itself by self-checking on every
    load and hiding all consequences on mismatch, but nobody is looking at the
    page at 5 AM, so `web_200` here would be pure decoration.

    So this runs the repo's OWN checker, `job/selfcheck.js`, which replays
    assets/tree.js against a live /evaluate and asserts it reproduces NUTS's
    own frontrunners / ftlt / blackswan results. Exit 1 = the shape has drifted.
    Running the repo's script rather than reimplementing the walk here is
    deliberate: a third copy of the tree would be a third thing to drift.

    Plain GET inside the script — never ?force=true (see reference-nuts-algo).

    Three assertions:
      1. the site serves 200 (transport — cheap, and it is the delivery path
         for the 6 AM Telegram link)
      2. selfcheck.js exits 0 (the tree shape still matches NUTS)
      3. catalysts.json freshness. The builder runs at 04:30 — deliberately
         BEFORE this 5:00 check, so a failed build is caught the same morning
         rather than ~23 h later. (It was 05:45 first, which put it after the
         check and made the 6:30 retry slot useless for it, since fleet_health
         exits early once the day's digest has gone out.) A healthy file is
         ~30 min old at check time; 27 h is the limit, which fails a single
         missed night.
         A null `generated_at` is now a FAILURE, not a shrug — it means the
         file was never built by job/build_catalysts.py.

    Deliberately NOT a launchd_exit probe: exit 0 would only prove the wrapper
    woke up. Grading catalysts.json grades the thing that matters.
    """
    ok, detail = probe_web_200(url)
    if not ok:
        return False, f"site: {detail}"

    script = os.path.join(os.path.expanduser(repo_dir), "job", "selfcheck.js")
    if not os.path.exists(script):
        return False, f"selfcheck.js missing at {script}"
    def selfcheck():
        try:
            return subprocess.run(["node", script], capture_output=True, text=True,
                                  timeout=90, cwd=os.path.dirname(script))
        except FileNotFoundError:
            raise RuntimeError("node not on PATH for fleet-health")
    p = selfcheck()
    healed = ""
    if p.returncode != 0:
        fails = [ln.strip() for ln in p.stdout.splitlines() if "FAIL" in ln]
        if fails and all("drifted from the market" in f for f in fails):
            err = _nuts_heal()
            if err is None:
                p = selfcheck()
                healed = "healed: reloaded NUTS prices (late dividend/split) · "
            if p.returncode != 0:
                fails = [ln.strip() for ln in p.stdout.splitlines() if "FAIL" in ln] or fails
                return False, ("NUTS PRICE DATA WRONG — its stored history disagrees with "
                               "Yahoo (split/dividend/bad print), so the book may be wrong. "
                               f"Auto-reload: {err or 'ran, still off'}. "
                               "Fix in NUTS/backend (update_prices reload). " + " · ".join(fails))
    if p.returncode != 0:
        return False, ("TREE SHAPE DRIFTED from NUTS — consequences on the "
                       "radar are hidden until assets/tree.js is re-derived "
                       "from NUTS/backend/trees/. " + (" · ".join(fails)
                       or (p.stderr or "").strip()[:200]))
    book = next((ln.split("=", 1)[1].strip() for ln in p.stdout.splitlines()
                 if ln.strip().startswith("book =")), "?")

    cat = "catalysts not live yet"
    if catalysts_url:
        try:
            with urllib.request.urlopen(catalysts_url, timeout=30) as r:
                cj = json.loads(r.read().decode())
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code < 500:
                return False, f"catalysts.json unreadable: {exc}"
            raise RuntimeError(f"catalysts.json fetch failed: {exc}") from exc   # infra retry
        except Exception as exc:                       # noqa: BLE001
            return False, f"catalysts.json unreadable: {exc}"
        gen = cj.get("generated_at")
        if not gen:
            return False, "catalysts.json has no generated_at — never built by job/"
        age = _age_hours(_parse_stamp(gen).timestamp())
        if age > max_cat_age_h:
            return False, (f"catalysts stale: generated_at={gen} "
                           f"({age:.0f}h, limit {max_cat_age_h}h) — the 05:45 "
                           f"build has not landed")
        miss = cj.get("missing") or []
        cat = f"{len(cj.get('items') or [])} catalysts ({age:.0f}h old)"
        if miss:
            cat += f" · {len(miss)} source issue(s): {miss[0][:90]}"

    return True, f"{healed}tree shape matches NUTS · book {book} · {cat}"


def probe_wayback_main(repo_dir, **_):
    """wayback-main (5 Dec 2026): Wayback played the pre-24-Nov Main for 10 days after his hand edit. Runs the repo's OWN
    checker, build/check_main.py: the Main tree the live site ships (meta.json treeHash.LIVE) v the wayback-lane seat, which
    follows his live Main (both nightshift tree.trade_hash). Like nuts_radar, a second copy of the hash here would be one more
    thing to drift. Exit 0 = green, 1 = red (its one line names the fix: run build/refresh.sh), anything else = infra, retried.
    The script prints hashes only, never a rule of his tree."""
    script = os.path.join(os.path.expanduser(repo_dir), "build", "check_main.py")
    if not os.path.exists(script):
        return False, f"check_main.py missing at {script}"
    p = subprocess.run(["/usr/bin/python3", script], capture_output=True, text=True, timeout=120)
    line = (p.stdout.strip().splitlines() or [(p.stderr or "").strip()[-200:]])[-1]
    if p.returncode in (0, 1):
        return p.returncode == 0, line
    raise RuntimeError(f"check_main.py could not check: {line}")   # infra retry


def probe_wayback_drift(url, limit_pts=1.0, max_age_days=9, _get=None, **_):
    """wayback-drift (5 Dec 2026): the backtester's engine and Composer's own record of the SAME live days must agree. Reads the
    live site's /data/headline.json (build/headline.py: lifted from the site's own audit by the Sunday refresh, percent only) and
    reds when the two since-live returns sit more than limit_pts apart, or when the file is older than max_age_days (the refresh
    stopped writing it). A gap means the engine no longer plays what Composer trades: a tree, price or timing difference to find,
    never a reason to touch a live algo."""
    raw = (_get or (lambda u: urllib.request.urlopen(u, timeout=20).read()))(url)
    j = json.loads(raw)
    age = (datetime.date.today() - datetime.date.fromisoformat(j["built"])).days
    if age > max_age_days:
        return False, f"backtester headline is {age} days old (built {j['built']}): the Sunday refresh did not write it"
    s = j["since"]
    gap = abs(s["composer"] - s["engine"])
    return gap <= limit_pts, (f"since live, {s['days']} days: Composer {s['composer']:+.1f}% v the engine {s['engine']:+.1f}% "
                              f"(gap {gap:.1f} pts, limit {limit_pts:g})")


def probe_one_clock_lambda(log_group="/aws/lambda/gh-dispatcher",
                           ping_window_min=75, min_pings=2,
                           dispatch_window_h=26, min_dispatches=3, **_):
    """Health of the One Clock dispatch machinery itself (EventBridge Scheduler
    -> gh-dispatcher Lambda), independent of any single job.

    The expect_event checks on individual gh_run probes tell you a given job's
    primary went quiet, one job at a time, up to a day late. This probe watches
    the shared machinery directly, so one red row names the real culprit:

      1. Any ERROR/Traceback in the Lambda log inside 24h -> red with the tail,
         UNLESS Lambda's own async-invoke retry re-ran the SAME RequestId and
         that later attempt had no error (a one-off transient, e.g. GitHub's
         API returning a 502, self-healed with no human action). Still red
         for the case that actually needs a human: every attempt for that
         RequestId erroring (a revoked/rotated-but-not-updated GH_DISPATCH_PAT
         — urlopen raises on the 401 — a bad deploy, or a Lambda timeout that
         keeps recurring), in ONE place.
      2. PING OK count in the last `ping_window_min` minutes (health-hub tick,
         cron(1/15 ...) = 5 expected per 75 min; >= `min_pings` tolerates
         transients). Proves scheduler->Lambda->URL end to end, every hour of
         the day -- this is the canary, because it is the only One Clock leg
         that fires often enough to grade freshly at 5 AM.
      3. DISPATCH OK count across `dispatch_window_h` -> proves the PAT leg
         (mental-models 00:10 ET + >=4 daytime monitors land inside any 26h).

    Uses the `aws` CLI as claude-ops (CloudWatchLogsReadOnly); run_health.sh
    puts /usr/local/bin on PATH. An aws-CLI failure RAISES (infra retry path),
    the same convention as probe_gh_run's log fetch: an unreadable log is not
    a log with missing markers.

    RED-TEAM FIX 2026-09-22. A single transient GitHub-side 502 (not a PAT or
    deploy problem — a bad PAT gives 401/403, not 502) flagged this probe red
    even though Lambda's built-in async-invoke retry reused the SAME RequestId
    54s later and succeeded (`DISPATCH OK repo=ynab-budget-brief`). Verified in
    CloudWatch: both `START RequestId: aa6ab1ea-...` blocks share one id; the
    first ends in `[ERROR] HTTPError: HTTP Error 502`, the second in a clean
    REPORT. Self-healed noise like that must not page a human.
    """
    req_id_re = re.compile(r"RequestId:\s*([a-f0-9-]+)")

    def _logs(minutes_back, pattern):
        start = int((time.time() - minutes_back * 60) * 1000)
        p = subprocess.run(
            ["aws", "logs", "filter-log-events", "--log-group-name", log_group,
             "--start-time", str(start), "--filter-pattern", pattern,
             "--query", "events[].message", "--output", "text"],
            capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"aws logs failed: {p.stderr.strip()[:150]}")
        out = p.stdout.strip()
        return [l for l in out.splitlines() if l.strip()] if out else []

    def _events(minutes_back):
        start = int((time.time() - minutes_back * 60) * 1000)
        p = subprocess.run(
            ["aws", "logs", "filter-log-events", "--log-group-name", log_group,
             "--start-time", str(start),
             "--query", "events[].{t:timestamp,m:message}", "--output", "json"],
            capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"aws logs failed: {p.stderr.strip()[:150]}")
        out = p.stdout.strip()
        return json.loads(out) if out else []

    errors = _logs(24 * 60, "?ERROR ?Traceback ?\"Task timed out\"")
    if errors:
        # Group the day's events into per-RequestId retry attempts so a
        # transient that Lambda already retried into a success doesn't page.
        events = sorted(_events(24 * 60), key=lambda e: e["t"])
        attempts = {}  # RequestId -> [had_error, had_error, ...] in order
        target_5xx = set()  # RequestIds whose only errors were a ping URL answering 5xx
        # 10 Dec 2026: GitHub answered 500 to hedgelab's noon dispatch on all 9 tries (5 min)
        # and the row stayed red 24 h after the run was caught up. A retries-exhausted
        # dispatch (`DISPATCH FAIL ... tries=`, GitHub 5xx/network) that a LATER
        # `DISPATCH OK` for the same repo+workflow followed (mac_heartbeat's catch-up, or the
        # next schedule) is recovered. A 4xx FAIL has no `tries=`, so it stays red.
        fail_re = re.compile(r"DISPATCH FAIL repo=(\S+) workflow=(\S+) .*tries=")
        ok_re = re.compile(r"DISPATCH OK repo=(\S+) workflow=(\S+)")
        failed_at, ok_at = {}, {}  # rid -> (pair, t); pair -> last OK t
        cur_id, cur_error, cur_ours = None, False, False
        for e in events:
            msg = e["m"]
            mf, mo = fail_re.search(msg), ok_re.search(msg)
            if mf and cur_id:
                failed_at[cur_id] = (mf.groups(), e["t"])
            if mo:
                ok_at[mo.groups()] = max(ok_at.get(mo.groups(), 0), e["t"])
            if msg.startswith("START RequestId:"):
                m = req_id_re.search(msg)
                cur_id, cur_error, cur_ours = (m.group(1) if m else None), False, False
            elif "[ERROR]" in msg or "Task timed out" in msg:
                cur_error = True
                # 26 Oct 2026: health-hub's tick answered 500 for 35 min (Telegram throttled
                # its sends) and this row stayed red 24 h pointing at the PAT. A ping URL that
                # ANSWERED 5xx = scheduler, Lambda and network all worked; the target's own
                # rows grade it (health-hub: tick loop fresh + sends delivered), and the PING OK
                # count below still goes red if pings keep failing. 4xx (wrong URL/secret in the
                # Lambda env), timeouts and every dispatch error stay red here.
                if not ("_ping_url" in msg and re.search(r"HTTP Error 5\d\d", msg)):
                    cur_ours = True
            elif msg.startswith("REPORT RequestId:"):
                m = req_id_re.search(msg)
                rid = m.group(1) if m else cur_id
                if rid:
                    attempts.setdefault(rid, []).append(cur_error)
                    if cur_error and not cur_ours:
                        target_5xx.add(rid)
                    elif cur_error:
                        target_5xx.discard(rid)
        # Red only for a RequestId where every attempt in the window errored
        # (retries exhausted or none happened yet) — a real, unresolved fault.
        caught_up = {rid for rid, (pair, t) in failed_at.items() if ok_at.get(pair, 0) > t}
        unresolved = [rid for rid, tries in attempts.items()
                      if tries and all(tries) and rid not in target_5xx
                      and rid not in caught_up]
        target_down = sum(1 for rid, tries in attempts.items()
                          if tries and all(tries) and rid in target_5xx)
        if unresolved:
            return False, (f"{len(errors)} Lambda error line(s) in 24h, "
                           f"{len(unresolved)} RequestId never recovered on "
                           f"retry — first: {errors[0][:180]}\n(check "
                           f"GH_DISPATCH_PAT validity and the gh-dispatcher "
                           f"deploy; log group {log_group})")
    pings = _logs(ping_window_min, '"PING OK"')
    if len(pings) < min_pings:
        return False, (f"only {len(pings)} PING OK in {ping_window_min}m "
                       f"(expect ~{ping_window_min // 15}) — EventBridge "
                       f"Scheduler or the Lambda is not firing; check "
                       f"`aws scheduler list-schedules --name-prefix one-clock`")
    dispatches = _logs(dispatch_window_h * 60, '"DISPATCH OK"')
    if len(dispatches) < min_dispatches:
        return False, (f"only {len(dispatches)} DISPATCH OK in "
                       f"{dispatch_window_h}h (expect >=5) — the workflow_dispatch "
                       f"leg (PAT) is failing while pings still pass; the "
                       f"GH_DISPATCH_PAT has likely been revoked or lost repos")
    err_note = (f"{len(errors)} error line(s) self-healed on retry"
                if errors else "0 errors")
    if errors and caught_up:
        err_note += f"; {len(caught_up)} failed dispatch(es) caught up by a later DISPATCH OK"
    if errors and target_down:
        err_note += f"; {target_down} ping(s) got a 5xx from the target (graded by its own row)"
    return True, (f"{len(pings)} pings/{ping_window_min}m, "
                  f"{len(dispatches)} dispatches/{dispatch_window_h}h, {err_note}")


def probe_rsync_log(log_path, max_age_h=36, min_files=1, read_timeout_s=60, **_):
    """The LAST rsync run in an append-only backup log actually copied a real tree.

    Replaces launchd_exit on the T7 backup (2026-09-12). Three independent things
    can go wrong here and an exit status sees only one of them:

      1. The job never ran            -> no run block dated inside max_age_h.
      2. rsync errored mid-transfer   -> `sync done (exit 23)`, which has happened
         twice in this log, not exit 0.
      3. The Google-Drive source never mounted -> rsync walks an EMPTY tree, copies
         nothing, and exits 0. This is the failure that matters most: it is
         completely silent, and it is discovered on the one day you actually need
         to restore.

    RED-TEAM FIX 2026-09-12. The first version of this probe asserted
    `Number of files >= 1` and was a FALSE GREEN, verified against rsync 3.4.4:

        $ rsync -a --stats empty_src/ dst/   # mount point exists, volume gone
        Number of files: 1 (dir: 1)          # <- the source dir counts as a file
        exit 0

    Only a source directory that does not EXIST gives `0` + exit 23. An unmounted
    volume whose mount point survives - the common macOS shape, and the exact T7
    case - gives 1 and exit 0, and the old floor passed it.

    So the assertion is now a BASELINE on the `reg:` sub-count, not a floor on the
    total. `Number of files: 31,007 (reg: 26,975, dir: 4,030, link: 2)` is the live
    shape; an empty tree prints `1 (dir: 1)` with no `reg:` group at all, so a
    missing `reg:` group is itself the unmounted signal. `min_files` is per-row and
    deliberately well below the true count (deleting a big folder must not page),
    but far above what a partial or absent mount can produce.

    Grades only the FINAL run block. The log is append-only, so an unscoped regex
    would cheerfully match a healthy run from last March and call the backup well.

    A missing/unreadable log is itself a failure: it means the T7 volume is not
    mounted, which is exactly the state where nothing is being backed up.
    """
    path = os.path.expanduser(log_path)
    # Read on a daemon thread with a deadline, so a blocked open() cannot freeze
    # the whole run. 2026-09-13: the first launchd run after this probe shipped sat
    # 27h inside open() — macOS held the read behind a Removable Volumes permission
    # prompt for python3.14 (terminal runs pass on iTerm/tmux's own grant) that
    # nobody was awake to click, so health.json was never pushed and the Actions
    # watchdog paged a day later. A brew python upgrade re-arms that prompt. The
    # read stays in THIS process on purpose: the launchd TCC log attributes it to
    # python3.14 itself, the binary holding the grant; a child like /bin/cat would
    # be a separate request whose attribution was never verified.
    box = {}

    def _read():
        try:
            with open(path, errors="replace") as f:
                box["text"] = f.read()
        except OSError as e:
            box["err"] = e

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(read_timeout_s)
    if reader.is_alive():
        return False, (f"reading {log_path} blocked >{read_timeout_s}s — most likely "
                       f"a macOS permission prompt: allow "
                       f"{os.path.realpath(sys.executable)} under System Settings › "
                       f"Privacy & Security › Files & Folders › Removable Volumes")
    if isinstance(box.get("err"), FileNotFoundError):
        return False, f"{log_path} unreachable — T7 volume not mounted?"
    if "err" in box:
        return False, f"{log_path} unreadable: {box['err']}"
    text = box["text"]

    starts = list(re.finditer(r"^=== (\d{4}-\d\d-\d\d) ([\d:]+) sync start ",
                              text, re.M))
    if not starts:
        return False, "no rsync run block found in log"
    last = starts[-1]
    block = text[last.start():]

    done = re.search(r"^=== (\d{4}-\d\d-\d\d) ([\d:]+) sync done \(exit (\d+)\) ===",
                     block, re.M)
    if not done:
        return False, f"run started {last.group(1)} {last.group(2)} never finished"

    stamp = f"{done.group(1)} {done.group(2)}"
    code = int(done.group(3))
    try:
        ts = datetime.datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return False, f"unparseable finish stamp {stamp!r}"
    age = _age_hours(ts)
    if age > max_age_h:
        return False, f"last backup finished {age:.0f}h ago (limit {max_age_h}h)"
    if code != 0:
        return False, f"rsync exited {code} at {stamp} (23 = partial transfer)"

    nfiles = re.search(r"^Number of files: ([\d,]+)(?: \(([^)]*)\))?", block, re.M)
    if not nfiles:
        return False, f"no rsync --stats block in the {stamp} run"
    count = int(nfiles.group(1).replace(",", ""))
    # The `reg:` sub-count is the only number that means "real files were walked".
    # No `reg:` group at all => the tree held nothing but directories => unmounted.
    reg = re.search(r"reg: ([\d,]+)", nfiles.group(2) or "")
    if not reg:
        return False, (f"rsync saw {count} entries but NO regular files at {stamp} "
                       f"— source tree empty/unmounted")
    reg_n = int(reg.group(1).replace(",", ""))
    if reg_n < min_files:
        return False, (f"rsync saw only {reg_n:,} regular files at {stamp} "
                       f"(baseline {min_files:,}) — partial or unmounted source")

    moved = re.search(r"^Number of regular files transferred: ([\d,]+)", block, re.M)
    moved_n = int(moved.group(1).replace(",", "")) if moved else -1
    return True, (f"{stamp}, {reg_n:,} regular files seen "
                  f"(baseline {min_files:,}), {moved_n:,} transferred, {age:.0f}h ago")


def _last_expected_tick(active_window, now=None):
    """Latest UTC time a job ticking inside active_window ("HH:MM", "HH:MM",
    UTC, may wrap past midnight) should have run by now: now itself while
    inside the window, else the most recent window end. UTC because the
    schedules are UTC crons -- a local window drifts an hour at every DST flip.
    `now` is an aware UTC datetime."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    (fh_, fm), (th, tm) = (map(int, t.split(":")) for t in active_window)
    mins, start, end = now.hour * 60 + now.minute, fh_ * 60 + fm, th * 60 + tm
    inside = (start <= mins <= end) if start <= end else (mins >= start or mins <= end)
    since_open = (mins - start) % 1440
    if inside and since_open > 20:           # just opened: the first tick may not be logged yet
        return now
    last_end = now.replace(hour=th, minute=tm, second=0, microsecond=0)
    return last_end if last_end <= now else last_end - datetime.timedelta(days=1)


def _cloudwatch_last_outcome(log_group, log_grep, max_age_h, fail_grep=None,
                             active_window=None, slack_min=20):
    """See probe_cloudwatch_marker(today_only=False).

    active_window ("10:00", "23:55"): the newest good outcome must be within
    slack_min of the last tick the schedule owed -- a Lambda whose schedule
    stopped at 18:00 would otherwise pass on its 17:xx ticks the next morning."""
    start_ms = int((time.time() - max_age_h * 3600) * 1000)
    p = subprocess.run(
        ["aws", "logs", "filter-log-events", "--log-group-name", log_group,
         "--start-time", str(start_ms),
         "--query", "events[].[timestamp,message]", "--output", "text"],
        capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"aws logs failed: {p.stderr.strip()[:150]}")
    events = []                                  # [ms, text] per log event
    for line in (p.stdout or "").splitlines():
        head = line.split("\t", 1)
        if len(head) == 2 and head[0].strip().isdigit() and len(head[0].strip()) >= 12:
            events.append([int(head[0].strip()), head[1]])
        elif events:
            events[-1][1] += "\n" + line
    if not events:
        return False, f"no log events in {log_group} for {max_age_h}h — the Lambda did not run"
    patterns = [log_grep] if isinstance(log_grep, str) else list(log_grep)
    good = [ms for ms, t in events if any(re.search(pat, t) for pat in patterns)]
    bad = [(ms, t) for ms, t in events if fail_grep and re.search(fail_grep, t)]
    if not good:
        why = f"; newest failure: {bad[-1][1].strip()[:90]!r}" if bad else ""
        return False, (f"{len(events)} events in {max_age_h}h but no success outcome "
                       f"({', '.join(repr(m) for m in patterns)}){why}")
    age = _age_hours(good[-1] / 1000)
    if active_window:
        owed = _last_expected_tick(active_window)
        newest = datetime.datetime.fromtimestamp(good[-1] / 1000, datetime.timezone.utc)
        if newest < owed - datetime.timedelta(minutes=slack_min):
            return False, (f"newest good outcome {newest:%m-%d %H:%M} UTC but the schedule "
                           f"owed a tick by {owed:%m-%d %H:%M} UTC — the Lambda stopped firing")
    # Two failures after the newest good, not one (round 8): a lone Lambda
    # timeout on the night's LAST tick (03:55 UTC) has no later tick to heal it
    # until 14:00 UTC, so it pinned the row red -- and buzzing -- all morning.
    # A job that is really broken fails every tick and piles up far more.
    since = [b for b in bad if b[0] > good[-1]]
    if len(since) >= 2:
        return False, (f"latest runs are failing ({len(since)} since the last good): "
                       f"{since[-1][1].strip()[:90]!r} "
                       f"({_age_hours(since[-1][0] / 1000):.1f}h ago; last good outcome {age:.1f}h ago)")
    if since:
        return True, (f"{len(good)} good outcomes in {max_age_h}h, newest {age:.1f}h ago; "
                      f"1 failure since (one-off, not repeated): {since[-1][1].strip()[:60]!r}")
    return True, f"{len(good)} good outcomes in {max_age_h}h, newest {age:.1f}h ago, no failure since"


def probe_cloudwatch_marker(log_group, log_grep, max_age_h=30, today_only=True,
                            fail_grep=None, active_window=None, **_):
    """A Lambda's own success marker in CloudWatch, for work that leaves NO trace
    on GitHub.

    Added 2026-09-12 for financial-telegram-bot's daily report — the weakest row
    on the board while being one of the most important jobs on it.

    Why gh_run cannot do this one: the GitHub workflow is a 30-minute BACKSTOP
    that defers to the AWS Lambda. On a normal day its entire log is "Lambda
    already delivered today — skipping runner send (no double-report)". There is
    no marker to grep because the workflow deliberately did nothing, and grading
    it green proved only that the backstop correctly stood down. The actual proof
    that a report reached Jalal's phone is REPORT_DELIVERED, in CloudWatch.

    Nor can the skip-line be asserted instead: on the one day the Lambda fails,
    the backstop DOES send and prints something else, so a probe keyed to the
    skip-line would go red exactly when the safety net worked.

    Same conventions as probe_gh_run: `log_grep` is one regex or a list and ALL
    must match; `{date}` expands to today|yesterday. An aws-CLI failure RAISES
    (infra retry path) rather than reporting a missing marker — an unreadable log
    is not a log without markers. Runs as claude-ops, CloudWatchLogsReadOnly.

    today_only=False + fail_grep (2026-09-27, for the ynab-nag Lambda, which
    ticks every 5 min from 10:00 to 23:55 and so has NO events "today" at 05:00):
    grade the whole max_age_h window, and fail when the NEWEST event matching
    fail_grep is later than the newest event matching log_grep -- the job's
    latest runs all broke (a KV outage returns "kv-error" every tick and sends
    nothing) even though healthy ticks from earlier are still in the window.
    """
    if not today_only:
        return _cloudwatch_last_outcome(log_group, log_grep, max_age_h, fail_grep,
                                        active_window=active_window)
    start_ms = int((time.time() - max_age_h * 3600) * 1000)
    p = subprocess.run(
        ["aws", "logs", "filter-log-events",
         "--log-group-name", log_group,
         "--start-time", str(start_ms),
         "--query", "events[].[timestamp,message]", "--output", "text"],
        capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"aws logs failed: {p.stderr.strip()[:150]}")
    raw = p.stdout or ""
    # Keep the WIDE read window (it distinguishes "log group unreachable" from
    # "the Lambda produced nothing today"), but correlate the markers to TODAY's
    # events. Red team round 3: with --query events[].message the timestamps were
    # discarded and every pattern was matched against 30h of concatenated text, so
    # two markers that must describe the SAME run could be satisfied by two
    # different runs a day apart. Nothing here was a live false green -- the
    # {today} pin and the explicit ok=false check closed the reachable paths --
    # but this is the only proof the daily report was delivered, and it should
    # not depend on a second assertion to stay honest.
    _today_d = datetime.date.today()
    _today_lines, _cur_is_today = [], False
    for line in raw.splitlines():
        head = line.split("\t", 1)
        if len(head) == 2 and head[0].strip().isdigit() and len(head[0].strip()) >= 12:
            ev_ms = int(head[0].strip())
            _cur_is_today = (datetime.date.fromtimestamp(ev_ms / 1000) == _today_d)
            if _cur_is_today:
                _today_lines.append(head[1])
        elif _cur_is_today:
            _today_lines.append(line)          # continuation of a multi-line event
    text = "\n".join(_today_lines)
    if not raw.strip():
        return False, f"no log events in {log_group} for {max_age_h}h"
    if not text.strip():
        return False, (f"{log_group} has events in the last {max_age_h}h but NONE "
                       f"from today ({_today_d}) — the Lambda did not run")

    today = datetime.date.today()
    dates = "|".join(d.isoformat() for d in
                     (today, today - datetime.timedelta(days=1)))

    # {today} vs {date}: {date} carries the usual today|yesterday buffer, which
    # every row whose slot can land after the 5 AM check needs. This job does NOT
    # need it — the Lambda fires 04:15 and the check runs 05:00 — and taking the
    # buffer anyway costs a full day of blindness: with a 30 h read window, a day
    # where the Lambda never ran leaves YESTERDAY's 04:15 lines sitting 24 h 45 m
    # back, inside the window, satisfying "yesterday", and the row reports a
    # report that was never sent. {today} pins to today alone so a missed day
    # fails the same morning; the wide read window is kept so a late-but-delivered
    # report is still found.
    patterns = [log_grep] if isinstance(log_grep, str) else list(log_grep)
    missing = [pat for pat in patterns
               if not re.search(_expand_dates(pat, today), text)]
    if missing:
        return False, (f"delivery marker missing in {max_age_h}h of CloudWatch "
                       f"({', '.join(repr(m) for m in missing)})")

    # ok=false means the Lambda ran and FAILED to deliver — the exact state a
    # green Lambda invocation hides. Surface errors=N without failing on it: a
    # partial report still reached him, and paging on one bad section would
    # train him to ignore this row.
    # The NEWEST REPORT_DELIVERED line decides (red team 2026-09-27): a failed
    # first attempt followed by a successful retry delivered the report.
    last_rd = re.findall(r"REPORT_DELIVERED ok=(true|false)", text)
    if last_rd and last_rd[-1] == "false":
        return False, "REPORT_DELIVERED ok=false — Lambda ran but did not deliver"
    errs = re.findall(r"REPORT_DELIVERED ok=true sections=(\d+) errors=(\d+)", text)
    if errs:
        sections, errors = errs[-1]
        note = f"delivered, {sections} sections"
        if int(errors):
            note += f", {errors} section error(s) — report went but incomplete"
        return True, note
    return True, "delivery marker confirmed"


def probe_log_block(log_path, block_re, log_grep, max_age_h, fail_grep=None,
                    weekday_only=False, **_):
    """Assert markers inside the LAST run block of an append-only log.

    Added 2026-09-12 for toolcheck, which had no probe at all. The generic
    problem it solves: `probe_log_marker` pins {date} to today|yesterday, which
    is right for a daily job and useless for a WEEKLY one — toolcheck runs
    Sundays, so on a Tuesday there is no today/yesterday marker to find and the
    row would page every week. Dropping the date pin instead is worse: the log is
    append-only, so a bare "24 passed, 0 failed" would match a healthy run from
    August and report a toolbox that has been broken for a month as fine.

    So: isolate the newest block, check ITS timestamp against max_age_h, and
    require every marker inside that block only.

    `block_re` must capture a parseable "YYYY-MM-DD HH:MM:SS" as group 1.
    `fail_grep` (round 8): a line the producer prints on a partial failure that
    does not stop it printing its success marker; a match in the block is red.
    `weekday_only`: max_age_h counts Mon-Fri hours only (_weekday_age_hours).
    """
    path = os.path.expanduser(log_path)
    try:
        text = _read(path)
    except FileNotFoundError:
        return False, f"{log_path} missing"
    blocks = list(re.finditer(block_re, text, re.M))
    if not blocks:
        return False, "no run block found in log"
    last = blocks[-1]
    try:
        ts = datetime.datetime.strptime(last.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S").timestamp()
    except (ValueError, IndexError):
        return False, f"unparseable block stamp {last.group(0)[:60]!r}"
    age = _weekday_age_hours(ts) if weekday_only else _age_hours(ts)
    if age > max_age_h:
        if weekday_only:
            return False, (f"last run {_age_hours(ts)/24:.1f}d ago = {age:.0f} weekday h "
                           f"(limit {max_age_h}h) — job has stopped firing")
        return False, (f"last run {age/24:.1f}d ago "
                       f"(limit {max_age_h/24:.1f}d) — job has stopped firing")
    block = text[last.start():]
    patterns = [log_grep] if isinstance(log_grep, str) else list(log_grep)
    missing = [pat for pat in patterns if not re.search(pat, block, re.M)]
    if missing:
        tail = " / ".join(l for l in block.strip().splitlines()[-2:])
        return False, (f"last run {age/24:.1f}d ago but marker missing "
                       f"({', '.join(repr(m) for m in missing)}) — tail: {tail[:100]}")
    hit = re.search(fail_grep, block, re.M) if fail_grep else None
    if hit:
        line = block[block.rfind("\n", 0, hit.start()) + 1:].split("\n", 1)[0].strip()
        return False, f"last run {age/24:.1f}d ago finished, but part failed: {line[:110]!r}"
    return True, f"clean run {age/24:.1f}d ago"


def probe_log_tail(path, last_line, max_age_h, grace_min=0, grace_lines=12, grace_unless=None, slot_et=None, min_share=None, now=None, **_):
    """Fresh log whose LAST non-empty line is a success shape.

    For a job that prints a one-line outcome but no timestamp (tranche-nag:
    `sent N chars` or `nothing due`). mtime proves it ran; the last line proves
    the run ENDED in a success state rather than a traceback. Added red team
    round 4, 2026-09-12, replacing a file_mtime row whose waiver claimed the job
    "prints no success marker" -- which was not true.

    grace_min: a job that logs a retry chain before its outcome (aoife-typing:
    up to ~14 min of model timeouts, then `wrote coach`) is mid-run whenever the
    file was written < grace_min ago. Then a success line anywhere in the last
    grace_lines lines proves the previous cycle finished; only a tail with no
    success at all in that window fails (false alarm 2026-09-19: probed 4 min
    before the cycle's `wrote coach` line).

    grace_unless (2026-10-15): a regex for a last line that means the run FINISHED
    (dhaka-yearly: "NIGHTLY ..."). Grace is for mid-run tails only; a finished
    failure right after an earlier success must not borrow that success.

    slot_et (2026-12-09, a list since 24 Dec): (["HH:MM", ...], grace_min, last_min) for a job launchd
    fires at those ET times (_weekday_slot_due). The last line's stamp must be from the newest slot
    already due: a missed 15:44 left the 12:44 "not today's slot" line last, and the 98 h max age kept
    the row green for days. The day's last slot is due sooner, before the trade, as the site grades it.
    A date with no time ('ok DATE already read') covers that whole day.

    min_share (24 Dec 2026): last_line's two groups are done and total; a finished run below this share is a failure.
    """
    # {today_ymd} (round 8): for a job that writes one log per day, e.g.
    # dhaka-yearly's data/run-20260928.log.
    path = path.replace("{today_ymd}", datetime.date.today().strftime("%Y%m%d"))
    p = os.path.expanduser(path)
    if not os.path.exists(p):
        return False, f"{path} missing"
    age = _age_hours(os.path.getmtime(p))
    if age > max_age_h:
        return False, f"stale: last written {age/24:.1f}d ago (limit {max_age_h}h)"
    lines = [l for l in _read(p).splitlines() if l.strip()]
    # A half-day's slots after the close log a quiet line: they never hide how the last read before it ended (24 Dec 2026).
    while slot_et and len(lines) > 1 and (m := re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d) · (outside the session|not today's 3:44 slot)", lines[-1])) \
            and m[2] >= (_nyse_close(m[1]) or "24:00"):
        lines.pop()
    last = lines[-1].strip() if lines else ""
    if not re.search(last_line, last):
        if grace_min and age * 60 <= grace_min and not (grace_unless and re.search(grace_unless, last)):
            hit = next((l.strip() for l in reversed(lines[-grace_lines:])
                        if re.search(last_line, l.strip())), None)
            # Red team 2026-09-27: a 15-min job keeps the file young forever, so
            # grace was ALWAYS on and any old success in the last 12 lines passed
            # while short error cycles piled up behind it. When the lines carry
            # stamps, the hit may be no older than one grace window plus a cycle,
            # measured against the NEWEST line (the file's mtime proves that is now).
            def _stamp(line):
                m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?", line)
                try:
                    return _parse_stamp(m.group(1) + (m.group(2) or "")) if m else None
                except ValueError:
                    return None
            t_hit = hit and _stamp(hit)
            t_new = max((t for t in map(_stamp, lines[-grace_lines:]) if t), default=None)
            if t_hit and t_new and (t_new - t_hit).total_seconds() / 60 > 2 * grace_min + 15:
                hit = None
            if hit:
                return True, (f"written {age*60:.0f}min ago, mid-run; "
                              f"last finished {hit[:40]!r}")
        return False, f"written {age:.0f}h ago but last line is not a success: {last[:90]!r}"
    if min_share and (m := re.search(last_line, last)) and int(m[1]) < min_share * int(m[2]):
        return False, f"only {m[1]} of {m[2]} read"
    if slot_et:
        due = _weekday_slot_due(*slot_et, now=now)
        m = re.search(r"(\d{4}-\d\d-\d\d)(?:[ T](\d\d:\d\d))?", last)
        if not m or f"{m[1]} {m[2] or '24:00'}" < due:
            return False, f"the {due[-5:]} ET run due {due} is missing: last line {last[:60]!r}"
    return True, f"written {age:.0f}h ago, ended {last[:40]!r}"


def _nyse_close(day):
    """'16:00', '13:00' on a half-day, None on a holiday: main-match.py's own dates, the ones the job runs on
    (read, not imported: that file loads the whole engine)."""
    src = _read(os.path.expanduser("~/.local/bin/main-match.py"))
    holidays, half = (ast.literal_eval(re.search(rf"^{n} = (\{{.*?\}})", src, re.M | re.S)[1]) for n in ("HOLIDAYS", "HALF"))
    return None if day in holidays else "13:00" if day in half else "16:00"


def _weekday_slot_due(slots, grace_min, last_min, now=None):
    """'YYYY-MM-DD HH:MM' (ET) of the newest slot already due at `now`: a slot is due grace_min on, the day's last one
    last_min on. Only the slots before that day's NYSE close count, none on a holiday or a weekend."""
    from zoneinfo import ZoneInfo
    now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    up_to = lambda m: (now - datetime.timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M")
    day = now.date()
    while True:
        close = (_nyse_close(str(day)) if day.weekday() < 5 else None) or ""
        todays = [f"{day} {s}" for s in slots if s < close]
        due = [s for s in todays if s <= up_to(last_min if s == todays[-1] else grace_min)]
        if due:
            return due[-1]
        day -= datetime.timedelta(days=1)


def probe_bot_selftest(url, secret_env, **_):
    """A synthetic message through the bot's REAL handler produced a real reply.

    Red team 2026-09-12. telegram_webhook proves the hook points at the function
    and the guard bites, but every bot answers Telegram 200 even when its handler
    raised or fell back to an apology ("brain's lagging", "the planner isn't
    answering", a caught error) -- so a bot that could not reply stayed green.

    Each bot's webhook takes `X-Selftest: 1` plus its webhook secret (header only,
    never ?s=). It then runs one fixed, read-only message (zinger: a text;
    voices: /nuts; milestones: /recent; school: preview today; health-hub:
    /status) through the real handler with every Bot API call captured instead
    of sent, and answers {"ok", "sent", "why"} -- a verdict and a count, never
    the reply text. Nobody is messaged and nothing is written.

    The secret comes from the environment (run_health.sh reads it by name from
    each bot's .env). THIS REPO IS PUBLIC: never put a secret in the roster and
    never echo one in a detail string.
    """
    secret = os.environ.get(secret_env)
    if not secret:
        return False, f"{secret_env} not set (see run_health.sh)"
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Content-Type": "application/json", "X-Selftest": "1",
        "X-Telegram-Bot-Api-Secret-Token": secret})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code >= 500:                    # cold start / platform blip: infra retry path
            raise RuntimeError(f"selftest answered HTTP {e.code}") from e
        return False, f"selftest answered HTTP {e.code}" + (" (secret rejected)" if e.code in (401, 403) else "")
    except ValueError:
        return False, "selftest answered non-JSON (old deploy without the selftest?)"
    if body.get("ok") is True and int(body.get("sent") or 0) >= 1:
        return True, f"synthetic message got a real reply ({body['sent']} captured, nothing sent)"
    return False, f"selftest failed: {str(body.get('why') or 'no verdict')[:100]}"


def _headless_browser():
    """chrome-headless-shell exits by itself after --dump-dom (about 1 s); full
    Chrome 153 dumps the DOM and then never exits, so it is only the fallback."""
    shells = sorted(glob.glob(os.path.expanduser(
        "~/Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))
    if shells:
        return shells[-1], []
    return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", ["--headless=new", "--disable-features=MacAppCodeSignClone"]


def probe_web_render(url, expect_text, **_):
    """Render the page in a headless browser and prove the app RAN.

    Red team 2026-09-12: web_200 proved the host served an app shell, and a game
    whose JavaScript throws still serves that shell with a 200. This runs the JS
    (8 s of virtual time) and fails on an uncaught error in the console, on Next's
    "Application error: a client-side exception" page, or when expect_text (body
    text, <head> excluded) is missing -- a login wall or a blank page.
    """
    exe, extra = _headless_browser()
    with tempfile.TemporaryDirectory() as prof:
        cmd = [exe, *extra, "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}",
               "--enable-logging=stderr", "--v=0", "--virtual-time-budget=8000", "--dump-dom", url]
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=45)
            dom, log = p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:       # full Chrome: DOM already dumped
            dom, log = e.stdout or b"", e.stderr or b""
    dom = dom.decode("utf-8", "replace")
    log = log.decode("utf-8", "replace")
    if len(dom) < 200:
        return False, f"no rendered page ({len(dom)} bytes from {os.path.basename(exe)})"
    if "Application error: a client-side exception" in dom:
        return False, "the app crashed in the browser (Next.js client exception page)"
    errs = [l for l in log.splitlines() if "CONSOLE" in l and "Uncaught" in l]
    if errs:
        m = re.search(r'"(Uncaught[^"]{0,110})', errs[0])
        return False, f"JS error on load: {m.group(1) if m else errs[0][-110:]}"
    body = re.sub(r"<head\b.*?</head>|<(script|style)\b[^>]*>.*?</\1>", " ", dom, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", body)))
    if expect_text not in text:
        return False, f"rendered, but {expect_text!r} is not on the page (wrong app, login wall or blank)"
    return True, f"rendered with no JS errors, {expect_text!r} on the page"


def probe_freshness(url, expect_items=None, only_items=None, skip_items=(), bypass_env=None, **_):
    """Served-data freshness, contract v1 (2026-10-02): grade what the SCREEN serves.

    Born from aoife-typing: its coach wrote a fresh mission every 15 min (log_tail
    green), but the app read `at` while the writer stamped `generatedAt`, so the
    screen served the 11 Sep mission for three weeks. A writer-side row cannot see
    that; this row reads the app's GET /api/freshness, which reports ages ONLY:
      {"app", "v": 1, "items": [{"name", "inputAgeH", "servedAgeH", "graceH", "maxAgeH"?}]}
    inputAgeH = hours since the newest input the served thing should reflect;
    servedAgeH = hours since the input the served thing actually reflects.
    The app reports raw ages and THIS function judges, so a bug in the app's own
    logic cannot mark itself green. Red when an input is past its grace and the
    served copy is older than it, or when servedAgeH passes maxAgeH.
    expect_items: names that must be present (a renamed or dropped item is red).
    only_items (2026-12-24): grade just these, each must be present. skip_items: leave these to another
    row; an item in neither list is graded here, so a new one is never unwatched.
    bypass_env: as probe_web_fresh, for login-only Vercel sites."""
    req = urllib.request.Request(url)
    if bypass_env:
        secret = os.environ.get(bypass_env)
        if not secret:
            return False, f"{bypass_env} not set (see run_health.sh)"
        req.add_header("x-vercel-protection-bypass", secret)
    # 65 s: an app's /api/freshness may wait up to 60 s on its slowest served route (ftb, 21 Oct 2026)
    try:
        with urllib.request.urlopen(req, timeout=65) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        # aoife-times 27 Dec 2026: row added before the endpoint shipped; a bare "HTTP Error 404" hid that
        return False, "404: /api/freshness is not on the live site, the app's endpoint was never deployed (commit + vercel --prod)"
    items = data.get("items")
    if data.get("v") != 1 or not isinstance(items, list) or not items:
        return False, f"not a freshness v1 reply: {str(data)[:120]}"
    names = {str(i.get("name")) for i in items if isinstance(i, dict)}
    missing = sorted(set(only_items or expect_items or ()) - names)
    if missing:
        return False, f"freshness item(s) missing: {', '.join(missing)}"
    bad, good = [], []
    for i in items:
        name, inp, srv = i.get("name"), i.get("inputAgeH"), i.get("servedAgeH")
        if name in skip_items or (only_items and name not in only_items):
            continue
        grace, cap = float(i.get("graceH") or 0), i.get("maxAgeH")
        if (inp is not None and float(inp) < -1) or (srv is not None and float(srv) < -1):
            bad.append(f"{name}: stamp in the FUTURE (input {inp}h, served {srv}h) — clock/field bug")
        elif inp is not None and float(inp) > grace and (srv is None or float(srv) > float(inp) + 0.25):
            bad.append(f"{name}: screen serves data {'(none)' if srv is None else f'{float(srv):.0f}h'} old, "
                       f"newest input {float(inp):.0f}h old (grace {grace:g}h)"
                       + (f" — why: {str(i['why'])[:240]}" if i.get("why") else ""))
        elif cap is not None and srv is None:
            # moneymap 2026-10-02: a capped feed serving NOTHING (stamp key gone) is not fresh
            bad.append(f"{name}: nothing served (limit {float(cap):g}h)")
        elif cap is not None and float(srv) > float(cap):
            bad.append(f"{name}: served data {float(srv):.0f}h old (limit {float(cap):g}h)")
        else:
            good.append(f"{name} {'nothing yet' if srv is None else f'{float(srv):.1f}h'}")
    return (not bad), ("; ".join(bad) if bad else "screen fresh: " + ", ".join(good))


def probe_pending_stamp(path, max_check_age_h, pending_grace_h, **_):
    """A Mac drift checker's JSON stamp (2026-10-03, aoife-gcal-drift):
    {"checkedAt": ISO, "pending": n, "pendingSinceAt": ISO|null}. Red when the
    checker itself stopped (checkedAt too old -- it leaves the stamp untouched on
    failure) or when a change has sat unsynced past pending_grace_h."""
    p = os.path.expanduser(path)
    try:
        data = json.loads(_read(p))
    except Exception as e:                  # noqa: BLE001
        return False, f"stamp unreadable: {type(e).__name__}"
    chk = data.get("checkedAt")
    if not chk:
        return False, "no checkedAt in stamp"
    age = _age_hours(datetime.datetime.fromisoformat(chk).timestamp())
    if age > max_check_age_h:
        return False, f"drift checker last ran {age:.1f}h ago (limit {max_check_age_h}h)"
    n = int(data.get("pending") or 0)
    if n and data.get("pendingSinceAt"):
        lag = _age_hours(datetime.datetime.fromisoformat(data["pendingSinceAt"]).timestamp())
        if lag > pending_grace_h:
            return False, f"{n} change(s) unsynced for {lag:.1f}h (grace {pending_grace_h}h)"
        return True, f"{n} change(s) pending {lag:.1f}h (inside {pending_grace_h}h grace)"
    return True, f"in sync, checked {age:.1f}h ago"


def _git(repo, *args, timeout=20):
    return subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                          text=True, timeout=timeout)


def probe_unpushed_work(roots, max_age_h=24, ignore=None, **_):
    """Commits that exist ONLY on this Mac (2026-10-03). For every git repo under
    `roots` with a remote: the CURRENT branch's commits not on its upstream (or, with
    no upstream, not on any remote). Red when any such commit is older than max_age_h
    -- if the disk dies, that work is gone. Purely local and read-only: no fetch, no
    push. Side branches are ignored on purpose (abandoned experiments are not "forgot
    to push"); repos with no remote at all are counted, not graded (Time Machine
    covers them hourly). `ignore` = {repo_dir_name: "why"}."""
    ignore = ignore or {}
    now = time.time()
    old, fresh, mac_only = [], 0, 0
    for root in roots:
        root = os.path.expanduser(root)
        single = os.path.isdir(os.path.join(root, ".git"))
        cands = [root] if single else sorted(
            os.path.join(root, d) for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d, ".git")))
        for repo in cands:
            name = os.path.basename(repo.rstrip("/"))
            if name in ignore:
                continue
            if single:                           # ~/.local/bin reads better than "bin"
                name = repo.replace(os.path.expanduser("~"), "~", 1)
            if not _git(repo, "remote").stdout.strip():
                mac_only += 1
                continue
            try:                                 # 23 Oct: a recipe that says "no git remote" never pushes
                if "no git remote" in open(os.path.join(repo, "AGENTS.md")).read().lower():
                    old.append((1e9, f"{name}: AGENTS.md says 'no git remote' but it has one → add a push step there"))
            except OSError:
                pass
            if not _git(repo, "branch", "--show-current").stdout.strip():
                continue                         # detached HEAD: nothing to push
            up = _git(repo, "rev-parse", "--abbrev-ref", "@{u}")
            rng = [f"{up.stdout.strip()}..HEAD"] if up.returncode == 0 \
                else ["HEAD", "--not", "--remotes"]
            stamps = [int(t) for t in
                      _git(repo, "log", "--format=%ct", *rng).stdout.split() if t.isdigit()]
            if not stamps:
                continue
            age = (now - min(stamps)) / 3600
            if age > max_age_h:
                old.append((age, f"{name} +{len(stamps)} ({age / 24:.0f}d) → git -C {repo.replace(os.path.expanduser('~'), '~', 1)} push"))
            else:
                fresh += 1
    tail = f"; {fresh} newer than {max_age_h}h; {mac_only} Mac-only repos (no remote, Time Machine)"
    if old:
        old.sort(reverse=True)
        return False, (f"{len(old)} repo(s) hold commits only on this Mac >{max_age_h}h: "
                       + ", ".join(t for _, t in old) + tail)
    return True, "every current branch is on GitHub" + tail


PROBE_FNS = {"web_fresh": probe_web_fresh, "web_200": probe_web_200,
             "web_render": probe_web_render, "bot_selftest": probe_bot_selftest,
             "one_clock_lambda": probe_one_clock_lambda,
             "local_stamp": probe_local_stamp, "launchd_exit": probe_launchd_exit,
             "file_mtime": probe_file_mtime, "gh_run": probe_gh_run,
             "launchd_running": probe_launchd_running,
             "planner_backup": probe_planner_backup,
             "log_marker": probe_log_marker,
             "telegram_webhook": probe_telegram_webhook,
             "nuts": probe_nuts,
             "nuts_radar": probe_nuts_radar,
             "rsync_log": probe_rsync_log,
             "cloudwatch_marker": probe_cloudwatch_marker,
             "freshness": probe_freshness,
             "pending_stamp": probe_pending_stamp,
             "unpushed_work": probe_unpushed_work,
             "log_block": probe_log_block,
             "wayback_main": probe_wayback_main,
             "wayback_drift": probe_wayback_drift}

# ── the fleet roster ────────────────────────────────────────────────────────
# repo: GitHub repo name for the Notion row (None = not a repo, Telegram-only).
# To retire a launchd job: `launchctl unload` it and rename its plist to
# `<label>.plist.retired` (never delete the plist) — the launchd_exit/
# launchd_running probes then report the row as retired instead of paging as
# "job not loaded" (2026-09-17, after com.jalal.supervisor's row false-alarmed
# for two days past its retirement).
PROBE_FNS["log_tail"] = probe_log_tail


def _outcome_drift(item):
    """Outcome words a log_tail row's job can log that the row never classified.

    16 Oct 2026: aaii-macromicro learned to log "PUSHED" (a real new-week commit)
    but its row only knew "OK", so the first real push read as a 06:30 red buzz.
    A row may carry `outcomes`: the job's source file, a regex whose group 1 is an
    outcome word in that source, and every word sorted into "ok" (word -> a real
    sample line, which a test proves last_line accepts) or "not_ok". Any other word
    found in the source = drift, caught the day the job's code changes, before the
    new line is ever written.
    """
    o = item["outcomes"]
    src = os.path.expanduser(o["src"])
    if not os.path.exists(src):
        return [f"source {o['src']} missing"]
    known = set(o["ok"]) | set(o.get("not_ok", ()))
    found = set(re.findall(o["verb_re"], _read(src)))
    if not found:
        return [f"no outcome words match {o['verb_re']!r} in {o['src']} (pattern stale?)"]
    tails = {w for line in re.findall(o.get("tail_line_re", r"(?!)"), _read(src)) for w in re.findall(r'"([^"]+)"', line)}
    return [f"logs {w!r}, not classified" for w in sorted(found - known)] + \
           [f"logs tail {w!r}, no green sample" for w in sorted(tails - set(o.get("tails", ())))]


def probe_outcome_drift(**_):
    """Every log_tail row with `outcomes` knows every outcome word its job logs."""
    rows = [i for i in FLEET if i.get("outcomes")]
    bad = [f"{i['name'].split(' (')[0]}: {d}" for i in rows for d in _outcome_drift(i)]
    if bad:
        return False, ("checker drift (the job may be fine; its fleet row does not know "
                       "this outcome yet, so add it to the row's outcomes + last_line):\n"
                       + "\n".join(bad))
    return True, f"{len(rows)} rows: every logged outcome word is classified"


PROBE_FNS["outcome_drift"] = probe_outcome_drift

ALGOS_LIVE_ITEMS = ["algos-live", "main-match-344", "sanity"]   # the live row grades these, the other algos row the rest

FLEET = [
    # dhaka-flights (nightly trip tracker) ROW RETIRED 2026-11-27: Ticket ① and Ticket ②
    # are both bought (site/booked.json), so run_daily prints "ALL BOOKED" and publishes
    # nothing: data.json is frozen on purpose and would read stale forever. The page
    # still gets a row below (dhaka-hotels: hotel_rates.json on the same site).
    # com.jalal.dhaka-hotels (launchd, 5:00 AM, run_hotel_rates.sh) — the award
    # -points research behind the trip site's Stays table. Rostered 2026-08-06;
    # schedule_snapshot has always listed it, the fleet never watched it.
    # Deliberately NOT launchd_exit: the wrapper `exit 0`s when a flight run is
    # still holding the browser session, so standing down looks exactly like a
    # successful refresh — the same trap as the T7 backup. Reading the PUBLISHED
    # file instead covers the whole chain (scrape → write → commit → push).
    # TIMING NOTE: this job fires at 5:00 AM — the SAME MINUTE as
    # com.jalal.fleet-health — so the probe usually reads YESTERDAY's file.
    # `updated` is date-only (parses as midnight), which puts a normal morning
    # at ~29 h and a genuinely missed night at ~53 h; 36 sits between them.
    # repo is None ON PURPOSE even though the job lives in dhaka-flights:
    # notion_health.py stamps one row per repo and the LAST result wins, so a
    # healthy hotel refresh would paint the flights row ✅ while the flight
    # tracker was down. Telegram carries both entries independently.
    # Graded on the OLDEST row's `checked`, NOT the top-level `updated`:
    # run_hotel_rates.py rewrites and pushes hotel_rates.json every night even
    # when it scraped nothing, so `updated` proves only that the job ran. That
    # is how 2026-08-11 → 08-16 stayed ✅ while the Browserbase free tier was
    # dry and not one rate had refreshed. `checked` is per-row and is stamped
    # ONLY on a real scrape (tests: test_build_keeps_previous_rate_when_scrape
    # _fails), so it is the field that actually means "we have fresh data".
    # max_age_h 96, not 36: a MISS on one property is normal and self-heals,
    # and both stamps are date-only (they parse as midnight, so a normal
    # morning already reads ~29 h). 96 fires on ~3 dead nights, not on one.
    # dhaka-hotels ROW RETIRED 2026-12-10 with its job (Jalal: retire; flights + hotel are booked).
    # com.jalal.dhaka-flights and com.jalal.dhaka-hotels booted out, plists → .plist.retired.
    # carmax-scraper + leasehackr-scraper — ROWS RETIRED 2026-12-10 (Jalal: "useless
    # now, I am getting the Tesla"). com.jalal.carmax booted out, plist →
    # .plist.retired; leasehackr daily_scraper.yml + weekly_scraper.yml + both
    # keepalive.yml disabled (gh workflow disable); AWS one-clock-leasehackr-daily
    # and -historical DISABLED. Re-enable: undo those, restore the rows from git history.
    # com.jalal.mac-audit (launchd, 3:10 AM + 4:10 AM retry) — nightly security
    # posture diff of the Mac itself (repo: mac-audit, private).
    # This job is SILENT BY DESIGN: it Telegrams only when the posture changed,
    # so "no message" proves nothing on its own. That makes this probe the only
    # thing separating "quiet because healthy" from "quiet because dead" — which
    # is exactly the failure mode the 2026-08-06 audit found across the fleet.
    # state/last_success is written LAST and ONLY after a run that could actually
    # see the machine (<= MAX_BLIND collectors unavailable), so a green tick here
    # proves the collectors ran — not merely that the wrapper woke up and exited 0.
    # 24 h: the job stamps at ~03:10 and this check runs at 05:00, so a healthy
    # morning reads ~1.8 h while the FIRST missed night already reads ~25.8 h.
    {"name": "mac-audit (nightly security posture)", "repo": "mac-audit",
     "probe": "local_stamp", "path": "~/PycharmProjects/mac-audit/state/last_success",
     "max_age_h": 24},
    # 48 -> 36 on the three daily entries below (2026-08-06). Their runs land
    # AFTER the 09:00 UTC check, so the freshest run the check can ever see is
    # yesterday's — 17-23 h old on a good day, 41-47 h after ONE missed day.
    # 48 therefore needed TWO consecutive misses to alarm; 36 catches the first
    # while leaving 13-19 h of slack over the worst measured run time.
    # ── One Clock (AWS EventBridge primary triggers, 2026-08-29) ────────────
    # The dispatch machinery itself. One red row here names the real culprit
    # when several expect_event rows would otherwise go red one by one.
    {"name": "one-clock (EventBridge->Lambda dispatcher)", "repo": "one-clock",
     "probe": "one_clock_lambda"},
    # The dead-man's-switch's own dead-man's-switch: health.yml (GH side)
    # watches this Mac; this row watches health.yml back, and expect_event
    # confirms AWS (one-clock-notion-health, 12:37 UTC) is what fires it —
    # mutual watching, so neither side can die silently.
    # Marker added 2026-09-12. The job prints its own dated confirmation after the
    # Notion write, so {date} is pinnable — a green run that wrote nothing fails.
    {"name": "github-notion-sync (daily health stamp)", "feeds_screen": True, "screen_repo": "voices-bot", "repo": "github-notion-sync",
     "probe": "gh_run", "workflow": "health.yml", "max_age_h": 36,
     "log_grep": r"Notion updated: [1-9]\d* rows.*checked {date}",
     "expect_event": "workflow_dispatch"},
    # 2026-11-29: sync.yml went daily and gained the Aoife hub check. Nothing outside the job
    # watched it: a disabled cron or a run GitHub never starts sends no alert of its own.
    # Both markers stay true on a quiet day (no new repo, nothing missing from the hub).
    # 2026-12-28: the hub marker is the EMPTY list. "add aoife-times" pinged him 17 days while
    # this row stayed green; a missing app is now a red row, so Watch adds it to the hub page.
    {"name": "github-notion-sync (repo table + Aoife hub check)", "repo": "github-notion-sync",
     "probe": "gh_run", "workflow": "sync.yml", "max_age_h": 36,
     "log_grep": [r"Aoife hub missing: \[\]", r"Done\. created=\d+ updated=[1-9]\d*"],
     "no_rescue": True},  # an older run from before the app went missing must not pass for today's
    # AAII (2026-09-27): sentiment-scraper + its Google Sheet are RETIRED (the
    # sheet's service-account key had leaked). The dashboard now reads aaii.com
    # itself (Substack backup) at /api/aaii; the morning bot reads that API.
    # as_of is AAII's weekly survey date (Wednesdays), so 240 h = one missed week.
    {"name": "financial-dashboard /api/aaii (AAII weekly, fresh)", "repo": "financial-telegram-bot",
     "probe": "web_fresh", "url": "https://financial-telegram-bot-beryl.vercel.app/api/aaii",
     "json_key": "as_of", "max_age_h": 240},
    # Red whenever the Substack backup is carrying the data: a dead primary
    # source must not hide behind a working fallback.
    {"name": "financial-dashboard /api/aaii (primary = aaii.com)", "repo": "financial-telegram-bot",
     "probe": "web_200", "url": "https://financial-telegram-bot-beryl.vercel.app/api/aaii",
     "expect_text": "\"source\":\"aaii.com\"",
     "weak_ok": "asserts WHICH source served; the /api/aaii freshness row above is the data check"},
    # ynab-budget-brief: cron 11:00 UTC, actually runs 12:00-13:40 (10 days).
    # Since the 2026-08-19 quota redesign the run sends TWO messages (Eating
    # Out, then Aoife+Nabila). Each marker is printed only AFTER its
    # send_telegram() returns — together they prove both messages were
    # actually delivered, not merely that Python exited 0.
    {"name": "ynab-budget-brief (7am budget brief)", "repo": "ynab-budget-brief",
     "probe": "gh_run", "workflow": "daily_brief.yml", "max_age_h": 36,
     "log_grep": [r"Sent eating-out brief:", r"Sent family brief:"],
     "expect_event": "workflow_dispatch"},
    # Markers added 2026-09-12, as a PAIR. The slot line carries the date and
    # which half of the day it is; the append line carries the metric count. Both
    # must match: the slot alone proves only that the job picked a slot, and the
    # append alone could be a stale re-run of yesterday's slot.
    {"name": "financial-dashboard-history (2x-daily snapshots)", "feeds_screen": True, "screen_repo": "financial-telegram-bot", "repo": "financial-dashboard-history",
     "probe": "gh_run", "workflow": "scraper.yml", "max_age_h": 36,
     # no_rescue + either/or (red team, 2026-09-12). The AM and PM runs are
     # DIFFERENT snapshots, so the earlier-run fallbacks above were greening a
     # missing PM off the AM run's slot line. With the fallbacks off, the row must
     # be provable from the newest run's OWN log -- and there are two legitimate
     # ways it proves its slot: it appended, or its dedupe guard found the slot
     # already done by an earlier run and correctly skipped the append.
     "no_rescue": True,
     # {today}, not {date} (red team round 3). The job labels its slots by UTC
     # date (a run at 01:30 UTC prints slot <UTC-today>-AM, which is 21:30 the
     # previous evening ET). Combined with the today|yesterday buffer and
     # (?:AM|PM), ONE marker accepted FOUR different slot strings -- so three of
     # the four snapshots in the window could be missing and the row stayed green.
     # Pinned to today, the alternation is safe: at the 05:00 ET check only the
     # AM slot can exist yet, so a missed AM now goes red the same morning.
     # {utctoday} (4 Oct 2026): the job labels slots by UTC date, and the 23:00 ET
     # quiet run is past midnight UTC -- {today} paged the healthy 21:30 ET run.
     # {utcdate} (JAL-18, 19 Oct 2026): {utctoday} went red every evening from
     # 00:00 UTC until the new UTC day's first run, when the newest run's slot is
     # still yesterday's. Today|yesterday UTC only; max_age_h + no_rescue still
     # make the newest run's OWN log prove its slot.
     "log_grep": [r"slot {utcdate}-(?:AM|PM)",
                  # carried_forward capped under half of the 38 metrics (producer-side red
                  # team 2026-09-12): with every fetcher down, apply_fallbacks copies the
                  # last row forward and still prints "successfully appended". Normal is
                  # 0-3 (last 20 appends).
                  # 2026-09-27: the producer now caps each carry at 4 runs and prints
                  # stale=N (columns it had to leave blank); any stale column is red.
                  r"(?:Data successfully appended to Google Sheet\. \(\d+ metrics; carried_forward=(?:1[0-8]|[0-9]), na_remaining=\d+, stale=0\)"
                  r"|dedupe guard: slot {utcdate}-(?:AM|PM) already has a successful run)"],
     "expect_event": "workflow_dispatch"},
    # vix-fear-greed: RETIRED + ARCHIVED 2026-08-29, probe deliberately removed.
    # Its whole job was writing the FEAR/GREED tag into the VIX sheet's cell C2.
    # That computation now lives in financial-telegram-bot
    # (dashboard/lib/vixFearGreed.js, cascade CBOE -> FRED -> C2), and both the
    # dashboard and the Telegram brief read it from /api/sheets instead of the
    # cell. The tag is therefore covered by the financial-telegram-bot probes
    # below; a probe here would only ever fail on an archived repo.
    # ── added 2026-08-06 after a GitHub-wide Actions outage took down hedgelab
    # and trading-algorithm- for hours and the digest said NOTHING: neither repo
    # was rostered. Both have an `if: failure()` Telegram step, which is useless
    # for exactly this failure mode — when a runner is never acquired the job
    # never starts, so no in-workflow step can alert. Only an external probe can.
    #
    # max_age_h on the two weekday-only entries is deliberately 72, not 48: the
    # last Friday run is ~60-64h old by the time the Monday 5am ET (09:00 UTC)
    # check runs, and both repos' Monday crons fire AFTER it. 48 would page every
    # Monday morning.
    # Marker added 2026-09-12: the committed result file for today. NOTE the trap
    # this relies on probe_gh_run's earlier-run fallback to survive — hedgelab has
    # a duplicate guard, so the NEWEST green run of the day is often just
    # "Today's plan already committed — skipping duplicate." with no marker at
    # all. The fallback re-checks earlier runs inside max_age_h and finds the one
    # that did the work. Grading the latest run alone would page on a healthy day.
    {"name": "hedgelab (noon hedge check)", "repo": "hedgelab",
     # 76, not 72 (2 Nov 2026): Fri 12:10 ET -> Mon 12:10 ET is exactly 72h, and
     # 73h on a clock-change weekend (Fri 16:10Z -> Mon 17:10Z), so 72 went red
     # every Monday morning. A missed Monday run is still red by 16:10 ET.
     "probe": "gh_run", "workflow": "daily.yml", "max_age_h": 76,
     "log_grep": r"results/daily/{weekday}\.json",  # weekday-only: Sun/Mon see Friday's
     # AWS one-clock-hedgelab-daily (12:10 ET) is the primary since 27 Sep 2026.
     "expect_event": "workflow_dispatch"},
    # Rebuilt 2026-08-24 to read NUTS's /evaluate instead of its own drifted
    # tree (it had been reporting BIL while NUTS was TQQQ). It is now SILENT
    # unless the holding changed, so silence in Telegram is indistinguishable
    # from death — this probe is the ONLY liveness signal, which is precisely
    # why the bot has no daily heartbeat message.
    #
    # The marker matches BOTH shapes on purpose: a quiet run prints
    # "NUTS-SIGNAL OK unchanged=…", a change prints "NUTS-SIGNAL CHANGED …".
    # One `|` covering both, never two patterns that can't both hold (the
    # reddit-scraper lesson). Neither line can print unless the NUTS fetch
    # succeeded AND its RSI unit test passed — main.py exits 1 first otherwise
    # — so this cannot go green on stale or untrusted numbers. Conclusion-only
    # (what this entry was until now) would have stayed green through the
    # entire BIL-vs-TQQQ divergence.
    {"name": "trading-algorithm- (30-min signal)", "repo": "trading-algorithm-",
     "probe": "gh_run", "workflow": "trading_alert.yml", "max_age_h": 72,
     # date={weekday} (red team 2026-09-27): with max_age_h 72 alone, a job that
     # died at Tuesday's open still read green Wed + Thu off Monday's last run.
     # main.py stamps date= on both lines; weekday-only, so {weekday} not {date}.
     "log_grep": r"NUTS-SIGNAL (?:OK unchanged=|CHANGED ).*date={weekday}",
     "rescue_max_failures": 2,          # 3+ of the last 5 half-hourly runs red = broken
     "expect_event": "workflow_dispatch"},
    # reddit-scraper's commit step is `git commit … || exit 0`, so a run that
    # scrapes nothing still exits GREEN having written nothing — conclusion-only
    # was blind to it. The workflow has TWO legitimate shapes (03:00 scrape,
    # 09:00 retry that dedupes itself), so each marker is an either/or:
    #   1. the guard step actually PRINTED its decision, and
    #   2. the push landed at least one data file (or the run was the legitimate
    #      no-op). It used to grep "Google News Aggregator", a banner printed when
    #      that scraper STARTS -- proof of nothing (producer-side red team 2026-09-12).
    # `[^$\n]+` is load-bearing: Actions echoes the step's source in the log, so
    # a plain "already updated today" would match `echo "…($LAST)…"` on every
    # run and never fail. Excluding `$` keeps the echoed source out.
    # reddit-backup (added 2026-09-26): reddit_backup.yml refills lists the Mac
    # left stale (RSS, 6 per run, every 3 h). With nothing stale it still reads
    # one list and prints "GITHUB REDDIT CHECK: rss ok", so a backup that stopped
    # reaching Reddit from GitHub turns red BEFORE the day the Mac dies. Listed
    # before the daily-data row on purpose: same repo, notion_health keeps the
    # LAST result per repo, and Telegram carries both.
    # max_age_h 12 (was 8, 9 Oct): GitHub fires the 3-h cron only every 6-9.5 h
    # (6-day sample, longest gap 9.5 h), so 8 h went red on GitHub's lag alone.
    # reddit-backup (GitHub RSS) ROW RETIRED 2026-11-17: Reddit ended RSS (every .rss
    # url 404s, from GitHub too: run 44211265798), and RSS was GitHub's only way in.
    # Jalal OK'd dropping RSS as a backup; reddit_backup.yml is disabled (gh workflow).
    {"name": "reddit-scraper (daily data)", "feeds_screen": True, "repo": "reddit-scraper",
     "probe": "gh_run", "workflow": "daily_scrape.yml", "max_age_h": 36,
     "log_grep": [r"last data/ commit: [^$\n]+ — proceeding"
                  r"|data/ already updated today \([^$\n]+\) — skipping",
                  r"DATA PUSHED: [1-9]\d* data files"
                  r"|data/ already updated today \([^$\n]+\) — skipping",
                  # 2026-09-27: Google News used to swallow every error and exit 0
                  # while Ritholtz/Trung still pushed (26 Sep). It now prints this.
                  r"GOOGLE NEWS: saved [1-9]\d* articles"
                  r"|data/ already updated today \([^$\n]+\) — skipping"]},
    # reddit-browser (added 2026-09-26): Reddit blocks GitHub's IPs, so the top
    # lists now come from launchd com.jalal.reddit-browser (07:35 + 19:35), which
    # drives a headless Chromium on the Mac and pushes the CSVs. The daily_scrape
    # row above stays green through a dead Mac job, because GitHub's RSS backup
    # refills stale lists (with ranks instead of upvotes). Hence two rows:
    #   1. the run itself: every run opens "== YYYY-MM-DD HH:MM:SS start"; a good
    #      one ends "REDDIT PUSHED: N files" or, when Reddit had nothing new,
    #      "NO REDDIT CHANGES (scraper exit 0)". A scrape that saved nothing says
    #      "(scraper exit 1)" and fails the grep. 26 h = two missed runs.
    #      reddit-scraper tests/test_robustness.py pins these exact patterns.
    #   2. the data, on the LIVE site: /api/status lists, per list, when the Mac
    #      last REACHED its real page (`checked`; saved or, if too short to save,
    #      not). The OLDEST is graded, so one list the Mac keeps failing to reach
    #      turns it red while the rest refresh; a quiet sub (r/lifehacks, 7 posts
    #      in Sep 2026) doesn't. max_age_h 36 = real hours (_parse_stamp converts
    #      these UTC "…Z" stamps since 2026-09-26): graded at 05:00/06:30, two
    #      missed 12-hourly runs read ~33-35 h (green), three ~45-47 h (red).
    #      Not graded: `reddit_missing` (lists never saved).
    # repo None on both: notion_health stamps one row per repo, last result wins.
    {"name": "reddit-browser (Mac 07:35/19:35 Reddit lists)", "feeds_screen": True, "screen_repo": "reddit-scraper", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/reddit-browser.log",
     "block_re": r"^== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) start",
     # "(scraper exit 0)" on BOTH arms (round 8): reddit-browser.sh prints
     # REDDIT PUSHED with the scraper's real exit code, and a failed scrape still
     # pushes the one reddit_browser.json it touched ("checked" stamps).
     "log_grep": r"REDDIT PUSHED: [1-9]\d* files in \w+ \(scraper exit 0\)|NO REDDIT CHANGES \(scraper exit 0\)",
     "max_age_h": 26},
    {"name": "reddit-browser (live site: every Reddit list fresh)", "repo": None,
     "probe": "web_fresh", "url": "https://reddit-scraper-lyart.vercel.app/api/status",
     "rows_key": "reddit_lists", "json_key": "checked", "max_age_h": 36},
    #   3. the backups (added 2026-09-26; rss dropped 17 Nov 2026, see below): each Mac run ends with
    #      "METHOD CHECK: page ok · json ok · rss ok" only if the page method saved
    #      at least half the lists AND both backups (Reddit's JSON and RSS through
    #      the same browser) just fetched a real list. Rows 1-2 stay green while the
    #      Mac quietly runs on a backup; this one doesn't. reddit-scraper
    #      tests/test_reddit_backups.py pins the exact line.
    {"name": "reddit-browser (backup methods: page, json, rss all work)", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/reddit-browser.log",
     "block_re": r"^== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) start",
     # 2026-10-14: json is a dead backup (Reddit 403s every .json url from the
     # Mac since 12 Oct, fresh profile too), so the row grades page + rss only.
     # The line still says "json ok"/"json FAILED" honestly; it just isn't graded.
     # 2026-11-17: Reddit ended RSS (every .rss url 404s from the Mac, a fresh
     # profile AND GitHub); Jalal OK'd dropping it. The run no longer checks rss, so
     # the line ends "json …  (" and the row grades the page. Name kept: Watch keys on it.
     "log_grep": r"METHOD CHECK: page ok · json (?:ok|FAILED)  \(",
     # Top comments read each post's page since 17 Nov (were RSS: 33 of 33 failed that
     # night and the row stayed green on them). A run that read none and failed some,
     # or a crashed step = red, naming the line. Not "STOPPED: 3 failures" alone: a
     # 429 burst after some reads is by design (next run asks them), 5 times by 17 Nov.
     "fail_grep": r"TOP COMMENTS: (?:0 new, \d+ none yet, [1-9]\d* failed|FAILED)",
     "max_age_h": 26},
    # financial-telegram-bot is the owner's most important repo and was entirely
    # unrostered. Its own health-check Telegrams on warn/critical, but nothing
    # watched whether that health check still RUNS — a monitor that dies is
    # indistinguishable from a healthy fleet. Roster the monitor itself.
    # 2026-09-12: SPLIT INTO TWO ROWS, because "the report was delivered" and "the
    # backstop still works" are different facts and used to be conflated into one
    # green row that proved neither. See probe_cloudwatch_marker's docstring.
    {"name": "financial-telegram-bot (report DELIVERED)", "repo": "financial-telegram-bot",
     "probe": "cloudwatch_marker",
     "log_group": "/aws/lambda/financial-telegram-report", "max_age_h": 30,
     "log_grep": [r"REPORT_DELIVERED ok=true",
                  r"Report sent at {today} \d\d:\d\d:\d\d"]},
    # REPORT_DELIVERED means "stored for the digest card", not "reached Telegram"
    # (red team 2026-09-12). health-hub stamps a sender only after Telegram accepts
    # a card carrying it. At 05:00 this grades YESTERDAY's card (sent 06:50-10:00 ET,
    # so 19-22 h old); 30 h covers a late card and the 25-hour DST day.
    {"name": "financial-telegram-bot (report reached Telegram in the digest card)", "repo": "financial-telegram-bot",
     "probe": "web_fresh", "url": "https://jalal-health.vercel.app/api/health",
     "json_key": "digest_report_at", "max_age_h": 30},
    # Liveness-only ON PURPOSE, and this is the declared reason the lint wants:
    # this workflow's healthy output is "I did nothing, the Lambda had it". There
    # is no success marker to assert, and asserting the skip-line would go RED on
    # the one day the backstop actually saves the report. Delivery is proven by
    # the CloudWatch row above; this row only answers "is the safety net loaded".
    {"name": "financial-telegram-bot (backstop workflow alive)", "repo": "financial-telegram-bot",
     "probe": "gh_run", "workflow": "daily_report.yml", "max_age_h": 36,
     "weak_ok": "backstop: healthy output is a no-op; delivery proven in CloudWatch"},
    # Marker added 2026-09-12. "Overall: ok" is printed only after all 17 endpoint
    # checks pass; a green run where an endpoint was unhealthy prints "Overall:
    # degraded" and now fails the row instead of passing it.
    {"name": "financial-telegram-bot (self-health monitor)", "repo": "financial-telegram-bot",
     "probe": "gh_run", "workflow": "health-check.yml", "max_age_h": 36,
     "log_grep": r"Overall: ok",
     "expect_event": "workflow_dispatch"},
    # The BACKUP needs two probes because neither failure mode implies the other.
    # `launchd_exit` alone was a probe that could essentially never fail: the script
    # ends with `tail … && mv`, so it used to report mv's status and discard rsync's
    # (fixed 2026-08-06 to `exit $rc`), AND it deliberately `exit 0`s when the T7 is
    # unmounted — so an unplugged drive read "last exit 0 ✅" every morning while
    # nothing was backed up. mtime catches "not running / drive gone"; exit status
    # catches "ran but rsync errored". A silently dead backup is the worst class of
    # failure here: it is only discovered when you need to restore.
    # 2026-09-12: these were TWO weak rows — file_mtime ("the log was touched")
    # and launchd_exit ("rsync exited 0"). Neither could see the failure that
    # actually matters: if the Google-Drive source does not mount, rsync walks an
    # empty tree, copies nothing, touches the log, and exits 0. Both rows stayed
    # green. probe_rsync_log grades the final run block instead and asserts a
    # non-zero file count, so an unmounted source now FAILS.
    {"name": "T7 Google-Drive backup (real tree copied)", "repo": None,
     # 3 Oct 2026: reads the script's MIRROR in ~/.local/state, not the T7 copy.
     # Every brew python upgrade is a new binary path, macOS re-asks the Removable
     # Volumes permission, and the read hung on a prompt nobody could answer remotely
     # while the backup itself was fine. Same run blocks, written by the backup script.
     # An unmounted T7 still fails: the script exits before writing a fresh block.
     "probe": "rsync_log", "log_path": "~/.local/state/t7-sync/sync.log",
     # Live reg-count has sat at 26,968-26,975 across every run in the log.
     # 20,000 is a ~26% floor: deleting a large folder must not page, but an
     # unmounted source (reg: absent) or a half-mounted one cannot reach it.
     # Raised from the old `>= 1` floor, which a red team proved was a false
     # green -- rsync prints `Number of files: 1 (dir: 1)`, exit 0, on an
     # empty tree whose mount point still exists.
     "min_files": 20000,
     "max_age_h": 36,
     "weak_ok": None},
    {"name": "zinger-bot (Telegram bot on Vercel)", "repo": "zinger-bot",
     "probe": "web_200", "url": "https://zinger-bot.vercel.app",
     "weak_ok": "root serves even when the handler is dead; the telegram_webhook row is the real check"},
    # The web_200 above probes the ROOT, which a dead handler still serves — a
    # gap noted in AGENTS.md and closed here 2026-08-25. Same two-independent-
    # deaths reasoning as voices-bot: the function can stop serving, OR Telegram
    # can stop pointing at it, and neither probe sees the other's failure.
    {"name": "zinger-bot (telegram webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "ZINGER_BOT_TOKEN",
     "expect_url": "https://zinger-bot.vercel.app/api/webhook"},
    {"name": "zinger-bot (synthetic message gets a real reply)", "repo": None,
     "probe": "bot_selftest", "url": "https://zinger-bot.vercel.app/api/webhook", "secret_env": "ZINGER_WEBHOOK_SECRET"},
    {"name": "aoife-math (daily game site)", "repo": "aoife-math",
     "probe": "web_render", "url": "https://aoife-math.vercel.app",
     "expect_text": "Try 1 of 2",
     "weak_ok": "static game: proves its own app shell is served, not that the game runs"},
    # nafis-mortgage (site) row DELETED 2026-10-03: Jalal no longer uses it ("a one
    # time thing"); its GitHub repo no longer exists. Code stays on the Mac.
    # Rostered 2026-08-25 during a coverage audit: aoife-math/columns/frameworks
    # were watched while these three equally-live sisters were not — coverage by
    # accident of when each was built, not by risk. aoife-puzzles matters most:
    # it is the WISC-V prep game, and a broken level reads to Jalal as a real
    # weakness in Aoife rather than a bug (see feedback-puzzle-validity-sacred).
    # aoife-puzzles (site) — ROW RETIRED 2026-11-14: Aoife stopped using the app;
    # repo archived on GitHub, Vercel project removed (his "get rid of").
    # aoife-columns / frameworks / order / algebra — ROWS RETIRED 2026-09-27: Aoife
    # stopped using them; repos archived on GitHub, Vercel projects removed.
    # backbench — ROW RETIRED 2026-09-12. It read `web_200` on backbench.vercel.app
    # and reported "daily trading brief: OK" because the static site answers. There
    # is no GitHub repo (404), no launchd job, and the local folder was retired the
    # same day. No brief has been sent. A green row for a job that does not exist is
    # worse than no row: it spends your trust. If backbench is ever revived, roster
    # it on the marker the brief PRINTS when it sends, not on the site responding.
    # Added 2026-08-17 alongside the Aoife's Planner rebuild. live_since is a
    # deliberate grace period: /api/plan-get (the plan-half endpoint the
    # backup script fetches) only goes live 2026-08-18, so the script's plan
    # half legitimately FAILs — and prints no OK marker — every night before
    # that (confirmed manually 2026-08-17: schedule half wrote a valid JSON
    # snapshot, plan half FAILed cleanly with no bogus file, script exited
    # nonzero). Alerting on that known gap would page for nothing; see
    # probe_planner_backup's docstring for the two independent checks.
    {"name": "aoife-planner-backup (nightly KV snapshot)", "repo": "aoifes-schedule",
     "probe": "planner_backup",
     "dest_dir": "~/Library/CloudStorage/GoogleDrive-jalal.chowdhury@gmail.com/My Drive/Aoife Planner Backups",
     "names": ["schedule", "plan"],
     "log_path": "~/Library/Logs/aoife-planner-backup.log",
     "live_since": "2026-08-18"},
    # Added 2026-08-18 with the aoife-school-bot deploy (launchd
    # com.jalal.aoife-school-bot-tick, scripts/tick.sh, every 30 min
    # 07:00–21:30 ET — the fleet's one deliberately daytime job). Since
    # 2026-10-11 it ticks around the clock (trip time zones); the server still
    # sends only 07:00–21:59 family-local, so night lines are TICK OK ... none.
    # A today-or-YESTERDAY window, not a max_age_h: this check runs at 5:00 AM
    # and the tick's first slot of the day is 07:00, so the freshest marker is
    # ALWAYS yesterday's 21:30 line. Grading age would be grading how long ago
    # 9:30 PM was.
    # `TICK OK` specifically, NEVER a bare `TICK`: a tick that cannot reach the
    # planner still answers HTTP 200 (by design — a 500 would strand it until
    # the next slot) and writes `TICK FAIL <date> planner-unreachable`, which
    # is exactly the silent-bot failure this probe exists to catch. See the
    # bot repo's AGENTS.md §5.
    # Trigger Board (added 2026-09-09): 07:00 + 18:00 launchd com.jalal.trigger-board
    # → ~/concierge/triggers/board/run.sh. run.sh prints `BOARD OK <slot> <date>`
    # only on exit 0; the 05:00 check sees yesterday's evening marker via {date}.
    # errors=0 (round 8): board.py used to turn a failed gym/meds/downloads fetch
    # into "trigger not firing" -- the card said "nothing to do" and BOARD OK was
    # written. run.sh now appends errors=<n> (FETCH ERRORS count); only 0 is green.
    {"name": "trigger-board (07:00 + 18:00 must-do nag)", "repo": None,
     "probe": "log_marker",
     "log_path": "~/Library/Logs/trigger-board.log",
     # each slot its own marker (27 Dec 2026, fleet-health-2): `\w+` let the morning run hide a dead 18:00 one
     "log_grep": [r"BOARD OK morning {date} errors=0\b", r"BOARD OK evening {date} errors=0\b"],
     "live_since": "2026-09-10"},
    # job-reaper (added 2026-09-15): launchd com.jalal.job-reaper runs every 5 min
    # → ~/.local/bin/job-reaper.py, which stops scheduled jobs hung past their cap
    # (one hung run blocks every later slot of that job). Each full pass ends with
    # `JOB-REAPER OK watched=N running=N reaped=N`. block_re skips manual `dry-run`
    # passes, and max_age_h=1 turns "the reaper itself stopped firing" red.
    {"name": "job-reaper (5-min hung-job stopper)", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/job-reaper.log",
     "block_re": r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) JOB-REAPER OK watched=\d+ running=\d+ reaped=\d+$",
     "log_grep": r"JOB-REAPER OK",
     "max_age_h": 1},
    # paystubs (1 Jan 2027): launchd com.jalal.paystubs, hourly at :23 -> ~/concierge/paystubs/paystubs.py reads every
    # paystub PDF in the Drive folder, checks each to the cent, adds new ones to the Paychecks Google Sheet and reads
    # the sheet back. One block per run, `=== paystubs <stamp> ===`; a clean run ends PAYSTUBS_OK. A stub that does
    # not add up, or a missing one, ends PAYSTUBS_HELD; a write the sheet does not show, or a crash, PAYSTUBS_FAIL
    # (neither prints OK). From 1 Dec a run with no tax rules for next year prints PAYSTUBS_TAXYEAR beside its OK
    # line: red until a fix session adds the year (~/concierge/paystubs/AGENTS.md). On every run it works the
    # tax out a second way; PAYSTUBS_TAXCHECK means the sheet's answer and that one differ. PAYSTUBS_SAVER means the
    # Gmail saver's hourly heartbeat file is over a day old, says error, or is gone (the saver or Drive stopped, so
    # new paystub emails are not reaching the Mac), two runs in a row. The job keeps file names,
    # amounts and tracebacks out of its log, so the tail this public file quotes is safe. No feeds_screen: the
    # screen is the Google Sheet itself, and a site that reads that sheet live and stores nothing (no
    # /api/freshness), and the job reads it back after every write.
    {"name": "paystubs (hourly: paystub PDFs into the Paychecks sheet)", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/paystubs.log",
     "block_re": r"^=== paystubs (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ===$",
     "log_grep": r"^PAYSTUBS_OK stubs=\d+ new=\d+ held=0 latest=\d{4}-\d\d-\d\d$",
     "fail_grep": r"^PAYSTUBS_(TAXYEAR|TAXCHECK|SAVER) ",
     "max_age_h": 2.5},
    # log_block, not log_marker (10 Oct 2026 audit): "TICK OK {date}" accepts
    # yesterday's marker, so a loop that died after the 07:00 tick stayed green
    # ~47 h. Ticks run 07:00-21:30 daily -> longest healthy gap 9.5 h.
    {"name": "aoife-school-bot (30-min Telegram tick)", "repo": "aoife-school-bot",
     "probe": "log_block",
     "log_path": "~/Library/Logs/aoife-school-bot-tick.log",
     "block_re": r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) TICK OK ",
     "log_grep": r"TICK OK", "max_age_h": 10},
    # The tick above proves the OUTBOUND half (the Mac pushing previews). It says
    # nothing about the INBOUND half: Jalal replying to the bot. Those die
    # independently — the tick keeps writing TICK OK while an unhooked bot
    # silently swallows every reply. Rostered 2026-08-25.
    # repo: None on purpose, so a healthy sibling row cannot paint over it in
    # Notion (last-row-wins trap).
    {"name": "aoife-school-bot (telegram webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "SCHOOL_BOT_TOKEN",
     "expect_url": "https://aoife-school-bot.vercel.app/api/webhook",
     "require_guard": True},
    {"name": "aoife-school-bot (synthetic preview gets a real reply)", "repo": None,
     "probe": "bot_selftest", "url": "https://aoife-school-bot.vercel.app/api/webhook", "secret_env": "SCHOOL_WEBHOOK_SECRET"},
    # aoife-milestones-bot had NO probe of any kind before 2026-08-25 — the only
    # live service in the fleet that was entirely unwatched. It is voice-driven
    # and write-through (voice → draft → ✓ → Sheet → Doc + Notion), so a deaf bot
    # loses milestones Jalal believes were recorded; the Sheet is master and it
    # simply stops gaining rows, which looks exactly like a quiet week.
    {"name": "aoife-milestones-bot (function serving)", "repo": "aoife-milestones-bot",
     "probe": "web_200", "url": "https://aoife-milestones-bot.vercel.app/api/webhook",
     "weak_ok": "paired with the telegram_webhook row; two independent deaths"},
    {"name": "aoife-milestones-bot (telegram webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "MILESTONES_BOT_TOKEN",
     "expect_url": "https://aoife-milestones-bot.vercel.app/api/webhook",
     "require_guard": True},
    {"name": "aoife-milestones-bot (synthetic /recent gets a real reply)", "repo": None,
     "probe": "bot_selftest", "url": "https://aoife-milestones-bot.vercel.app/api/webhook", "secret_env": "MILESTONES_WEBHOOK_SECRET"},
    # notebooklm-drip — RETIRED 2026-09-12. The drip finished its job: the 41
    # notebooks are populated and Jalal does not need it nightly any more, but
    # wants it available later. com.jalal.notebooklm-drip is unloaded and its
    # plist parked in ~/Library/LaunchAgents/_disabled-2026-09-12/. This row is
    # kept commented rather than deleted so reviving the job is one un-comment
    # here plus `launchctl bootstrap` on the parked plist — a deleted row would
    # mean a revived job silently runs unwatched.
    # {"name": "notebooklm-drip (nightly Gemini Notebook drip)", "repo": None,
    #  "probe": "log_marker",
    #  "log_path": "~/PycharmProjects/notebooklm-library/drip.log",
    #  "log_grep": r"=== drip {date}[\s\S]*?FINISHED types_still_open="},
    # Added 2026-08-18 with the Google Calendar sync (launchd
    # com.jalal.aoife-gcal-sync, scripts/gcal-sync/run.sh, 04:10 daily — after
    # the 03:40 planner backup, before this 05:00 check, so TODAY's marker is
    # the one that should be there and the {date} alternation is just slack).
    # `GCAL-SYNC OK` specifically, NEVER a bare `GCAL-SYNC`: the job prints
    # `GCAL-SYNC WAITING <calendar-api-disabled|calendar-not-shared-yet|
    # write-permission>` — one per owner setup step — and EXITS 0 while any of
    # them is pending, so exit code and file mtime both say "healthy" for a sync
    # that has never published a single event. Those WAITING states are exactly
    # what live_since covers: not an error tonight, but if it is still WAITING
    # on 2026-08-20 the owner needs telling, and this probe is what tells him.
    # All three cleared on 2026-08-18 and the first real sync published 12
    # events that evening, so this could have been tightened to 08-19 — it is
    # NOT, deliberately: that evening's manual kickstart wrote an OK marker
    # dated 08-18 into this very log, and the probe's today|yesterday window
    # would let it satisfy an 08-19 check even if the 04:10 run had failed.
    # Starting at 08-20 means the first graded morning can only be satisfied by
    # a marker the scheduled job actually produced.
    # repo is None ON PURPOSE: aoifes-schedule already owns the
    # aoife-planner-backup row, and notion_health.py stamps one row per repo
    # with the LAST result winning — a green backup would paint over a red
    # calendar sync (the same trap documented on dhaka-hotels). Telegram
    # carries both entries independently.
    {"name": "aoife-gcal-sync (nightly Google Calendar publish)", "feeds_screen": True, "screen_repo": "aoife-calendar", "repo": None,
     "probe": "log_marker",
     "log_path": "~/Library/Logs/aoife-gcal-sync.log",
     "log_grep": r"GCAL-SYNC OK {today}",          # runs 04:10, before the check
     "live_since": "2026-08-20"},
    # mental-models-backstop (6 AM cron-miss dispatcher) — ROW RETIRED 2026-10-12
    # with mental-models itself (see the mental-models note below).
    # Added 2026-08-24 with the daily-trackers deploy (launchd
    # com.jalal.daily-trackers, run_daily.sh, 3:30 AM + 4:30/5:30 AM retries —
    # widened from 4:30/5:30 to the fleet-standard 3-slot ladder the same
    # evening).
    # Appends five metric rows (Zillow Zestimate, Redfin estimate, MND 30-yr
    # mortgage rate, USD-CAD, USD-BDT) to the "Automa Data" Google Sheet that
    # the Daily Trackers spreadsheet reads live. `TRACKERS_OK 5/5`
    # specifically: a partial night prints `TRACKERS_FAIL [...]` instead
    # (per-metric isolation still writes what it can), and a bounds-rejected
    # value is a FAIL by design — a wrong number in that sheet is worse than a
    # missing one. The 3:30 marker exists well before the 5:00 check; if only
    # the 5:30 retry succeeds, the 6:30 slot sees it (the {date} window is
    # extra slack, not the mechanism).
    {"name": "daily-trackers (nightly Automa Data sheet update)", "repo": "daily-trackers",
     "probe": "log_marker",
     "log_path": "~/PycharmProjects/daily-trackers/cron.log",
     # {today}: slots 3:30/4:30 precede the check; a 5:30-only success is
     # re-graded green by the 6:30 retry slot.
     "log_grep": r"TRACKERS_OK 5/5 date={today}",
     "live_since": "2026-08-25"},
    # sheets-backup: nightly git snapshot of every sheet feeding the finance
    # dashboard + Automa Data (cron 06:10 UTC, ~3 h old at the 09:00 check; one
    # missed night reads ~27 h, so 24 catches it same-morning). The marker is
    # printed only after every fetch passed sanity_check, so a garbage/partial
    # night cannot paint the row green. Marker shape is anchored by a unit test
    # in sheets-backup — change both sides together.
    # 28, not 24 (DST replay 2026-09-12). The 06:10 UTC cron really lands 10:29-11:11
    # UTC, AFTER the 05:00 check, so the check always grades the previous run. At
    # 05:00 EST (10:00 UTC) that age is ~23.5 h, and one early run (before 10:00 UTC)
    # next to a normal one tips 24 h into a false red. Detection is not delayed: a
    # missed run is still red at the next morning's check either way.
    {"name": "sheets-backup (nightly sheets -> git)", "repo": "sheets-backup",
     "probe": "gh_run", "workflow": "backup.yml", "max_age_h": 28,
     # [1-9] (round 8): "0 owned tabs" is a run that backed up nothing.
     "log_grep": r"\dZ BACKUP OK: [1-9]\d* owned tabs, [1-9]\d* public sources",
     # AWS one-clock-sheets-backup (06:10 UTC) is the primary since 2 Oct 2026.
     "expect_event": "workflow_dispatch"},
    # ── ported off n8n 2026-08-24 ───────────────────────────────────────────
    # mental-models — ROWS RETIRED 2026-10-12 (Jalal: hardly reads it). daily.yml +
    # keepalive.yml disabled (gh workflow disable), AWS one-clock-mental-models
    # DISABLED, Mac backstop plist → com.jalal.mental-models-backstop.plist.retired.
    # Re-enable: see mental-models/AGENTS.md top note, then restore the gh_run row
    # (workflow daily.yml, max_age_h 24, log_grep MENTAL-MODELS OK [1-3]/3
    # date={date} index=\d+->\d+, expect_event workflow_dispatch) from git history.
    # voices-bot is a WEBHOOK, not a cron — there is no scheduled run to grade,
    # so "did it run" is the wrong question. The two ways it dies silently are
    # (a) the Vercel function stops serving and (b) Telegram stops pointing at
    # it. Neither probe catches the other's failure, so both are rostered:
    # a dead function still has a valid webhook registration, and an unhooked
    # bot still serves 200 on a GET.
    {"name": "voices-bot (function serving)", "repo": "voices-bot",
     "probe": "web_200", "url": "https://voices-bot.vercel.app/api/webhook",
     "weak_ok": "paired with the telegram_webhook row; two independent deaths"},
    # (b) — the one that actually happened, twice, on 2026-08-24.
    {"name": "voices-bot (telegram webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "VOICES_BOT_TOKEN",
     "expect_url": "https://voices-bot.vercel.app/api/webhook"},
    {"name": "voices-bot (synthetic /nuts gets a real reply)", "repo": None,
     "probe": "bot_selftest", "url": "https://voices-bot.vercel.app/api/webhook", "secret_env": "VOICES_WEBHOOK_SECRET"},
    # NUTS — rostered 2026-08-25 after Jalal spotted it missing. It is the
    # highest-consequence thing in the fleet (it models a live ~$178k Composer
    # symphony) and was the ONLY unwatched link in a chain whose watched end was
    # reporting green: trading-algorithm- ✅ + voices-bot ✅ both sit downstream
    # of this endpoint, and both go quiet — not red — when it freezes.
    # Two probes because they fail independently, same reasoning as voices-bot:
    # the API is what the consumers actually read, while the site is what Jalal
    # reads. A dead Vercel frontend leaves the API serving perfectly, and a
    # frozen API leaves the frontend rendering a stale page at HTTP 200.
    {"name": "NUTS (trading signal API)", "feeds_screen": True, "screen_side": True, "repo": "NUTS",
     "probe": "nuts",
     # 10 Dec 2026: com.jalal.nuts-compute-344 retired (main-match-344 reads 3:44 on the engine), so no 3:44 check.
     "read344_since": "2999-01-01",
     "url": "https://ju9t7h8903.execute-api.us-east-1.amazonaws.com/evaluate"},
    # nuts-sooty, NOT nuts.vercel.app — that is an unrelated old app that would
    # serve a cheerful 200 forever (see reference-nuts-algo).
    {"name": "NUTS (visualizer site)", "repo": None,
     # 5 Dec 2026: the site's "/" redirects to the Algos Signal room; ?old=1 is the old site itself (this row still
     # watches that it loads: it stays up until Jalal says delete it)
     "probe": "web_200", "url": "https://nuts-sooty.vercel.app/?old=1",
     "weak_ok": "site only; the SIGNAL is graded by the nuts probe row"},
    # Live sites with no row (27 Dec 2026, fleet-health-3): a dead deploy was seen by nobody until he opened it. The root page is
    # static (no function, no CPU); its own <title> proves the right app answered. Watch re-probes web_200 rows every 30 min
    # by day, hourly at night. Dhaka trip site is behind Vercel Authentication: the bypass header gets the real page, so a
    # login wall stays red. Kid sites Watch's kid_links already loads daily (PQ Academy, Card Path, Think Lab, Number Lab,
    # Key Critters, Calm Colors) are left to it.
    {"name": "gym (site serves)", "repo": None, "probe": "web_200", "url": "https://gym-jalal.vercel.app/",
     "expect_text": "<title>Gym</title>", "weak_ok": "site only; the Sunday read it serves is graded by the gym freshness row"},
    {"name": "capital-sprint (site serves)", "repo": None, "probe": "web_200", "url": "https://capital-sprint.vercel.app/",
     "expect_text": "<title>Capital Sprint</title>", "weak_ok": "a drill page; progress lives on each device"},
    {"name": "aoife-library (site serves)", "repo": None, "probe": "web_200", "url": "https://aoife-library.vercel.app/",
     "expect_text": "<title>Aoife's Library</title>", "weak_ok": "the books ship inside the site; no producer to grade"},
    {"name": "aoife-chess (site serves)", "repo": None, "probe": "web_200", "url": "https://aoife-chess.vercel.app/",
     "expect_text": "<title>Dragon Chess</title>", "weak_ok": "a local rules coach in the page; no producer to grade"},
    {"name": "aoife-bookshelf (site serves)", "repo": None, "probe": "web_200", "url": "https://aoife-bookshelf.vercel.app/",
     "expect_text": "<title>Aoife\u2019s Bookshelf</title>", "weak_ok": "site only; its /api/freshness is not contract v1 yet"},
    {"name": "sparring (site serves)", "repo": None, "probe": "web_200", "url": "https://sparring-rose.vercel.app/",
     "expect_text": "<title>Sparring</title>", "weak_ok": "site only; its data API (opening-coach) is graded by the chess blunders row"},
    {"name": "dhaka trip site (serves behind its login)", "repo": None, "probe": "web_200", "url": "https://dhaka-flights.vercel.app/",
     "bypass_env": "DHAKA_VERCEL_BYPASS", "expect_text": "<title>Trip \u00b7 Jan to Feb 2027</title>",
     "weak_ok": "the trip plan page; its nightly jobs retired 10 Dec (booked)"},
    # nuts-radar's risk is not uptime, it is a stale copy of NUTS's tree shape
    # silently reporting the wrong consequences — so this runs the repo's own
    # selfcheck.js against live /evaluate. See probe_nuts_radar.
    # nuts-radar (catalyst board) ROW RETIRED 2026-12-10 with its 04:30 job com.jalal.nuts-radar
    # (Jalal: retire; catalysts were cut from Algos on 4 Dec). The Tranche tab rows below stay.
    # health-hub (Jalal's health app, 2026-08-26): the tick loop IS the product —
    # med nags, eating-window alerts and fridge prompts all ride on it, and a
    # web_200 would stay green with the scheduler dead. /api/health exposes
    # last_tick, stamped at the END of every tick pass, so this proves the loop
    # completed recently. Primary trigger: com.jalal.health-tick every 5 min;
    # backstop: hourly GH tick.yml. max_age_h=3 tolerates a dead Mac (backstop
    # hourly, GH cron up to ~90 min late) yet pages the morning both are gone.
    {"name": "health-hub (tick loop fresh)", "feeds_screen": True, "repo": "health-hub",
     "probe": "web_fresh", "url": "https://jalal-health.vercel.app/api/health",
     "json_key": "last_tick", "max_age_h": 3},
    # Same two-independent-deaths reasoning as the other webhook bots; repo None
    # so a healthy tick row can't paint over a deaf bot in Notion.
    # Round 8: last_tick stayed fresh while every tgSend failed (each caught and
    # only console-logged -- a blocked bot or wrong chat id reached nobody).
    # tick.js now records send outcomes; red when none succeeded in 30 h or the
    # newest attempt failed. 30 h: sends land most days from 06:50 (card) to the
    # 18:00 target message, so the longest normal gap is ~13 h.
    {"name": "health-hub (Telegram sends actually delivered)", "repo": None,
     "probe": "web_fresh", "url": "https://jalal-health.vercel.app/api/health",
     "json_key": "send_ok_at", "max_age_h": 30,
     "fail_key": "send_error_at", "fail_note_key": "send_error"},
    {"name": "health-hub (telegram webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "HEALTH_BOT_TOKEN",
     "expect_url": "https://jalal-health.vercel.app/api/telegram",
     "require_guard": True},
    {"name": "health-hub (synthetic /status gets a real reply)", "repo": None,
     "probe": "bot_selftest", "url": "https://jalal-health.vercel.app/api/telegram", "secret_env": "HEALTH_WEBHOOK_SECRET"},
    # The ALERTS bot (@TweetSyn_bot, TELEGRAM_TOKEN via the Dhaka flights .env)
    # owns the Silent-digest card buttons: a tap is a callback to /api/defensive.
    # 2026-09-19 its webhook came back EMPTY mid-morning (registered at the 06:50
    # card, gone by 08:45; no script on the Mac calls deleteWebhook) and every
    # button died silently. The tick re-registers it every 5 min; this row is
    # the alarm if that ever stops working.
    {"name": "alerts bot (digest-tap webhook registered)", "repo": None,
     "probe": "telegram_webhook", "token_env": "TELEGRAM_TOKEN",
     "expect_url": "https://jalal-health.vercel.app/api/defensive",
     "require_guard": True},

    # ── 2026-09-12 coverage audit ───────────────────────────────────────────
    # A full inventory of every launchd job and cloud cron found ten live jobs
    # the roster had never watched. They were unwatched by accident of when
    # each was built, not by risk — the same finding as the 2026-08-25 audit.
    # The three daemons come FIRST because everything above them depends on
    # the Mac being awake and reachable.

    # keepawake is `caffeinate -s`. If it dies the Mac sleeps and EVERY
    # overnight row in this roster stops happening — the single highest-
    # leverage probe the fleet was missing. launchd_running, not launchd_exit:
    # see that function's docstring for why the exit column lies here.
    # toolcheck — rostered 2026-09-12. It was NOT redundant with fleet health, as
    # first suspected: fleet health grades the JOBS, toolcheck grades the TOOLS the
    # jobs are built on (24 CLI checks: arm64 brew, keys in the right .env, uv,
    # node, vercel). A broken tool surfaces through fleet health only later, as
    # whichever job happened to need it failing for a reason that reads unrelated.
    # Weekly (Sundays 04:40), hence log_block with an 8-day limit: one missed
    # Sunday reads ~8d and pages, a normal Saturday reads ~6d and does not.
    # "0 failed" is asserted, not just "it ran" — toolcheck's whole output is a
    # pass/fail count, so a run that found 20 broken tools must NOT read green.
    {"name": "toolcheck (weekly CLI toolbox physical)", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/toolcheck.log",
     "block_re": r"^===== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+\(exit \d+\) =====",
     "log_grep": r"[1-9]\d* passed, 0 failed",
     "max_age_h": 192},
    {"name": "keepawake (Mac stays awake for overnight jobs)", "repo": None,
     "probe": "launchd_running", "label": "com.jalal.keepawake"},
    # The always-on `claude remote-control` session. Its death is invisible
    # until Jalal tries to reach the Mac from his phone and cannot.
    {"name": "claude-concierge (remote session alive)", "repo": None,
     "probe": "launchd_running", "label": "com.jalal.claude-concierge"},
    # The blackout guard is RunAtLoad with NO interval — it fires on boot or
    # login, so on a week with no reboot it correctly never runs. Grading a
    # dated marker would therefore page on a perfectly healthy quiet week.
    # Assert only that it is still REGISTERED and last exited clean; that is
    # the whole failure mode worth catching (an unloaded guard is a silent
    # return to the blackout nights it exists to prevent).
    {"name": "overnight-blackout-check (guard registered)", "repo": None,
     "probe": "launchd_exit", "label": "com.jalal.overnight-blackout-check",
     "weak_ok": "RunAtLoad with no interval — a dated marker would page every no-reboot week"},

    # aoife-typing coach: every 15 min, and `--quiet` sends nothing to stdout,
    # which is why the launchd .out.log is empty and looked dead. The real log
    # is written by the script itself and carries an ISO stamp per run.
    {"name": "aoife-typing (15-min coach loop)", "repo": "aoife-typing",
     # log_tail, not "any line stamped today" (producer-side red team 2026-09-12):
     # coach.mjs stamps EVERY log() call, so "ERROR <stack>", "no state yet" (state
     # fetch broken) and "no APP_KEY" all matched as proof. It fires at :05/:20/
     # :35/:50 around the clock, so the newest line must be a FINISHED state: a
     # mission written, one already built, or a round still inside its hour.
     "probe": "log_tail", "path": "~/Library/Logs/aoife-typing-coach.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:.]+Z (?:wrote coach: |\d{4}-\d\d-\d\d: "
                  r"(?:mission already built$|last round \d+ min ago \S+ waiting for the hour$))",
     "max_age_h": 2,
     # A cycle logs up to ~14 min of free-model timeouts before `wrote coach`;
     # a probe inside that window must look past the retry lines (2026-09-19).
     "grace_min": 16,
     "feeds_screen": True},
    # ...and the screen side (2026-10-02): the mission the app SERVES must come
    # from her newest finished day. The row above stayed green for the three
    # weeks the screen served the 11 Sep mission (`at` vs `generatedAt`).
    {"name": "aoife-typing (screen serves the newest coach mission)", "repo": "aoife-typing",
     "probe": "freshness", "url": "https://aoife-typing.vercel.app/api/freshness",
     "expect_items": ["coach mission"]},
    # aoife-mathcamp (2026-11-14): her next lesson must be planned from her newest sitting (Mac brain,
    # every 20 min 07-22, grace 3 h). Seed lessons cover an empty queue, so a stale plan never blocks her.
    # Brain job RETIRED 27 Dec 2026 (his yes: never used). Green while she has no sitting; red = she played, so
    # bring the job back (one line in aoife-mathcamp AGENTS.md, Brain).
    {"name": "aoife-mathcamp (next lesson planned from her newest sitting)", "repo": "aoife-mathcamp",
     "probe": "freshness", "url": "https://aoife-mathcamp.vercel.app/api/freshness",
     "expect_items": ["next lesson plan"]},
    # Times Lab coach (2026-12-27): launchd com.jalal.times-coach (20:05) reads her save and writes the plan her
    # home screen shows as Today (aoife-times tools/coach.mjs → KV times:plan). It writes every night, played or not.
    # The screen row is red when she has answers more than 26 h newer than the plan on her screen.
    {"name": "times-coach (nightly plan for Times Lab, Mac)", "repo": "aoife-times",
     "probe": "log_tail", "path": "~/Library/Logs/times-coach.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:.]+Z wrote plan: (?:focus [×÷]\d+ (?:main|alt|heart)|no focus) · \d pieces · \d+ cards$",
     "max_age_h": 26, "feeds_screen": True},
    {"name": "aoife-times (Today plan built from her newest answers)", "repo": "aoife-times",
     "probe": "freshness", "url": "https://aoife-times.vercel.app/api/freshness",
     "expect_items": ["coach plan"]},
    # Gym Sunday read (2026-12-27): launchd com.jalal.gym-review (Sunday 21:00) has Claude read the week's workouts
    # and saves up to 3 one-tap changes the app shows on Home (gym tools/review.mjs → KV gym:review). It saves every
    # Sunday, workouts or not, so the log is at most 7 days old (+4 h: DST night, a slow run). The screen row is red
    # when the read the app serves is older than 8 days.
    {"name": "gym-review (Sunday read for the Gym app, Mac)", "repo": "gym",
     "probe": "log_tail", "path": "~/Library/Logs/gym-review.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:.]+Z saved: \d tip\(s\) of \d+ offered$",
     "max_age_h": 172, "feeds_screen": True},
    {"name": "gym (Home serves this week's Sunday read)", "repo": "gym",
     "probe": "freshness", "url": "https://gym-jalal.vercel.app/api/freshness",
     "expect_items": ["weekly read"]},
    # later-jar (2026-10-02): every tab reads the cached YNAB copy (jar:ynab:cache,
    # 5-min refresh). Red when the screen is stuck on a copy > 1 h old (YNAB down).
    {"name": "later-jar (screen serves a fresh YNAB copy)", "repo": "later-jar",
     "probe": "freshness", "url": "https://later-jar.vercel.app/api/freshness",
     "expect_items": ["ynab-jars"]},
    # chess blunders (2026-12-16): launchd com.jalal.chess-games (05:30) runs Stockfish over his real chess.com
    # games and writes the list Sparring's Blunders drill shows (opening-coach api/blunders.js, KV
    # opening-coach:blun). It writes every night, new games or not. Red when the served list is > 30 h old.
    {"name": "chess blunders (Sparring serves last night's game review)", "repo": "opening-coach",
     "probe": "freshness", "url": "https://opening-coach.vercel.app/api/freshness",
     "expect_items": ["blunders"]},
    # algos (2026-12-04): Jalal's one Composer dashboard. Every card is a relayed copy of a feed the
    # Mac or the night shift writes (own, split, centred, night-shift KV, this health file). Catalysts cut
    # for good 4 Dec (algos 3d1ad4e, his call). test_algos_row_matches_the_sites_freshness_parts pins this list.
    # Red when the screen serves a copy past its feed's own cadence. Ages only; the site itself is private.
    {"name": "algos (screen serves fresh algo feeds)", "repo": "algos",
     "probe": "freshness", "url": "https://algos-jalal.vercel.app/api/freshness",
     # headline (6 Dec 2026): its since-live line, which wayback-backtester build/refresh.sh adds a close to each morning
     # (09:40, Mon–Sat). Graded by the close it reaches (22 h after a close), so a silently missed morning reds here.
     # main-match (9 Dec 2026): the Engine v Composer card, graded by the close it covers (due by the next weekday 06:45 + 3 h).
     # months (22 Dec 2026): the Months tables built into the site. Today's live reads have their own row below.
     "expect_items": ["split", "centred", "own", "lane", "health", "headline", "main-match", "months"],
     "skip_items": ALGOS_LIVE_ITEMS},
    # algos reads today (24 Dec 2026): Watch keeps one open item per row, so an overnight red above hid a wrong live number.
    # The name differs from the "algos-live (" job row before the bracket: the bracket is cut on his phone.
    # main-match-344 (9 Dec 2026): the card's "3:44 PM · before the trade" block, graded by the market day it covers (due 15:49 ET, 12:49 on a half-day).
    # sanity: the engine off Composer's day by over 0.5 pt, or the current read withholds its day move.
    {"name": "algos reads today (live screen)", "repo": "algos",
     "probe": "freshness", "url": "https://algos-jalal.vercel.app/api/freshness",
     "only_items": ALGOS_LIVE_ITEMS,
     "fix_note": "the reads come from ~/.local/bin/algos-live.py (every 30 min) and ~/.local/bin/main-match-344.py (3:44 PM); logs "
                 "~/Library/Logs/algos-live.log and main-match-344.log. 'sanity' = the engine is off Composer (dayvs, "
                 "written by ~/.local/bin/main-match.py at 06:45, log main-match.log), or the live read holds "
                 "back its day move (algos lib/servedFreshness.js sanityItem): find the wrong price or pack, never loosen the check."},
    # tesla-watch (2026-10-10): Mac launchd com.jalal.tesla-watch 08:10/13:10/19:10 ET opens a real
    # Chrome (Akamai blocks headless) on tesla.com -> public/data/latest.json -> git push -> Vercel.
    # Writer row: the run line only counts when Tesla was read, every formula check matched
    # Tesla's own quotes, and the data push landed. Screen row: /api/freshness reads the same file.
    {"name": "tesla-watch (Tesla lease prices read + pushed)", "repo": "tesla-watch",
     "probe": "log_marker", "log_path": "~/Library/Logs/tesla-watch.log",
     "log_grep": r"tesla-watch run {date}T\S+ tesla_ok=True checks=(\d+)/\1 .* git=(?:pushed|nothing to commit)",
     "live_since": "2026-10-11", "feeds_screen": True},
    {"name": "tesla-watch (screen serves fresh Tesla prices)", "repo": "tesla-watch",
     "probe": "freshness", "url": "https://tesla-watch-jalal.vercel.app/api/freshness",
     "expect_items": ["tesla-prices", "watch-run"]},
    # aoife-puzzles (2026-10-02): position, rematch queue and avoid-list are all
    # recomputed from her raw sessions on each request; this proves the serving
    # helpers still see her newest session.
    # aoife-cards (2026-10-18): Aoife's 500-card collection. Every game's server POSTs events; her Card Path page
    # reads cards:state through /api/state. events = newest event vs the one the page serves; power = today's
    # 9 AM power-game pick (null when he picks none). feed (2026-10-25) = newest REFUSED event POST vs the last
    # accepted event: a game whose events keep bouncing (bad key, bad body) goes red. Ages only, no child data.
    {"name": "aoife-cards (Card Path serves her newest cards)", "repo": "aoife-cards",
     "probe": "freshness", "url": "https://aoife-cards.vercel.app/api/freshness",
     "expect_items": ["events", "power", "feed"]},
    # cards-backup (2026-10-25): ~/.local/bin/cards-backup (launchd com.jalal.cards-backup, 03:45 daily) copies
    # cards:state + cards:hist to ~/.local/state/cards-backup/ (her collection cannot be rebuilt). "saved …" is
    # printed only after both reads passed the collection check and both files were written; a failure is one
    # "cards-backup: <reason>" line and no file is touched. 24 h + 1 h DST + 1 h slack.
    {"name": "cards-backup (Mac copy of her card collection)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/cards-backup.log",
     "last_line": r"^cards-backup: saved cards-\d\d\.json \+ latest\.json \(\d+ bytes, \d+ hist days\)$",
     "max_age_h": 26},
    # aoife-puzzles (screen sees her newest session) — ROW RETIRED 2026-11-14: Aoife stopped using the app;
    # repo archived on GitHub, Vercel project removed (his "get rid of").
    # moneymap-jalal (2026-10-02): the plan the site serves vs the plan files on the
    # Mac (stamped to KV every 30 min by com.jalal.moneymap-input-stamp).
    {"name": "moneymap-jalal (served plan = newest plan files)", "repo": None, "screen_repo": "moneymap-jalal",
     "probe": "freshness", "url": "https://moneymap-jalal.vercel.app/api/freshness",
     "expect_items": ["plan", "plan-input-stamp"]},
    # nightshift-site (2026-10-30): the Composer night shift (composer-auto-research/nightshift, launchd 01:30)
    # pushes one payload per night to KV ns:latest; the site serves it. Red when it is > 28 h old.
    {"name": "nightshift-site (served night = last night's run)", "repo": None, "screen_repo": "nightshift-site",
     "probe": "freshness", "url": "https://nightshift-jalal.vercel.app/api/freshness",
     "expect_items": ["night shift run"]},
    # health-hub (2026-10-02): the morning digest card vs the newest sender item,
    # and the clean-streak chip recomputed each ET day. Rewrite -> /api/health?fresh=1.
    # 2026-10-19: + inbox = age of the newest Telegram Inbox item (max 30 h). It is
    # expected here (not a second row) so a dropped item is red without grading the
    # other two twice. Row name kept so its history stays one line.
    {"name": "health-hub (digest card + streak served fresh)", "repo": "health-hub",
     "probe": "freshness", "url": "https://jalal-health.vercel.app/api/freshness",
     "expect_items": ["digest-card", "clean-streak", "inbox"]},
    # financial dashboard (2026-10-02): the Rubber Band card vs the newest NYSE close,
    # and the history sheet behind "What moved" / tap charts (2 runs/day).
    # 2026-10-09: + served:* — the 6 market routes can now serve a KV saved copy for days;
    # red when the copy predates the newest NYSE close by > 6 h, or nothing is served.
    # 2026-11-01: + fwd-pe — the SPY chart's forward P/E lens (FactSet weekly report): red when a
    # new report sits unread past 6 h, or the newest served report is over 30 days old.
    # 2026-11-01: + served:vol / served:breadth / served:polymarket (graded by the app since the robustness
    # audit; polymarket leaves the reply when nothing is served, so only expect_items sees it die) and pe —
    # the Market Valuation tile's trailing P/E: red when it lags the newest close past 6 h, or CAPE / nothing
    # stands in (served:fred grades only the FRED series and stays green then).
    # 2026-11-15: + centred — the Centred tile (/api/centred, the lane's nightly public feed, 30 h).
    # 2026-11-28: + own — the Today card (/api/own, own-watch's 06:25 feed of alarms + race, 30 h).
    {"name": "financial-dashboard (rubber band + history served fresh)", "repo": "financial-telegram-bot",
     "probe": "freshness", "url": "https://financial-telegram-bot-beryl.vercel.app/api/freshness",
     "expect_items": ["rubber-band", "split", "history-sheet", "served:spy", "served:spy-daily-move",
                      "served:market-extra", "served:fred", "served:sheets", "served:fear-greed", "fwd-pe",
                      "served:vol", "served:breadth", "served:polymarket", "pe", "centred", "own"]},
    # Daily Reader (2026-10-02): every tab graded through get_data(), the page's own
    # path. The reddit-browser web_fresh row reads the Mac's `checked` stamp, which
    # stays fresh even when list_problem() rejects the new list and the old one shows.
    {"name": "reddit-scraper (live site: every tab serves fresh data)", "repo": "reddit-scraper",
     "probe": "freshness", "url": "https://reddit-scraper-lyart.vercel.app/api/freshness",
     "expect_items": ["reddit-monthly", "reddit-yearly", "news", "am-reads", "am-reads-check",
                      "satpost", "github-trending"]},
    # voices-bot (2026-10-02): the /status reply reads health.json (this repo's own
    # run). aoife-milestones-bot: Doc + Notion mirrors vs the newest Sheet row.
    {"name": "voices-bot (/status serves a fresh fleet file)", "repo": "voices-bot",
     "probe": "freshness", "url": "https://voices-bot.vercel.app/api/freshness",
     "expect_items": ["fleet-status"]},
    {"name": "aoife-milestones-bot (Doc/Notion/recap reflect the Sheet)", "repo": "aoife-milestones-bot",
     "probe": "freshness", "url": "https://aoife-milestones-bot.vercel.app/api/freshness",
     "expect_items": ["doc-mirror", "notion-mirror", "monthly-recap"]},
    # nuts-radar Tranche tab (gist reflects the newest plan): ROW RETIRED 2026-12-27 (Jalal: he dropped the
    # plan on 3 Nov; both jobs retired, com.jalal.tranche-fresh + com.jalal.tranche-publish -> .plist.retired).
    # Aoife's Google Calendar copy (2026-10-03): gcal-drift dry-runs the sync at
    # :15/:45 (read-only scope) and stamps pending changes. A daytime planner edit
    # clears in 30 min, a late one by 04:10 (~7 h), a hand edit on the calendar by
    # the next 04:10 (~24 h) -> 25 h grace.
    {"name": "aoife calendar (Google copy matches the planner)", "repo": None,
     "screen_side": True, "screen_repo": "aoife-calendar",
     "probe": "pending_stamp", "path": "~/.local/state/aoife-gcal-drift.json",
     "max_check_age_h": 1.25, "pending_grace_h": 25},
    # Aoife's schedule busy marks (2026-10-11): run.sh's gcal-busy reads Jalal's +
    # Nabila's Google free/busy (07:00-21:59 ET via the bot tick, + 04:10) ->
    # KV aoife_busy -> the amber "Busy" marks on the app. servedAgeH = the OLDEST
    # calendar's last good read; null until both calendars are shared with the
    # service account (free/busy only) -- red here is the reminder. quiet_red: a
    # convenience overlay going stale is not an outage. repo None: aoifes-schedule
    # already owns the aoife-planner-backup row (one Notion row per repo).
    {"name": "aoifes-schedule (screen freshness)", "repo": None, "screen_repo": "aoifes-schedule",
     "probe": "freshness", "url": "https://aoifes-schedule.vercel.app/api/freshness",
     "expect_items": ["calendar busy times"], "quiet_red": True},
    # Work that lives only on this Mac (2026-10-03): on 2-3 Oct six repos had
    # commits never pushed (later-jar 8 days). quiet_red: shows in the morning card
    # but never buzzes -- a reminder, not an outage. Never pushes anything itself; since
    # 21 Oct a red row makes run_health.sh's ~/.local/bin/unpushed-autofix open one silent
    # Fix session that pushes what is safe (deploy cap checked) and logs the rest to OPEN.md.
    {"name": "unpushed work (commits only on this Mac)", "repo": None,
     "probe": "unpushed_work", "quiet_red": True,
     # human_fix (10 Oct 2026): red clears when Jalal pushes, not with the clock, so a
     # noon red + morning green is a fix, not an hour-dependent check -- offhours_note
     # skips it (9 Oct: carmax pushed 21:14 read as "only passes at certain hours").
     "human_fix": True,
     "roots": ["~/PycharmProjects", "~/.local/bin", "~/concierge"], "max_age_h": 24,
     "ignore": {"nafis-mortgage": "retired one-off (3 Oct 2026); GitHub repo gone, kept on the Mac only",
                "filee-local": "private offline build; push URL DISABLED on purpose, never push (20 Oct 2026)"}},

    # 10 Oct 2026 robustness audit: five Mac jobs had NO row, so a crash or a job
    # that stopped firing was silent. Each row reads the job's own outcome line.
    # aaii-macromicro: the AAII backup feed (Thu 13:30/17:30, Fri 09:30/14:00).
    # Longest healthy gap = Fri 14:00 -> Thu 13:30 = 167.5 h. Exits 1 with "FAIL ..."
    # Success = "OK" (repo already current) or "PUSHED" (new week committed, 16 Oct 2026:
    # the 15 Oct real push read red because only OK matched). DRY never counts.
    {"name": "aaii-macromicro (AAII backup feed, Mac)", "repo": "financial-telegram-bot",
     "probe": "log_tail", "path": "~/Library/Logs/aaii-macromicro.out.log",
     "last_line": r"^\S+ (OK|PUSHED) (macromicro|aaii\.com) ", "max_age_h": 170,  # aaii.com direct read first since 26 Oct
     "outcomes": {"src": "~/PycharmProjects/financial-telegram-bot/scripts/aaii-mac/aaii-macromicro.mjs",
                  "verb_re": r"log\(`([A-Z]+) ",
                  "ok": {"OK": "2026-10-09T18:00:11.855Z OK macromicro 2026-10-08 → week 2026-10-07: bull 40.3 | repo already has 2026-10-07 (macromicro) — no commit",
                         "PUSHED": "2026-10-15T21:30:14.351Z PUSHED macromicro 2026-10-15 → week 2026-10-14: bull 38.7 | replaced 2026-10-07 | commit 09dd4bd"},
                  "not_ok": ["FAIL", "DRY"]}},
    # podcast-requests: every 30 min since 27 Dec 2026 (his call; was 5 min, the row name keeps the old words: it is a key); takes taps AND uploads done
    # scripts to ElevenReader. Every run ends with one PODCAST RUN line; stalled=N>0 means
    # a tap is 2 h+ old and not in ElevenReader (it also pinged why) -> red until it lands.
    {"name": "podcast-requests (Podcast-this taps -> ElevenReader, every 5 min)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/podcast-requests.log",
     "last_line": r"PODCAST RUN: docs=\d+ writing=\d+ uploaded=\d+ stalled=0$", "max_age_h": 1,
     "outcomes": {"src": "~/PycharmProjects/podcast-factory/favorites-queue/pull_requests.py",
                  "verb_re": r"PODCAST (RUN|REQUESTS(?: FAILED)?)",
                  "ok": {"RUN": "2026-10-16T19:45:06Z PODCAST RUN: docs=0 writing=0 uploaded=0 stalled=0"},
                  "not_ok": ["REQUESTS", "REQUESTS FAILED"]}},
    # openrouter-spend-watch (10 Oct 2026, Jalal: alert if OpenRouter spends > $1 in a day):
    # hourly at :23 it reads the account's total usage and pings the alerts thread once a
    # day over $1. One line per run is its only output, so a dead job = silent spend.
    {"name": "openrouter-spend-watch ($1/day spend alert)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/openrouter-spend-watch.log",
     "last_line": r"^\S+ \S+ OPENROUTER SPEND today=-?\d+\.\d\d sent=[01]$", "max_age_h": 2,
     "outcomes": {"src": "~/.local/bin/openrouter-spend-watch", "verb_re": r"(OPENROUTER SPEND(?: [A-Z]+\b)?)",
                  "ok": {"OPENROUTER SPEND": "2026-10-16 15:23:04 OPENROUTER SPEND today=0.04 sent=0"},
                  "not_ok": ["OPENROUTER SPEND FAILED"]}},
    # ftb-fault-matrix: nightly 21:40; only Telegrams on a FAIL, so a crash or a
    # skipped night was invisible. The backreference demands N/N -- every test passed.
    {"name": "ftb-fault-matrix (nightly backup-path drill)", "repo": "financial-telegram-bot",
     "probe": "log_tail", "path": "~/Library/Logs/ftb-fault-matrix.log",
     "last_line": r"^=== (\d+)/\1 passed ===$", "max_age_h": 26},
    # signal-ping (2026-10-31): ~/.local/bin/signal-ping, launchd 08:30 daily. Rings once when a /v2 signal
    # (AAII, VIX/3M, Lead combos) fires; quiet on every other day, so a dead job looked the same as calm
    # markets. The last line counts the signals it read from the live site; a fetch failure, a traceback or
    # "stale: <id> …" (a signal whose newest reading is 5+ days old can never fire) ends the log on another line.
    {"name": "signal-ping (dashboard signal fires -> one ping)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/signal-ping.log",
     "last_line": r"^ok \d{4}-\d\d-\d\d · [1-9]\d* signals$", "max_age_h": 26,
     "outcomes": {"src": "~/.local/bin/signal-ping", "verb_re": r'(?:print|sys\.exit)\(f?"([a-z][a-z -]*[a-z])(?::| \{)',
                  "ok": {"ok": "ok 2026-10-31 · 6 signals"},
                  "not_ok": ["stale", "signal-states failed", "would ring"]}},  # would ring = --dry, never the last line
    # x-deals (2026-10-31): ~/concierge/deals/x_deals.py, three launchd jobs, each with its own log. On 31 Oct a
    # regex named WATCH replaced the 👀 path and every unblocked run crashed before saving state, with no alert.
    # Main job: every 10 min, silent 9 PM-11 AM, so at 05:00/06:30 the last line is the 20:50 run's (~10 h).
    {"name": "x-deals (deal pings, every 10 min 11 AM-9 PM)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/x-deals.out.log",
     "last_line": r"^\d\d-\d\d \d\d:\d\d ok · \d+ new of (\d+|\?) posts$", "max_age_h": 16,  # 16 Nov: new of read
     "grace_min": 10, "grace_lines": 400,  # a daytime check mid-run: one run logs 100+ deal lines
     # 1 Nov: a finished run whose source (X list, Slickdeals, taste check, Amazon pages) failed 30+ min ends
     # "FAILED · …"; the runs every 10 min keep the log young, so without this grace hid it behind an old ok
     "grace_unless": r"^\d\d-\d\d \d\d:\d\d FAILED · "},
    {"name": "x-deals-bryan (10 AM DealsByBryan queue)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/x-deals-bryan.out.log",
     "last_line": r"^\d\d-\d\d \d\d:\d\d bryan: queued [1-9]\d* deals$", "max_age_h": 26},  # 0 = the page never loaded
    {"name": "x-deals-taste (Sunday 11 AM taste-profile update)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/x-deals-taste.out.log",
     "last_line": r"^\d\d-\d\d \d\d:\d\d taste-week: (no taps this week|\d+ taps already in the profile|proposed \d+ line changes)$",
     "max_age_h": 170,  # weekly: Sunday 05:00 sees last Sunday's run, ~163 h + the DST night
     "outcomes": {"src": "~/concierge/deals/x_deals.py", "verb_re": r'log\(f?"taste-week: (?:\{[^}]*\} )?([A-Za-z][a-z ]*[a-z])',
                  "ok": {"no taps this week": "11-01 11:00 taste-week: no taps this week",
                         "taps already in the profile": "11-01 11:01 taste-week: 4 taps already in the profile",
                         "proposed": "10-29 10:18 taste-week: proposed 7 line changes"},
                  "not_ok": ["Claude failed"]}},
    # deals-board (2026-10-31): ~/PycharmProjects/deals-board/scripts/publish.py at :05/:35 all day uploads the
    # private deals site's latest.json to Blob (git push until 12 Nov: each one rebuilt the site). A traceback goes to deals-board.out.log, so here it shows as a stale log.
    # Screen row: /api/freshness reads the same blob (login-only site: bypass secret, his OK 31 Oct).
    {"name": "deals-board (publish deals to the private site)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/deals-board.log",
     "last_line": r"^deals-board publish \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d deals=[1-9]\d* taps=\d+ site_taps=ok blob=(uploaded|unchanged)$",
     "max_age_h": 2, "feeds_screen": True, "screen_repo": "deals-board"},
    {"name": "deals-board (screen serves fresh deals)", "repo": None, "screen_repo": "deals-board",
     "probe": "freshness", "url": "https://deals-board-jalal.vercel.app/api/freshness",
     "expect_items": ["deals-feed"], "bypass_env": "DEALS_VERCEL_BYPASS"},
    # puzzle-flags (2026-11-15): ~/concierge/puzzle-flags/flags.py at :07/:37, 07:07-21:37, reads the tutor's 🚩 "Puzzle
    # wrong?" flags from Think Lab, Story & Number Lab and Math Camp; 18:00-22:00 it runs one Claude fix session per flag
    # (credit lane), whose lines land in the same log before the tick's own end line. An app it cannot read ends
    # "FAILED n app(s) unreachable". 17 Nov: the ok line says what it checked ("0 open of 2 flags · 3 apps checked"):
    # the bare "ok · 0 open" read as an empty fetch to Jev (Watch 12a0b6d2). At 05:00/06:30 the last line is the 21:37 tick's (~9 h, + the DST night).
    {"name": "puzzle-flags (tutor's 🚩 puzzle flags picked up)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/puzzle-flags.log",
     "last_line": r"^\d\d-\d\d \d\d:\d\d (ok · \d+ open of \d+ flags · [1-9]\d* apps checked|off)$", "max_age_h": 11,  # off = his switch (state/off)
     "grace_min": 65, "grace_lines": 300,  # a check during an evening fix session: its report sits after the last ok
     "grace_unless": r"^\d\d-\d\d \d\d:\d\d FAILED "},
    # midterms (2026-10-31): ~/.local/bin/midterms-odds. Daily 06:40 posts the brief line; after the race is
    # settled it prints "done | …". "polymarket read failed" still ends on "posted | ⚠️ couldn't read Polymarket":
    # he sees that on the brief, so it is not a silent failure.
    # midterms-odds + midterms-mi-flip ROWS RETIRED 2026-12-10 with their jobs (election was 3 Nov).
    # chess-review (2026-11-02): ~/.local/bin/chess-review, every 15 min; opens a coach review session after a play.
    {"name": "chess-review (coach review after each play, every 15 min)", "repo": None,
     "probe": "launchd_exit", "label": "com.jalal.chess-review",
     "weak_ok": "logs started/quiet/playing/opened lines; a failed read or session open exits 1 until a clean run"},
    # changedetection: KeepAlive server on :5055 (IRS page watches).
    {"name": "changedetection (local watch server :5055)", "repo": None,
     "probe": "web_200", "url": "http://127.0.0.1:5055/", "expect_text": "<title>Change Detection</title>",
     "weak_ok": "a server that answers is the whole job; watches report on their own"},

    # financial-telegram-bot's two LOCAL launchd jobs. The two existing
    # financial-telegram-bot rows grade the cloud daily report and the
    # self-health monitor; neither sees these, on the highest-stakes
    # automation in the fleet.
    {"name": "defensive-nag (hourly risk prompt)", "repo": None,
     # log_tail (red team 2026-09-27): the {date} marker is a UTC date, so a nag
     # that died at 20:20 still passed ~33 h later. Runs hourly 08:20-22:20 local
     # into one log (stdout+stderr); at 05:00 the last write is ~6.7 h old and at
     # the 06:30 re-check ~8.2 h. 11 h, not 9 (round 8): the night clocks go back
     # adds a real hour, and 9 h false-redded -- LOUDLY -- that one morning a year.
     # Still catches a missed evening; a traceback ends the log on a non-indented,
     # non-marker line.
     "probe": "log_tail", "path": "~/Library/Logs/defensive-nag.log",
     # Round 8: every run now ENDS with "  nag outcome: sent=N failed=N pending=X"
     # (a failed reminder used to leave no trace). Only failed=0 is green.
     "last_line": r"^nag outcome: sent=\d+ failed=0 pending=\w+$", "max_age_h": 11},
    # rubber-band is weekdays 18:30 ONLY, so a Monday 05:00 check is looking at
    # Friday evening — ~58 h. A dated marker would page every Monday.
    # 10 Oct 2026: was a flat 72 h, so a missed Tuesday stayed green until Thursday
    # evening. Now weekday_only: Fri 18:30 -> Mon 05:00 counts 10.5 h; one missed
    # weekday run -> 34.5 h at the next morning check -> red. 28 h leaves room for
    # a late-firing run (Mac asleep at 18:30) without a false red at 20:00.
    # Was file_mtime with weak_ok "prints no success marker". Not true (red team
    # round 4): every run prints `published -> <gist raw URL>` after the gist
    # write succeeds. Graded on the newest run block only; 72h covers Fri 18:30
    # to the Monday 05:00 check.
    {"name": "rubber-band (weekday evening check)", "feeds_screen": True, "screen_repo": "financial-telegram-bot", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/rubber-band.log",
     "block_re": r"^rubber-band run (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)",
     # Round 8: `published` prints even when every Composer curve failed
     # (fetch_all_curves never throws; each leg logs "curve X: FAILED") and when
     # a colour-change alert logs "NOT sent". The wrapper's `=== exit 0 ===` also
     # covers the defensive-trigger evaluate that runs after the publish.
     # 26 Oct: the wrapper (financial-telegram-bot@92ebd00) prints both codes as
     # `=== exit 0 / evaluate 0 ===`; match that exact line, both must be 0.
     "log_grep": [r"^\s*published → https://gist\.githubusercontent\.com/",
                  r"^=== exit 0 / evaluate 0 ===$"],
     "fail_grep": r"curve \S+: FAILED|alert \(\d+ changes\): NOT sent",
     "weekday_only": True, "max_age_h": 28},

    # The tranche pair. 07:12 publish is the one Jalal would actually notice
    # missing. nag prints no date ("sent N chars" / "nothing due"), so it gets
    # mtime; publish stamps every line and gets the stronger dated marker.
    # tranche-nag retired 2026-09-23 (Jalal: no Tranche alerts any more; plist → .plist.retired).
    # tranche-publish (07:12 board publish): ROW RETIRED 2026-12-27 with the job (Jalal: retire both).

    # aoife-reads was the one Aoife site with no uptime probe while its eight
    # siblings all had one.
    # aoife-reads (site) — ROW RETIRED 2026-11-14: Aoife stopped using the app;
    # repo archived on GitHub, Vercel project removed (his "get rid of").
    # money-moves is deliberately NOT rostered: it has no reachable public URL.
    # money-moves.vercel.app 404s (no production alias assigned) and the
    # deployment URL 302s into Vercel SSO. There is nothing a probe could
    # asserted that would mean "Jalal can open his tax page". Fix the alias
    # first, then add a web_200 row here.

    # ── coverage audit 2026-09-27: live jobs that had NO row ────────────────
    # ynab-nag Lambda: since 26 Sep EVERY family budget nag (Later Jar,
    # NAG_MODE=app) is sent by this Lambda, every 5 min 10:00-23:55 ET via
    # EventBridge one-clock-ynab-nag -- not by a GitHub run, so no gh_run row
    # could see it. Each tick prints "[app-nag] <outcome>". A KV outage returns
    # "kv-error" on every tick and sends nothing while the Lambda stays green, so
    # the newest failure must not be newer than the newest good outcome. It has
    # no events "today" at 05:00, hence today_only=False over a 10 h window
    # (reaches back to ~19:00 the previous evening).
    {"name": "ynab-nag Lambda (family budget nags, every 5 min)", "repo": None,
     "probe": "cloudwatch_marker", "log_group": "/aws/lambda/ynab-nag",
     # active_window is the EventBridge cron itself, cron(0/5 14-23,0-3), in
     # UTC -- so it stays right across DST (10:00-23:55 EDT, 09:00-22:55 EST).
     "today_only": False, "max_age_h": 14, "active_window": ("14:00", "03:55"),
     "log_grep": r"\[app-nag\] (?:checked|before-first-slot|quiet|reminded|no-reminder|waiting|muted|sent-\d+)\s*$",
     "fail_grep": r"\[app-nag\] kv-error|Task timed out|\[ERROR\]|Budget brief failed|Traceback"},
    # dhaka-yearly (launchd 01:15): nightly.sh deploys only after the engine, the
    # rule check AND the page test pass, and undoes data.json otherwise -- so the
    # LIVE `updated_tz` moves only on a fully good night. 26 h: a run finishing
    # ~02:00 is ~3 h old at 05:00; one missed night reads ~27 h.
    # The run itself (round 8): the live site's updated_tz is also freshened by
    # manual daytime runs, and nightly.sh used to `|| true` a failed push and a
    # failed notify. Every run now ENDS with one line (engine/nightly_line.py);
    # manual runs append to the same dated file, so its last line is the latest
    # run. 01:15 launchd -> ~3-5 h old at 05:00/06:30.
    # One Clock dead-man (2026-09-27): every 5 min the Mac pushes a one-shot AWS
    # alarm 45 min ahead; if the Mac goes quiet the alarm fires a Telegram alert
    # from the cloud. This row catches the heartbeat job itself failing.
    {"name": "mac-heartbeat (One Clock dead-man switch)", "repo": "one-clock",
     "probe": "launchd_exit", "label": "com.jalal.mac-heartbeat",
     "weak_ok": "exit code only; the real check is the cloud alarm itself, which fires within 45 min of the beats stopping"},
    {"name": "dhaka-yearly (01:15 nightly run ended OK)", "feeds_screen": True, "screen_repo": "dhaka-yearly", "repo": None,
     "probe": "log_tail", "path": "~/PycharmProjects/dhaka-yearly/data/run-{today_ymd}.log",
     # NIGHTLY IDLE (2026-09-27): after the booked departure no year is left to
     # search (6-31 Jan 2027), so the run deliberately does nothing.
     "last_line": r"^(?:NIGHTLY OK plans=[1-9]\d* problems=0 pushed=[0-9a-f]{7} notify=(?:ok|none)"
                  r"|NIGHTLY IDLE: no year to search: .+)$",
     # 24, not 8 (3 Oct 2026): the dated filename + required last line already pin
     # this to TONIGHT's run; 8 h turned any off-schedule fleet run after ~09:45
     # into a false loud alert for a run that had ended OK.
     # grace (15 Oct 2026): a manual re-run appends ~300 lines to the same dated
     # file; a fleet check landing mid-run read "flights home: 18 outbound(s)
     # clicked" as the last line and paged red. While the file was written in the
     # last 75 min (a run is capped at 60), an earlier OK line from today passes.
     # The 01:15 run itself has no earlier OK line, so it cannot hide behind this.
     "grace_min": 75, "grace_lines": 2000, "grace_unless": r"^NIGHTLY ",
     "max_age_h": 24},
    {"name": "dhaka-yearly (nightly trip plans, live site)", "screen_side": True, "screen_repo": "dhaka-yearly", "repo": None,
     "probe": "web_fresh", "url": "https://dhaka-yearly.vercel.app/data.json",
     "json_key": "updated_tz", "max_age_h": 26,
     # Between trips the run prints NIGHTLY IDLE and stops refreshing on purpose
     # (from ~6 Jan 2027 until the next year is watched): PAUSED, not red.
     "paused_if": {"path": "~/PycharmProjects/dhaka-yearly/data/run-{today_ymd}.log",
                   "last_line": r"^NIGHTLY IDLE: "}},
    # AM Reads (reddit-scraper am_reads.yml, 07:45 ET + two backup crons). Both
    # outcome lines are anchored on the log's own "…Z " timestamp: the echoed
    # workflow source also contains "NO CHANGE: AM Reads already current" (the
    # Actions echo trap), but there it follows `echo "`, never the stamp.
    {"name": "reddit-scraper (AM Reads morning list)", "feeds_screen": True, "repo": "reddit-scraper",
     # 4 Nov 2026: Cloudflare walls ritholtz.com for GitHub's runners, so the Mac
     # (mac/am-reads-mac.sh, in the 07:00/08:30/10:00 daily-reader-kick) is the producer
     # and am_reads.yml only a backup that never parses. One line per run, printed only
     # after the scraper exited 0 AND parsed articles: the parse proof rides on it.
     # {date}: runs after the 05:00 check. Never grade the GH backup's "NOT NEEDED" line.
     "probe": "log_marker", "log_path": "~/Library/Logs/daily-reader-kick.log",
     "log_grep": r"{date} \d\d:\d\d:\d\d AM READS MAC (?:PUSHED [0-9a-f]{7,}|NO CHANGE) \(Extracted [1-9]\d* articles\)"},
    # llm-balance-check (launchd 08:10) is the only warning before the paid
    # OpenRouter lane runs dry. A blank balance (API/key broken) prints
    # "openrouter=" with no number and fails the row. Runs after the 05:00
    # check, so {date}.
    {"name": "llm-balance-check (daily OpenRouter balance warning)", "repo": None,
     "probe": "log_marker", "log_path": "~/Library/Logs/llm-balance-check.log",
     # sent=none|200 (round 8): the script logs whether the warning actually went
     # out; sent=notoken / sent=000 / sent=4xx is a warning that never arrived.
     "log_grep": r"{date} \d\d:\d\d:\d\d openrouter=\d[\d.]* sent=(?:none|200)\b"},
    # money-burn (10 Oct 2026): 06:20 daily 💸 digest line (OpenRouter / Claude /
    # GitHub / AWS spend). Runs at 06:20 so the 06:30 re-check grades TODAY's run (red
    # team: at 06:40 every failure surfaced ~22 h late). Only "MONEY OK posted=… with a
    # real OpenRouter number" is green; MONEY FAIL, openrouter=na or a traceback = red.
    # posted=quiet (12 Oct 2026) = a day with nothing worth saying: no card, still green.
    # --dry never writes this log.
    {"name": "money-burn (06:20 💸 digest spend line)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/money-burn.log",
     "last_line": r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d MONEY OK posted=(?:digest|direct|quiet) openrouter=\d", "max_age_h": 26,
     "outcomes": {"src": "~/.local/bin/money-burn", "verb_re": r"MONEY ([A-Z]+)",
                  "ok": {"OK": "2026-10-16 06:20:11 MONEY OK posted=digest openrouter=6.53 github=352 claude=ok aws=0.00 secs=6"},
                  "not_ok": ["DRY", "FAIL"]}},
    # own-watch (28 Nov 2026): the 06:25 read-only Composer watch of what he owns (3 Opposite 3 tripwires,
    # Main's dip-buy tripwire, a 4-runner race). It feeds the Today card on Finance /v2 (own.json in the
    # Split gist -> /api/own; the dashboard freshness row's `own` item grades what the screen serves).
    # A failed run ends `failed: ...`; --dry never writes this log. Other red last lines: `race not read ...`,
    # `unread 3+ days: NAME (why)`, `Main rules changed ...` (day 1: the dip alarm cannot heal by itself), `numbers old: last close
    # DATE` (3+ trading days behind), `Composer refused (NNN): backup numbers` (day 1: a refusal does not heal by itself),
    # `backup numbers 3+ days: ...` (Composer unread 3 mornings; days 1-2 of a plain outage end `ok` on Composer's saved history
    # carried on by the own engine's moves), `not written 3+ days: gist, site, copies` (any of the three).
    # Timing (corrected 29 Nov round 3): Watch grades this row every 2 min, so a red last line opens a fix session at once. A
    # Composer outage makes the run wait 20 + 20 min and every call tries 4 times: a run can last 80 min or more. Its stdout
    # reaches the log only when it ends, so until then the row reads yesterday's line; 26 h holds a run that ends by about 08:25.
    {"name": "own-watch (06:25 alarms on what he owns + race)", "repo": None,
     "feeds_screen": True, "screen_repo": "financial-telegram-bot",
     "probe": "log_tail", "path": "~/Library/Logs/own-watch.log",
     "last_line": r"^ok \d{4}-\d\d-\d\d · \d+ alarms tripped · race day \d+$", "max_age_h": 26,
     # for the Watch fix session (roster_rows hands it every text field of a row): where the code is, and the one trap
     "fix_note": "script ~/.local/bin/own-watch.py (tests test_own_watch.py beside it; contract "
                 "~/concierge/notes/own-watch-2026-11-28/CONTRACT.md). FIRST run pgrep -f own-watch.py: never start a run while one "
                 "is running (a slow Composer morning runs 80 min or more and its lines reach the log only when it ends). Row "
                 "'stale' = the job did not run today or is still running; 'missing' = the log file is gone. "
                 "The lines above the last say why ('site not written: "
                 "push failed (401)', 'race not read: a runner tree changed'). 'Main rules changed' = he edited live Main: set "
                 "GUARDS to live Main's ten top guards and TELL him; but when a line above says \"dip not read: Main's tree not "
                 "parsed\", Composer changed its tree format and he edited nothing: fix spine(), leave GUARDS, do not tell him he "
                 "edited. Never change an alarm's rule, window or level. "
                 "'unread 3+ days: NAME (why)' = that alarm had no reading for 3 days, and the why is its note: 'numbers old' = "
                 "the curves stop at an old close; 'price pack behind' or 'not read' = the night shift's price pack or the dip "
                 "helper (see 'dip not read:' above); 'old ballast not served' or 'old ballast behind' = Composer no longer serves "
                 "the old ballast: tell him, no code fix; 'history short' = a curve under 760 days. "
                 "'numbers old: last close DATE' = the numbers are 3+ trading days behind: check Composer serves a newer close; "
                 "a market closed two weekdays in a row gives one false red, nothing to fix. "
                 "'Composer refused (NNN): backup numbers' = Composer said no and will not heal by itself: 401 or 403 = the "
                 "Composer key in composer-auto-research's .env no longer works (tell him, only he can make a key); 404 = a "
                 "symphony id in SIDS is gone (ask him, never guess an id). "
                 "'backup numbers 3+ days' = Composer unread 3 mornings, the feed is Composer's saved history carried on by our "
                 "own engine: check the Composer key "
                 "and api status; a plain Composer outage needs no code fix. 'not written 3+ days: gist|site|copies' = a place "
                 "the feed is written refuses (gist: gh login, a 404 = the gist is gone; site: only 'push failed (401)' is the "
                 "key: ~/.config/own-watch/push.key v the dashboard's OWN_PUSH_KEY, "
                 "compare by sha256 and never print either, and a changed Vercel env only counts after a redeploy; 422 = this "
                 "Mac's clock is 5+ min ahead or the feed carries something the dashboard relay does not know; 409 = the site "
                 "already holds a newer copy; 503 = the site's store is down; 405 = the dashboard's POST route is not deployed; "
                 "0 = no answer; copies: "
                 "~/.config/own-watch/archive or trees not writable). 'a runner tree changed' = restore with git -C ~/concierge "
                 "checkout notes/own-watch-2026-11-28/trees; never edit FROZEN or a tree to make it pass. --dry writes to neither "
                 "home, so it cannot prove a home fix; a real run (03:35-21:00 only) can ring him on a new trip."},
    # main-match (9 Dec 2026): weekdays 06:45, after own-watch. Our engine v Composer on live Main over the last 120 closes, tie
    # memory, causes; the public feed goes to the Split gist and the locked envelope to the Tranche gist, and the 'ok' line is
    # printed only after both were written. The algos "Engine v Composer" card shows it (Phase 2, 9 Dec): graded on the screen
    # by the algos freshness row's "main-match" item. Worst healthy gap: Friday 06:45 ->
    # Monday 06:45 = 72 h, + a slow own-watch wait and DST = 76 h. Other last lines: `failed: ...`, `numbers old: last close
    # DATE, the latest trading day is DATE` (Composer lacks the latest NYSE trading day; the public feed says behind: true), `engine behind: price pack ends DATE` (the night shift's pack lacks the close).
    {"name": "main-match (weekday engine v Composer on Main)", "feeds_screen": True, "screen_repo": "algos", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/main-match.log",
     "last_line": r"^ok \d{4}-\d\d-\d\d · raw \d+/\d+ · memory \d+/\d+ · (same today|different today \((tie|knock-on|new-tie)\))$",
     "max_age_h": 76,
     "fix_note": "script ~/.local/bin/main-match.py + main-match-engine.js (tests test_main_match.py beside them; spec "
                 "~/concierge/notes/main-match-2026-12-09/SPEC.md). State ~/.local/state/main-match: never hand-edit memory.json. "
                 "'engine failed' with 'patch anchor missing' above = wayback-backtester/public/engine.js changed the two lines "
                 "main-match-engine.js swaps: update the anchors A1/A2 there to the new lines, never edit engine.js. 'engine behind' "
                 "= the night shift's price pack lacks the last close (look at the nightshift log, not this job). 'numbers old' = "
                 "Composer served an old close. Composer 401/403 = the key in composer-auto-research .env (tell him). 'gist edit "
                 "failed' = gh login. 'different today (tie / knock-on / new-tie)' is the answer, NOT a failure; '(unexplained)' is red on "
                 "purpose: the engine missed Composer's last close with no tie to blame, so find why."},
    # split (24 Dec 2026): the Split number carries a flag (a tree edited since the anchor, no or an old Composer curve) or keeps an older
    # curve after a failed replay, and exits 1 on both; the site's `split` item grades age only, so nobody saw it. Not log_tail: its
    # detail quotes the log, and a Composer error there can carry a tree's id into this public repo.
    {"name": "split (Main / Opposite 3 share)", "feeds_screen": True, "screen_repo": "algos", "repo": "financial-telegram-bot",
     "probe": "launchd_exit", "label": "com.jalal.split",
     "weak_ok": "split.py exits 1 on a flag or a failed replay; the number's age is the algos row's split item",
     "fix_note": "scripts/split.py run (04:00 + 09:00), log ~/Library/Logs/split.log: the reason is its last line. "
                 "'edited since the anchor' = he re-reads both totals and re-anchors (tell him); 'no Composer curve' or an old one = "
                 "own-watch's copy (~/.local/bin/own-watch.py); 'replay failed' = the engine replay, usually Composer timing out. Never "
                 "hand-edit the anchor to clear it."},
    # main-match-344 (9 Dec 2026, SPEC phase 3): market days 15:44 ET (12:44 on a half-day: launchd fires both, the script reads
    # only in the 20-10 min before the NYSE calendar's close and logs "not today's 3:44 slot" at the other), Main's pick before Composer's ~3:50 trade: Composer's
    # inline backtest (its pick only if it has a bar for today) + our engine on live Yahoo prices appended to the night shift's
    # pack; public kinds to the Split gist, the locked why to the Tranche gist; 'ok' only after both were written. A market
    # holiday ends 'market holiday (NYSE calendar)'; Yahoo down on a trading day or a missed window = `failed:`. Worst healthy gap: Thursday 15:44 before a Friday holiday -> Monday
    # 15:44 = 96 h. The screen is graded by the `algos reads today` row's "main-match-344" item.
    {"name": "main-match-344 (Main's pick at 3:44 PM, before the trade)", "feeds_screen": True, "screen_repo": "algos", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/main-match-344.log",
     "last_line": r"^(ok \d{4}-\d\d-\d\d \d\d:\d\d · Composer (live bar|yesterday only) · engine read · ties today \d+|ok \d{4}-\d\d-\d\d already read|\S+ · (market holiday \(NYSE calendar\)|not today's 3:44 slot \(close \d\d:\d\d\)): nothing written)$",
     "max_age_h": 98,
     # the last line must be from the newest slot, the day's last due 5 min on (15:49, 12:49 on a half-day: before the trade, as the
     # site grades it): a missed 15:44 leaves 12:44's "not today's slot" line last.
     # The second try (15:47, 12:47 on a half-day) logs 'ok DATE already read' after a good first read.
     # On a half-day the 15:44 slot logs that line after the 12:44 ok; on a holiday both slots log "market holiday".
     "slot_et": (["12:44", "15:44"], 20, 5),
     "fix_note": "script ~/.local/bin/main-match-344.py (tests in test_main_match.py beside it, class At344; spec "
                 "~/concierge/notes/main-match-2026-12-09/SPEC.md phase 3). 'engine behind: price pack ends DATE' = the night shift's "
                 "pack lacks yesterday's close (look at the nightshift log); 'no live price for N funds' = Yahoo did not answer for "
                 "them (keyless, like NUTS). Composer 401/403 = the key in composer-auto-research .env (tell him). 'gist edit failed' "
                 "= gh login. A tie today is NOT a failure: it is the answer. 'NYSE calendar says today closes' = extend HOLIDAYS/HALF in "
                 "main-match.py. A by-hand --now read is kept apart (at344-manual.json), never published or scored."},
    # algos-live (10 Dec 2026, his "use the engine for everything" + "keep opposites in there"): Main AND Opposite 3 on the real
    # engine with live Yahoo prices, weekdays :15/:45 from 9:45 to 15:15 and 15:40 ET; public kinds -> Split gist, locked rules ->
    # Tranche gist; 'ok' only after both. Replaces NUTS on the Algos Signal section. The last line must be from the newest slot
    # before the NYSE close (+20 min; the day's last +5, before the trade, as the site grades it); later slots log "outside the session". The screen side is the `algos reads today`
    # row's item "algos-live". Worst healthy gap: Thursday 15:40 before a Friday holiday -> Monday 09:45 = 90 h.
    {"name": "algos-live (Main + Opposite 3 on the engine, every 30 min)", "feeds_screen": True, "screen_repo": "algos", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/algos-live.log",
     "last_line": r"^(ok \d{4}-\d\d-\d\d \d\d:\d\d · Main .+ · Opposite 3 .+|\S+ · (market holiday \(NYSE calendar\)|outside the session \(close \d\d:\d\d\)): nothing written)$",
     "max_age_h": 98,
     "slot_et": ([f"{h:02d}:{m}" for h in range(9, 16) for m in (15, 45) if (h, m) not in ((9, 15), (15, 45))] + ["15:40"], 20, 5),
     "fix_note": "script ~/.local/bin/algos-live.py (tests test_algos_live.py beside it; engine main-match-engine.js with 'path' + 'force'). "
                 "'price pack ends DATE' = the night shift's pack lacks yesterday's close (look at the nightshift log). 'no live price' "
                 "= Yahoo did not answer for a fund (keyless). 'engine failed: patch anchor missing' = wayback-backtester/public/engine.js "
                 "changed a line main-match-engine.js swaps (A1-A4): update the anchor, never edit engine.js. Composer 401/403 = the key in "
                 "composer-auto-research .env (tell him). 'gist edit failed' = gh login. 'NYSE calendar says today closes' = extend "
                 "HOLIDAYS/HALF in main-match.py."},
    # algos-watch (24 Dec 2026): Tue-Sat 07:05, ~10 min; the Compare page's feed. 'ok DATE' names the newest close in the feed, so
    # slot_et asks for each market day's close by 08:35 the next morning (00:00 + 1955 min); a holiday or weekend asks for none.
    # Worst healthy gap: Saturday 07:15 -> Tuesday 07:15 = 72 h. The site's /api/freshness has no item for this feed yet.
    {"name": "algos-watch (Compare page feed, his book v his watchlist)", "feeds_screen": True, "screen_repo": "algos", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/algos-watch.log",
     "last_line": r"^ok \d{4}-\d\d-\d\d · (\d+) of ([1-9]\d*) read · \d+ skipped$", "min_share": 0.5,
     "max_age_h": 74, "grace_min": 20, "slot_et": (["00:00"], 1955, 1955),
     "fix_note": "script ~/.local/bin/algos-watch.py. 'the 00:00 ET run due DATE is missing' = the feed lacks DATE's close: the 07:05 "
                 "job did not run, or Composer served an old close. 'Main or Opposite 3 was not read' = Composer did not answer. "
                 "Composer 401/403 = the key in composer-auto-research .env (tell him). A few skipped algos are normal, the page counts them; "
                 "'only N of M read' = under half answered."},
    # algos-ask (24 Dec 2026): a KeepAlive loop that logs only questions and errors: a quiet log is healthy, one that errors for 10+ min is not.
    {"name": "algos-ask (question relay for the Ask panel)", "repo": None,
     "probe": "launchd_running", "label": "com.jalal.algos-ask", "error_log": "~/Library/Logs/algos-ask.log",
     "fix_note": "script ~/.local/bin/algos-ask relay, log ~/Library/Logs/algos-ask.log (ids and error names only). 'only logging errors' = "
                 "alive but cut off from the site's queue: URLError = no network, HTTPError 401 or ValueError = its KV key or URL."},
    # coach-relay (27 Dec 2026, fleet-health-4): same kind of loop for Sparring's Ask dot and the Play bot -> Claude moves.
    # 26 Dec it logged ~360 errors in a row for 2.5 h with no row. Only 'MM-DD HH:MM:SS error' lines count; its older undated lines do not.
    {"name": "coach-relay (chess relay for Sparring Ask + Play bot)", "repo": None,
     "probe": "launchd_running", "label": "com.jalal.coach-relay", "error_log": "~/Library/Logs/coach-relay.log",
     "fix_note": "script ~/.local/bin/coach-relay, log ~/Library/Logs/coach-relay.log. 'only logging errors' = alive but cut off from "
                 "opening-coach /api/coachgame: URLError = no network, HTTP 5xx = the site or its KV (Upstash cap)."},
    # ynab-dhaka-moves (27 Dec 2026, fleet-health-9): from Fri 1 Jan 2027 10:00 it sends ONE card (his tap moves January's
    # money); each tick logs 'ISO-minute {state}'. Red from the 2 Jan 05:00 check until a tick logged sent=True.
    # One-shot: delete this row after 10 Jan 2027 (the job's window ends 5 Jan).
    {"name": "ynab-dhaka-moves (1 Jan card to move January money)", "repo": None,
     "probe": "log_marker", "log_path": "~/Library/Logs/ynab-dhaka-moves.log",
     "log_grep": r"(?m)^2027-01-0[1-4]T\d\d:\d\d \{'sent': True", "live_since": "2027-01-02",
     "fix_note": "script ~/.local/bin/ynab-dhaka-moves (tick every 15 min). Silent test: DRY=1 NOW=2027-01-01T10:00 FAKE_TAP=approve "
                 "STATE=<scratch>.json ynab-dhaka-moves tick. Never run `move` without DRY: it moves his money."},
    # own-watch-drill (29 Nov 2026, his "do all 5"): Sunday 07:10, breaks own-watch one way at a time on a scratch copy
    # (Composer down -> backup engine, damaged state, changed runner tree, one home down, both down) and asks the site once
    # that it refuses a feed with a wrong key (the real key is proven by the daily job's own push). Sends nothing, never calls Composer. A failed drill ends `failed: <names>`.
    {"name": "own-watch-drill (Sunday fire drill of the own-watch backups)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/own-watch-drill.log",
     "last_line": r"^ok \d{4}-\d\d-\d\d · 6 of 6 drills passed$", "max_age_h": 170,
     "fix_note": "script ~/.local/bin/own-watch-drill.py: the lines above the last name the drill that failed and what the job said. It runs "
                 "own-watch.py's main() on a temp state folder with Composer switched off; never touch the real "
                 "~/.config/own-watch or call Composer to fix it. A drill fails for more than one reason: read the lines the drill printed "
                 "under its name before touching anything. 'composer_down' failing is often the backup engine "
                 "(~/PycharmProjects/composer-auto-research nightshift run_bt + its price pack) no longer running the saved trees, "
                 "but also a pack that is behind or an alarm that reads unread."},
    # Watch (22 Oct 2026): the 2-min Mac monitor in ~/concierge/watch. Every tick whose live
    # step (reaper, cards, sessions) finished touches step.ok, so one older than 30 min means
    # Watch stopped or its live step crashes (25 Oct: state.json was saved even by a crashing tick).
    {"name": "watch-self (Mac monitor ticks every 2 min)", "repo": None,
     "probe": "file_mtime", "path": "~/.local/state/watch/step.ok", "max_age_h": 0.5,
     "weak_ok": "touched only after a tick's live step finished; age is exactly the liveness asked"},
    # Watch canary (23 Oct 2026; was fleet-diagnose's, retired the same day — Watch is the only
    # fixer now): daily after 04:30 Watch proves the Claude login (`claude -p`), the alerts bot +
    # its webhook and the tap store, and writes one CANARY OK|FAIL line. A failure re-checks
    # every 15 min (network) or hourly, so this row stays red until it really works again.
    {"name": "watch-canary (Claude login + alerts bot + tap store)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/watch-canary.log",
     "last_line": r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d CANARY OK ", "max_age_h": 26,
     "outcomes": {"src": "~/concierge/watch/checks.py", "verb_re": r"CANARY ([A-Z]+)",
                  "ok": {"OK": "2026-10-23 10:11:58 CANARY OK claude telegram webhook tapstore"},
                  "not_ok": ["FAIL"]}},
    # Hindsight (25 Oct 2026): every session's memory. /health said fine while half a busy morning's
    # prompts got no memory (recall past the hook's 10 s) and one session ran 5 days without its memory
    # tools. hindsight-preflight.sh (keeper, every 30 min) makes a real recall, starts the plugin's MCP
    # server, checks the cost guards and ends each run with ONE HINDSIGHT OK|FAIL line.
    {"name": "hindsight (session memory: real recall + MCP tools)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/hindsight-preflight.log",
     "last_line": r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d HINDSIGHT OK ", "max_age_h": 1.5,
     "outcomes": {"src": "~/.local/bin/hindsight-preflight.sh", "verb_re": r"HINDSIGHT ([A-Z]+)",
                  "ok": {"OK": "2026-10-25 12:46:39 HINDSIGHT OK recall 7.9s \u00b7 MCP starts \u00b7 prompts cancelled 59 of 258 in 24 h"},
                  "not_ok": ["FAIL"]}},
    # Always-on Telegram pollers (launchd KeepAlive) had no row (25 Oct 2026): KeepAlive restarts a
    # crash, not a loop stuck in a call. The errand desk stamps its heartbeat at the top of every
    # poll pass (<= ~65 s apart).
    {"name": "errand-desk (Telegram errands loop)", "repo": None,
     "probe": "file_mtime", "path": "~/.local/state/errand-desk/heartbeat", "max_age_h": 0.25,
     "weak_ok": "stamped at the top of every poll pass; proves the loop turns, not that a poll worked (it logs nothing per pass)"},
    # Family facts (22 Nov 2026, his ask: "make sure you don't lose any information"). The 20:30 job
    # ~/.local/bin/facts-sync touches facts-sync.ok only after ALL of: Form Filler answers copied into
    # the vault, a locked full snapshot saved, vault + snapshot copied to Google Drive, and the Drive
    # copies unlocked and matched (family-facts drill). It then logs "<ts> backup: ... DRILL OK ..." (23 Nov:
    # read that line, not the .ok mtime -- the roster lint refused a bare file_mtime row and health.json froze).
    # Failed or skipped night = "FAILED ..." last line or a stale log = red.
    {"name": "facts-sync (family facts: sync, snapshot, Drive copy, restore test)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/facts-sync.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:]+Z backup: .*DRILL OK vault \d+ lines, snapshot \d+ docs",
     "max_age_h": 26},
    # Form Filler keeper (12 Dec 2026, his ask: "make sure it's constantly updating itself"). facts-sync calls
    # ~/.local/bin/form-keeper after its backup: a Claude window reads new mail, Drive files, Notion edits and
    # the vault, queues new facts for the app and flags out-of-date wording as Sense check items. It logs one
    # line a night. "keeper: FAILED ..." or a stale log = red.
    {"name": "form-keeper (Form Filler keeps itself up to date)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/form-keeper.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:]+Z keeper: OK read mail \d+ drive \d+ notion \d+ · fields read [1-9]\d* · facts queued \d+ · flags \d+",
     "max_age_h": 26},
    # Trip watcher (19 Dec 2026, his ask: "keep an eye on everything ... inform me right away"). launchd
    # com.jalal.trip-keeper runs ~/.local/bin/trip-keeper at 07:00, 12:00, 17:00 and 21:30: a Claude window reads
    # the travel mail threads he is waiting on, keeps the trip page and its log current and rings Alerts on news.
    # One log line a run; the longest gap is 9.5 h. "trip: FAILED ..." or a stale log = red. Retire after 8 Feb 2027.
    {"name": "trip-keeper (watches travel mail, 4 runs a day)", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/trip-keeper.log",
     "last_line": r"^\d{4}-\d\d-\d\dT[\d:]+Z trip: OK (?:threads \d+ · new mail \d+ · alerts \d+ · notion edits \d+ · site edits \d+ · drafts \d+|trip over)",
     "max_age_h": 12},
    # The bookshelf bot logs a heartbeat line every hour with its failed polls in a row. Its own
    # watchdog restarts a pass stuck 2 h, so 3.5 h without a heartbeat = the watchdog failed too.
    {"name": "aoife-bookshelf-bot (hourly heartbeat, polls OK)", "repo": None,
     "probe": "log_block", "log_path": "~/Library/Logs/aoife-bookshelf-bot.log",
     "block_re": r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) heartbeat: alive, offset \d+, poll fails in a row \d+$",
     "log_grep": r"poll fails in a row [0-4]$",
     "max_age_h": 3.5},
    # pack-refresh (14 Nov 2026): wayback-backtester/build/refresh.sh, launchd Sundays 09:40, rebuilds the
    # research price pack from Yahoo, gates it, commits + pushes (= the Vercel deploy). It never retries
    # in the week, so a trailing "not now" (hours / lane job / lock) or FAILED is red. OK lands ~11:00;
    # Sun 09:40 -> next Sun 06:30 = 165 h (+1 h DST) -> 170; a missed Sunday is red Monday 05:00 (187 h).
    # grace: a Sunday 12:00 off-hours check may land mid-build (~80 min), not a red.
    # 5 Dec 2026: launchd runs it DAILY (DAILY=1); Mon–Sat it is the tree watch, which writes NO log line unless a live tree
    # changed (then that day is a full refresh and ends on the same OK line), so the 170 h rule still reads the Sunday run.
    {"name": "pack-refresh (weekly Wayback price pack, Mac)", "feeds_screen": True,
     "screen_repo": "wayback-backtester", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/pack-refresh.log",
     "last_line": r"^\[[\d-]+ [\d:]+\] pack refresh(?: OK: .* live stamp \S+|: no new day, nothing to do"
                  r"|: the pack is unchanged \(\w+\), nothing to do)$",
     "max_age_h": 170, "grace_min": 180, "grace_unless": r"FAILED|not now",
     "outcomes": {"src": "~/PycharmProjects/wayback-backtester/build/refresh.sh",
                  "verb_re": r'say "(?:pack refresh:? )?(\w[\w ]*?) ?[:,(]',
                  "ok": {"OK": "[2026-11-14 19:20:25] pack refresh OK: 2089ac \u2192 3b06cc, prices to 2026-11-13, live stamp 2026-11-14-a82c2206",
                         "no new day": "[2026-11-15 09:41:02] pack refresh: no new day, nothing to do",
                         "the pack is unchanged": "[2026-11-15 09:41:30] pack refresh: the pack is unchanged (3b06cc), nothing to do"},
                  "not_ok": ["FAILED", "not now", "start", "store", "site audit", "dry run", "put back", "tree sync", "tree watch"]}},
    # centred-publish (15 Nov 2026): ~/.local/bin/centred-publish.py, run by wayback-lane/run.sh at the end of
    # the nightly 21:00 lane, publishes the Centred feeds (the dashboard's /api/centred = its screen side, the
    # financial-dashboard row's `centred` item). One line per run: OK (an alert NOT delivered is retried next
    # run, still OK) or FAILED = red. The lane ends ~00:35 but ran to 04:28 on 15 Nov: 00:35 -> next night's
    # 04:30 = 28 h, so 26 h would false-red a late night; 30 h, the same as the dashboard's `centred` item.
    {"name": "centred-publish (nightly Centred feed, Mac)", "feeds_screen": True,
     "screen_repo": "financial-telegram-bot", "repo": None,
     "probe": "log_tail", "path": "~/Library/Logs/centred-publish.log",
     "last_line": r"^\[[\d-]+T[\d:]+[-+]\d\d:\d\d\] centred publish OK: state \w+, \d+ of \d+ off"
                  r"(?: \u00b7 alert (?:sent|cleared|NOT delivered, retried next run))?$",
     "max_age_h": 30,
     "outcomes": {"src": "~/.local/bin/centred-publish.py", "verb_re": r"centred publish ([A-Z]+)",
                  "ok": {"OK": "[2026-11-15T04:28:52-05:00] centred publish OK: state off, 2 of 31 off"},
                  "not_ok": ["FAILED"],
                  # 25 Nov: the job learned "alert cleared" (64dedff) and the verb check missed it, so the
                  # quoted words on its `told =` line are outcome words too, each with a real green sample.
                  "tail_line_re": r"told = .*", "tails": {
                      "sent": "[2026-11-15T04:28:52-05:00] centred publish OK: state off, 2 of 31 off \u00b7 alert sent",
                      "cleared": "[2026-11-25T21:36:46-05:00] centred publish OK: state centred, 0 of 31 off \u00b7 alert cleared",
                      "NOT delivered, retried next run": "[2026-11-15T04:28:52-05:00] centred publish OK: state off, 2 of 31 off \u00b7 alert NOT delivered, retried next run"}}},
    # The SCREEN side: the live site's pack (the same cal.json the page loads) ends on a recent trading
    # day. Date-only = midnight. Worst healthy gap: a market-holiday Friday, so the pack ends Thursday,
    # graded Sunday 06:30 before the run = 246.5 h (+1 h DST); 10 days (240 h) would false-red ~2-3x a
    # year, so 11 days (264 h). A missed Sunday: the writer row is red Monday, this one Tuesday.
    {"name": "wayback-backtester (live price pack fresh)", "screen_side": True, "repo": "wayback-backtester",
     "probe": "web_fresh", "url": "https://wayback-backtester.vercel.app/data/cal.json",
     "json_key": "[-1]", "max_age_h": 264},
    # wayback-main (5 Dec 2026): Wayback played the pre-24-Nov Main for 10 days. Green = the Main tree the live site ships
    # (meta.json treeHash.LIVE) is the wayback-lane seat (follows his live Main at the 21:00 lane after a hand edit). Red detail
    # = "live Main changed; run build/refresh.sh in wayback-backtester": that run copies the seat in (slimmer/sync_trees.py),
    # rebuilds, gates and ships even with no new price day (daytime only, 07:00-19:00). repo None: the cal.json row above
    # stamps the Notion row.
    {"name": "wayback-main", "repo": None, "probe": "wayback_main",
     "repo_dir": "~/PycharmProjects/wayback-backtester"},
    # wayback-drift (5 Dec 2026): Composer's own since-live return v the backtester engine's, same days (headline.json, weekly).
    # Red = they sit over 1 point apart, or the file is over 9 days old. quiet_red: a to-do for the engine, never an outage.
    {"name": "wayback-drift", "repo": None, "probe": "wayback_drift", "quiet_red": True,
     "url": "https://wayback-backtester.vercel.app/data/headline.json"},
    # checker drift (16 Oct 2026): reads each job's SOURCE for outcome words its
    # log_tail row never classified (see _outcome_drift). quiet_red: a stale checker
    # is a to-do for the checker, not an outage -- morning card only, never a buzz.
    {"name": "fleet checker drift (job logs an outcome its row does not know)", "repo": None,
     "probe": "outcome_drift", "quiet_red": True, "max_age_h": 24},
]


def _cfg_line(item) -> str:
    """One-line probe config so a failure block is self-describing."""
    keys = ("probe", "repo", "workflow", "url", "path", "label",
            "json_key", "max_age_h", "log_grep", "dest_dir", "names",
            "log_path", "live_since", "token_env", "expect_url")
    def fmt(v):
        return " + ".join(v) if isinstance(v, list) else v
    return " · ".join(f"{k}={fmt(item[k])}"
                      for k in keys if item.get(k) is not None)


def _paused(item):
    """paused_if (2026-10-03): {"path": log, "last_line": regex}. When the job's own
    newest log line says it is deliberately idle, a screen row that would go red
    on old data reports PAUSED instead (dhaka-yearly between trips: the nightly run
    prints NIGHTLY IDLE and stops refreshing data.json on purpose). The writer's
    own row still grades the job; this only stops a false red on the screen side.
    Returns the detail string, or None when not paused."""
    cfg = item.get("paused_if")
    if not cfg:
        return None
    path = os.path.expanduser(cfg["path"].replace(
        "{today_ymd}", datetime.date.today().strftime("%Y%m%d")))
    if not os.path.exists(path) and "{today_ymd}" in cfg["path"]:
        # Before tonight's run there is no log for today yet (27 Dec 2026): the newest dated log
        # decides, or every idle night would show red from midnight to the 01:15 run.
        older = sorted(glob.glob(os.path.expanduser(cfg["path"].replace("{today_ymd}", "*"))))
        path = older[-1] if older else path
    try:
        lines = [ln.strip() for ln in _read(path).splitlines() if ln.strip()]
    except Exception:                       # noqa: BLE001 -- no log = not paused
        return None
    if lines and re.search(cfg["last_line"], lines[-1]):
        return f"PAUSED — job is idle on purpose: {lines[-1][:120]}"
    return None


RUN_BUDGET_S = 20 * 60   # job-reaper stops com.jalal.fleet-health at 30 min


_SECRET_ENV_KEYS = ("token_env", "secret_env", "bypass_env")


def _redact_secrets(item, text: str) -> str:
    """Mask the row's own secrets in a detail line (20 Oct 2026 audit).

    A token with a trailing space or CRLF (run_health.sh's grep|cut keeps it)
    makes http.client raise InvalidURL / ValueError quoting the whole URL or
    header value. That is not an OSError, so it reaches run_checks unwrapped and
    str(e) would carry the token into health.json — and this repo is PUBLIC."""
    for key in _SECRET_ENV_KEYS:
        raw = os.environ.get(item.get(key) or "") or ""
        for v in (raw, raw.strip()):
            if len(v) >= 4:
                text = text.replace(v, "***")
    return text


def run_checks(rows=None) -> list:
    # The lint runs HERE, not only in main(). A red team (2026-09-12) pointed out
    # that a programmatic caller doing `from fleet_health import run_checks` would
    # bypass main() entirely and execute an unwaived liveness-only row -- which is
    # the exact route by which a backbench-shaped false green re-enters the board.
    # The guard belongs on the door the rows actually walk through.
    bad = lint_roster()
    if bad:
        names = ", ".join(i["name"] for i in bad)
        raise SystemExit(f"roster lint failed (see lint_roster): {names}")
    results = []
    started = time.monotonic()
    for item in (FLEET if rows is None else rows):
        fn = PROBE_FNS[item["probe"]]
        err = ""
        paused = _paused(item)
        # Whole-run budget (10 Oct 2026 audit): every probe has its own timeout, but
        # 14 gh_run rows x 3 slow attempts can pass the job-reaper's 30-min cap, which
        # kills the run with NO report at all. Past the budget, remaining rows are
        # filed as "probe error" (= could not check) and the run still publishes.
        if time.monotonic() - started > RUN_BUDGET_S:
            results.append({"name": item["name"], "repo": item.get("repo"),
                            "probe": item["probe"], "ok": False,
                            "detail": f"probe error: run budget exhausted ({RUN_BUDGET_S // 60} min) — row not checked",
                            "cfg": _cfg_line(item)})
            print(f"  ❌ {item['name']} — run budget exhausted, not checked")
            continue
        for attempt in range(1, 0 if paused else PROBE_ATTEMPTS + 1):
            try:
                ok, detail = fn(**item)
                break
            except Exception as e:           # noqa: BLE001 — infra error: retry
                err = _redact_secrets(item, f"probe error: {type(e).__name__}: {e}")[:300]
                if attempt < PROBE_ATTEMPTS:
                    print(f"  … {item['name']}: {err} (attempt {attempt}, retrying)")
                    time.sleep(PROBE_RETRY_PAUSE_S)
        else:                                # all attempts raised
            ok, detail = False, f"{err} (after {PROBE_ATTEMPTS} attempts)"
        if paused:
            ok, detail = True, paused
        detail = _redact_secrets(item, detail)
        results.append({"name": item["name"], "repo": item.get("repo"),
                        "probe": item["probe"], "ok": ok, "detail": detail,
                        "cfg": _cfg_line(item)})
        print(f"  {'✅' if ok else '❌'} {item['name']} — {detail.splitlines()[0]}")
    return results


# ── reporting ───────────────────────────────────────────────────────────────

def _is_retired(r) -> bool:
    """A launchd row the probe found deliberately retired (see _plist_state) —
    ok=True, but not a real "healthy" result: it still needs its roster row
    deleted, so the digest must not fold it into either the healthy count or
    a "recovered" banner."""
    return bool(r.get("ok")) and str(r.get("detail", "")).startswith("RETIRED — ")


def annotate_history(results) -> list:
    """Carry failing_since across days (before health.json is overwritten) and
    return the systems that failed last run but are healthy now.

    A row that flips from failing to RETIRED is not a recovery — the job was
    deliberately shut down, not fixed — so it is excluded here too.
    """
    try:
        prev = json.loads(_read(HEALTH_FILE))
    except Exception:                        # noqa: BLE001 — first run ever
        return []
    prev_date = prev.get("checked", "")[:10]
    prev_bad = {r["name"]: r.get("failing_since") or prev_date
                for r in prev.get("results", []) if not r.get("ok")}
    today = datetime.date.today().isoformat()
    for r in results:
        if not r["ok"]:
            r["failing_since"] = prev_bad.get(r["name"], today)
    return sorted(n.split(" (")[0] for n in prev_bad
                  if any(r["name"] == n and r["ok"] and not _is_retired(r)
                         for r in results))


def _health_history(days=30) -> list:
    """[(date, results)] for every health.json commit in the last `days` days,
    oldest first, read from git. Any git failure = []."""
    try:
        def git(*args):
            return subprocess.run(["git", "-C", REPO_DIR] + list(args), capture_output=True,
                                  text=True, timeout=30, check=True).stdout
        since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        log = git("log", f"--since={since}", "--format=%h %ad", "--date=short", "--", "health.json")
    except Exception:                        # noqa: BLE001 — never break the fleet run
        return []
    out = []
    for h, d in (line.split() for line in reversed(log.splitlines())):
        try:                                 # one bad snapshot is skipped, not the whole history
            rows = json.loads(git("show", f"{h}:health.json")).get("results")
            if isinstance(rows, list):
                out.append((d, rows))
        except Exception:                    # noqa: BLE001
            continue
    return out


def repeat_counts(results, days=30) -> dict:
    """Rows that keep coming back (27 Dec 2026): {name: {"episodes", "streak"}} for
    every row red at least once in the last `days` days, read commit by commit
    (05:00 and 06:30 each day). A run of red commits is ONE episode and a green
    commit ends it, so a row red at 05:00 and green on the 06:30 retry every day
    counts each day. `streak` = days of the red run ending now, only for rows red
    right now. Today's `results` count as the newest commit. Only rows in today's
    `results` are named. A "probe error" commit (could not check, same split as
    loud_alert) is unknown: skipped, it neither starts nor ends an episode."""
    def is_red(r):
        return not r.get("ok") and not str(r.get("detail", "")).startswith("probe error:")
    try:
        today = datetime.date.today().isoformat()
        named = lambda r: isinstance(r, dict) and isinstance(r.get("name"), str)   # a bad row is skipped, not the feature
        results = [r for r in results if named(r)]
        current = {r["name"] for r in results if not _is_retired(r)}
        seen = {}                            # name -> [(date, red)] for commits where it could be checked
        for d, rows in _health_history(days) + [(today, results)]:
            for r in rows if isinstance(rows, list) else []:
                if named(r) and r["name"] in current and (r.get("ok") or is_red(r)):
                    seen.setdefault(r["name"], []).append((d, is_red(r)))
        red_now = {r["name"] for r in results if is_red(r)}
        out = {}
        for name, flags in seen.items():
            reds = [f for _, f in flags]
            if not any(reds):
                continue
            tail = reds[::-1].index(False) if False in reds else len(reds)
            out[name] = {"episodes": sum(f and not (i and reds[i - 1]) for i, f in enumerate(reds)),
                         "streak": len({d for d, _ in flags[len(flags) - tail:]}) if name in red_now else 0}
        return out
    except Exception:                        # noqa: BLE001 — never break the fleet run
        return {}


def repeat_note(repeat) -> str:
    """One digest line naming rows with 2+ red episodes in 30 days, or red today
    for 2+ days in a row. "" when nothing qualifies."""
    hits = sorted(((v["episodes"], n) for n, v in repeat.items()
                   if v["episodes"] >= 2 or v["streak"] >= 2), key=lambda x: (-x[0], x[1]))
    shown = {}                               # one entry per short name (two probes, one app)
    for e, n in hits:
        shown.setdefault(n.split(" (")[0], f"×{e}" if e >= 2 else f"red {repeat[n]['streak']} days")
    if not shown:
        return ""
    return "🔁 Keeps coming back (30 days): " + " · ".join(
        f"{n} {v}" for n, v in list(shown.items())[:5])


def _size(lines) -> int:
    return sum(len(l) + 1 for l in lines)


def _failure_block(r, today, budget=None) -> list:
    """The lines for ONE failure. The name (and 'failing since') are the head
    and are never dropped; everything after it — config line, detail, log tail —
    is filled in until `budget` chars run out.

    Trimming has to happen HERE, per failure, not on the finished digest: a
    naive tail-chop of the whole message drops the LAST failure blocks and the
    healthy-systems line entirely, so a 4-repo outage reads as a 2-repo one.
    Losing a log tail costs a paste-into-Claude round trip; losing a failure
    name means the owner never learns that system is down.
    """
    head = [f"❌ {r['name']}"]
    since = r.get("failing_since")
    if since and since != today:
        head.append(f"   ⏳ failing since {since}")
    rest = [f"   [{r['cfg']}]"] + [f"   {dl}" for dl in r["detail"].splitlines()]
    if budget is None:
        return head + rest + [""]
    mark = "   …(detail trimmed — full text in health.json)"
    out, used = list(head), _size(head)
    for line in rest:
        if used + len(line) + 1 > budget:
            if used + len(mark) + 1 <= budget:   # the marker must fit too
                out.append(mark)
            break
        out.append(line)
        used += len(line) + 1
    return out + [""]


# A gh_run probe that never found a run at all — the workflow did not START,
# as opposed to starting and failing. Anchored to the exact string probe_gh_run
# emits for that case.
_NEVER_STARTED = re.compile(r"^no run in ")


def correlated_note(results) -> list:
    """Several workflows going stale AT ONCE is ONE event, not N separate bugs.

    On 2026-08-27 GitHub silently dropped ~9 h of scheduled events across every
    repo in the account. The digest reported that as three unrelated repo
    failures — three wrong debugging sessions — because each probe only ever
    sees its own system. Nothing here is wrong per probe; what was missing is
    the sentence that ties them together, so name the shape before the blocks.

    Only *never started* counts. A run that started and failed has a real,
    per-repo cause, and lumping those together would send the reader looking
    for a fleet outage that isn't there.
    """
    stale = [r for r in results
             if not r["ok"] and r.get("probe") == "gh_run"
             and _NEVER_STARTED.match(r["detail"])]
    if len(stale) < 2:
        return []
    repos = sorted({r["repo"] for r in stale if r.get("repo")})
    if len(repos) < 2:
        where = repos[0] if repos else "one repo"
        return [f"\u26a0\ufe0f {len(stale)} workflows in the same repo ({where}) never "
                f"started \u2014 ONE event, not {len(stale)} bugs. Debug them together.", ""]
    return [f"\u26a0\ufe0f {len(stale)} workflows across {len(repos)} repos never started "
            f"\u2014 ONE event, not {len(stale)} bugs. Suspect GitHub's cron dispatcher "
            f"before the repos: check the newest event=schedule run ACROSS all "
            f"repos first. If that is hours old it is GitHub, and recovery is "
            f"`gh workflow run <wf>` per missed workflow.", ""]


def format_digest(results, recovered=()) -> str:
    """One line when all healthy; full paste-to-Claude blocks when not.

    Every failing system is named no matter how many fail at once (a fleet-wide
    outage is exactly when the digest must not eat its own tail), and the
    "✅ the other N healthy" line always survives, so the message states the
    scope of the damage even when the detail had to be cut.

    Retired launchd rows (ok=True, detail starts "RETIRED — ", see
    _is_retired) are real signal too — a deleted-but-not-yet-removed roster
    row — but they are not failures and not "healthy" either: they are pulled
    out of both the healthy count and the "N of M FAILING" totals and listed
    in their own "🗂 retired" line so the nag to delete the row survives even
    on an otherwise all-clear day.
    """
    today = datetime.date.today().isoformat()
    retired = [r for r in results if _is_retired(r)]
    retired_names = {r["name"] for r in retired}
    counted = [r for r in results if r["name"] not in retired_names]
    bad = [r for r in counted if not r["ok"]]

    if not bad and not retired:
        text = f"✅ Fleet check {today} — all {len(counted)} systems healthy"
        if recovered:
            text += f" · recovered: {', '.join(recovered)}"
        return text

    def _retired_names() -> str:
        return ", ".join(r["name"].split(" (")[0] for r in retired)

    if not bad:
        # Nothing is actually broken — the only news is a retired row that
        # still needs its roster entry deleted. No 🚨: that emoji is reserved
        # for a real failure, or the nag trains Jalal to ignore the alarm.
        text = (f"🗂 Fleet check {today} — 0 of {len(counted)} FAILING · "
                f"{len(retired)} retired: {_retired_names()} — delete "
                f"{'this row' if len(retired) == 1 else 'these rows'}")
        if recovered:
            text += f" · recovered: {', '.join(recovered)}"
        return text

    header = f"🚨 FLEET CHECK {today}: {len(bad)} of {len(counted)} FAILING"
    if retired:
        header += f" · {len(retired)} retired"
    footer = []
    if recovered:
        footer.append(f"💚 recovered today: {', '.join(recovered)}")
    ok_full = [r["name"] for r in counted if r["ok"]]
    shorts = [n.split(" (")[0] for n in ok_full]
    # Keep the qualifier when one repo has several probes, otherwise two rows
    # collapse to "leasehackr-scraper, leasehackr-scraper" and read as a dupe.
    ok_names = [s if shorts.count(s) == 1 else full
                for s, full in zip(shorts, ok_full)]
    if ok_names:
        footer.append(f"✅ the other {len(ok_names)} healthy: {', '.join(ok_names)}")
    footer += ["", "Paste this whole message to Claude to debug "
                   "(fleet_health.py in github-notion-sync)."]

    blocks = [_failure_block(r, today) for r in bad]
    retired_block = []
    if retired:
        plural = "this row" if len(retired) == 1 else "these rows"
        retired_block = [f"🗂 retired ({len(retired)}): {_retired_names()} "
                          f"— delete {plural}", ""]
    # Header + footer (+ the retired line, which is never trimmed — it is one
    # short line) are reserved first; whatever is left is split evenly across
    # the failures, and blocks that come in under their share hand the slack
    # back to the big ones (usually a gh_run block carrying a log tail).
    note = correlated_note(results)
    room = TELEGRAM_LIMIT - len(header) - 1 - _size(note) - _size(footer) - _size(retired_block)
    if bad and sum(_size(b) for b in blocks) > room:
        share = max(0, room // len(bad))
        slack = sum(share - _size(b) for b in blocks if _size(b) < share)
        big = [i for i, b in enumerate(blocks) if _size(b) >= share]
        budget = share + (slack // len(big) if big else 0)
        blocks = [b if _size(b) < share else _failure_block(bad[i], today, budget)
                  for i, b in enumerate(blocks)]
    body = [l for b in blocks for l in b] + retired_block
    if _size(body) > room:
        # Pathological (dozens of failures at once): fall back to the roll call
        # of what is down. The names are the last thing to go, and the footer
        # is never touched. The retired line is the first thing to go — a
        # cleanup nag matters less than a live failure name.
        body = [f"❌ {r['name']}" for r in bad]
        while body and _size(body) > room:
            body.pop()
            if body:
                body[-1] = "…(+ more — full list in health.json)"
    return "\n".join([header, ""] + note + body + footer)


def digest_post(item_id, text, parse_mode="HTML", photo=None, caption=None, quiet=False) -> bool:
    """Hand an overnight message to the health-hub Silent digest instead of the chat
    (one 07:00 card, a button per item; a tap replays the full message — 11 Sep 2026).
    True = stored; False = caller sends to Telegram as before. Needs DIGEST_URL + DIGEST_KEY."""
    url, key = os.environ.get("DIGEST_URL"), os.environ.get("DIGEST_KEY")
    if not url or not key:
        return False
    payload = {"id": item_id, "text": text, "parse_mode": parse_mode, "photo": photo, "caption": caption}
    if quiet:   # counts as reported + delivered, but no row/button on the card (12 Oct 2026)
        payload["quiet"] = True
    body = json.dumps(payload).encode()
    req = urllib.request.Request(f"{url}?k={urllib.parse.quote(key)}", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode() or "{}").get("ok") is True
    except Exception as e:  # noqa: BLE001
        print(f"digest hand-off failed ({e}); sending directly")
        return False


def _telegram_send(text, silent=False) -> str:
    """Plain-text send (no parse_mode — log excerpts would break Markdown),
    3 attempts. silent=True = no buzz (the 05:00 digest; alerts stay loud).

    Returns "digest" (queued in health-hub's Silent digest — NOT yet in front
    of Jalal; the card itself goes out 06:50-07:30, see WINDOW in
    health-hub/lib/digest.js), "direct" (a real Telegram send — genuinely
    delivered), or "" on failure. already_ran_today() cares about this
    distinction (2026-09-15): a "digest" hand-off must not skip the 6:30 retry,
    or a problem that self-heals between 5:00 and 6:30 (e.g. the mental-models
    6 AM backstop) reaches Jalal's card still showing yesterday's — well,
    this morning's — stale red.
    """
    # all green = a quiet heartbeat: Jalal only wants to hear about breakage (12 Oct 2026)
    if silent and digest_post("fleet", text, "", quiet=text.startswith("✅")):   # Silent digest card first (11 Sep 2026)
        print("handed to the Silent digest (health-hub)")
        return "digest"
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print("(no Telegram creds — digest not sent)")
        return ""
    for attempt in range(1, 4):
        try:
            body = json.dumps({"chat_id": chat, "text": text,
                               "disable_web_page_preview": True,
                               "disable_notification": bool(silent)}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                print(f"Telegram digest: HTTP {r.status}")
                return "direct"
        except Exception as e:               # noqa: BLE001
            print(f"WARN: Telegram send attempt {attempt} failed: {e}")
            if attempt < 3:
                time.sleep(15)
    return ""


LOUD_FROM = datetime.time(6, 25)   # the 05:00 run stays silent; 06:30 re-checks and buzzes


def loud_alert(results, now=None, prev=None):
    """One BUZZING message when systems are still red after the 6:30 re-check.

    Red team 2026-09-27: the digest goes to health-hub's Silent card, whose button
    reads "🛠 Fleet health" whether the fleet is green or on fire -- a red fleet
    was indistinguishable from a healthy one unless he tapped. Owner decision
    2026-09-27: reds are loud. Safety rules: never before LOUD_FROM (the 05:00
    run must not wake anyone; 06:30 re-checks first, so self-healed rows never
    buzz), and once per failing name per day (a manual re-run repeats nothing).
    Returns the record to store in health.json, or the previous one unchanged.
    """
    now = now or datetime.datetime.now()
    today = now.date().isoformat()
    if prev is None:
        try:
            prev = json.loads(_read(HEALTH_FILE)).get("loud") or {}
        except Exception:                    # noqa: BLE001
            prev = {}
    already = set(prev.get("names", [])) if prev.get("date") == today else set()
    # quiet_red rows (2026-10-03) show in the digest but never buzz; nor do rows Watch is on (23 Oct).
    quiet = {i["name"] for i in FLEET if i.get("quiet_red")} | watch_handling()
    bad = [r for r in results if not r.get("ok") and r["name"] not in quiet]
    new = [r for r in bad if r["name"] not in already]
    if not new or now.time() < LOUD_FROM:
        return prev if prev.get("date") == today else {}
    # Same denominator as format_digest: retired launchd rows are not systems.
    live = [r for r in results if not _is_retired(r)]
    # Round 8: a GitHub/AWS outage at 06:30 makes every gh_run/aws row raise 3x
    # and come back "probe error: ...". Those say the CHECKER could not look,
    # not that the system is down; lumping them in sent "20 of 20 failing" --
    # the message most likely to teach him to ignore the buzz.
    real = [r for r in bad if not str(r.get("detail", "")).startswith("probe error:")]
    blind = [r for r in bad if r not in real]
    # ALERT-STYLE (24 Oct 2026): one line + the names; the full detail is the 🛠 Fleet health card.
    short = lambda rows: ", ".join(r["name"].split(" (")[0] for r in rows[:4]) + (f" +{len(rows) - 4} more" if len(rows) > 4 else "")
    if real:
        lines = [f"🛠 Fleet health · {len(real)} of {len(live)} red", short(real)
                 + (f" · {len(blind)} unchecked" if blind else "")]
    else:
        lines = [f"🛠 Fleet health · {len(blind)} of {len(live)} unchecked", "GitHub/AWS trouble · " + short(blind)]
    if _telegram_send("\n".join(lines)) != "direct":
        print("WARN: loud alert not delivered")
        # 10 Oct 2026 audit: a dropped buzz used to leave no trace -- red rows then
        # lived only on the silent card. `undelivered` makes notion_health.py's
        # cloud watchdog fail loudly (from GitHub's network) the same morning.
        kept = prev if prev.get("date") == today else {"date": today, "names": []}
        return dict(kept, undelivered=sorted(r["name"] for r in new))
    print(f"loud alert sent for {len(new)} new failing system(s)")
    return {"date": today, "names": sorted(already | {r["name"] for r in bad})}


# 23 Oct 2026: Watch (~/concierge/watch, the 2-min Mac monitor) is the only fixer. False = the
# handoff below to fleet-diagnose is off (its launchd job is retired). Undo: True + restore its plist.
DIAG_HANDOFF = False
# One message per problem (23 Oct 2026): rows Watch already graded red are its job — it sends at
# most one message for each (an ASK card, a NEVER line, "not fixed twice"), so the buzz leaves
# them out. Watch stale (> 30 min) or switched off → everything buzzes as before.
WATCH_STATE_FILE = os.path.expanduser("~/.local/state/watch/state.json")


def watch_handling():
    """Row names Watch is handling right now (graded red, Watch alive and on); else empty."""
    try:
        if (time.time() - os.path.getmtime(WATCH_STATE_FILE) > 1800
                or os.path.exists(os.path.join(os.path.dirname(WATCH_STATE_FILE), "off"))):
            return set()
        st = json.loads(_read(WATCH_STATE_FILE))
    except (OSError, ValueError):
        return set()
    return {n for n, u in st.items() if isinstance(u, dict) and u.get("status") == "red"}


DIAG_QUEUE = os.path.expanduser("~/.local/state/fleet-diagnose/queue")
DIAG_LABEL = "com.jalal.fleet-diagnose"


def queue_diagnosis(results, prev, loud, now=None):
    """Hand rows that JUST buzzed to ~/.local/bin/fleet-diagnose (10 Oct 2026).

    Owner ask: wake up to "cause + proposed fix + Approve button", not a bare red
    line. A read-only Claude run looks at each row and sends a 🩺 card. Only rows
    this run buzzed for (loud_alert's own once-a-day rule), minus "probe error"
    rows (the checker could not look) and human_fix rows (only Jalal clears them).
    Never raises: a diagnosis problem must not break the morning check.
    Returns the queued names.
    """
    try:
        now = now or datetime.datetime.now()
        today = now.date().isoformat()
        if (loud or {}).get("date") != today:
            return []
        already = set(prev.get("names", [])) if (prev or {}).get("date") == today else set()
        buzzed = (set(loud.get("names", [])) | set(loud.get("undelivered", []))) - already
        human = {c["name"] for c in FLEET if c.get("human_fix")}
        rows = [{"name": r["name"], "detail": str(r.get("detail", ""))[:600],
                 "failing_since": r.get("failing_since")}
                for r in results
                if r["name"] in buzzed and not r.get("ok") and r["name"] not in human
                and not str(r.get("detail", "")).startswith("probe error:")]
        if not rows:
            return []
        os.makedirs(DIAG_QUEUE, exist_ok=True)
        path = os.path.join(DIAG_QUEUE, f"{now:%Y%m%d-%H%M%S}.json")
        with open(path + ".tmp", "w") as f:
            # buzz_failed: the loud alert itself never reached the phone, so the
            # 🩺 cards make a sound instead of arriving silent (red team 10 Oct).
            undelivered = set(loud.get("undelivered", []))
            json.dump({"day": today, "when": f"{now:%H:%M}", "rows": rows,
                       "buzz_failed": any(r["name"] in undelivered for r in rows)}, f, indent=2)
        os.replace(path + ".tmp", path)
        subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{DIAG_LABEL}"],
                       capture_output=True, timeout=15)
        print(f"diagnosis queued for {len(rows)} row(s)")
        return [r["name"] for r in rows]
    except Exception as e:                   # noqa: BLE001 — never break the fleet run
        print(f"WARN: could not queue diagnosis: {type(e).__name__}: {e}")
        return []


def queue_night(results, now=None):
    """The 05:00 run hands its red rows to fleet-diagnose for the NIGHT FIX (18 Oct 2026).

    Owner ask (17 Oct): "before I even wake up … whatever can be taken care of is taken
    care of". The 05:00 run stays SILENT (no buzz, `loud` untouched); it only queues the
    rows red right now so the diagnosis is ready when fleet-diagnose opens its 05:45
    `Night fix` session. Same exclusions as queue_diagnosis (probe error, human_fix) plus
    quiet_red (never buzzes, so never a night fix). Never raises. Returns the queued names.
    """
    try:
        now = now or datetime.datetime.now()
        if now.time() >= LOUD_FROM:          # only the silent early run queues this way
            return []
        skip = {c["name"] for c in FLEET if c.get("human_fix") or c.get("quiet_red")}
        rows = [{"name": r["name"], "detail": str(r.get("detail", ""))[:600],
                 "failing_since": r.get("failing_since")}
                for r in results
                if not r.get("ok") and r["name"] not in skip
                and not str(r.get("detail", "")).startswith("probe error:")]
        if not rows:
            return []
        os.makedirs(DIAG_QUEUE, exist_ok=True)
        path = os.path.join(DIAG_QUEUE, f"{now:%Y%m%d-%H%M%S}-night.json")
        with open(path + ".tmp", "w") as f:
            json.dump({"day": now.date().isoformat(), "when": f"{now:%H:%M}", "rows": rows,
                       "night": True, "buzz_failed": False}, f, indent=2)
        os.replace(path + ".tmp", path)
        subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{DIAG_LABEL}"],
                       capture_output=True, timeout=15)
        print(f"night diagnosis queued for {len(rows)} row(s)")
        return [r["name"] for r in rows]
    except Exception as e:                   # noqa: BLE001 — never break the fleet run
        print(f"WARN: could not queue night diagnosis: {type(e).__name__}: {e}")
        return []


def _public_detail(detail: str) -> str:
    """The detail as committed to health.json (20 Oct 2026 audit). This repo is
    PUBLIC, and failed-run log tails come from private repos (ynab-budget-brief,
    sheets-backup). Keep the verdict line and the run URL; the full detail still
    goes to the private digest."""
    lines = str(detail).splitlines() or [""]
    keep = [lines[0].split(" — tail: ")[0]]
    keep += [l for l in lines[1:] if l.startswith("run: ")]
    return "\n".join(keep)


def publish(results, telegram_mode: str, loud=None, repeat=None) -> None:
    results = [dict(r, detail=_public_detail(r.get("detail", ""))) for r in results]
    payload = {"checked": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
               # "sent"/"failed": unchanged contract — notion_health.py's Dead-Mac
               # watchdog dies on anything but "sent". telegram_mode is the new,
               # separate signal already_ran_today() actually needs: "digest" vs
               # "direct" (see _telegram_send).
               "telegram": "sent" if telegram_mode else "failed",
               "telegram_mode": telegram_mode or None,
               "loud": loud or {},
               "repeat": repeat or {},       # repeat_counts: rows that keep coming back
               "results": results}
    _push(payload, payload["checked"])


def _push(payload, label) -> None:
    with open(HEALTH_FILE, "w") as f:
        json.dump(payload, f, indent=1)
    def git(*args):
        return subprocess.run(["git", "-C", REPO_DIR] + list(args),
                              capture_output=True, text=True, timeout=60)
    git("add", "health.json")
    # "-- health.json" commits ONLY that file. A bare commit took whatever else
    # was staged: on 2026-09-26 a test run swept a session's staged roster edit
    # into "Fleet health: 15:08" and pushed it.
    c = git("commit", "-m", f"Fleet health: {label}", "--", "health.json")
    if c.returncode == 0:
        p = git("push")
        print("health.json pushed" if p.returncode == 0
              else f"WARN: push failed: {p.stderr.strip()[:150]}")
    elif "nothing to commit" not in c.stdout:
        print(f"WARN: commit failed: {c.stderr.strip()[:150]}")


def already_ran_today() -> bool:
    """True if today's check completed AND actually reached Jalal.

    2026-09-15: this used to accept telegram=="sent", which a Silent-digest
    hand-off also sets — but a hand-off only QUEUES the item; the health-hub
    card isn't delivered until its 06:50-07:30 autoFlush window. Treating that
    as "delivered" let a 5:00 finding that self-heals by 6:30 (mental-models'
    6 AM backstop is exactly this) reach the card still showing the stale red,
    because the retry slot skipped instead of re-checking and overwriting it.
    Only a "direct" send (no digest configured, or its hand-off failed) is
    truly delivered already; "digest" must still fall through to a re-check.
    """
    try:
        h = json.loads(_read(HEALTH_FILE))
        today = datetime.date.today().isoformat()
        # A direct send at 05:00 is delivered, but it was SILENT: while rows are
        # still red and no loud alert went out today, the 6:30 slot must re-check.
        loud = h.get("loud") or {}
        unbuzzed = (any(not r.get("ok") for r in h.get("results", []))
                    and (loud.get("date") != today or bool(loud.get("undelivered"))))
        return (h.get("checked", "")[:10] == today
                and h.get("telegram_mode") == "direct" and not unbuzzed)
    except Exception:                        # noqa: BLE001
        return False


def _lock_is_fresh() -> bool:
    """A lock only backs the retry slot off while its writer is still ALIVE.

    Red team 2026-09-27: job-reaper SIGKILLs a hung 05:00 run at ~05:30, the
    finally-block never runs, and the orphaned lock (1.5 h old at 06:30, under
    LOCK_STALE_S) made the retry slot log "backing off" and exit 0 -- no digest
    that day, nothing loud until the cloud watchdog hours later. The pid inside
    the lock decides; age is only the fallback for an unreadable lock."""
    try:
        age = time.time() - os.path.getmtime(LOCK_FILE)
    except OSError:
        return False
    try:
        pid = int(_read(LOCK_FILE).strip())
    except (OSError, ValueError):
        return age < LOCK_STALE_S
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False                         # writer is dead: the lock is an orphan
    except PermissionError:
        pass                                 # alive, just not ours to signal
    return age < LOCK_STALE_S


# ── roster lint ─────────────────────────────────────────────────────────────
# Probes that assert LIVENESS, not WORK. Each is fine in the right place and
# useless in the wrong one, and the wrong one is invisible: a green row reads
# identically either way.
#
# Why this exists (2026-09-12): the roster carried a row called "backbench
# (daily trading brief)" that probed web_200 on a static site. It reported OK
# every morning for weeks. There was no repo, no scheduled job, and no brief had
# ever been sent. Nothing in the file flagged it, because choosing a weak probe
# looked exactly like choosing a strong one.
#
# So a weak probe is now a DECISION SOMEONE HAD TO TYPE. Add `weak_ok` with the
# reason liveness is genuinely sufficient for that row, or the monitor refuses to
# start. This cannot catch a wrong reason — it can only make the choice visible,
# which is the whole failure mode it is aimed at.
LIVENESS_ONLY = {"web_200", "launchd_exit", "file_mtime"}


def lint_roster(fleet=None):
    """Every liveness-only row must say why liveness is enough. Returns offenders."""
    offenders = []
    for item in (FLEET if fleet is None else fleet):
        pats = item.get("log_grep") or []
        pats = [pats] if isinstance(pats, str) else list(pats)
        # Red team 2026-09-27: log_grep=[""] or "." passed the lint and matches
        # any log -- a marker that cannot miss is decoration.
        vacuous = any(re.search(re.sub(r"\{[a-z]+\}", "", p), probe_text)
                      for p in pats for probe_text in ("", "zz"))
        weak = (item["probe"] in LIVENESS_ONLY or vacuous
                or (item["probe"] == "gh_run" and not item.get("log_grep")))
        # Round 8: a token this probe does not expand (or a typo like {yesterday})
        # is searched for literally and can never match -- a permanent false red
        # at best, and no weak_ok excuses it.
        tokens = {t for p in pats for t in re.findall(r"\{[a-z]+\}", p)}
        if item["probe"] == "cloudwatch_marker" and item.get("today_only") is False:
            bad_tok = tokens               # _cloudwatch_last_outcome expands none
        else:
            bad_tok = tokens - set(DATE_TOKENS) if item["probe"] in TOKEN_PROBES else tokens
        if bad_tok:
            item = dict(item, lint_why=f"date token {sorted(bad_tok)} is never expanded "
                                       f"by probe {item['probe']!r}")
            offenders.append(item)
        elif weak and not item.get("weak_ok"):
            offenders.append(item)
        # 2026-10-02 (aoife-typing): a writer that feeds a screen needs a row that
        # reads the SCREEN side too -- a green writer proved nothing for 3 weeks.
        # A web_fresh/nuts row that fetches the SAME file the page renders may
        # stand in, marked screen_side=True (dhaka-flights data.json, 2026-10-02).
        # screen_repo: the app a row's writer feeds / its screen check belongs to,
        # when `repo` is None or a different repo (Notion stamping uses `repo`).
        elif item.get("feeds_screen") and not any(
                (r["probe"] == "freshness" or r.get("screen_side"))
                and (r.get("screen_repo") or r.get("repo"))
                == (item.get("screen_repo") or item.get("repo"))
                for r in (FLEET if fleet is None else fleet)):
            offenders.append(dict(item, lint_why="feeds_screen but no 'freshness'/screen_side row "
                                                 f"for {item.get('screen_repo') or item.get('repo')!r}"))
    return offenders


def main(argv=()) -> None:
    now = datetime.datetime.now()
    bad = lint_roster()
    if bad:
        print("=== ROSTER LINT FAILED — refusing to run ===")
        for item in bad:
            print(f"  {item['name']}: " + (item.get("lint_why") or
                  f"probe {item['probe']!r} only proves liveness (or its log_grep "
                  f"matches anything). Give it a real success marker, or add "
                  f'weak_ok="<why liveness is enough>".'))
        raise SystemExit(2)
    if "--retry-slot" in argv:
        if already_ran_today():
            print(f"=== {now:%Y-%m-%d %H:%M} retry slot: already ran today — skipping ===")
            return
        if _lock_is_fresh():
            print(f"=== {now:%Y-%m-%d %H:%M} retry slot: earlier run still in "
                  f"progress (lock) — backing off ===")
            return
    print(f"=== Fleet health check {now:%Y-%m-%d %H:%M} ===")
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))
    try:
        results = run_checks()
        recovered = annotate_history(results)
        text = format_digest(results, recovered)
        note = offhours_note(results, now)
        if note:
            text += "\n\n" + note
        repeat = repeat_counts(results)
        rnote = repeat_note(repeat)
        if rnote and len(text) + 2 + len(rnote) <= TELEGRAM_LIMIT:   # never break the send
            text += "\n\n" + rnote
        if text.startswith("✅") and "\n\n" in text:   # a ✅ text is a quiet item the card never shows: the note leads (27 Dec 2026)
            head, _, notes = text.partition("\n\n")
            text = notes + "\n\n" + head
        mode = _telegram_send(text, silent=True)   # 05:00 digest — no buzz (11 Sep 2026)
        try:
            prev_loud = json.loads(_read(HEALTH_FILE)).get("loud") or {}
        except Exception:                    # noqa: BLE001
            prev_loud = {}
        loud = loud_alert(results, prev=prev_loud)
        # Before publish (red team 10 Oct): a git-push timeout in publish raises, and
        # health.json already marks the rows as buzzed, so nothing would queue later.
        if DIAG_HANDOFF:                     # off since 23 Oct: Watch finds and fixes reds itself
            queue_diagnosis(results, prev_loud, loud)
            queue_night(results, now)        # 18 Oct: the 05:00 run feeds the 05:45 Night fix (silent)
        publish(results, mode, loud, repeat)
    finally:
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass
    print("=== Done ===")


def cli(argv) -> int:
    """Run main() and turn EVERY failure into an alert. Returns the exit code:
    0 ok, 3 = failed AND already alerted (run_health.sh alerts on any other
    nonzero code, e.g. a SyntaxError before this function exists)."""
    try:
        main(argv)
        return 0
    except SystemExit as e:
        # Red team 2026-09-27: the roster lint exits via SystemExit(2), which
        # `except Exception` never sees -- a bad roster edit stopped every
        # morning check with no alert at all. A clean exit (0/None) stays quiet.
        if e.code in (0, None):
            return 0
        _telegram_send(f"🚨 fleet_health.py REFUSED TO RUN (exit {e.code}) — the "
                       "checker is down, not the fleet. Most likely the roster "
                       "lint: a liveness-only row without weak_ok. See "
                       "health.log. Paste this to Claude to debug.")
        return 3
    except Exception:                        # noqa: BLE001 — die LOUDLY
        import traceback
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        _telegram_send("🚨 fleet_health.py itself CRASHED — the checker is "
                       f"down, not the fleet:\n{tb[-1500:]}\n"
                       "Paste this to Claude to debug.")
        return 3


QUIET_FILE = os.path.join(REPO_DIR, "health-quiet.json")
# Scheduled off-hours runs (launchd com.jalal.fleet-quiet, 12:00 + 23:00) pass
# --slot and write one file per hour, so the 23:00 run cannot erase the noon one.
QUIET_SLOT_GLOB = os.path.join(REPO_DIR, "health-quiet-*.json")


def offhours_note(results, now=None, max_age_h=20) -> str:
    """One digest line naming rows that were RED at an off-hours quiet run but are
    GREEN in this morning run -- the signature of a check that only passes at certain
    hours (3 Oct 2026: dhaka-yearly's 8 h window paged a manual 10:24 run). Rows red
    now are already in the failure list, so they are not repeated here."""
    import glob
    now = now or datetime.datetime.now()
    human_fix = {c["name"] for c in FLEET if c.get("human_fix")}
    green_now = {r["name"] for r in results if r.get("ok") and r["name"] not in human_fix}
    hits = {}
    for path in sorted(glob.glob(QUIET_SLOT_GLOB)):
        try:
            q = json.loads(_read(path))
            at = datetime.datetime.strptime(q["checked"], "%Y-%m-%d %H:%M")
        except Exception:                    # noqa: BLE001 — a bad file is no evidence
            continue
        if (now - at).total_seconds() > max_age_h * 3600:
            continue
        for r in q.get("results", []):
            if not r.get("ok") and r["name"] in green_now:
                hits.setdefault(r["name"].split(" (")[0], []).append(f"{at:%H:%M}")
    if not hits:
        return ""
    names = ", ".join(f"{n} (red at {'/'.join(t)})" for n, t in sorted(hits.items()))
    return ("⏰ Green now but RED at an off-hours check — the check may only pass at "
            f"certain hours: {names}"[:400] + ". Paste this to Claude.")


def quiet_main(argv=()) -> int:
    """`--quiet`: grade every row and print the verdicts, NOTHING else (3 Oct 2026).

    A manual daytime re-run used to go through main(): it overwrote the morning
    digest item, rewrote + pushed health.json and sent a loud 🚨 to the phone --
    on 3 Oct a 10:24 test run paged Jalal for a row that was only red because of
    the hour. This path never calls _telegram_send, publish, loud_alert or the
    lock, and writes its verdicts to health-quiet.json (gitignored) instead.
    annotate_history only READS health.json. Exit 0 = all green, 1 = some red."""
    bad = lint_roster()
    if bad:
        for item in bad:
            print(f"LINT: {item['name']}: {item.get('lint_why') or 'liveness-only row'}")
        return 2
    now = datetime.datetime.now()
    results = run_checks()
    annotate_history(results)
    slot = "--slot" in argv
    with open(os.path.join(REPO_DIR, f"health-quiet-{now:%H}.json") if slot
              else QUIET_FILE, "w") as f:
        json.dump({"checked": now.strftime("%Y-%m-%d %H:%M"), "quiet": True,
                   "results": results}, f, indent=1)
    red = [r for r in results if not r.get("ok")]
    # Same split as loud_alert: "probe error" = the checker could not look (e.g. a
    # Telegram connection reset on 21 Oct 08:19), not a red system.
    blind = [r for r in red if str(r.get("detail", "")).startswith("probe error:")]
    print(f"=== QUIET fleet check {now:%Y-%m-%d %H:%M}: "
          f"{len(results) - len(red)} of {len(results)} healthy"
          + (f", {len(blind)} could not be checked" if blind else "")
          + " — nothing sent ===")
    for r in red:
        print(f"  {'⚠️' if r in blind else '❌'} {r['name']} — {r.get('detail', '')}")
    return 1 if red else 0


def refresh_main() -> int:
    """`--refresh` (24 Dec 2026, launchd com.jalal.fleet-refresh, hourly by day): re-grade
    ONLY the rows red in today's health.json and publish the ones that pass now.

    The screens read health.json, so a row fixed at 08:00 stayed red on them until the
    next morning. This can only turn a row green: it sends nothing, never adds a red,
    and leaves "checked" (the full run's time) and the loud/telegram fields alone."""
    now = datetime.datetime.now()
    h = json.loads(_read(HEALTH_FILE))
    if h.get("checked", "")[:10] != f"{now:%Y-%m-%d}" or _lock_is_fresh():
        return 0
    red = {r["name"] for r in h["results"] if not r.get("ok")}
    if not red:
        return 0
    print(f"=== refresh {now:%Y-%m-%d %H:%M}: {len(red)} red ===")
    good = {r["name"]: r for r in run_checks([i for i in FLEET if i["name"] in red]) if r.get("ok")}
    if good and not _lock_is_fresh():
        h["results"] = [dict(good[r["name"]], detail=_public_detail(
                            f"{good[r['name']].get('detail', '')} · re-checked {now:%H:%M}"))
                        if r["name"] in good else r for r in h["results"]]
        _push(h, f"{now:%Y-%m-%d %H:%M} re-check")
    return 0


if __name__ == "__main__":
    if "--refresh" in sys.argv[1:]:
        sys.exit(refresh_main())
    if "--quiet" in sys.argv[1:]:
        sys.exit(quiet_main(sys.argv[1:]))
    sys.exit(cli(sys.argv[1:]))
