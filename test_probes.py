"""Per-branch tests for the probe functions (red team round 8, 2026-09-27).

test_fleet_health.py covers the digest, the alert flow and the probes changed in
earlier rounds. This file covers every other probe, one test per return branch,
so a refactor that flips a red into a green fails here first.

Run: python3 -m unittest test_probes -v   (stdlib only, no deps)

Nothing here touches the network beyond 127.0.0.1, runs a real `gh`/`aws`/
`launchctl`/`node`/Chrome, or sends a Telegram message: subprocess.run and
urlopen targets are faked, and files live in temp dirs.
"""
import datetime
import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import fleet_health as fh


# ── helpers ──────────────────────────────────────────────────────────────────

class _Server:
    """Local HTTP server. routes: path -> (status, body_bytes_or_str, headers)."""

    def __init__(self, routes):
        routes_ = routes

        class H(http.server.BaseHTTPRequestHandler):
            def _serve(self):
                status, body, headers = routes_.get(self.path.split("?")[0],
                                                     (404, b"nope", {}))
                if callable(body):
                    body = body(self)
                if isinstance(body, str):
                    body = body.encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _serve

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                self._serve()

            def log_message(self, *a):
                pass

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _proc(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def _local(hours_ago=0.0, fmt="%Y-%m-%d %H:%M:%S"):
    return (datetime.datetime.now() - datetime.timedelta(hours=hours_ago)).strftime(fmt)


def _utc_iso(hours_ago=0.0):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class _Patched(unittest.TestCase):
    """Restores fh.subprocess.run and env vars after every test."""

    def setUp(self):
        self._run = fh.subprocess.run
        self._env = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        fh.subprocess.run = self._run
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def write(self, name, text, age_h=None):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        if age_h is not None:
            t = time.time() - age_h * 3600
            os.utime(p, (t, t))
        return str(p)


# ── web_200 ──────────────────────────────────────────────────────────────────

class WebTwoHundred(_Patched):

    def setUp(self):
        super().setUp()
        self.other = _Server({"/login": (200, "vercel login", {})})
        self.srv = _Server({
            "/ok": (200, "<html>Key Critters</html>", {}),
            "/wall": (302, "", {"Location": self.other.base + "/login"}),
            "/gone": (404, "", {}),
        })

    def tearDown(self):
        self.srv.close()
        self.other.close()
        super().tearDown()

    def test_plain_200_is_green(self):
        self.assertEqual(fh.probe_web_200(self.srv.base + "/ok"), (True, "HTTP 200"))

    def test_expect_text_present_is_green(self):
        ok, d = fh.probe_web_200(self.srv.base + "/ok", expect_text="Key Critters")
        self.assertTrue(ok)
        self.assertIn("app shell", d)

    def test_expect_text_missing_is_red(self):
        ok, d = fh.probe_web_200(self.srv.base + "/ok", expect_text="Zap Zone")
        self.assertFalse(ok)
        self.assertIn("placeholder", d)

    def test_redirect_to_another_host_is_red_even_though_it_ends_200(self):
        ok, d = fh.probe_web_200(self.srv.base + "/wall")
        self.assertFalse(ok)
        self.assertIn("off-host", d)

    def test_404_is_red_not_a_probe_error(self):
        # 27 Dec 2026 (fleet-health-3): a raise was filed "probe error" = "could not check, GitHub/AWS trouble",
        # so a deleted deploy never counted as red. A 4xx is the site's answer, not infra.
        ok, d = fh.probe_web_200(self.srv.base + "/gone")
        self.assertFalse(ok)
        self.assertIn("404", d)

    def test_5xx_still_raises_for_the_retry_path(self):
        self.srv.close()
        self.srv = _Server({"/down": (503, "", {})})
        with self.assertRaises(Exception):
            fh.probe_web_200(self.srv.base + "/down")


class NewSiteRows(unittest.TestCase):
    """fleet-health-3 (27 Dec 2026): each live site row is green on its own page and red on a placeholder,
    a 404 or a login wall. The bypass row sends its header and is red without it."""

    NAMES = ("gym (", "capital-sprint (", "aoife-library (", "aoife-chess (", "aoife-bookshelf (", "sparring (", "dhaka trip site (")

    def test_each_row_goes_red_when_the_site_breaks(self):
        login = _Server({"/login": (200, "Log in to Vercel", {})})
        for prefix in self.NAMES:
            r = next(x for x in fh.FLEET if x["name"].startswith(prefix))
            page = (lambda want: lambda h: want if (not r.get("bypass_env") or h.headers.get("x-vercel-protection-bypass") == "s3")
                    else "")(f"<html><head>{r['expect_text']}</head></html>")
            srv = _Server({"/": (200, page, {}), "/blank": (200, "<title>Vercel</title>", {}), "/wall": (302, "", {"Location": login.base + "/login"})})
            try:
                with mock.patch.dict(os.environ, {r["bypass_env"]: "s3"} if r.get("bypass_env") else {}):
                    self.assertTrue(fh.probe_web_200(**dict(r, url=srv.base + "/"))[0], prefix)
                    for path in ("/blank", "/gone", "/wall"):
                        self.assertFalse(fh.probe_web_200(**dict(r, url=srv.base + path))[0], (prefix, path))
                if r.get("bypass_env"):
                    with mock.patch.dict(os.environ, {r["bypass_env"]: ""}):
                        self.assertFalse(fh.probe_web_200(**dict(r, url=srv.base + "/"))[0])
            finally:
                srv.close()
        login.close()

# ── local_stamp / file_mtime ────────────────────────────────────────────────

class LocalStampAndMtime(_Patched):

    def test_today_stamp_is_green(self):
        p = self.write("s", datetime.date.today().isoformat())
        self.assertTrue(fh.probe_local_stamp(p, 30)[0])

    def test_old_stamp_is_red_with_days(self):
        p = self.write("s", (datetime.date.today() - datetime.timedelta(days=4)).isoformat())
        ok, d = fh.probe_local_stamp(p, 30)
        self.assertFalse(ok)
        self.assertIn("d ago", d)

    def test_future_stamp_is_red(self):
        p = self.write("s", (datetime.date.today() + datetime.timedelta(days=3)).isoformat())
        ok, d = fh.probe_local_stamp(p, 30)
        self.assertFalse(ok)
        self.assertIn("FUTURE", d)

    def test_garbage_stamp_raises(self):
        p = self.write("s", "not a date")
        with self.assertRaises(ValueError):
            fh.probe_local_stamp(p, 30)

    def test_mtime_fresh_green_stale_red_missing_red(self):
        fresh = self.write("f", "x", age_h=1)
        stale = self.write("g", "x", age_h=50)
        self.assertTrue(fh.probe_file_mtime(fresh, 26)[0])
        ok, d = fh.probe_file_mtime(stale, 26)
        self.assertFalse(ok)
        self.assertIn("stale", d)
        ok, d = fh.probe_file_mtime(str(self.dir / "nope"), 26)
        self.assertFalse(ok)
        self.assertIn("missing", d)


# ── launchd_exit / launchd_running ──────────────────────────────────────────

class Launchd(_Patched):

    LIST = ("PID\tStatus\tLabel\n"
            "-\t0\tcom.jalal.good\n"
            "-\t78\tcom.jalal.bad\n"
            "412\t0\tcom.jalal.daemon\n"
            "-\t0\tcom.jalal.deadd\n")

    def setUp(self):
        super().setUp()
        self._dirs = fh.LAUNCHD_PLIST_DIRS
        fh.LAUNCHD_PLIST_DIRS = [self.dir]
        fh.subprocess.run = lambda *a, **k: _proc(0, self.LIST)

    def tearDown(self):
        fh.LAUNCHD_PLIST_DIRS = self._dirs
        super().tearDown()

    def test_exit_zero_green_nonzero_red(self):
        self.assertEqual(fh.probe_launchd_exit("com.jalal.good"), (True, "last exit 0"))
        self.assertEqual(fh.probe_launchd_exit("com.jalal.bad"), (False, "last exit 78"))

    def test_label_prefix_does_not_match_a_longer_label(self):
        # "com.jalal.dead" must not be satisfied by "com.jalal.deadd".
        ok, d = fh.probe_launchd_exit("com.jalal.dead")
        self.assertFalse(ok)
        self.assertIn("no com.jalal.dead.plist", d)

    def test_not_loaded_but_plist_present_is_red(self):
        self.write("com.jalal.idle.plist", "<plist/>")
        ok, d = fh.probe_launchd_exit("com.jalal.idle")
        self.assertFalse(ok)
        self.assertIn("NOT LOADED", d)

    def test_retired_plist_is_green_but_says_delete_the_row(self):
        self.write("com.jalal.old.plist.retired", "<plist/>")
        ok, d = fh.probe_launchd_exit("com.jalal.old")
        self.assertTrue(ok)
        self.assertIn("RETIRED", d)

    def test_running_needs_a_pid(self):
        self.assertEqual(fh.probe_launchd_running("com.jalal.daemon"), (True, "alive, pid 412"))
        ok, d = fh.probe_launchd_running("com.jalal.deadd")
        self.assertFalse(ok)
        self.assertIn("NOT RUNNING", d)

    def test_launchctl_failure_raises(self):
        fh.subprocess.run = lambda *a, **k: _proc(1, "", "boom")
        with self.assertRaises(RuntimeError):
            fh.probe_launchd_exit("com.jalal.good")
        with self.assertRaises(RuntimeError):
            fh.probe_launchd_running("com.jalal.daemon")


# ── gh_run ───────────────────────────────────────────────────────────────────

class GhRun(_Patched):
    """Fake `gh`: run list returns self.runs, run view --log returns self.logs[id]."""

    def setUp(self):
        super().setUp()
        self.runs, self.logs, self.calls, self.flaky = [], {}, [], {}
        self._pause, fh.GH_LOG_PAUSE_S = fh.GH_LOG_PAUSE_S, 0
        self.addCleanup(setattr, fh, "GH_LOG_PAUSE_S", self._pause)

        def fake(cmd, *a, **k):
            self.calls.append(cmd)
            if cmd[:3] == ["gh", "run", "list"]:
                return _proc(0, json.dumps(self.runs))
            if "--log-failed" in cmd:
                return _proc(0, "2026-09-27T01:00:00Z Error: boom\n")
            if "--log" in cmd:
                rid = int(cmd[3])
                if self.flaky.get(rid, 0) > 0:      # GitHub's jobs API 502 (3 Dec 2026)
                    self.flaky[rid] -= 1
                    return _proc(1, "", "failed to get jobs: HTTP 502: Server Error")
                if rid not in self.logs:
                    return _proc(1, "", "HTTP 410")
                return _proc(0, self.logs[rid])
            raise AssertionError(cmd)
        fh.subprocess.run = fake

    def run_(self, rid, hours_ago, conclusion="success", status="completed",
             event="schedule"):
        return {"databaseId": rid, "createdAt": _utc_iso(hours_ago), "status": status,
                "conclusion": conclusion if status == "completed" else "", "event": event}

    def test_no_runs_is_red(self):
        self.assertEqual(fh.probe_gh_run("r", "w.yml", 26), (False, "no runs found"))

    def test_list_failure_raises(self):
        fh.subprocess.run = lambda *a, **k: _proc(1, "", "rate limited")
        with self.assertRaises(RuntimeError):
            fh.probe_gh_run("r", "w.yml", 26)

    def test_recent_success_green_old_success_red(self):
        self.runs = [self.run_(1, 2)]
        self.assertTrue(fh.probe_gh_run("r", "w.yml", 26)[0])
        self.runs = [self.run_(1, 40)]
        ok, d = fh.probe_gh_run("r", "w.yml", 26)
        self.assertFalse(ok)
        self.assertIn("no run in", d)

    def test_hung_run_is_red(self):
        self.runs = [self.run_(1, 3, status="in_progress"), self.run_(2, 5)]
        ok, d = fh.probe_gh_run("r", "w.yml", 26)
        self.assertFalse(ok)
        self.assertIn("HUNG", d)

    def test_just_started_run_grades_the_previous_finished_one(self):
        self.runs = [self.run_(1, 0.2, status="in_progress"), self.run_(2, 5)]
        self.assertTrue(fh.probe_gh_run("r", "w.yml", 26)[0])

    def test_utctoday_uses_the_utc_date_in_the_evening(self):
        # 6 Oct 2026, 23:00 ET quiet run: gh_run passed the LOCAL date into
        # _expand_dates, which overrode {utctoday}, so the 21:30 ET run's
        # "slot 2026-10-07-AM" was graded against 2026-10-06 and paged red.
        utc = datetime.datetime.now(datetime.timezone.utc).date()
        self.runs = [self.run_(1, 1)]
        self.logs = {1: f"2026-10-07T01:31:00Z slot {utc.isoformat()}-AM; proceeding.\n"}
        real_date = fh.datetime.date

        class LocalYesterday(real_date):
            @classmethod
            def today(cls):
                return utc - datetime.timedelta(days=1)
        fh.datetime.date = LocalYesterday
        try:
            ok, d = fh.probe_gh_run("r", "w.yml", 26, log_grep=r"slot {utctoday}-(?:AM|PM)")
        finally:
            fh.datetime.date = real_date
        self.assertTrue(ok, d)

    def _fdh_grade(self, log):
        row = next(i for i in fh.FLEET if i["name"].startswith("financial-dashboard-history"))
        self.runs = [self.run_(1, 1)]
        self.logs = {1: log}
        return fh.probe_gh_run("r", "w.yml", 36, log_grep=row["log_grep"], no_rescue=True)

    def test_utcdate_greens_yesterdays_slot_before_the_first_utc_run(self):
        # JAL-18, 19 Oct 2026 21:00 EDT (01:00 UTC on the 20th): the newest run
        # (19:33Z) deduped slot 2026-10-19-PM, and {utctoday} asked for -20-.
        yday = (datetime.datetime.now(datetime.timezone.utc).date()
                - datetime.timedelta(days=1)).isoformat()
        ok, d = self._fdh_grade(f"slot {yday}-PM\ndedupe guard: slot {yday}-PM already has a successful run\n")
        self.assertTrue(ok, d)

    def test_utcdate_greens_a_late_run_labelled_tomorrow_am(self):
        # Watch a8e002bb, 2 Nov 2026 17:34 ET: GitHub ran the 14:00Z cron at 22:30Z;
        # the job labels runs after 20:00 UTC as the next UTC day's AM slot. Real lines:
        tmrw = (datetime.datetime.now(datetime.timezone.utc).date()
                + datetime.timedelta(days=1)).isoformat()
        log = (f"2026-11-02T22:31:16Z INFO: dedupe guard: no prior successful run found in slot {tmrw}-AM; proceeding.\n"
               "2026-11-02T22:31:16Z Data successfully appended to Google Sheet. (70 metrics; carried_forward=0, na_remaining=0, stale=0)\n")
        ok, d = self._fdh_grade(log)
        self.assertTrue(ok, d)
        # Tripwire: the same late run with a stale column is still red.
        self.assertFalse(self._fdh_grade(log.replace("stale=0", "stale=2"))[0])

    def test_utcdate_still_red_when_the_slot_marker_is_missing_or_old(self):
        # Tripwire: no slot line at all, or a slot two UTC days old, is still red.
        old = (datetime.datetime.now(datetime.timezone.utc).date()
               - datetime.timedelta(days=2)).isoformat()
        self.assertFalse(self._fdh_grade("nothing useful here\n")[0])
        self.assertFalse(self._fdh_grade(
            f"slot {old}-PM\ndedupe guard: slot {old}-PM already has a successful run\n")[0])

    def test_failure_with_no_rescue_shows_log_tail(self):
        self.runs = [self.run_(1, 1, "failure")]
        ok, d = fh.probe_gh_run("r", "w.yml", 26)
        self.assertFalse(ok)
        self.assertIn("Error: boom", d)

    def test_failure_rescued_by_earlier_success(self):
        self.runs = [self.run_(1, 1, "failure"), self.run_(2, 3)]
        ok, d = fh.probe_gh_run("r", "w.yml", 26)
        self.assertTrue(ok)
        self.assertIn("blip", d)

    def test_rescue_needs_the_primary_event_when_expect_event_is_set(self):
        self.runs = [self.run_(1, 1, "failure"), self.run_(2, 3, event="schedule")]
        ok, _ = fh.probe_gh_run("r", "w.yml", 26, expect_event="workflow_dispatch")
        self.assertFalse(ok)

    def test_rescue_never_reaches_past_max_age(self):
        self.runs = [self.run_(1, 1, "failure"), self.run_(2, 30)]
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 26)[0])

    def test_no_rescue_row_stays_red(self):
        self.runs = [self.run_(1, 1, "failure"), self.run_(2, 3)]
        ok, d = fh.probe_gh_run("r", "w.yml", 26, no_rescue=True)
        self.assertFalse(ok)
        self.assertIn("no_rescue", d)

    def test_expect_event_missing_from_window_is_red(self):
        self.runs = [self.run_(1, 1, event="schedule"), self.run_(2, 5, event="schedule")]
        ok, d = fh.probe_gh_run("r", "w.yml", 26, expect_event="workflow_dispatch")
        self.assertFalse(ok)
        self.assertIn("PRIMARY trigger", d)

    def test_expect_event_anywhere_in_window_is_green(self):
        self.runs = [self.run_(1, 1, event="schedule"),
                     self.run_(2, 5, event="workflow_dispatch")]
        self.assertTrue(fh.probe_gh_run("r", "w.yml", 26, expect_event="workflow_dispatch")[0])

    def test_log_grep_hit_green(self):
        self.runs = [self.run_(7, 1)]
        self.logs[7] = f"x\t2026Z WROTE {datetime.date.today()}\n"
        ok, d = fh.probe_gh_run("r", "w.yml", 26, log_grep=r"WROTE {today}")
        self.assertTrue(ok)
        self.assertIn("data confirmed", d)

    def test_log_grep_every_pattern_must_match(self):
        self.runs = [self.run_(7, 1)]
        self.logs[7] = "only ALPHA here\n"
        ok, d = fh.probe_gh_run("r", "w.yml", 26, log_grep=["ALPHA", "BETA"])
        self.assertFalse(ok)
        self.assertIn("'BETA'", d)
        self.assertNotIn("'ALPHA'", d)

    def test_log_grep_date_token_rejects_a_week_old_marker(self):
        old = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
        self.runs = [self.run_(7, 1)]
        self.logs[7] = f"WROTE {old}\n"
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 26, log_grep=r"WROTE {date}")[0])

    def test_log_grep_unfetchable_log_raises_not_red(self):
        self.runs = [self.run_(7, 1)]          # no self.logs[7] -> rc 1
        with self.assertRaises(RuntimeError):
            fh.probe_gh_run("r", "w.yml", 26, log_grep="X")

    def test_log_grep_earlier_same_window_run_rescues_a_noop(self):
        self.runs = [self.run_(8, 1), self.run_(7, 4)]
        self.logs[8] = "already done, nothing to do\n"
        self.logs[7] = "MARKER\n"
        ok, d = fh.probe_gh_run("r", "w.yml", 26, log_grep="MARKER")
        self.assertTrue(ok)
        self.assertIn("earlier same-window run", d)

    def test_log_grep_unfetchable_earlier_run_raises_not_red(self):
        # ynab-budget-brief 3 Dec 2026: the 15:12 schedule backstop skipped as a
        # duplicate (no markers); the 12:00 dispatch run that sent the brief had
        # them, but its log 502'd -> row went red. An unfetchable sibling log must
        # take the infra-retry path, then rescue once the log comes back.
        self.runs = [self.run_(8, 1, event="schedule"),
                     self.run_(7, 4, event="workflow_dispatch")]
        self.logs[8] = "Brief already sent today (1 successful run(s)) — skipping duplicate.\n"
        pats = [r"Sent eating-out brief:", r"Sent family brief:"]
        with self.assertRaises(RuntimeError):     # no self.logs[7] -> rc 1 (the 502)
            fh.probe_gh_run("r", "w.yml", 36, log_grep=pats, expect_event="workflow_dispatch")
        self.logs[7] = "Sent eating-out brief:\nSent family brief:\n"
        ok, d = fh.probe_gh_run("r", "w.yml", 36, log_grep=pats, expect_event="workflow_dispatch")
        self.assertTrue(ok, d)
        self.assertIn("earlier same-window run", d)
        # Tripwire: every log fetched and none has the markers -> still red.
        self.logs[7] = "Sent eating-out brief:\n"
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 36, log_grep=pats,
                                         expect_event="workflow_dispatch")[0])

    def test_log_grep_survives_a_few_502s_in_one_probe(self):
        # Watch's re-probe tries ONCE; the jobs API 502'd ~half the calls on 3 Dec.
        # The log fetch itself must retry, on the newest run and the rescue run alike.
        self.runs = [self.run_(8, 1, event="schedule"),
                     self.run_(7, 4, event="workflow_dispatch")]
        self.logs[8] = "skipping duplicate.\n"
        self.logs[7] = "Sent eating-out brief:\nSent family brief:\n"
        self.flaky = {8: 2, 7: fh.GH_LOG_TRIES - 1}
        ok, d = fh.probe_gh_run("r", "w.yml", 36, expect_event="workflow_dispatch",
                                log_grep=[r"Sent eating-out brief:", r"Sent family brief:"])
        self.assertTrue(ok, d)
        # Tripwire: a 502 on every try is still not a pass.
        self.flaky = {8: 0, 7: fh.GH_LOG_TRIES}
        with self.assertRaises(RuntimeError):
            fh.probe_gh_run("r", "w.yml", 36, log_grep=r"Sent family brief:")

    def test_log_grep_earlier_rescue_is_bounded_and_honours_no_rescue(self):
        self.runs = [self.run_(8, 1), self.run_(7, 40)]
        self.logs[8], self.logs[7] = "noop\n", "MARKER\n"
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 26, log_grep="MARKER")[0])
        self.runs = [self.run_(8, 1), self.run_(7, 4)]
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 26, log_grep="MARKER",
                                         no_rescue=True)[0])

    def test_failed_newest_rescued_run_still_needs_its_marker(self):
        self.runs = [self.run_(8, 1, "failure"), self.run_(7, 4)]
        self.logs[7] = "no marker\n"
        self.assertFalse(fh.probe_gh_run("r", "w.yml", 26, log_grep="MARKER")[0])
        self.logs[7] = "MARKER\n"
        ok, d = fh.probe_gh_run("r", "w.yml", 26, log_grep="MARKER")
        self.assertTrue(ok)
        self.assertIn("blip", d)

    def test_flapping_counts_only_the_window(self):
        self.runs = [self.run_(5, 1, "failure"), self.run_(4, 4),
                     self.run_(3, 40, "failure"), self.run_(2, 44, "failure")]
        # Two failures are outside the 26 h window: 1 fail in window <= 1 -> rescue ok.
        self.assertTrue(fh.probe_gh_run("r", "w.yml", 26, rescue_max_failures=1)[0])


# ── planner_backup / log_marker ─────────────────────────────────────────────

class PlannerAndLogMarker(_Patched):

    def test_planner_green_needs_files_and_marker(self):
        t = datetime.date.today().isoformat()
        for n in ("schedule", "plan"):
            self.write(f"b/{t}-{n}.json", "{}")
        log = self.write("l.log", f"PLANNER-BACKUP OK {t}\n")
        self.assertTrue(fh.probe_planner_backup(str(self.dir / "b"),
                                                ["schedule", "plan"], log)[0])

    def test_planner_yesterdays_files_do_not_count(self):
        y = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        self.write(f"b/{y}-plan.json", "{}")
        log = self.write("l.log", f"PLANNER-BACKUP OK {y}\n")
        ok, d = fh.probe_planner_backup(str(self.dir / "b"), ["plan"], log)
        self.assertFalse(ok)
        self.assertIn("plan", d)

    def test_planner_corrupt_json_is_red(self):
        t = datetime.date.today().isoformat()
        self.write(f"b/{t}-plan.json", "{not json")
        log = self.write("l.log", f"PLANNER-BACKUP OK {t}\n")
        self.assertFalse(fh.probe_planner_backup(str(self.dir / "b"), ["plan"], log)[0])

    def test_planner_marker_or_log_missing_is_red(self):
        t = datetime.date.today().isoformat()
        self.write(f"b/{t}-plan.json", "{}")
        log = self.write("l.log", "PLANNER-BACKUP FAIL plan\n")
        self.assertFalse(fh.probe_planner_backup(str(self.dir / "b"), ["plan"], log)[0])
        ok, d = fh.probe_planner_backup(str(self.dir / "b"), ["plan"], str(self.dir / "x"))
        self.assertFalse(ok)
        self.assertIn("missing", d)

    def test_planner_live_since_grace(self):
        ok, d = fh.probe_planner_backup("/nope", ["plan"], "/nope", live_since="2999-01-01")
        self.assertTrue(ok)
        self.assertIn("grace", d)

    def test_log_marker_date_token_today_or_yesterday(self):
        y = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        old = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        log = self.write("m.log", f"OK {y}\n")
        self.assertTrue(fh.probe_log_marker(log, r"OK {date}")[0])
        self.assertFalse(fh.probe_log_marker(log, r"OK {today}")[0])
        log = self.write("m.log", f"OK {old}\n")
        self.assertFalse(fh.probe_log_marker(log, r"OK {date}")[0])

    def test_am_reads_row_grades_the_mac_parse_not_the_github_backup(self):
        """4 Nov 2026: ritholtz.com walls GitHub, the Mac produces AM Reads. Known-bad
        shapes stay red: a failed Mac run, the GH backup's no-op line, a stale day."""
        row = next(r for r in fh.FLEET if r["name"].startswith("reddit-scraper (AM Reads"))
        t = datetime.date.today().isoformat()
        old = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        grade = lambda text: fh.probe_log_marker(self.write("k.log", text), row["log_grep"])[0]
        self.assertTrue(grade(f"{t} 09:01:04 AM READS MAC PUSHED d6788983 (Extracted 11 articles)\n"))
        self.assertTrue(grade(f"{t} 08:30:09 AM READS MAC NO CHANGE (Extracted 11 articles)\n"))
        self.assertFalse(grade(f"{t} 07:00:05 AM READS MAC FAILED: scraper exit 1 (its own FAILED line is above)\n"))
        self.assertFalse(grade("AM READS BACKUP NOT NEEDED: the Mac read ritholtz.com at x\nNO CHANGE: AM Reads already current\n"))
        self.assertFalse(grade(f"{t} 07:00:05 AM READS MAC NO CHANGE (Extracted 0 articles)\n"))
        self.assertFalse(grade(f"{old} 10:00:04 AM READS MAC PUSHED d6788983 (Extracted 11 articles)\n"))

    def test_log_marker_missing_file_and_grace(self):
        self.assertFalse(fh.probe_log_marker(str(self.dir / "x"), "OK")[0])
        self.assertTrue(fh.probe_log_marker(str(self.dir / "x"), "OK",
                                            live_since="2999-01-01")[0])


# ── telegram_webhook ────────────────────────────────────────────────────────

class TelegramWebhook(_Patched):
    """Fakes the getWebhookInfo call; the unauth POST goes to a local server."""

    def setUp(self):
        super().setUp()
        self.info = {}
        self._urlopen = fh.urllib.request.urlopen
        real = self._urlopen

        def fake(req, *a, **k):
            url = req.full_url if hasattr(req, "full_url") else req
            if "api.telegram.org" in url:
                self.assertIn("SECRET_TOKEN_VALUE", url)   # uses the env token
                return _Resp(json.dumps({"ok": True, "result": self.info}))
            return real(req, *a, **k)
        fh.urllib.request.urlopen = fake
        os.environ["T_ENV"] = "SECRET_TOKEN_VALUE"
        self.guard = _Server({"/api/hook": (401, "no", {}),
                              "/api/open": (200, "ok", {}),
                              "/api/down": (502, "bad gateway", {})})

    def tearDown(self):
        fh.urllib.request.urlopen = self._urlopen
        self.guard.close()
        super().tearDown()

    def test_missing_token_env_is_red(self):
        del os.environ["T_ENV"]
        self.assertFalse(fh.probe_telegram_webhook("T_ENV", "https://x/api/hook")[0])

    def test_matching_url_green_and_query_secret_never_echoed(self):
        self.info = {"url": "https://bot.example/api/hook?s=GUARDSECRET",
                     "pending_update_count": 0}
        ok, d = fh.probe_telegram_webhook("T_ENV", "https://bot.example/api/hook")
        self.assertTrue(ok)
        self.info["url"] = "https://evil.example/api/hook?s=GUARDSECRET"
        ok, d = fh.probe_telegram_webhook("T_ENV", "https://bot.example/api/hook")
        self.assertFalse(ok)
        self.assertNotIn("GUARDSECRET", d)
        self.assertNotIn("SECRET_TOKEN_VALUE", d)

    def test_empty_webhook_says_deaf(self):
        self.info = {"url": ""}
        ok, d = fh.probe_telegram_webhook("T_ENV", "https://bot.example/api/hook")
        self.assertFalse(ok)
        self.assertIn("deaf", d)

    def test_recent_error_red_old_error_green(self):
        self.info = {"url": "https://bot.example/api/hook",
                     "last_error_message": "Wrong response 500",
                     "last_error_date": int(time.time()) - 3600}
        self.assertFalse(fh.probe_telegram_webhook("T_ENV", "https://bot.example/api/hook")[0])
        self.info["last_error_date"] = int(time.time()) - 3 * 86400
        self.assertTrue(fh.probe_telegram_webhook("T_ENV", "https://bot.example/api/hook")[0])

    def test_guard_401_green_open_red_5xx_raises(self):
        for path, want in (("/api/hook", True), ("/api/open", False)):
            self.info = {"url": self.guard.base + path}
            ok, d = fh.probe_telegram_webhook("T_ENV", self.guard.base + path,
                                              require_guard=True)
            self.assertEqual(ok, want, d)
        self.info = {"url": self.guard.base + "/api/down"}
        with self.assertRaises(RuntimeError):
            fh.probe_telegram_webhook("T_ENV", self.guard.base + "/api/down",
                                      require_guard=True)


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status = body.encode(), status

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ── bot_selftest ─────────────────────────────────────────────────────────────

class BotSelftest(_Patched):

    def setUp(self):
        super().setUp()
        seen = self.seen = {}

        def record(h):
            seen["headers"] = dict(h.headers)
            return json.dumps({"ok": True, "sent": 1})
        self.srv = _Server({
            "/good": (200, record, {}),
            "/apology": (200, json.dumps({"ok": False, "sent": 1, "why": "planner down"}), {}),
            "/silent": (200, json.dumps({"ok": True, "sent": 0}), {}),
            "/html": (200, "<html>old deploy</html>", {}),
            "/denied": (403, "no", {}),
            "/cold": (503, "cold", {}),
        })
        os.environ["S_ENV"] = "hunter2"

    def tearDown(self):
        self.srv.close()
        super().tearDown()

    def test_real_reply_green_and_secret_goes_only_in_the_header(self):
        ok, d = fh.probe_bot_selftest(self.srv.base + "/good", "S_ENV")
        self.assertTrue(ok)
        self.assertEqual(self.seen["headers"].get("X-Selftest"), "1")
        self.assertEqual(self.seen["headers"].get("X-Telegram-Bot-Api-Secret-Token"), "hunter2")
        self.assertNotIn("hunter2", d)

    def test_every_failure_shape(self):
        for path, frag in (("/apology", "planner down"), ("/silent", "no verdict"),
                           ("/html", "non-JSON"), ("/denied", "secret rejected")):
            ok, d = fh.probe_bot_selftest(self.srv.base + path, "S_ENV")
            self.assertFalse(ok, path)
            self.assertIn(frag, d, path)

    def test_5xx_raises_for_retry(self):
        with self.assertRaises(RuntimeError):
            fh.probe_bot_selftest(self.srv.base + "/cold", "S_ENV")

    def test_missing_secret_env_red(self):
        del os.environ["S_ENV"]
        self.assertFalse(fh.probe_bot_selftest(self.srv.base + "/good", "S_ENV")[0])


# ── nuts ─────────────────────────────────────────────────────────────────────

class Nuts(_Patched):

    def good(self):
        return {"unit_test": {"pass": True},
                "download_errors": {},
                "data_quality": {"SPY": {"last_date": _local(24, "%Y-%m-%d")},
                                 "TQQQ": {"last_date": _local(24, "%Y-%m-%d")}},
                "evaluated_at": _local(12, "%Y-%m-%d %H:%M"),
                "final_result": "TQQQ", "final_source": "frontrunners",
                "closes": [{"d": _local(24 * 4, "%Y-%m-%d"), "at_344": None},
                           {"d": _local(24 * 3, "%Y-%m-%d"), "at_344": {"t": "15:44"}},
                           {"d": _local(24 * 2, "%Y-%m-%d"), "at_344": None}],
                "tape": {"date": _local(24, "%Y-%m-%d"), "reads": [{"t": "15:44"}]}}

    def grade(self, payload, **kw):
        srv = _Server({"/evaluate": (200, json.dumps(payload), {})})
        try:
            return fh.probe_nuts(srv.base + "/evaluate", **kw)
        finally:
            srv.close()

    def test_the_record_is_graded(self):
        on = {"tape_since": "2000-01-01", "read344_since": "2000-01-01"}
        off = {"tape_since": "2999-01-01", "read344_since": "2999-01-01"}
        ok, d = self.grade(self.good(), **on)
        self.assertTrue(ok, d)
        self.assertIn("closes to", d)
        old = [{"d": _local(24 * 9, "%Y-%m-%d"), "at_344": {"t": "15:44"}}]
        none344 = [{"d": _local(24 * n, "%Y-%m-%d"), "at_344": None} for n in (4, 3, 2)]
        cases = [
            ("closes", [], "no closes record"),
            ("closes", None, "no closes record"),
            ("closes", old, "closes record stalled"),
            ("tape", {"date": None, "reads": []}, "no tape"),
            ("tape", None, "no tape"),
            ("tape", {"date": _local(24 * 8, "%Y-%m-%d"), "reads": []}, "tape stalled"),
            ("closes", none344, "no 3:44 PM read"),
        ]
        for key, val, frag in cases:
            p = self.good()
            p[key] = val
            ok, d = self.grade(p, **on)
            self.assertFalse(ok, (key, val))
            self.assertIn(frag, d, key)
        # before their start days the tape and the 3:44 PM read are not graded; the closes record always is
        for key, val in (("tape", {"date": None, "reads": []}), ("closes", none344)):
            p = self.good()
            p[key] = val
            ok, d = self.grade(p, **off)
            self.assertTrue(ok, (key, d))
        p = self.good()
        p["closes"] = []
        self.assertFalse(self.grade(p, **off)[0])
        # only the newest 3 rows count for the 3:44 PM read
        p = self.good()
        p["closes"] = [{"d": _local(24 * 6, "%Y-%m-%d"), "at_344": {"t": "15:44"}}] + none344
        self.assertFalse(self.grade(p, **on)[0])

    def test_healthy_payload_green(self):
        ok, d = self.grade(self.good())
        self.assertTrue(ok, d)
        self.assertIn("TQQQ", d)

    def test_each_assertion_fails_on_its_own(self):
        cases = [
            ("unit_test", {"pass": False, "expected": 30, "calculated": 70}, "DO NOT TRADE"),
            ("download_errors", {"SPY": "timeout"}, "download_errors"),
            ("data_quality", {}, "no data_quality"),
            ("data_quality", {"SPY": {"last_date": _local(24 * 9, "%Y-%m-%d")},
                              "TQQQ": {"last_date": _local(24, "%Y-%m-%d")}}, "stale prices: SPY"),
            ("evaluated_at", None, "no evaluated_at"),
            ("evaluated_at", _local(120, "%Y-%m-%d %H:%M"), "recompute stalled"),
            ("final_result", "", "final_result empty"),
        ]
        for key, val, frag in cases:
            p = self.good()
            p[key] = val
            ok, d = self.grade(p)
            self.assertFalse(ok, key)
            self.assertIn(frag, d, key)


# ── nuts_radar ───────────────────────────────────────────────────────────────

class NutsRadar(_Patched):

    def setUp(self):
        super().setUp()
        self.cat = {"generated_at": _local(1, "%Y-%m-%d %H:%M"), "items": [1, 2, 3],
                    "missing": []}
        self.srv = _Server({"/": (200, "radar", {}),
                            "/cat.json": (200, lambda h: json.dumps(self.cat), {}),
                            "/gone.json": (404, "", {}),
                            "/down.json": (502, "", {}),
                            "/bad.json": (200, "{nope", {})})
        self.write("repo/job/selfcheck.js", "// fake")
        self.node = _proc(0, "PASS frontrunners\nbook = TQQQ 60 / BIL 40\n")
        fh.subprocess.run = lambda cmd, *a, **k: self.node

    def tearDown(self):
        self.srv.close()
        fh.NUTS_HEAL_STAMP = self.stamp
        super().tearDown()

    stamp = fh.NUTS_HEAL_STAMP

    def grade(self, cat_path="/cat.json"):
        return fh.probe_nuts_radar(self.srv.base + "/", str(self.dir / "repo"),
                                   catalysts_url=self.srv.base + cat_path)

    def test_healthy_green_with_book(self):
        ok, d = self.grade()
        self.assertTrue(ok, d)
        self.assertIn("TQQQ 60 / BIL 40", d)
        self.assertIn("3 catalysts", d)

    def test_selfcheck_failure_is_drift(self):
        self.node = _proc(1, "FAIL ftlt: expected SQQQ got BIL\n")
        ok, d = self.grade()
        self.assertFalse(ok)
        self.assertIn("DRIFTED", d)
        self.assertIn("FAIL ftlt", d)

    # Real 9 Dec 21:24 ET red: Yahoo booked the 1 Dec bond dividends after NUTS's price run.
    DRIFT = (" FAIL BIL   nuts=44.92 yahoo=99.83  <- NUTS price history drifted from the market\n"
             " FAIL TLT   nuts=55.04 yahoo=57.13  <- NUTS price history drifted from the market\n"
             " PASS QQQ   nuts=47.13 yahoo=47.13\n")

    def heal_setup(self, aws_out='{"status": "ok", "errors": []}', aws_rc=0, after=None):
        fh.NUTS_HEAL_STAMP = str(self.dir / "heal.stamp")
        self.calls, runs = [], [_proc(1, self.DRIFT), after or self.node]
        def run(cmd, *a, **k):
            self.calls.append(cmd[0])
            return _proc(aws_rc, aws_out) if cmd[0] == "aws" else runs.pop(0) if len(runs) > 1 else runs[0]
        fh.subprocess.run = run

    def test_price_drift_heals_with_one_reload_then_green(self):
        self.heal_setup()
        ok, d = self.grade()
        self.assertTrue(ok, d)
        self.assertIn("healed: reloaded NUTS prices", d)
        self.assertEqual(self.calls, ["node", "aws", "aws", "node"])

    def test_price_drift_heal_fails_stays_red_with_reason(self):
        self.heal_setup(aws_out="AccessDenied", aws_rc=255)
        ok, d = self.grade()
        self.assertFalse(ok)
        self.assertIn("NUTS PRICE DATA WRONG", d)
        self.assertIn("update_prices: AccessDenied", d)

    def test_price_drift_still_off_after_reload_red(self):
        self.heal_setup(after=_proc(1, self.DRIFT))
        ok, d = self.grade()
        self.assertFalse(ok)
        self.assertIn("ran, still off", d)
        self.assertIn("FAIL BIL", d)

    def test_price_drift_heal_tried_once_per_6h(self):
        self.heal_setup(aws_out="AccessDenied", aws_rc=255)
        self.grade()
        self.heal_setup()
        ok, d = self.grade()
        self.assertFalse(ok)
        self.assertIn("already tried <6 h ago", d)
        self.assertNotIn("aws", self.calls)

    def test_missing_selfcheck_red(self):
        os.remove(self.dir / "repo/job/selfcheck.js")
        ok, d = self.grade()
        self.assertFalse(ok)
        self.assertIn("missing", d)

    def test_catalyst_branches(self):
        self.cat = {"generated_at": _local(40, "%Y-%m-%d %H:%M")}
        self.assertIn("stale", self.grade()[1])
        self.cat = {"items": []}
        self.assertIn("never built", self.grade()[1])
        self.assertFalse(self.grade("/gone.json")[0])
        self.assertFalse(self.grade("/bad.json")[0])
        with self.assertRaises(RuntimeError):
            self.grade("/down.json")

    def test_source_issue_is_noted_not_red(self):
        self.cat["missing"] = ["FOMC calendar 404"]
        ok, d = self.grade()
        self.assertTrue(ok)
        self.assertIn("FOMC calendar", d)


# ── one_clock_lambda ─────────────────────────────────────────────────────────

class OneClockLambda(_Patched):
    """Fake aws: --filter-pattern calls return text lines; the unfiltered call
    returns the JSON event stream used to group retries by RequestId."""

    def setUp(self):
        super().setUp()
        self.errors, self.pings, self.dispatches, self.events = [], ["PING OK"] * 5, \
            ["DISPATCH OK repo=a"] * 6, []

        def fake(cmd, *a, **k):
            if "--filter-pattern" in cmd:
                pat = cmd[cmd.index("--filter-pattern") + 1]
                lines = (self.errors if "ERROR" in pat else
                         self.pings if "PING" in pat else self.dispatches)
                return _proc(0, "\n".join(lines))
            return _proc(0, json.dumps(self.events))
        fh.subprocess.run = fake

    def test_healthy_green(self):
        ok, d = fh.probe_one_clock_lambda()
        self.assertTrue(ok)
        self.assertIn("0 errors", d)

    def ev(self, *pairs):
        return [{"t": i, "m": m} for i, m in enumerate(pairs)]

    def test_error_healed_by_retry_of_same_request_is_green(self):
        self.errors = ["[ERROR] HTTPError: HTTP Error 502"]
        self.events = self.ev("START RequestId: aa1", "[ERROR] HTTPError 502",
                              "REPORT RequestId: aa1", "START RequestId: aa1",
                              "DISPATCH OK repo=x", "REPORT RequestId: aa1")
        ok, d = fh.probe_one_clock_lambda()
        self.assertTrue(ok)
        self.assertIn("self-healed", d)

    def _hedgelab_10dec(self, later=()):
        # Replay of 10 Dec 2026: GitHub 500 on all 3 tries of all 3 Lambda attempts.
        fail = "DISPATCH FAIL repo=hedgelab workflow=daily.yml status=500 tries=3"
        self.errors = ["[ERROR] HTTPError: HTTP Error 500: Internal Server Error"]
        self.events = self.ev(*(["START RequestId: 806b", fail, "[ERROR] HTTPError 500",
                                 "REPORT RequestId: 806b"] * 3), *later)

    def test_dispatch_5xx_never_caught_up_is_red(self):
        self._hedgelab_10dec()
        ok, d = fh.probe_one_clock_lambda()
        self.assertFalse(ok)
        self.assertIn("never recovered", d)

    def test_dispatch_5xx_caught_up_by_later_ok_is_green(self):
        self._hedgelab_10dec(later=("START RequestId: cc3",
                                    "DISPATCH OK repo=hedgelab workflow=daily.yml status=204",
                                    "REPORT RequestId: cc3"))
        ok, d = fh.probe_one_clock_lambda()
        self.assertTrue(ok, d)
        self.assertIn("caught up", d)

    def test_later_ok_for_another_workflow_does_not_heal(self):
        self._hedgelab_10dec(later=("START RequestId: cc3",
                                    "DISPATCH OK repo=hedgelab workflow=other.yml status=204",
                                    "REPORT RequestId: cc3"))
        self.assertFalse(fh.probe_one_clock_lambda()[0])

    def test_error_on_every_attempt_is_red(self):
        self.errors = ["[ERROR] HTTPError: HTTP Error 401"]
        self.events = self.ev("START RequestId: bb2", "[ERROR] 401", "REPORT RequestId: bb2",
                              "START RequestId: bb2", "[ERROR] 401", "REPORT RequestId: bb2")
        ok, d = fh.probe_one_clock_lambda()
        self.assertFalse(ok)
        self.assertIn("never recovered", d)

    PING500 = ("[ERROR] HTTPError: HTTP Error 500: Internal Server Error\nTraceback (most recent call last):\n"
               '  File "/var/task/lambda_function.py", line 37, in _ping_url')

    def test_ping_target_5xx_on_every_attempt_is_the_targets_row_not_red(self):
        # 26 Oct 2026 replay: health-hub's tick 500'd x3, dispatcher fine all day.
        self.errors = ["[ERROR] HTTPError: HTTP Error 500: Internal Server Error"]
        self.events = self.ev(*[m for _ in range(3) for m in
                                ("START RequestId: dd4", self.PING500, "REPORT RequestId: dd4")])
        ok, d = fh.probe_one_clock_lambda()
        self.assertTrue(ok, d)
        self.assertIn("5xx from the target", d)

    def test_ping_4xx_or_a_dispatch_5xx_is_still_red(self):
        for msg in (self.PING500.replace("Error 500", "Error 401"),
                    "[ERROR] HTTPError: HTTP Error 502\n  File \"x\", line 60, in _dispatch"):
            self.errors = [msg.splitlines()[0]]
            self.events = self.ev("START RequestId: ee5", msg, "REPORT RequestId: ee5")
            ok, d = fh.probe_one_clock_lambda()
            self.assertFalse(ok, msg)
            self.assertIn("never recovered", d)

    def test_timeout_counts_as_an_error(self):
        self.errors = ["Task timed out after 30.00 seconds"]
        self.events = self.ev("START RequestId: cc3", "Task timed out after 30.00 seconds",
                              "REPORT RequestId: cc3")
        self.assertFalse(fh.probe_one_clock_lambda()[0])

    def test_too_few_pings_or_dispatches_is_red(self):
        self.pings = ["PING OK"]
        self.assertIn("PING OK", fh.probe_one_clock_lambda()[1])
        self.pings = ["PING OK"] * 5
        self.dispatches = ["DISPATCH OK repo=a"]
        self.assertIn("PAT", fh.probe_one_clock_lambda()[1])

    def test_aws_failure_raises(self):
        fh.subprocess.run = lambda *a, **k: _proc(255, "", "ExpiredToken")
        with self.assertRaises(RuntimeError):
            fh.probe_one_clock_lambda()


# ── rsync_log ────────────────────────────────────────────────────────────────

class RsyncLog(_Patched):

    def block(self, hours_ago=2, code=0, files="31,007 (reg: 26,975, dir: 4,030)", done=True):
        s = _local(hours_ago + 0.1)
        e = _local(hours_ago)
        out = f"=== {s} sync start ===\nNumber of files: {files}\n" \
              f"Number of regular files transferred: 12\n"
        if done:
            out += f"=== {e} sync done (exit {code}) ===\n"
        return out

    def grade(self, text, **kw):
        return fh.probe_rsync_log(self.write("rsync.log", text), min_files=20000, **kw)

    def test_healthy_green(self):
        ok, d = self.grade(self.block())
        self.assertTrue(ok, d)
        self.assertIn("26,975", d)

    def test_only_the_last_block_counts(self):
        ok, d = self.grade(self.block(30) + self.block(2, code=23))
        self.assertFalse(ok)
        self.assertIn("exited 23", d)

    def test_each_failure(self):
        cases = [
            ("", "no rsync run block"),
            (self.block(done=False), "never finished"),
            (self.block(50), "finished 50h ago"),
            (self.block(files="1 (dir: 1)"), "NO regular files"),
            (self.block(files="400 (reg: 300, dir: 100)"), "only 300"),
        ]
        for text, frag in cases:
            ok, d = self.grade(text)
            self.assertFalse(ok, frag)
            self.assertIn(frag, d)

    def test_missing_log_says_unmounted(self):
        ok, d = fh.probe_rsync_log(str(self.dir / "none.log"))
        self.assertFalse(ok)
        self.assertIn("not mounted", d)


# ── log_block ────────────────────────────────────────────────────────────────

class LogBlock(_Patched):
    RE = r"^=== toolcheck (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ==="

    def test_newest_block_graded_alone(self):
        old = f"=== toolcheck {_local(24 * 14)} ===\n24 passed, 0 failed\n"
        new = f"=== toolcheck {_local(24 * 2)} ===\n22 passed, 2 failed\n"
        p = self.write("t.log", old + new)
        ok, d = fh.probe_log_block(p, self.RE, r"\d+ passed, 0 failed", 24 * 8)
        self.assertFalse(ok)
        self.assertIn("marker missing", d)
        p = self.write("t.log", new + f"=== toolcheck {_local(1)} ===\n24 passed, 0 failed\n")
        self.assertTrue(fh.probe_log_block(p, self.RE, r"\d+ passed, 0 failed", 24 * 8)[0])

    def test_stale_block_and_no_block_and_missing(self):
        p = self.write("t.log", f"=== toolcheck {_local(24 * 10)} ===\n24 passed, 0 failed\n")
        self.assertIn("stopped firing", fh.probe_log_block(p, self.RE, "passed", 24 * 8)[1])
        p = self.write("t.log", "random\n")
        self.assertFalse(fh.probe_log_block(p, self.RE, "passed", 24 * 8)[0])
        self.assertFalse(fh.probe_log_block(str(self.dir / "x"), self.RE, "passed", 24)[0])


# ── web_render (fake browser output) ─────────────────────────────────────────

class WebRender(_Patched):

    def setUp(self):
        super().setUp()
        self.out = _proc(0, b"", b"")
        fh.subprocess.run = lambda *a, **k: self.out

    def dom(self, body):
        return ("<html><head><title>Key Critters</title></head><body>"
                + body + "</body></html>" + " " * 300).encode()

    def test_rendered_app_green(self):
        self.out = _proc(0, self.dom("<div>Start typing</div>"), b"")
        self.assertTrue(fh.probe_web_render("http://x", "Start typing")[0])

    def test_text_only_in_head_does_not_count(self):
        self.out = _proc(0, self.dom("<div>blank</div>"), b"")
        self.assertFalse(fh.probe_web_render("http://x", "Key Critters")[0])

    def test_js_error_and_next_crash_and_empty_dom(self):
        self.out = _proc(0, self.dom("<div>Start typing</div>"),
                         b'[1:2:INFO:CONSOLE(3)] "Uncaught TypeError: x is undefined", source: a.js\n')
        ok, d = fh.probe_web_render("http://x", "Start typing")
        self.assertFalse(ok)
        self.assertIn("Uncaught TypeError", d)
        self.out = _proc(0, self.dom("Application error: a client-side exception has occurred"), b"")
        self.assertIn("crashed", fh.probe_web_render("http://x", "Start")[1])
        self.out = _proc(0, b"<html></html>", b"")
        self.assertIn("no rendered page", fh.probe_web_render("http://x", "Start")[1])

    def test_full_chrome_timeout_still_grades_the_dumped_dom(self):
        dom = self.dom("<div>Start typing</div>")

        def hang(*a, **k):
            raise subprocess.TimeoutExpired("chrome", 45, output=dom, stderr=b"")
        fh.subprocess.run = hang
        self.assertTrue(fh.probe_web_render("http://x", "Start typing")[0])


# ── run_checks retry wrapper ─────────────────────────────────────────────────

class RunChecksRetry(_Patched):

    def setUp(self):
        super().setUp()
        self._fleet, self._fns = fh.FLEET, dict(fh.PROBE_FNS)
        self._pause, self._lint = fh.PROBE_RETRY_PAUSE_S, fh.lint_roster
        fh.PROBE_RETRY_PAUSE_S = 0
        fh.lint_roster = lambda fleet=None: []

    def tearDown(self):
        fh.FLEET, fh.PROBE_RETRY_PAUSE_S, fh.lint_roster = self._fleet, self._pause, self._lint
        fh.PROBE_FNS.clear()
        fh.PROBE_FNS.update(self._fns)
        super().tearDown()

    def test_transient_then_success_is_green(self):
        n = {"calls": 0}

        def flaky(**_):
            n["calls"] += 1
            if n["calls"] < 2:
                raise RuntimeError("502")
            return True, "fine"
        fh.PROBE_FNS["flaky"] = flaky
        fh.FLEET = [{"name": "a", "probe": "flaky"}]
        r = fh.run_checks()
        self.assertTrue(r[0]["ok"])
        self.assertEqual(n["calls"], 2)

    def test_always_raising_is_red_after_all_attempts(self):
        def dead(**_):
            raise RuntimeError("boom")
        fh.PROBE_FNS["dead"] = dead
        fh.FLEET = [{"name": "a", "probe": "dead"}]
        r = fh.run_checks()
        self.assertFalse(r[0]["ok"])
        self.assertIn(f"after {fh.PROBE_ATTEMPTS} attempts", r[0]["detail"])

    def test_a_returned_red_is_not_retried(self):
        n = {"calls": 0}

        def red(**_):
            n["calls"] += 1
            return False, "real failure"
        fh.PROBE_FNS["red"] = red
        fh.FLEET = [{"name": "a", "probe": "red"}]
        self.assertFalse(fh.run_checks()[0]["ok"])
        self.assertEqual(n["calls"], 1)

    def test_a_crlf_token_in_an_exception_never_reaches_the_detail(self):
        """20 Oct 2026 audit: http.client's InvalidURL quotes the whole
        '/bot<TOKEN>\\r/...' path; health.json is pushed to a PUBLIC repo."""
        token = "123456789:AAFakeTokenValueForTheRedactionTest"

        def bad_url(**_):
            raise ValueError(f"URL can't contain control characters. {('/bot' + token + chr(13) + '/x')!r}")
        fh.PROBE_FNS["bad_url"] = bad_url
        fh.FLEET = [{"name": "a", "probe": "bad_url", "token_env": "FAKE_TOK"}]
        with mock.patch.dict(os.environ, {"FAKE_TOK": token + "\r"}):
            r = fh.run_checks()
        self.assertFalse(r[0]["ok"])
        self.assertNotIn(token, r[0]["detail"])
        self.assertIn("***", r[0]["detail"])

    def test_lint_failure_stops_the_run(self):
        fh.lint_roster = lambda fleet=None: [{"name": "weak row"}]
        with self.assertRaises(SystemExit):
            fh.run_checks()


# ── _telegram_send routing ───────────────────────────────────────────────────

class TelegramSend(_Patched):

    def setUp(self):
        super().setUp()
        self._post, self._urlopen = fh.digest_post, fh.urllib.request.urlopen
        self.sent = []

        def fake_urlopen(req, *a, **k):
            self.sent.append(json.loads(req.data))
            return _Resp("{}")
        fh.urllib.request.urlopen = fake_urlopen
        self._sleep = fh.time.sleep
        fh.time.sleep = lambda s: None
        os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "t", "c"

    def tearDown(self):
        fh.digest_post, fh.urllib.request.urlopen = self._post, self._urlopen
        fh.time.sleep = self._sleep
        super().tearDown()

    def test_silent_goes_to_the_digest_first(self):
        fh.digest_post = lambda *a, **k: True
        self.assertEqual(fh._telegram_send("x", silent=True), "digest")
        self.assertEqual(self.sent, [])

    def test_digest_down_falls_back_to_a_silent_direct_send(self):
        fh.digest_post = lambda *a, **k: False
        self.assertEqual(fh._telegram_send("x", silent=True), "direct")
        self.assertTrue(self.sent[0]["disable_notification"])

    def test_loud_never_uses_the_digest(self):
        fh.digest_post = lambda *a, **k: self.fail("loud alert went to the digest")
        self.assertEqual(fh._telegram_send("x"), "direct")
        self.assertFalse(self.sent[0]["disable_notification"])

    def test_no_creds_or_all_attempts_failing_returns_empty(self):
        fh.digest_post = lambda *a, **k: False

        def boom(*a, **k):
            raise OSError("down")
        fh.urllib.request.urlopen = boom
        self.assertEqual(fh._telegram_send("x"), "")
        del os.environ["TELEGRAM_TOKEN"]
        self.assertEqual(fh._telegram_send("x"), "")


class LoudAlertDenominator(unittest.TestCase):
    """Round 8: the buzz said "N of 71" while the digest said "N of 68" —
    retired rows are not systems in either message."""

    def test_retired_rows_are_not_counted(self):
        sent = []
        orig = fh._telegram_send
        fh._telegram_send = lambda text, silent=False: (sent.append(text), "direct")[1]
        try:
            res = [{"name": "a", "ok": False, "detail": "x"},
                   {"name": "b", "ok": True, "detail": "HTTP 200"},
                   {"name": "old", "ok": True, "detail": "RETIRED — plist is x.plist.retired"}]
            fh.loud_alert(res, now=datetime.datetime(2026, 9, 28, 6, 31), prev={})
        finally:
            fh._telegram_send = orig
        self.assertEqual(sent[0], "🛠 Fleet health · 1 of 2 red\na")


class LoudAlertCheckerTrouble(unittest.TestCase):
    """Round 8: probe errors (checker could not look) are named apart from real reds."""

    def _send(self, res):
        sent = []
        orig = fh._telegram_send
        fh._telegram_send = lambda text, silent=False: (sent.append(text), "direct")[1]
        try:
            fh.loud_alert(res, now=datetime.datetime(2026, 9, 28, 6, 31), prev={})
        finally:
            fh._telegram_send = orig
        return sent[0]

    def test_outage_only_is_not_called_systems_failing(self):
        res = [{"name": f"r{i} (x)", "ok": False,
                "detail": "probe error: RuntimeError: gh run list failed (after 3 attempts)"}
               for i in range(20)]
        msg = self._send(res)
        self.assertNotIn(" red", msg)
        self.assertIn("20 of 20 unchecked", msg)

    def test_mixed_counts_real_reds_only(self):
        res = [{"name": "a (x)", "ok": False, "detail": "last run failure"},
               {"name": "b (x)", "ok": False, "detail": "probe error: TimeoutError"},
               {"name": "c", "ok": True, "detail": "ok"}]
        msg = self._send(res)
        self.assertIn("1 of 3 red", msg)
        self.assertIn("1 unchecked", msg)
        self.assertEqual(len(msg.splitlines()), 2)


class CardWindow(unittest.TestCase):
    """notion_health: a LATE card is not a MISSING card (round 8)."""

    def setUp(self):
        import notion_health as nh
        self.nh = nh
        self._open, self._die, self._urlopen = nh._card_window_open, nh.die, nh.urllib.request.urlopen
        self.died = []

        def die(msg):
            self.died.append(msg)
            raise SystemExit(1)
        nh.die = die

    def tearDown(self):
        nh = self.nh
        nh._card_window_open, nh.die, nh.urllib.request.urlopen = self._open, self._die, self._urlopen

    def _check(self, hours_ago, window_open):
        stamp = (datetime.datetime.now() - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M")
        self.nh.urllib.request.urlopen = lambda *a, **k: _Resp(json.dumps({"digest_fleet_at": stamp}))
        self.nh._card_window_open = lambda now_utc=None: window_open
        try:
            self.nh.check_card_delivered("2026-09-28 06:31")
        except SystemExit:
            pass
        return not self.died

    def test_todays_card_passes(self):
        self.assertTrue(self._check(2, window_open=True))

    def test_yesterdays_card_waits_while_window_open(self):
        self.assertTrue(self._check(26, window_open=True))

    def test_yesterdays_card_dies_after_window(self):
        self.assertFalse(self._check(26, window_open=False))

    def test_two_day_old_card_dies_even_inside_window(self):
        self.assertFalse(self._check(50, window_open=True))

    def _check_late_queue(self, card_hours_ago, queued_hours_ago):
        """23 Nov: a frozen morning skipped the fleet item; it was re-queued at 12:49,
        after the 07:05 card, and a 19:43 re-run called the working card 'not delivered'."""
        fmt = lambda h: (datetime.datetime.now() - datetime.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M")
        body = {"digest_fleet_at": fmt(36), "digest_report_at": fmt(card_hours_ago)}
        self.nh.urllib.request.urlopen = lambda *a, **k: _Resp(json.dumps(body))
        self.nh._card_window_open = lambda now_utc=None: False
        try:
            self.nh.check_card_delivered(fmt(queued_hours_ago))
        except SystemExit:
            pass
        return not self.died

    def test_item_queued_after_todays_card_waits_for_next_card(self):
        self.assertTrue(self._check_late_queue(card_hours_ago=12, queued_hours_ago=7))

    def test_item_queued_before_todays_card_but_not_carried_dies(self):
        self.assertFalse(self._check_late_queue(card_hours_ago=12, queued_hours_ago=14))

    def test_no_card_at_all_lately_still_dies(self):
        self.assertFalse(self._check_late_queue(card_hours_ago=30, queued_hours_ago=7))

    def test_stamp_age_is_eastern_on_a_utc_runner(self):
        """14 Dec 2026: runner at 04:18 UTC read the 07:05 ET card as 21 h old (limit 20)."""
        utc = datetime.timezone.utc
        age = self.nh._stamp_age_hours("2026-12-13 07:05", datetime.datetime(2026, 12, 14, 4, 18, tzinfo=utc))
        self.assertAlmostEqual(age, 16.2, places=1)

    def test_window_clock_is_eastern(self):
        utc = datetime.timezone.utc
        self.assertTrue(self.nh._card_window_open(datetime.datetime(2026, 9, 28, 12, 37, tzinfo=utc)))   # 08:37 EDT
        self.assertFalse(self.nh._card_window_open(datetime.datetime(2026, 9, 28, 14, 30, tzinfo=utc)))  # 10:30 EDT
        self.assertTrue(self.nh._card_window_open(datetime.datetime(2026, 12, 1, 14, 30, tzinfo=utc)))   # 09:30 EST


class LogBlockFailGrep(_Patched):
    """Round 8: rubber-band prints `published` even when curves failed."""
    RE = r"^rubber-band run (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)"

    def _block(self, extra=""):
        t = _local(2, "%Y-%m-%dT%H:%M:%S")
        return (f"rubber-band run {t}\n  curve C3: 3266 days to x\n{extra}"
                f"  published → https://gist.githubusercontent.com/u/raw/rb.json\n=== exit 0 / evaluate 0 ===\n")

    def grade(self, text):
        row = next(r for r in fh.FLEET if r["name"].startswith("rubber-band"))
        return fh.probe_log_block(self.write("rb.log", text), row["block_re"], row["log_grep"],
                                  row["max_age_h"], fail_grep=row["fail_grep"],
                                  weekday_only=row.get("weekday_only", False))

    def test_clean_block_green(self):
        self.assertTrue(self.grade(self._block())[0])

    def test_failed_curve_or_unsent_alert_is_red(self):
        for bad in ("  curve m1: FAILED (401)\n", "  alert (2 changes): NOT sent\n"):
            ok, d = self.grade(self._block(bad))
            self.assertFalse(ok, bad)
            self.assertIn("part failed", d)

    def test_nonzero_exit_is_red(self):
        self.assertFalse(self.grade(self._block().replace("exit 0", "exit 1"))[0])

    def test_failed_evaluate_or_old_line_is_red(self):
        # 26 Oct: a failed GO DEFENSIVE check fails the job even when the radar published.
        self.assertFalse(self.grade(self._block().replace("evaluate 0", "evaluate 1"))[0])
        self.assertFalse(self.grade(self._block().replace(" / evaluate 0", ""))[0])

    def test_failure_in_an_older_block_does_not_count(self):
        old = self._block("  curve m1: FAILED (401)\n").replace(_local(2, "%Y-%m-%dT%H"), _local(30, "%Y-%m-%dT%H"))
        self.assertTrue(self.grade(old + self._block())[0])


class WeekdayAge(unittest.TestCase):
    """10 Oct 2026: rubber-band (weekdays 18:30) was a flat 72 h, so a missed
    Tuesday stayed green until Thursday evening."""

    def ts(self, *a):
        return datetime.datetime(*a).timestamp()

    def test_weekend_is_not_counted(self):
        # Fri 9 Oct 18:30 -> Mon 12 Oct 05:00 = 10.5 weekday hours
        self.assertAlmostEqual(fh._weekday_age_hours(self.ts(2026, 10, 9, 18, 30),
                                                     self.ts(2026, 10, 12, 5, 0)), 10.5)

    def test_missed_tuesday_is_red_by_wednesday_morning(self):
        row = next(r for r in fh.FLEET if r["name"].startswith("rubber-band"))
        self.assertTrue(row.get("weekday_only"))
        # Mon 18:30 -> Wed 05:00 = 34.5 h > limit; Mon 18:30 -> Tue 20:00 = 25.5 h ok
        self.assertGreater(fh._weekday_age_hours(self.ts(2026, 10, 12, 18, 30),
                                                 self.ts(2026, 10, 14, 5, 0)), row["max_age_h"])
        self.assertLess(fh._weekday_age_hours(self.ts(2026, 10, 12, 18, 30),
                                              self.ts(2026, 10, 13, 20, 0)), row["max_age_h"])
        # and a normal Friday -> Monday 06:30 re-check stays green
        self.assertLess(fh._weekday_age_hours(self.ts(2026, 10, 9, 18, 30),
                                              self.ts(2026, 10, 12, 6, 30)), row["max_age_h"])


class TightenedMarkers(unittest.TestCase):
    """Round 8 producer-side fakes: each marker must reject the fake shape."""

    def row(self, prefix):
        return next(r for r in fh.FLEET if r["name"].startswith(prefix))

    def test_reddit_browser_failed_scrape_push_is_red(self):
        import re
        pat = self.row("reddit-browser (Mac")["log_grep"]
        self.assertTrue(re.search(pat, "REDDIT PUSHED: 27 files in eb8d61d (scraper exit 0)"))
        self.assertFalse(re.search(pat, "REDDIT PUSHED: 1 files in eb8d61d (scraper exit 1)"))

    def test_aaii_macromicro_push_is_green(self):
        import re
        pat = self.row("aaii-macromicro")["last_line"]
        self.assertTrue(re.search(pat, "2026-10-15T21:30:14.351Z PUSHED macromicro 2026-10-15 \u2192 week 2026-10-14: bull 38.7 | commit 09dd4bd"))
        self.assertTrue(re.search(pat, "2026-10-09T18:00:11.855Z OK macromicro 2026-10-08 \u2192 week 2026-10-07: bull 40.3 | repo already has 2026-10-07"))
        self.assertFalse(re.search(pat, "2026-10-15T17:31:06.341Z FAIL Cloudflare challenge did not clear"))
        self.assertFalse(re.search(pat, "2026-10-15T17:31:06.341Z DRY macromicro 2026-10-15"))

    def test_sheets_backup_zero_tabs_is_red(self):
        import re
        pat = self.row("sheets-backup")["log_grep"]
        self.assertTrue(re.search(pat, "2026-09-27T11:57:55.1221940Z BACKUP OK: 52 owned tabs, 6 public sources"))
        self.assertFalse(re.search(pat, "2026-09-27T11:57:55.1221940Z BACKUP OK: 0 owned tabs, 6 public sources"))
        # the Actions echo of the workflow source never carries a timestamp before it
        self.assertFalse(re.search(pat, '\x1b[36;1mecho "BACKUP OK: 5 owned tabs, 6 public sources"'))


class DateTokens(unittest.TestCase):
    """Round 8: one expander for every probe; the lint refuses tokens a probe
    would search for literally."""

    def test_expand(self):
        mon = datetime.date(2026, 9, 28)
        self.assertEqual(fh._expand_dates("x {today}", mon), "x 2026-09-28")
        self.assertEqual(fh._expand_dates("{date}", mon), "(?:2026-09-28|2026-09-27)")
        self.assertEqual(fh._expand_dates("{weekday}", mon), "(?:2026-09-28|2026-09-25)")
        self.assertEqual(fh._expand_dates(r"\d{4}", mon), r"\d{4}")   # quantifiers untouched
        self.assertEqual(fh._expand_dates("slot {utctoday}", mon), "slot 2026-09-28")
        self.assertEqual(fh._expand_dates("slot {utcdate}", mon), "slot (?:2026-09-28|2026-09-27|2026-09-29)")

    def test_log_marker_now_understands_weekday(self):
        import re
        self.assertTrue(re.search(fh._expand_dates("OK {weekday}", datetime.date(2026, 9, 28)),
                                  "OK 2026-09-25"))

    def lint(self, **row):
        base = {"name": "t", "weak_ok": None}
        return fh.lint_roster([dict(base, **row)])

    def test_lint_rejects_unexpanded_tokens(self):
        self.assertTrue(self.lint(probe="log_block", log_grep="OK {date}", block_re="x", max_age_h=1))
        self.assertTrue(self.lint(probe="log_marker", log_grep="OK {yesterday}"))
        self.assertTrue(self.lint(probe="cloudwatch_marker", log_grep="OK {today}", today_only=False))
        bad = self.lint(probe="log_marker", log_grep="OK {yesterday}", weak_ok="excuse")
        self.assertTrue(bad, "weak_ok must not excuse a token that can never match")
        self.assertIn("never expanded", bad[0]["lint_why"])

    def test_lint_accepts_supported_tokens_and_quantifiers(self):
        self.assertFalse(self.lint(probe="log_marker", log_grep=r"OK {weekday} \d{2}"))
        self.assertFalse(self.lint(probe="gh_run", log_grep="OK {today}", repo="r", workflow="w"))
        self.assertFalse(self.lint(probe="cloudwatch_marker", log_grep="REPORT_DELIVERED {today}"))


class WebFreshFailKey(unittest.TestCase):
    """Round 8: health-hub's newest send failing beats a fresh last_tick."""

    def grade(self, payload):
        srv = _Server({"/h": (200, json.dumps(payload), {})})
        try:
            return fh.probe_web_fresh(srv.base + "/h", "send_ok_at", 26,
                                      fail_key="send_error_at", fail_note_key="send_error")
        finally:
            srv.close()

    def test_ok_newer_than_error_green(self):
        self.assertTrue(self.grade({"send_ok_at": _local(1, "%Y-%m-%d %H:%M"),
                                    "send_error_at": _local(5, "%Y-%m-%d %H:%M")})[0])

    def test_error_newer_than_ok_red_with_reason(self):
        ok, d = self.grade({"send_ok_at": _local(5, "%Y-%m-%d %H:%M"),
                            "send_error_at": _local(1, "%Y-%m-%d %H:%M"),
                            "send_error": "403 bot was blocked"})
        self.assertFalse(ok)
        self.assertIn("blocked", d)

    def test_never_failed_green_never_sent_red(self):
        self.assertTrue(self.grade({"send_ok_at": _local(1, "%Y-%m-%d %H:%M")})[0])
        self.assertFalse(self.grade({"send_error_at": _local(1, "%Y-%m-%d %H:%M")})[0])

    def test_missing_key_carries_the_page_error(self):
        # 26 Dec 2026: the Upstash 500K cap read as a bare "no 'digest_report_at' in the response".
        ok, d = self.grade({"ok": False, "error": "kvGet health:lasttick: ERR max requests limit exceeded. Limit: 500000"})
        self.assertFalse(ok)
        self.assertIn("max requests limit exceeded", d)


class PackRefreshRows(unittest.TestCase):
    """14 Nov 2026: the weekly Wayback pack. Screen row = last day of the live cal.json array."""

    def row(self, prefix):
        return next(r for r in fh.FLEET if r["name"].startswith(prefix))

    def screen(self, days_ago):
        cal = [(datetime.date.today() - datetime.timedelta(days=d)).isoformat() for d in (30, days_ago)]
        srv = _Server({"/data/cal.json": (200, json.dumps(cal), {})})
        try:
            return fh.probe_web_fresh(**dict(self.row("wayback-backtester ("), url=srv.base + "/data/cal.json"))
        finally:
            srv.close()

    def test_screen_fresh_pack_green(self):
        self.assertTrue(self.screen(9)[0])        # a holiday-Friday week, graded Sunday before the run

    def test_screen_stale_pack_red(self):
        ok, d = self.screen(12)
        self.assertFalse(ok)
        self.assertIn("limit 264h", d)

    def tail(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "pack-refresh.log")
            Path(p).write_text(text)
            return fh.probe_log_tail(**dict(self.row("pack-refresh ("), path=p))

    def test_writer_not_now_and_failed_red_even_after_an_ok(self):
        ok_line = self.row("pack-refresh (")["outcomes"]["ok"]["OK"]
        self.assertTrue(self.tail(ok_line + "\n")[0])
        for last in ("[2026-11-22 09:40:00] not now: a lane / night-shift job is running",
                     "[2026-11-22 10:50:00] pack refresh FAILED: git push"):
            self.assertFalse(self.tail(f"{ok_line}\n{last}\n")[0], last)

    def test_wayback_main_row_reads_check_main(self):
        """5 Dec 2026: the repo's check_main.py decides; exit 1 = red with its line, exit 2 = infra (raises, retried)."""
        row = self.row("wayback-main")
        self.assertEqual(row["name"], "wayback-main")
        run = fh.subprocess.run
        self.addCleanup(setattr, fh.subprocess, "run", run)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "build").mkdir(); Path(d, "build", "check_main.py").write_text("# fake")
            green = "Wayback ships live Main: 9d90b227 = the lane seat (pack built 2026-12-05)"
            red = "live Main changed; run build/refresh.sh in wayback-backtester (it ships 9d90b227, the lane seat is c9459b8b)"
            for rc, out, want in ((0, green, True), (1, red, False)):
                fh.subprocess.run = lambda cmd, *a, **k: _proc(rc, out + "\n")
                self.assertEqual(fh.probe_wayback_main(**dict(row, repo_dir=d)), (want, out))
            fh.subprocess.run = lambda cmd, *a, **k: _proc(2, "could not check: URLError: timed out\n")
            with self.assertRaises(RuntimeError):
                fh.probe_wayback_main(**dict(row, repo_dir=d))
            os.remove(os.path.join(d, "build", "check_main.py"))
            self.assertFalse(fh.probe_wayback_main(**dict(row, repo_dir=d))[0])

    def test_wayback_drift_row_reds_on_a_gap_or_an_old_file(self):
        """5 Dec 2026: FAKE headline files. Within 1 point = green; over = red; a file over 9 days old = red; unreadable raises."""
        row = self.row("wayback-drift")
        today = datetime.date.today()
        def head(composer, engine, built=today):
            return lambda u: json.dumps({"built": built.isoformat(), "since": {"days": 12, "composer": composer, "engine": engine}}).encode()
        ok, line = fh.probe_wayback_drift(**dict(row, _get=head(2.4, 1.9)))
        self.assertTrue(ok); self.assertIn("gap 0.5 pts", line)
        ok, line = fh.probe_wayback_drift(**dict(row, _get=head(2.4, 0.9)))
        self.assertFalse(ok); self.assertIn("gap 1.5 pts", line)
        ok, line = fh.probe_wayback_drift(**dict(row, _get=head(2.4, 2.4, today - datetime.timedelta(days=10))))
        self.assertFalse(ok); self.assertIn("10 days old", line)
        with self.assertRaises(Exception):
            fh.probe_wayback_drift(**dict(row, _get=lambda u: b"<html>not json"))

    def test_centred_publish_ok_green_failed_red(self):
        row = self.row("centred-publish (")
        ok_line = row["outcomes"]["ok"]["OK"]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "centred-publish.log")
            for last, want in ((ok_line, True), (ok_line + " \u00b7 alert sent", True),
                               (ok_line + " \u00b7 alert NOT delivered, retried next run", True),
                               ("[2026-11-25T21:36:46-05:00] centred publish OK: state centred, 0 of 31 off \u00b7 alert cleared", True),
                               ("[2026-11-16 00:35:00] centred publish FAILED: CalledProcessError gh", False)):
                Path(p).write_text(f"{ok_line}\n{last}\n")
                self.assertEqual(fh.probe_log_tail(**dict(row, path=p))[0], want, last)

    def test_times_coach_wrote_plan_green_error_red(self):
        row = self.row("times-coach (")
        ok_line = "2026-12-27T15:20:11.482Z wrote plan: focus ×12 main · 4 pieces · 44 cards"
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "times-coach.log")
            for last, want in ((ok_line, True), ("2026-12-28T01:05:03.100Z wrote plan: no focus · 2 pieces · 20 cards", True),
                               ("2026-12-28T01:05:03.100Z wrote plan: focus ÷7 heart · 3 pieces · 32 cards", True),
                               ("2026-12-28T01:05:03.100Z ERROR plan not saved: {\"error\":\"locked\"}", False),
                               ("2026-12-28T01:05:03.100Z no save yet", False)):
                Path(p).write_text(f"{ok_line}\n{last}\n")
                self.assertEqual(fh.probe_log_tail(**dict(row, path=p))[0], want, last)

    def test_gym_review_saved_green_failed_red(self):
        row = self.row("gym-review (")
        ok_line = "2026-12-27T16:37:11.431Z saved: 3 tip(s) of 3 offered"
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "gym-review.log")
            for last, want in ((ok_line, True), ("2026-12-27T16:34:52.859Z saved: 0 tip(s) of 0 offered", True),
                               ("2027-01-04T02:00:09.100Z saved: 1 tip(s) of 12 offered", True),
                               ("2027-01-04T02:00:09.100Z FAILED: gw exit 4: Claude gave no answer", False),
                               ("2027-01-04T02:00:09.100Z FAILED: server 400", False),
                               ("SyntaxError: Unexpected token", False)):
                Path(p).write_text(f"{ok_line}\n{last}\n")
                self.assertEqual(fh.probe_log_tail(**dict(row, path=p))[0], want, last)
            Path(p).write_text(ok_line + "\n")
            week_late = time.time() - 173 * 3600
            os.utime(p, (week_late, week_late))
            ok, line = fh.probe_log_tail(**dict(row, path=p))
            self.assertFalse(ok); self.assertIn("stale", line)


class DatedLogTail(_Patched):
    """Round 8: dhaka-yearly's per-day run log, graded by its last line."""

    def row(self):
        return next(r for r in fh.FLEET if r["name"].startswith("dhaka-yearly (01:15"))

    def grade(self, last):
        name = f"run-{datetime.date.today():%Y%m%d}.log"
        self.write(name, f"== engine ...\ncheck: 58 plans, 0 problem(s)\n{last}\n")
        r = dict(self.row(), path=str(self.dir / "run-{today_ymd}.log"))
        return fh.probe_log_tail(**r)

    def test_ok_line_green(self):
        self.assertTrue(self.grade("NIGHTLY OK plans=58 problems=0 pushed=0db75b1 notify=ok")[0])

    def test_failed_or_old_format_red(self):
        for last in ("NIGHTLY FAILED: push, notify", "NIGHTLY FAILED: deploy (alert failed)",
                     "NIGHTLY OK plans=0 problems=0 pushed=0db75b1 notify=ok", "== done"):
            self.assertFalse(self.grade(last)[0], last)

    def test_mid_rerun_after_an_ok_night_stays_green(self):
        # 15 Oct 2026: a fleet check landed mid manual re-run and paged red
        ok, d = self.grade("NIGHTLY OK plans=40 problems=0 pushed=097eec3 notify=ok\n"
                           "== Thu Oct 15 10:29:36 EDT 2026 start (--force)\n"
                           "  flights home: 18 outbound(s) clicked")
        self.assertTrue(ok, d)
        self.assertIn("mid-run", d)

    def test_failed_rerun_after_an_ok_night_is_red(self):
        ok, d = self.grade("NIGHTLY OK plans=40 problems=0 pushed=097eec3 notify=ok\n"
                           "== start (--force)\nNIGHTLY FAILED: page test")
        self.assertFalse(ok, d)

    def test_tonights_run_in_progress_without_an_ok_is_red(self):
        self.assertFalse(self.grade("  flights home: 18 outbound(s) clicked")[0])

    def test_yesterdays_file_does_not_count(self):
        y = datetime.date.today() - datetime.timedelta(days=1)
        self.write(f"run-{y:%Y%m%d}.log", "NIGHTLY OK plans=58 problems=0 pushed=0db75b1 notify=ok\n")
        r = dict(self.row(), path=str(self.dir / "run-{today_ymd}.log"))
        ok, d = fh.probe_log_tail(**r)
        self.assertFalse(ok)
        self.assertIn("missing", d)


class DefensiveNagOutcome(_Patched):
    """Round 8: the nag's last line is its outcome; only failed=0 is green.
    (First draft anchored on leading spaces, which log_tail strips -- a live
    grade caught that false red.)"""

    def grade(self, tail):
        r = next(x for x in fh.FLEET if x["name"].startswith("defensive-nag"))
        p = self.write("dn.log", "defensive-trigger nag 2026-09-27T15:20:05+00:00 mode=INVESTED\n" + tail)
        return fh.probe_log_tail(**dict(r, path=p))

    def test_real_line_green(self):
        self.assertTrue(self.grade("  nag outcome: sent=0 failed=0 pending=none\n")[0])

    def test_failed_send_or_traceback_or_header_only_red(self):
        for tail in ("  send FAILED: GO DEFENSIVE (send returned False)\n"
                     "  nag outcome: sent=0 failed=1 pending=PENDING_DEFENSIVE\n",
                     "Traceback (most recent call last):\n",
                     ""):
            self.assertFalse(self.grade(tail)[0], tail)


class ServedFreshness(unittest.TestCase):
    """2026-10-02: grade what the screen serves (aoife-typing at/generatedAt bug)."""

    def grade(self, items, **kw):
        srv = _Server({"/f": (200, json.dumps({"app": "x", "v": 1, "items": items}), {})})
        try:
            return fh.probe_freshness(srv.base + "/f", **kw)
        finally:
            srv.close()

    def test_endpoint_not_deployed_names_the_cause(self):
        # 27 Dec: aoife-times row went live before its /api/freshness was deployed
        srv = _Server({"/f": (200, "{}", {})})
        try:
            ok, d = fh.probe_freshness(srv.base + "/missing")
        finally:
            srv.close()
        self.assertFalse(ok)
        self.assertIn("never deployed", d)

    def test_served_matches_newest_input_green(self):
        ok, d = self.grade([{"name": "coach mission", "inputAgeH": 10, "servedAgeH": 10, "graceH": 3}])
        self.assertTrue(ok, d)

    def test_the_2_oct_bug_is_red(self):
        # she played 26 h ago; the screen still served the 11 Sep mission (~500 h)
        ok, d = self.grade([{"name": "coach mission", "inputAgeH": 26, "servedAgeH": 505, "graceH": 3}])
        self.assertFalse(ok)
        self.assertIn("coach mission", d)

    def test_inside_grace_green_past_grace_red(self):
        self.assertTrue(self.grade([{"name": "c", "inputAgeH": 1, "servedAgeH": 30, "graceH": 3}])[0])
        self.assertFalse(self.grade([{"name": "c", "inputAgeH": 4, "servedAgeH": 30, "graceH": 3}])[0])

    def test_the_live_reads_are_graded_apart_from_the_rest(self):
        # 24 Dec: one Algos row held an overnight red, so a wrong live number opened no fix session.
        rest, live = (next(r for r in fh.FLEET if r["name"].startswith(n)) for n in ("algos (screen serves", "algos reads today ("))
        fresh = {n: {"name": n, "inputAgeH": None, "servedAgeH": 0, "graceH": 0, "maxAgeH": 0}
                 for n in rest["expect_items"] + live["only_items"]}

        def old(n):
            return {**fresh, n: {**fresh[n], "servedAgeH": None}}

        def both(items):
            return tuple(self.grade(list(items.values()), **{k: r[k] for k in ("expect_items", "only_items", "skip_items") if k in r})[0]
                         for r in (rest, live))
        self.assertEqual(both(fresh), (True, True))
        self.assertEqual(both(old("headline")), (False, True))
        for n in live["only_items"]:
            self.assertEqual(both(old(n)), (True, False), n)
            self.assertEqual(both({k: v for k, v in fresh.items() if k != n}), (True, False), n)     # dropped = red
        self.assertEqual(both({**old("headline"), "sanity": old("sanity")["sanity"]}), (False, False))
        self.assertEqual(both({k: v for k, v in fresh.items() if k != "months"}), (False, True))
        self.assertEqual(both({**fresh, "new": {**fresh["sanity"], "name": "new", "servedAgeH": None}}), (False, True))   # in neither list

    def test_input_but_nothing_served_red_no_input_green(self):
        self.assertFalse(self.grade([{"name": "c", "inputAgeH": 5, "servedAgeH": None, "graceH": 3}])[0])
        self.assertTrue(self.grade([{"name": "c", "inputAgeH": None, "servedAgeH": None, "graceH": 3}])[0])

    def test_max_age_and_future_stamp_red(self):
        self.assertFalse(self.grade([{"name": "feed", "inputAgeH": None, "servedAgeH": 30,
                                      "graceH": 1, "maxAgeH": 26}])[0])
        self.assertFalse(self.grade([{"name": "c", "inputAgeH": -400000, "servedAgeH": 1, "graceH": 3}])[0])
        self.assertFalse(self.grade([{"name": "stamp", "inputAgeH": None, "servedAgeH": None,
                                      "graceH": 0, "maxAgeH": 3}])[0])

    def test_red_line_carries_the_apps_why(self):
        # 5 Nov 2026: "served:sheets: screen serves data (none)" hid which part was flagged
        ok, d = self.grade([{"name": "served:sheets", "inputAgeH": 19, "servedAgeH": None, "graceH": 6,
                             "why": "sheet VIX 25.87 is 56% off CBOE close 16.61: flagged stale"}])
        self.assertFalse(ok)
        self.assertIn("why: sheet VIX 25.87 is 56% off CBOE", d)

    def test_missing_item_or_bad_shape_red(self):
        self.assertFalse(self.grade([{"name": "other", "inputAgeH": 1, "servedAgeH": 1, "graceH": 3}],
                                    expect_items=["coach mission"])[0])
        self.assertFalse(self.grade([])[0])

    def test_lint_feeds_screen_needs_a_freshness_row(self):
        w = {"name": "w", "repo": "r", "probe": "log_tail", "path": "x", "last_line": "y", "max_age_h": 1,
             "feeds_screen": True}
        f = {"name": "f", "repo": "r", "probe": "freshness", "url": "u"}
        self.assertEqual(len(fh.lint_roster([w])), 1)
        self.assertEqual(fh.lint_roster([w, f]), [])
        side = {"name": "s", "repo": "r", "probe": "web_fresh", "url": "u", "screen_side": True}
        self.assertEqual(fh.lint_roster([w, side]), [])


class PausedIf(unittest.TestCase):
    """2026-10-03: a screen row pauses while its job says it is idle on purpose."""

    def row(self, last):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "run.log")
        with open(path, "w") as f:
            f.write("== start\n" + last + "\n\n")
        return {"name": "x", "paused_if": {"path": path, "last_line": r"^NIGHTLY IDLE: "}}

    def test_idle_last_line_pauses(self):
        self.assertTrue(fh._paused(self.row("NIGHTLY IDLE: no year to search: 2027 trip departed"))
                        .startswith("PAUSED — "))

    def test_ok_line_or_missing_log_does_not_pause(self):
        self.assertIsNone(fh._paused(self.row("NIGHTLY OK plans=3 problems=0 pushed=abc1234 notify=ok")))
        self.assertIsNone(fh._paused({"name": "x", "paused_if": {"path": "/nope/x.log", "last_line": "."}}))
        self.assertIsNone(fh._paused({"name": "x"}))

    def test_idle_only_in_an_earlier_line_does_not_pause(self):
        self.assertIsNone(fh._paused(self.row("NIGHTLY IDLE: x\nNIGHTLY FAILED: engine")))

    def test_no_log_today_yet_uses_the_newest_dated_log(self):
        d = tempfile.mkdtemp()
        for day, line in (("20000101", "NIGHTLY OK plans=3"), ("20000102", "NIGHTLY IDLE: 2027 trip booked")):
            with open(os.path.join(d, f"run-{day}.log"), "w") as f:
                f.write(line + "\n")
        row = {"name": "x", "paused_if": {"path": os.path.join(d, "run-{today_ymd}.log"), "last_line": r"^NIGHTLY IDLE: "}}
        self.assertTrue(fh._paused(row).startswith("PAUSED"))
        os.remove(os.path.join(d, "run-20000102.log"))   # the newest log is a real run: not paused
        self.assertIsNone(fh._paused(row))


class PendingStamp(unittest.TestCase):
    """2026-10-03: aoife-gcal-drift stamp."""

    def grade(self, stamp):
        d = tempfile.mkdtemp(); p = os.path.join(d, "s.json")
        with open(p, "w") as f:
            json.dump(stamp, f)
        return fh.probe_pending_stamp(p, 1.25, 25)

    def iso(self, h):
        return (datetime.datetime.now().astimezone() - datetime.timedelta(hours=h)).isoformat()

    def test_in_sync_green_dead_checker_red(self):
        self.assertTrue(self.grade({"checkedAt": self.iso(0.3), "pending": 0, "pendingSinceAt": None})[0])
        self.assertFalse(self.grade({"checkedAt": self.iso(3), "pending": 0, "pendingSinceAt": None})[0])

    def test_pending_inside_grace_green_past_grace_red(self):
        self.assertTrue(self.grade({"checkedAt": self.iso(0.2), "pending": 2, "pendingSinceAt": self.iso(6)})[0])
        self.assertFalse(self.grade({"checkedAt": self.iso(0.2), "pending": 2, "pendingSinceAt": self.iso(26)})[0])

    def test_missing_stamp_red(self):
        self.assertFalse(fh.probe_pending_stamp("/nope/s.json", 1, 1)[0])


if __name__ == "__main__":
    unittest.main()


class WebFreshBypassHeader(unittest.TestCase):
    """bypass_env (2026-09-27): login-protected Vercel sites are read with the
    automation-bypass header; a missing secret is a clear red, never a leak."""

    def _run(self, env, **kw):
        import datetime as dt
        seen = {}
        class R:
            def __init__(self, req): seen["req"] = req
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"updated": dt.datetime.now().isoformat()}).encode()
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(fh.urllib.request, "urlopen", lambda req, timeout=0: R(req)):
            out = fh.probe_web_fresh(url="https://x.vercel.app/data.json",
                                     json_key="updated", max_age_h=26, **kw)
        return out, seen.get("req")

    def test_header_sent_and_secret_not_in_detail(self):
        (ok, detail), req = self._run({"BYP_TEST": "s" * 32}, bypass_env="BYP_TEST")
        self.assertTrue(ok, detail)
        self.assertEqual(req.get_header("X-vercel-protection-bypass"), "s" * 32)
        self.assertNotIn("s" * 32, detail)

    def test_missing_secret_is_red(self):
        os.environ.pop("BYP_MISSING", None)
        (ok, detail), req = self._run({}, bypass_env="BYP_MISSING")
        self.assertFalse(ok)
        self.assertIn("BYP_MISSING not set", detail)
        self.assertIsNone(req)

    def test_no_bypass_sends_no_header(self):
        (ok, _), req = self._run({})
        self.assertTrue(ok)
        self.assertIsNone(req.get_header("X-vercel-protection-bypass"))


class OutcomeDrift(unittest.TestCase):
    """16 Oct 2026: a job's new success word (aaii-macromicro PUSHED) must surface
    as quiet checker drift the day the code changes, not as a 06:30 false buzz."""

    def rows(self):
        return [r for r in fh.FLEET if r.get("outcomes")]

    def test_every_ok_sample_is_green_for_its_row(self):
        import re
        self.assertGreaterEqual(len(self.rows()), 6)
        for r in self.rows():
            for word, sample in r["outcomes"]["ok"].items():
                with self.subTest(row=r["name"], word=word):
                    self.assertRegex(sample, r["last_line"])

    def test_every_tail_sample_is_green_for_its_row(self):
        for r in self.rows():
            for word, sample in r["outcomes"].get("tails", {}).items():
                with self.subTest(row=r["name"], tail=word):
                    self.assertTrue(sample.endswith(word))
                    self.assertRegex(sample, r["last_line"])

    def test_catches_the_25_nov_tail_bug(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "job.py")
            Path(src).write_text("told = f' alert {(\"sent\" if off else \"cleared\")}'\nprint(f'job OK{told}')\n")
            item = {"name": "job (x)", "outcomes": {"src": src, "verb_re": r"job ([A-Z]+)", "ok": {"OK": "x"},
                                                    "tail_line_re": r"told = .*", "tails": {"sent": "x"}}}
            self.assertEqual(fh._outcome_drift(item), ["logs tail 'cleared', no green sample"])
            item["outcomes"]["tails"]["cleared"] = "x"
            self.assertEqual(fh._outcome_drift(item), [])

    def test_ok_and_not_ok_never_overlap(self):
        for r in self.rows():
            o = r["outcomes"]
            self.assertFalse(set(o["ok"]) & set(o.get("not_ok", ())), r["name"])

    def test_catches_the_16_oct_bug(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "job.mjs")
            Path(src).write_text("log(`OK ${s}`);\nlog(`PUSHED ${s}`);\nlog(`FAIL ${e}`);\n")
            item = {"name": "job (x)", "outcomes": {"src": src, "verb_re": r"log\(`([A-Z]+) ",
                                                    "ok": {"OK": "x"}, "not_ok": ["FAIL"]}}
            self.assertEqual(fh._outcome_drift(item), ["logs 'PUSHED', not classified"])
            with mock.patch.object(fh, "FLEET", [item]):
                ok, detail = fh.probe_outcome_drift()
            self.assertFalse(ok)
            self.assertIn("job: logs 'PUSHED'", detail)
            item["outcomes"]["ok"]["PUSHED"] = "x"
            self.assertEqual(fh._outcome_drift(item), [])

    def test_missing_source_or_stale_pattern_is_drift(self):
        with tempfile.TemporaryDirectory() as d:
            gone = {"name": "a", "outcomes": {"src": os.path.join(d, "nope"), "verb_re": "X", "ok": {}}}
            self.assertIn("missing", fh._outcome_drift(gone)[0])
            src = os.path.join(d, "job.py")
            Path(src).write_text("print('renamed everything')\n")
            stale = {"name": "a", "outcomes": {"src": src, "verb_re": r"MONEY ([A-Z]+)", "ok": {}}}
            self.assertIn("pattern stale", fh._outcome_drift(stale)[0])

    def test_drift_row_is_quiet(self):
        row = next(r for r in fh.FLEET if r["probe"] == "outcome_drift")
        self.assertTrue(row.get("quiet_red"))

    @unittest.skipUnless(os.path.exists(os.path.expanduser("~/.local/bin/money-burn")), "Mac only")
    def test_real_jobs_have_no_drift_today(self):
        for r in self.rows():
            with self.subTest(row=r["name"]):
                self.assertEqual(fh._outcome_drift(r), [])


class AlwaysOnServices(unittest.TestCase):
    """25 Oct 2026: Hindsight, the errand desk and the bookshelf bot had no row. Each must go red on its failure shape."""

    def row(self, prefix, **over):
        return {**next(r for r in fh.FLEET if r["name"].startswith(prefix)), **over}

    def write(self, text, age_s=0):
        f = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        t = time.time() - age_s
        os.utime(f.name, (t, t))
        return f.name

    def test_hindsight_fail_line_or_silence_is_red(self):
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ok = f"{now} HINDSIGHT OK recall 2.1s · MCP starts · prompts cancelled 3 of 80 in 24 h\n"
        grade = lambda text, age_s=0: fh.probe_log_tail(**self.row("hindsight", path=self.write(text, age_s)))[0]
        self.assertTrue(grade(ok))
        self.assertFalse(grade(ok + f"{now} HINDSIGHT FAIL recall answered HTTP 500\n"))
        self.assertFalse(grade(ok, age_s=2 * 3600))   # the keeper stopped running it

    def test_errand_desk_stale_heartbeat_is_red(self):
        grade = lambda age_s: fh.probe_file_mtime(**self.row("errand-desk", path=self.write("1", age_s)))[0]
        self.assertTrue(grade(60))
        self.assertFalse(grade(20 * 60))

    def test_bookshelf_failing_polls_or_no_heartbeat_is_red(self):
        stamp = lambda h: (datetime.datetime.now() - datetime.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
        beat = lambda h, fails: f"{stamp(h)} heartbeat: alive, offset 486010172, poll fails in a row {fails}\n"
        grade = lambda text: fh.probe_log_block(**self.row("aoife-bookshelf-bot", log_path=self.write(text)))[0]
        self.assertTrue(grade(beat(1, 0) + "poll error: timed out\n"))
        self.assertFalse(grade(beat(2, 0) + beat(1, 12)))   # polls failing for an hour
        self.assertFalse(grade(beat(4, 0)))   # no heartbeat since: stuck past its own watchdog

    def test_paystubs_held_stub_missing_tax_year_crash_or_silence_is_red(self):
        head = lambda h=0: f"=== paystubs {(datetime.datetime.now() - datetime.timedelta(hours=h)):%Y-%m-%d %H:%M:%S} ===\n"
        ok = "PAYSTUBS_OK stubs=115 new=0 held=0 latest=2026-12-31\n"   # the real line of 1 Jan 2027
        grade = lambda text: fh.probe_log_block(**self.row("paystubs", log_path=self.write(text)))[0]
        self.assertTrue(grade(head(1) + "PAYSTUBS_HELD held=1 missing=0 new=0 (what and why: ~/.local/state/paystubs/held.txt)\n" + head() + ok))
        self.assertFalse(grade(head(1) + ok + head() + "PAYSTUBS_HELD held=1 missing=0 new=0 (what and why: ~/.local/state/paystubs/held.txt)\n"))
        self.assertFalse(grade(head() + "PAYSTUBS_TAXYEAR no tax rules for 2028 in tax_tables.py\n" + ok))
        self.assertFalse(grade(head() + "PAYSTUBS_TAXCHECK the Tax tab and the second calculation differ for 2027 (run taxcheck.py)\n" + ok))
        self.assertFalse(grade(head() + "PAYSTUBS_SAVER the Gmail saver or Google Drive stopped: no run since 2027-01-03T10:00 UTC (what to do: ~/concierge/paystubs/AGENTS.md)\n" + ok))
        self.assertFalse(grade(head() + "PAYSTUBS_FAIL APIError (traceback: ~/.local/state/paystubs/error.txt)\n"))
        self.assertFalse(grade(head(4) + ok))   # the hourly job stopped firing


class TestWeekdayRowSpansClockChangeWeekend(unittest.TestCase):
    """Watch 467d9cd2 (2 Nov 2026): hedgelab went red at 16:12Z on the Monday after
    fall-back. Real runs: last Friday dispatch 2026-10-30T16:10:31Z, Monday's noon
    dispatch due 2026-11-02T17:10Z (12:10 EST)."""

    def test_hedgelab_window_covers_friday_to_monday_after_fall_back(self):
        row = next(r for r in fh.FLEET if r["name"] == "hedgelab (noon hedge check)")
        fri = datetime.datetime(2026, 10, 30, 16, 10, 31, tzinfo=datetime.timezone.utc)
        mon = datetime.datetime(2026, 11, 2, 17, 10, tzinfo=datetime.timezone.utc)
        gap_h = (mon - fri).total_seconds() / 3600
        # The probe at 16:12Z that went red was 72.03h after Friday's run.
        self.assertGreaterEqual(row["max_age_h"], gap_h + 2, "Monday dispatch needs slack to land")
        # Never loosen: a skipped Monday run must still go red the same day.
        self.assertLess(row["max_age_h"], 96 - 12)
