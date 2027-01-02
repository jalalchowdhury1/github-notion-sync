"""Tests for fleet_health digest logic.

Run: python3 -m unittest test_fleet_health -v   (stdlib only, no deps)
"""
import datetime
import json
import os
import re
import tempfile
import time
import types
import unittest
from pathlib import Path

import fleet_health as fh


def stale_gh(name, repo, days=1.2):
    """A gh_run probe that found NO run at all — the job never started."""
    return {"name": name, "repo": repo, "probe": "gh_run", "ok": False,
            "detail": f"no run in {days}d (limit 24h)\nlast run: https://x/1",
            "cfg": f"probe=gh_run · repo={repo} · max_age_h=24"}


def broken_gh(name, repo):
    """A gh_run probe whose run DID start and then failed — a real repo bug."""
    return {"name": name, "repo": repo, "probe": "gh_run", "ok": False,
            "detail": "last run failure (2h ago)\nrun: https://x/2",
            "cfg": f"probe=gh_run · repo={repo} · max_age_h=24"}


def healthy(name):
    return {"name": name, "repo": None, "probe": "web_200", "ok": True,
            "detail": "HTTP 200", "cfg": "probe=web_200"}


class CorrelatedStaleness(unittest.TestCase):

    def test_stale_probes_in_different_repos_are_reported_as_one_event(self):
        results = [stale_gh("a (daily)", "repo-one"),
                   stale_gh("b (nightly)", "repo-two"),
                   healthy("c")]
        digest = fh.format_digest(results)
        self.assertIn("ONE event", digest)
        self.assertIn("2 repos", digest)

    def test_one_event_banner_names_the_dispatcher_as_the_suspect(self):
        results = [stale_gh("a", "repo-one"), stale_gh("b", "repo-two")]
        self.assertIn("dispatcher", fh.format_digest(results))

    def test_stale_probes_inside_one_repo_do_not_blame_github(self):
        results = [stale_gh("a (daily)", "solo"), stale_gh("a (weekly)", "solo")]
        digest = fh.format_digest(results)
        self.assertIn("ONE event", digest)
        self.assertIn("same repo", digest)
        self.assertNotIn("dispatcher", digest)

    def test_a_single_stale_probe_gets_no_banner(self):
        results = [stale_gh("a", "repo-one"), healthy("c")]
        self.assertNotIn("ONE event", fh.format_digest(results))

    def test_runs_that_started_and_failed_are_not_correlated_staleness(self):
        results = [broken_gh("a", "repo-one"), broken_gh("b", "repo-two")]
        self.assertNotIn("ONE event", fh.format_digest(results))

    def test_banner_survives_when_the_digest_has_to_be_trimmed(self):
        many = []
        for i in range(30):
            r = stale_gh(f"job-{i}", f"repo-{i}")
            r["detail"] += "\n" + ("x" * 900)
            many.append(r)
        digest = fh.format_digest(many)
        self.assertLessEqual(len(digest), fh.TELEGRAM_LIMIT)
        self.assertIn("ONE event", digest)

class TestLogTailGrace(unittest.TestCase):
    """probe_log_tail grace window: a job mid-retry-chain is not a failure
    (aoife-typing false alarm 2026-09-19, probed 4 min before `wrote coach`)."""
    RE = r"^\d{4}-\d\d-\d\dT[\d:.]+Z wrote coach: "
    MID_RETRY = [
        "2026-09-19T10:20:12Z 2026-09-17: focus kyh",
        "2026-09-19T10:24:12Z   nemotron -> timeout",
        "2026-09-19T10:34:34Z wrote coach: Bubble Train (fallback)",
        "2026-09-19T10:35:43Z 2026-09-17: focus kyh",
        "2026-09-19T10:39:43Z   nemotron -> timeout",
        "2026-09-19T10:30:33Z   free router fallback: deepseek",
    ]

    def _log(self, lines, age_min=0):
        p = os.path.join(tempfile.mkdtemp(), "coach.log")
        Path(p).write_text("\n".join(lines) + "\n")
        if age_min:
            t = time.time() - age_min * 60
            os.utime(p, (t, t))
        return p

    def test_mid_retry_passes_inside_grace(self):
        ok, detail = fh.probe_log_tail(self._log(self.MID_RETRY), self.RE, 2, grace_min=16)
        self.assertTrue(ok, detail)
        self.assertIn("mid-run", detail)

    def test_mid_retry_fails_without_grace(self):
        ok, detail = fh.probe_log_tail(self._log(self.MID_RETRY), self.RE, 2)
        self.assertFalse(ok)
        self.assertIn("not a success", detail)

    def test_no_success_in_window_fails_inside_grace(self):
        lines = [f"2026-09-19T10:{m:02d}:00Z ERROR boom" for m in range(20, 34)]
        ok, detail = fh.probe_log_tail(self._log(lines), self.RE, 2, grace_min=16)
        self.assertFalse(ok)

    def test_success_outside_grace_age_still_fails(self):
        ok, _ = fh.probe_log_tail(self._log(self.MID_RETRY, age_min=20), self.RE, 2, grace_min=16)
        self.assertFalse(ok)

class TestRosterGuards(unittest.TestCase):
    """Rows that exist because of a real silent failure must stay in the roster."""

    def _row(self, prefix):
        return next(r for r in fh.FLEET if r["name"].startswith(prefix))

    def test_trigger_board_row_needs_both_slots(self):
        # fleet-health-2 (27 Dec 2026): one pattern for either slot stayed green with the 18:00 run dead.
        r = self._row("trigger-board (")
        y = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        p = os.path.join(tempfile.mkdtemp(), "tb.log")
        for slots, green in ((("morning",), False), (("evening",), False), (("morning", "evening"), True)):
            Path(p).write_text("".join(f"BOARD OK {s} {y} errors=0\n" for s in slots))
            self.assertEqual(fh.probe_log_marker(**dict(r, log_path=p))[0], green, slots)
        Path(p).write_text(f"BOARD OK morning {y} errors=0\nBOARD OK evening {y} errors=2\n")
        self.assertFalse(fh.probe_log_marker(**dict(r, log_path=p))[0])

    def test_alerts_bot_webhook_row_watches_the_digest_tap_endpoint(self):
        # 2026-09-19: @TweetSyn_bot's webhook came back empty; every card button died.
        r = self._row("alerts bot (digest-tap webhook")
        self.assertEqual(r["probe"], "telegram_webhook")
        self.assertEqual(r["token_env"], "TELEGRAM_TOKEN")
        self.assertTrue(r["expect_url"].endswith("/api/defensive"))
        self.assertTrue(r.get("require_guard"))

    def test_rubber_band_row_matches_the_wrapper_exit_line(self):
        # 26 Oct: the wrapper changed its exit line and the row went red on a good run.
        # Renders the wrapper's own echo with both codes 0; fails loudly if either side drifts.
        import os, re
        sh = os.path.expanduser("~/PycharmProjects/financial-telegram-bot/scripts/rubber_band_nightly.sh")
        if not os.path.exists(sh):
            self.skipTest("financial-telegram-bot not on this machine")
        echo = re.search(r'^echo "(=== exit \$rc.*===)"$', open(sh).read(), re.M)
        self.assertIsNotNone(echo, "rubber_band_nightly.sh no longer echoes '=== exit $rc ... ==='")
        line = echo.group(1).replace("$rc", "0").replace("$erc", "0")
        self.assertRegex(line, self._row("rubber-band (weekday")["log_grep"][-1])

    def test_algos_row_matches_the_sites_freshness_parts(self):
        # 4 Dec: algos cut its catalysts part (3d1ad4e); the row still expected it and went red.
        # Reads the site's own PARTS list; fails loudly if either side drifts.
        import os, re
        js = os.path.expanduser("~/PycharmProjects/algos/app/api/freshness/route.js")
        if not os.path.exists(js):
            self.skipTest("algos not on this machine")
        m = re.search(r"^const PARTS = \[([^\]]*)\];", open(js).read(), re.M)
        self.assertIsNotNone(m, "algos freshness route no longer has 'const PARTS = [...]'")
        parts = re.findall(r"'([^']+)'", m.group(1))
        rest, live = self._row("algos (screen serves"), self._row("algos reads today (")
        self.assertEqual(rest["skip_items"], live["only_items"])
        # sanity (lib/servedFreshness.js) and months (the route) are graded items with no part of their own
        self.assertEqual(sorted(rest["expect_items"] + live["only_items"]), sorted(parts + ["sanity", "months"]))

    def test_every_job_on_the_algos_page_has_a_row(self):
        # 24 Dec: the Algos page lists fleet rows by name prefix; a renamed or cut row left its "20 of 20 green" silently.
        import os, re
        js = os.path.expanduser("~/PycharmProjects/algos/lib/health.js")
        if not os.path.exists(js):
            self.skipTest("algos not on this machine")
        jobs = re.findall(r"^    \['([^']+)', '", open(js).read(), re.M)
        self.assertIn("own-watch (", jobs)
        gone = [p for p in jobs if not any(r["name"].startswith(p) for r in fh.FLEET)]
        self.assertEqual([p for p in gone if p != "nuts-radar (catalyst board)"], [])   # retired; the site is dropping its entry

    def test_the_splits_flag_and_failed_replay_reach_a_row(self):
        # 24 Dec: split.py exits 1 on a flag or a failed replay, and nothing graded it.
        r = self._row("split (Main")
        orig, lines = fh.subprocess.run, "-\t{}\tcom.jalal.split\n"
        try:
            for code, green in ((0, True), (1, False)):
                fh.subprocess.run = lambda *a, **k: fh.subprocess.CompletedProcess(a, 0, lines.format(code), "")
                self.assertEqual(fh.PROBE_FNS[r["probe"]](**r)[0], green)
        finally:
            fh.subprocess.run = orig

    def test_watch_names_every_algos_row_differently(self):
        # his phone cuts a row's name at " (": "algos live" beside "algos-live (" read as one thing twice.
        import re
        short = [" ".join(re.split(r"[\s:_-]+", r["name"].split(" (")[0])).lower() for r in fh.FLEET if r["name"].startswith("algos")]
        self.assertEqual(len(short), len(set(short)), short)

    def test_openrouter_spend_watch_row_reads_the_outcome_line(self):
        # 2026-10-10: Jalal asked for a ping when OpenRouter spends more than $1 in a day.
        import re
        r = self._row("openrouter-spend-watch")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 2)
        self.assertRegex("2026-10-10 21:23:01 OPENROUTER SPEND today=1.24 sent=1", r["last_line"])
        self.assertIsNone(re.search(r["last_line"],
                                    "2026-10-10 21:23:01 OPENROUTER SPEND FAILED: HTTPError: 401"))

    def test_cards_backup_row_reads_the_saved_line(self):
        # 2026-10-25: her card collection lived only in the shared KV; the Mac copy must not go stale unseen.
        import re
        r = self._row("cards-backup")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 26)
        self.assertRegex("cards-backup: saved cards-25.json + latest.json (1940 bytes, 6 hist days)", r["last_line"])
        for bad in ("cards-backup: GET cards:state: HTTP 401 unauthorized",
                    "cards-backup: cards:state holds an empty collection"):
            self.assertIsNone(re.search(r["last_line"], bad))

    def test_form_keeper_row_reads_the_ok_line(self):
        import re
        r = self._row("form-keeper")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 26)
        self.assertRegex("2026-12-12T17:05:00Z keeper: OK read mail 4 drive 2 notion 1 \u00b7 fields read 131 \u00b7 facts queued 0 \u00b7 flags 0", r["last_line"])
        for bad in ("2026-12-12T17:05:00Z keeper: FAILED no done file (window died or 25 min passed)",
                    "2026-12-12T17:05:00Z keeper: OK read mail 4 drive 2 notion 1 \u00b7 fields read 0 \u00b7 facts queued 0 \u00b7 flags 0",
                    "2026-12-12T17:05:00Z keeper: OK read mail 4 drive 2 notion 1 \u00b7 facts queued 0 \u00b7 flags 0"):
            self.assertIsNone(re.search(r["last_line"], bad))

    def test_trip_keeper_row_reads_the_ok_line(self):
        import re
        r = self._row("trip-keeper")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 12)
        self.assertRegex("2026-12-20T01:01:54Z trip: OK threads 4 \u00b7 new mail 0 \u00b7 alerts 0 \u00b7 notion edits 0 \u00b7 site edits 0 \u00b7 drafts 0", r["last_line"])
        for bad in ("2026-12-20T01:01:54Z trip: FAILED no done file (window died or 25 min passed)",
                    "2026-12-20T01:01:54Z trip: OK"):
            self.assertIsNone(re.search(r["last_line"], bad))

    def test_facts_sync_row_reads_the_drill_ok_line(self):
        # 2026-11-23: a bare file_mtime row tripped the roster lint and froze health.json for 30 h.
        import re
        r = self._row("facts-sync")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 26)
        self.assertRegex("2026-11-23T01:30:37Z backup: saved 32 docs \u00b7 Drive has 3 files \u00b7 DRILL OK vault 65 lines, "
                         "snapshot 32 docs (desk.20261122-203037.json.gpg)", r["last_line"])
        for bad in ("2026-11-22T19:46:11Z FAILED backup: unchanged (31 docs)",
                    "2026-11-22T19:40:00Z FAILED: no done file (window died or 15 min passed)",
                    "2026-11-23T01:30:34Z added 0: none (only rv_d_cit newer, skipped by rule)"):
            self.assertIsNone(re.search(r["last_line"], bad))

    def test_signal_ping_row_reads_the_ok_line(self):
        # 2026-10-31: the /v2 signal ping is silent on calm days, so a dead or blind job looked like calm markets.
        import re
        r = self._row("signal-ping")
        self.assertEqual(r["probe"], "log_tail")
        self.assertLessEqual(r["max_age_h"], 26)
        self.assertRegex("ok 2026-10-31 · 6 signals", r["last_line"])
        for bad in ("ok 2026-10-31",                                   # the pre-31-Oct line: counted nothing
                    "ok 2026-10-31 · 0 signals",                       # the site handed back no signals
                    "stale: hv data to 2026-10-20, pt no data",       # a frozen signal can't fire
                    "signal-states failed: Error: /api/history → 500",
                    "doorbell: 📈 <b>AAII fear 20+ · fired</b>"):     # died between the ring and the ok line
            self.assertIsNone(re.search(r["last_line"], bad), bad)

    def test_deal_and_midterms_rows_read_their_jobs_end_lines(self):
        # 2026-10-31: x-deals crashed every unblocked run for hours (a regex named WATCH replaced the 👀 path)
        # and no row noticed; deals-board and the midterms jobs had no row either.
        import re
        shapes = {
            "x-deals (": (["11-16 20:50 ok · 2 new of 200 posts", "10-31 20:50 ok · 0 new of ? posts"],   # 16 Nov cc696c4 shape
                          ["AttributeError: 're.Pattern' object has no attribute 'exists'",
                           "10-31 11:25 @dealsbybryan not-you(no) B0H1193GTB · 'Promo Code Ekouaer'"]),
            "x-deals-bryan": (["10-31 10:00 bryan: queued 100 deals"],
                              ["10-31 10:00 bryan: queued 0 deals",                      # the page never loaded
                               "subprocess.TimeoutExpired: Command '['/Applications/Google Chrome.app'] timed out"]),
            "x-deals-taste": (["10-29 10:18 taste-week: proposed 7 line changes", "11-01 11:00 taste-week: no taps this week"],
                              ["11-01 11:05 taste-week: Claude failed ('gw: timeout')"]),
            "deals-board (": (["deals-board publish 2026-10-31T11:05:09 deals=654 taps=24 site_taps=ok blob=uploaded",
                               "deals-board publish 2026-10-31T10:35:08 deals=621 taps=24 site_taps=ok blob=unchanged"],
                              ["deals-board publish 2026-10-31T11:05:09 deals=654 taps=24 site_taps=ok blob=FAILED BlobError: store suspended",
                               "deals-board publish 2026-10-31T11:05:09 deals=654 taps=24 site_taps=FAILED curl: (6) blob=uploaded",
                               "deals-board publish 2026-10-31T11:05:09 deals=0 taps=24 site_taps=ok blob=uploaded"]),
            "puzzle-flags (": (["11-17 09:07 ok · 0 open of 0 flags · 3 apps checked", "11-17 10:20 ok · 1 open of 2 flags · 3 apps checked",
                                "11-16 07:07 off"],       # 15 Nov; 17 Nov the line says what it checked
                               ["11-17 08:37 ok · 0 open",   # bare count: Jev read it as an empty fetch (Watch 12a0b6d2)
                                "11-17 09:07 ok · 0 open of 0 flags · 0 apps checked",
                                "11-15 10:20 FAILED 2 app(s) unreachable · 0 open of 0 flags · 1 apps checked", "11-15 18:07 thinklab mwhyqam3-1: fix session 1 starts",
                                "11-15 18:37 busy", "Traceback (most recent call last):"]),
        }
        for prefix, (good, bad) in shapes.items():
            r = self._row(prefix)
            self.assertEqual(r["probe"], "log_tail", prefix)
            for line in good:
                self.assertRegex(line, r["last_line"])
            for line in bad:
                self.assertIsNone(re.search(r["last_line"], line), line)
        screen = self._row("deals-board (screen")  # login-only site: without the bypass every read is Vercel's login page
        self.assertEqual((screen["probe"], screen["bypass_env"], screen["expect_items"]), ("freshness", "DEALS_VERCEL_BYPASS", ["deals-feed"]))

    def test_cards_freshness_row_expects_the_feed_item(self):
        # 2026-10-25: a game whose ✨ events keep bouncing must turn the row red.
        self.assertIn("feed", self._row("aoife-cards (Card Path")["expect_items"])

    def test_own_watch_rows_are_red_on_every_line_but_ok(self):
        # 2026-11-29 red team: neither row had a test that it can go red (§1.4 step 6), and the fix note named a line the job no longer prints
        row, drill = self._row("own-watch (06:25"), self._row("own-watch-drill")
        self.assertRegex("ok 2026-11-27 · 0 alarms tripped · race day 0", row["last_line"])
        for bad in ("failed: RuntimeError", "failed: HTTPError 401", "race not read · 2026-11-27 · 0 alarms tripped", "unread 3+ days: dip",
                    "not written 3+ days: site", "not written 3+ days: gist, copies", "Composer not read: ConnectionError",
                    "backup numbers 3+ days: Composer not read · 2026-11-27 · 0 alarms tripped", "backup numbers: Composer not read (day 1)",
                    "Main rules changed · Dip engine unread · set GUARDS in own-watch.py to live Main and tell him", "site not written: push failed (401)",
                    "unread 3+ days: Dip engine (price pack behind)", "numbers old: last close 2026-11-24", "Composer refused (401): backup numbers"):
            self.assertNotRegex(bad, row["last_line"], bad)
        self.assertRegex("ok 2026-11-29 · 6 of 6 drills passed", drill["last_line"])
        for bad in ("failed: composer_down", "failed: composer_down, site", "ok 2026-11-29 · 5 of 6 drills passed", "composer_down FAILED"):
            self.assertNotRegex(bad, drill["last_line"], bad)
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f:
            f.write("composer_down FAILED\nfailed: composer_down\n")
        try:
            self.assertFalse(fh.probe_log_tail(f.name, drill["last_line"], drill["max_age_h"])[0])
        finally:
            os.unlink(f.name)
        for said in ("not written 3+ days: gist|site|copies", "never edit FROZEN", "--dry", "redeploy",
                     # 2026-11-29 round 3: a fix session was sent to the key for every push code, told a parse error was his edit, and could start a second run
                     "pgrep -f own-watch.py", "not parsed", "numbers old", "Composer refused", "422", "409", "503", "405", "'stale'"):
            self.assertIn(said, row["fix_note"])
        self.assertIn("lines the drill printed", drill["fix_note"])
        self.assertNotIn("feed home down", row["fix_note"])

    def test_aoife_typing_log_tail_has_a_retry_grace_window(self):
        # 2026-09-19: probed 4 min before the cycle's `wrote coach` line and paged.
        r = self._row("aoife-typing")
        self.assertEqual(r["probe"], "log_tail")
        self.assertGreaterEqual(r.get("grace_min", 0), 15)

    def test_reddit_browser_rows_grade_the_run_and_every_list(self):
        # 2026-09-26: Reddit moved to a Mac job; GitHub's RSS backup hides a dead Mac.
        import re
        run = self._row("reddit-browser (Mac")
        self.assertEqual(run["probe"], "log_block")
        self.assertIsNone(run["repo"])
        good = "== 2026-09-26 07:35:01 start\nBROWSER SAVED: 26 of 26 lists\nREDDIT PUSHED: 27 files in 3bcaddd (scraper exit 0)\n"
        m = re.search(run["block_re"], good, re.M)
        self.assertEqual(m.group(1), "2026-09-26 07:35:01")
        self.assertRegex(good, run["log_grep"])
        self.assertRegex("NO REDDIT CHANGES (scraper exit 0)", run["log_grep"])
        self.assertNotRegex("NO REDDIT CHANGES (scraper exit 1)", run["log_grep"])
        self.assertNotRegex("REDDIT PUSHED: 0 files", run["log_grep"])
        site = self._row("reddit-browser (live site")
        self.assertEqual((site["probe"], site["rows_key"], site["json_key"]), ("web_fresh", "reddit_lists", "checked"))
        self.assertIsNone(site["repo"])

    def test_reddit_backup_rows_catch_a_dead_backup_before_it_is_needed(self):
        # 2026-09-26: the Mac got JSON + RSS fallbacks. 2026-11-17: Reddit ended RSS, the run
        # stopped checking it, and the GitHub RSS backup row was retired.
        import re
        mac = self._row("reddit-browser (backup methods")
        self.assertEqual((mac["probe"], mac["repo"]), ("log_block", None))
        self.assertRegex("METHOD CHECK: page ok · json ok  (page saved 26 of 26 lists)", mac["log_grep"])
        # json is retired (403 from the Mac since 12 Oct): a dead json alone stays green...
        self.assertRegex("METHOD CHECK: page ok · json FAILED  (page saved 24 of 24 lists; json: RuntimeError: HTTP 403)",
                         mac["log_grep"])
        # ...the page failing is red.
        self.assertNotRegex("METHOD CHECK: page FAILING · json ok  (page saved 3 of 26 lists)", mac["log_grep"])
        # Top comments tripwire, replaying the 17 Nov night (RSS 404s: 33 of 33 failed, row stayed green).
        bad = ("TOP COMMENTS: 0 new, 0 none yet, 33 failed (1021 cached, 0 left)",
               "TOP COMMENTS: 0 new, 0 none yet, 3 failed (1021 cached, 40 left) STOPPED: 3 failures in a row (RuntimeError: HTTP 403)",
               "TOP COMMENTS: FAILED RuntimeError: boom")
        good = ("TOP COMMENTS: 19 new, 0 none yet, 0 failed (1048 cached, 0 left)",
                "TOP COMMENTS: 0 new, 0 none yet, 0 failed (1048 cached, 0 left)",
                "TOP COMMENTS: 38 new, 1 none yet, 1 failed (1048 cached, 0 left)",
                "TOP COMMENTS: skipped (out of time)",
                "TOP COMMENTS: 21 new, 0 none yet, 3 failed (1019 cached, 10 left) STOPPED: 3 failures in a row (RuntimeError: HTTP 429)")
        for line in bad:
            self.assertRegex(line, mac["fail_grep"])
        for line in good:
            self.assertNotRegex(line, mac["fail_grep"])
        self.assertFalse([r for r in fh.FLEET if r["name"].startswith("reddit-backup (GitHub")])

    def test_every_telegram_webhook_row_names_a_token_and_a_path(self):
        for r in fh.FLEET:
            if r["probe"] != "telegram_webhook":
                continue
            self.assertTrue(r.get("token_env"), r["name"])
            self.assertTrue(r.get("expect_url", "").startswith("https://"), r["name"])



if __name__ == "__main__":
    unittest.main()


class WebhookGuardProbe(unittest.TestCase):
    """require_guard proves the secret still bites by POSTing WITHOUT one."""

    def _run(self, registered_url, unauth_status):
        import io, json, os, urllib.error
        os.environ["T_TOKEN"] = "x"
        info = {"ok": True, "result": {"url": registered_url, "pending_update_count": 0}}

        def fake_urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else req
            if "getWebhookInfo" in url:
                r = io.BytesIO(json.dumps(info).encode()); r.status = 200
                r.__enter__ = lambda s=r: s; r.__exit__ = lambda s, *a: None
                return r
            self.assertEqual(req.get_method(), "POST")
            self.assertNotIn("?", url)
            self.assertIsNone(req.get_header("X-telegram-bot-api-secret-token"))
            if unauth_status == 200:
                r = io.BytesIO(b"ok"); r.status = 200
                r.__enter__ = lambda s=r: s; r.__exit__ = lambda s, *a: None
                return r
            raise urllib.error.HTTPError(url, unauth_status, "nope", {}, None)

        orig = fh.urllib.request.urlopen
        fh.urllib.request.urlopen = fake_urlopen
        try:
            return fh.probe_telegram_webhook("T_TOKEN", "https://b.vercel.app/api/webhook",
                                             require_guard=True)
        finally:
            fh.urllib.request.urlopen = orig

    def test_header_guarded_bot_with_no_query_passes(self):
        ok, detail = self._run("https://b.vercel.app/api/webhook", 403)
        self.assertTrue(ok, detail)

    def test_query_guarded_bot_still_passes(self):
        ok, detail = self._run("https://b.vercel.app/api/webhook?s=secret", 401)
        self.assertTrue(ok, detail)

    def test_open_endpoint_pages(self):
        ok, detail = self._run("https://b.vercel.app/api/webhook", 200)
        self.assertFalse(ok)
        self.assertIn("guard is GONE", detail)
        self.assertNotIn("secret", detail)

    def test_5xx_on_the_guard_post_is_an_infra_error_not_a_verdict(self):
        with self.assertRaises(RuntimeError):
            self._run("https://b.vercel.app/api/webhook", 503)


class RsyncLogReadTest(unittest.TestCase):
    """probe_rsync_log must never hang the whole fleet run on a blocked read.

    2026-09-13: the first launchd run after the T7 probe shipped sat 27h inside
    open() on /Volumes/T7Files/sync.log — macOS held the read behind a Removable
    Volumes permission prompt nobody was awake to click, so health.json was never
    pushed. A FIFO with no writer blocks open() the same way.
    """

    def _log(self, tmp):
        now = datetime.datetime.now()
        start = (now - datetime.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        done = (now - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        path = os.path.join(tmp, "sync.log")
        with open(path, "w") as f:
            f.write(f"=== {start} sync start ===\n"
                    "Number of files: 31,007 (reg: 26,975, dir: 4,030, link: 2)\n"
                    "Number of regular files transferred: 12\n"
                    f"=== {done} sync done (exit 0) ===\n")
        return path

    def test_healthy_log_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, detail = fh.probe_rsync_log(self._log(tmp), min_files=1000)
        self.assertTrue(ok, detail)

    def test_missing_log_reads_as_unmounted(self):
        ok, detail = fh.probe_rsync_log("/nonexistent/T7Files/sync.log")
        self.assertFalse(ok)
        self.assertIn("not mounted", detail)

    def test_a_blocked_read_fails_the_probe_instead_of_hanging_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "sync.log")
            os.mkfifo(fifo)
            t0 = time.time()
            ok, detail = fh.probe_rsync_log(fifo, read_timeout_s=1)
        self.assertFalse(ok)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("Removable Volumes", detail)


def _iso(minutes_ago):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class GhRunInProgressTest(unittest.TestCase):
    """2026-09-14: a manual 09:30 fleet check landed seconds after One Clock's
    09:30 dispatches and paged two healthy repos as 'likely HUNG'."""

    def _probe(self, runs):
        orig = fh.subprocess.run
        fh.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout=json.dumps(runs), stderr="")
        try:
            return fh.probe_gh_run("repo", "wf.yml", max_age_h=36)
        finally:
            fh.subprocess.run = orig

    def test_a_run_started_minutes_ago_is_not_called_hung(self):
        ok, detail = self._probe([
            {"status": "in_progress", "conclusion": "", "createdAt": _iso(1),
             "databaseId": 2, "event": "workflow_dispatch"},
            {"status": "completed", "conclusion": "success", "createdAt": _iso(600),
             "databaseId": 1, "event": "schedule"}])
        self.assertTrue(ok, detail)
        self.assertNotIn("HUNG", detail)

    def test_a_run_stuck_for_hours_is_still_hung(self):
        ok, detail = self._probe([
            {"status": "in_progress", "conclusion": "", "createdAt": _iso(180),
             "databaseId": 2, "event": "workflow_dispatch"},
            {"status": "completed", "conclusion": "success", "createdAt": _iso(900),
             "databaseId": 1, "event": "schedule"}])
        self.assertFalse(ok)
        self.assertIn("likely HUNG", detail)


class WeekdayDateTokenTest(unittest.TestCase):
    """hedgelab runs weekdays only; {date} (today|yesterday) paged it every
    Sunday and Monday morning on Friday's perfectly good plan."""

    def test_monday_reaches_back_to_friday(self):
        self.assertEqual(fh._weekday_dates(datetime.date(2026, 9, 14)),
                         ["2026-09-14", "2026-09-11"])

    def test_sunday_reaches_back_to_friday(self):
        self.assertEqual(fh._weekday_dates(datetime.date(2026, 9, 13)),
                         ["2026-09-13", "2026-09-11"])

    def test_tuesday_is_today_or_monday(self):
        self.assertEqual(fh._weekday_dates(datetime.date(2026, 9, 15)),
                         ["2026-09-15", "2026-09-14"])


class RetrySlotDigestModeTest(unittest.TestCase):
    """2026-09-15: already_ran_today() used to accept telegram=="sent", which a
    Silent-digest hand-off also set even though the card isn't delivered until
    its 06:50-07:30 autoFlush window — so the 6:30 retry slot skipped instead
    of re-checking, and a problem that self-healed between 5:00 and 6:30 (the
    mental-models 6 AM backstop is exactly this) reached Jalal's card still
    showing the stale 5:00 red."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        self._orig = fh.HEALTH_FILE
        fh.HEALTH_FILE = self.path
        # publish() runs git commit + push. With the real subprocess.run this
        # test committed and pushed whatever was staged in the repo (it did,
        # 2026-09-26: "Fleet health: 15:08"). Record the calls instead.
        self.git_calls = []
        self._orig_run = fh.subprocess.run
        fh.subprocess.run = lambda cmd, *a, **k: (self.git_calls.append(cmd),
                                                  types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1]

    def tearDown(self):
        fh.HEALTH_FILE = self._orig
        fh.subprocess.run = self._orig_run
        os.remove(self.path)

    def _write(self, checked, telegram_mode):
        with open(self.path, "w") as f:
            json.dump({"checked": checked, "telegram": "sent" if telegram_mode else "failed",
                      "telegram_mode": telegram_mode, "results": []}, f)

    def test_digest_handoff_does_not_skip_the_retry(self):
        today = datetime.date.today().strftime("%Y-%m-%d %H:%M")
        self._write(today, "digest")
        self.assertFalse(fh.already_ran_today(),
                         "a queued-not-yet-delivered digest hand-off must still retry")

    def test_direct_send_skips_the_retry(self):
        today = datetime.date.today().strftime("%Y-%m-%d %H:%M")
        self._write(today, "direct")
        self.assertTrue(fh.already_ran_today())

    def test_failed_send_still_retries(self):
        today = datetime.date.today().strftime("%Y-%m-%d %H:%M")
        self._write(today, "")
        self.assertFalse(fh.already_ran_today())

    def test_yesterdays_direct_send_does_not_count_for_today(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
        self._write(yesterday, "direct")
        self.assertFalse(fh.already_ran_today())

    def test_publish_keeps_the_sent_failed_contract_for_the_dead_mac_watchdog(self):
        """notion_health.py dies on telegram != "sent" — must not regress."""
        fh.publish([], "digest")
        self.assertEqual(json.load(open(self.path))["telegram"], "sent")
        fh.publish([], "direct")
        self.assertEqual(json.load(open(self.path))["telegram"], "sent")
        fh.publish([], "")
        self.assertEqual(json.load(open(self.path))["telegram"], "failed")

    def test_publish_drops_log_tails_from_the_public_file(self):
        """20 Oct 2026 audit: log tails of private repos landed in this PUBLIC repo."""
        r = {"name": "a", "ok": False,
             "detail": "last run failure (2h ago)\nrun: https://x/runs/1\nlog tail:\nbudget $1234"}
        fh.publish([r, {"name": "b", "ok": False, "detail": "marker missing — tail: secret line"}], "digest")
        got = [x["detail"] for x in json.load(open(self.path))["results"]]
        self.assertEqual(got, ["last run failure (2h ago)\nrun: https://x/runs/1",
                               "marker missing"])
        self.assertIn("budget $1234", r["detail"], "the in-memory digest copy keeps the tail")

    def test_publish_commits_only_health_json(self):
        """A bare `git commit` swept other staged files into the fleet commit."""
        fh.publish([], "digest")
        commit = next(c for c in self.git_calls if "commit" in c)
        self.assertEqual(commit[-2:], ["--", "health.json"])


class ParseStampTest(unittest.TestCase):
    """2026-09-26: a zone suffix was cut off, so UTC stamps read as Mac-local
    and ages came out 4-5 h too young ("-4h old")."""

    def test_utc_and_offset_stamps_become_local(self):
        want = datetime.datetime(2026, 9, 26, 19, 10, 16,
                                 tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)
        for raw in ("2026-09-26T19:10:16Z", "2026-09-26T19:10:16+00:00",
                    "2026-09-26T15:10:16-0400", "2026-09-26T15:10:16-04:00"):
            self.assertEqual(fh._parse_stamp(raw), want, raw)

    def test_zoneless_stamps_stay_local(self):
        self.assertEqual(fh._parse_stamp("2026-09-26 06:50"), datetime.datetime(2026, 9, 26, 6, 50))
        self.assertEqual(fh._parse_stamp("2026-09-26T00:36"), datetime.datetime(2026, 9, 26, 0, 36))
        self.assertEqual(fh._parse_stamp("2026-09-26"), datetime.datetime(2026, 9, 26))

    def test_fresh_utc_stamp_is_not_negative(self):
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        age = fh._age_hours(fh._parse_stamp(now).timestamp())
        self.assertGreaterEqual(age, -0.01)
        self.assertLess(age, 0.1)


class LogTailWeekdaySlotTest(unittest.TestCase):
    """2026-12-09: main-match-344 runs at 12:44 and 15:44 every weekday; only one slot reads. A missed 15:44
    left the 12:44 "not today's 3:44 slot" line last, and the row's 98 h max age kept it green for days."""
    ROW = next(r for r in fh.FLEET if r["name"].startswith("main-match-344"))
    OK = "ok 2026-12-09 15:44 · Composer yesterday only · engine read · ties today 0"
    STRAY = "2026-12-09T12:44 · not today's 3:44 slot (close 16:00): nothing written"

    def _probe(self, lines, now):
        p = os.path.join(tempfile.mkdtemp(), "mm344.log")
        Path(p).write_text("\n".join(lines) + "\n")
        et = datetime.timezone(datetime.timedelta(hours=-5))
        return fh.probe_log_tail(p, self.ROW["last_line"], self.ROW["max_age_h"], slot_et=self.ROW["slot_et"],
                                 now=datetime.datetime(*now, tzinfo=et))

    def test_missed_344_goes_red_after_its_grace(self):
        self.assertTrue(self._probe([self.STRAY], (2026, 12, 9, 13, 0))[0])        # 12:44 slot ran, 15:44 not due yet
        ok, detail = self._probe([self.STRAY], (2026, 12, 10, 5, 0))               # next morning: the 15:44 never ran
        self.assertFalse(ok)
        self.assertIn("15:44", detail)
        self.assertTrue(self._probe([self.STRAY], (2026, 12, 9, 15, 48))[0])       # due 5 min on, before the 3:50 trade, as the site says "old"
        self.assertFalse(self._probe([self.STRAY], (2026, 12, 9, 15, 49))[0])
        thu = ["ok 2026-12-23 15:44 · Composer yesterday only · engine read · ties today 0"]
        self.assertTrue(self._probe(thu, (2026, 12, 24, 12, 48))[0])               # half-day: 12:49, not after the close
        self.assertFalse(self._probe(thu, (2026, 12, 24, 12, 49))[0])
        self.assertFalse(self._probe(["ok 2026-12-08 15:44 · Composer yesterday only · engine read · ties today 0"], (2026, 12, 10, 5, 0))[0])

    def test_the_344_read_and_quiet_slots_stay_green(self):
        self.assertTrue(self._probe([self.STRAY, self.OK], (2026, 12, 10, 5, 0))[0])
        self.assertFalse(self._probe([self.OK], (2026, 12, 12, 10, 0))[0])          # Saturday: Friday's is due, Wednesday's is not enough
        self.assertTrue(self._probe([self.OK.replace("12-09", "12-11")], (2026, 12, 13, 10, 0))[0])   # Sunday: Friday's
        self.assertFalse(self._probe([self.OK], (2026, 12, 14, 16, 30))[0])         # Monday after 16:04: Wednesday's is too old
        half = ["ok 2026-12-24 12:44 · Composer live bar · engine read · ties today 0",
                "2026-12-24T15:44 · not today's 3:44 slot (close 13:00): nothing written"]
        self.assertTrue(self._probe(half, (2026, 12, 24, 16, 30))[0])
        self.assertTrue(self._probe(["2026-12-25T15:44 · market holiday (NYSE calendar): nothing written"], (2026, 12, 26, 5, 0))[0])

    def test_a_failed_half_day_read_stays_red_after_the_close(self):
        stray = "2026-12-24T15:44 · not today's 3:44 slot (close 13:00): nothing written"
        self.assertFalse(self._probe(["failed: no live price: nothing written", stray, stray], (2026, 12, 24, 16, 30))[0])
        self.assertFalse(self._probe(["ok 2026-12-23 15:44 · Composer yesterday only · engine read · ties today 0", stray], (2026, 12, 24, 16, 30))[0])   # it never ran
        self.assertTrue(self._probe([self.OK.replace("12-09", "12-08"), self.STRAY], (2026, 12, 9, 14, 0))[0])   # a normal day's 12:44 line stays

    def test_the_second_try_already_read_line_stays_green(self):
        # 24 Dec: 15:47 (12:47 on a half-day) runs again and stops at once after a good first read.
        done = "ok 2026-12-09 already read"
        self.assertTrue(self._probe([self.OK, done], (2026, 12, 9, 16, 30))[0])
        self.assertTrue(self._probe([self.OK, done], (2026, 12, 10, 12, 30))[0])
        self.assertFalse(self._probe([self.OK, done], (2026, 12, 10, 16, 30))[0])   # the next day's 15:44 never ran
        self.assertTrue(self._probe(["ok 2026-12-24 already read"], (2026, 12, 24, 13, 30))[0])
        self.assertFalse(self._probe(["failed: over 150 s: nothing written"], (2026, 12, 9, 16, 30))[0])


class AlgosLiveSlotsTest(unittest.TestCase):
    """2026-12-24: only the 15:40 slot was graded, so a job dead since 11:15 read green until 16:00."""
    ROW = next(r for r in fh.FLEET if r["name"].startswith("algos-live"))

    def setUp(self):
        self._orig = fh._nyse_close
        fh._nyse_close = lambda d: {"2026-12-24": "13:00", "2026-12-25": None}.get(d, "16:00")

    def tearDown(self):
        fh._nyse_close = self._orig

    def _green(self, last, now):
        p = os.path.join(tempfile.mkdtemp(), "live.log")
        Path(p).write_text(last + "\n")
        et = datetime.timezone(datetime.timedelta(hours=-5))
        return fh.probe_log_tail(p, self.ROW["last_line"], self.ROW["max_age_h"], slot_et=self.ROW["slot_et"],
                                 now=datetime.datetime(*now, tzinfo=et))[0]

    @staticmethod
    def _ok(stamp):
        return f"ok {stamp} · Main stocks 75 cash 25 · closest 1pt · Opposite 3 cash 100 · closest 2pt"

    def test_the_slots_are_the_jobs_own(self):
        self.assertEqual(self.ROW["slot_et"][0], ["09:45", "10:15", "10:45", "11:15", "11:45", "12:15", "12:45", "13:15",
                                                  "13:45", "14:15", "14:45", "15:15", "15:40"])

    def test_a_job_that_stopped_mid_session_goes_red(self):
        self.assertFalse(self._green(self._ok("2026-12-23 11:15"), (2026, 12, 23, 14, 30)))
        self.assertTrue(self._green(self._ok("2026-12-23 13:45"), (2026, 12, 23, 14, 30)))     # 14:15 still in its grace
        self.assertFalse(self._green(self._ok("2026-12-23 13:45"), (2026, 12, 23, 14, 35)))
        self.assertTrue(self._green(self._ok("2026-12-22 15:40"), (2026, 12, 23, 10, 0)))      # before the first slot is due
        self.assertFalse(self._green(self._ok("2026-12-22 15:40"), (2026, 12, 23, 10, 5)))

    def test_the_last_read_is_due_before_the_trade(self):
        # the site calls the last read old 5 min after its slot (algos LAST_SLOT_GRACE_MIN); the other slots keep 20 here
        self.assertTrue(self._green(self._ok("2026-12-23 15:15"), (2026, 12, 23, 15, 44)))
        self.assertFalse(self._green(self._ok("2026-12-23 15:15"), (2026, 12, 23, 15, 45)))
        self.assertTrue(self._green(self._ok("2026-12-24 12:15"), (2026, 12, 24, 12, 49)))     # half-day: the 12:45 read, trade 12:50
        self.assertFalse(self._green(self._ok("2026-12-24 12:15"), (2026, 12, 24, 12, 50)))
        self.assertTrue(self._green(self._ok("2026-12-23 12:15"), (2026, 12, 23, 13, 4)))      # 12:45 is no last slot on a full day

    def test_half_day_and_holiday_are_green(self):
        self.assertTrue(self._green(self._ok("2026-12-24 12:45"), (2026, 12, 24, 16, 30)))     # no slot after a 1 PM close
        self.assertFalse(self._green(self._ok("2026-12-24 12:15"), (2026, 12, 24, 16, 30)))    # the 12:45 one still counts
        self.assertTrue(self._green(self._ok("2026-12-24 12:45"), (2026, 12, 25, 16, 30)))     # Christmas: Thursday's read stands
        self.assertTrue(self._green("2026-12-24T14:15 · outside the session (close 13:00): nothing written", (2026, 12, 24, 14, 40)))
        self.assertTrue(self._green("2026-12-25T11:45 · market holiday (NYSE calendar): nothing written", (2026, 12, 25, 12, 10)))
        self.assertTrue(self._green(self._ok("2026-12-24 12:45"), (2026, 12, 28, 9, 0)))       # Monday before the open

    def test_a_failed_half_day_read_stays_red_after_the_close(self):
        after = "".join(f"\n2026-12-24T{t} · outside the session (close 13:00): nothing written" for t in ("13:15", "13:45"))
        self.assertFalse(self._green("failed: published, but an algo has no engine read: main no live price" + after, (2026, 12, 24, 14, 0)))
        self.assertFalse(self._green(self._ok("2026-12-24 12:15") + after, (2026, 12, 24, 14, 0)))   # the 12:45 slot never ran
        self.assertTrue(self._green(self._ok("2026-12-24 12:45") + after, (2026, 12, 24, 14, 0)))

    def test_the_calendar_is_main_matchs_own(self):
        if not os.path.exists(os.path.expanduser("~/.local/bin/main-match.py")):
            self.skipTest("main-match not on this machine")
        self.assertEqual([self._orig(d) for d in ("2026-12-23", "2026-12-24", "2026-12-25")], ["16:00", "13:00", None])


class AlgosWatchAndAskTest(unittest.TestCase):
    """2026-12-24: the Compare page's feed job and the Ask relay had no row, so either could stop unseen."""

    def setUp(self):
        self._orig = fh._nyse_close, fh.subprocess.run
        fh._nyse_close = lambda d: {"2026-12-24": "13:00", "2026-12-25": None}.get(d, "16:00")

    def tearDown(self):
        fh._nyse_close, fh.subprocess.run = self._orig

    @staticmethod
    def _row(name):
        return next(r for r in fh.FLEET if r["name"].startswith(name))

    def _probe(self, text, now, age_min=60):
        p = os.path.join(tempfile.mkdtemp(), "watch.log")
        Path(p).write_text(text + "\n")
        os.utime(p, (time.time() - age_min * 60,) * 2)
        et = datetime.timezone(datetime.timedelta(hours=-5))
        return fh.probe_log_tail(**dict(self._row("algos-watch ("), path=p, now=datetime.datetime(*now, tzinfo=et)))

    def _green(self, day, now):
        return self._probe(f"ok {day} · 140 of 140 read · 0 skipped", now)[0]

    def test_a_missed_morning_goes_red(self):
        self.assertTrue(self._green("2026-12-22", (2026, 12, 24, 8, 34)))      # Wednesday's close is due 08:35 Thursday
        self.assertFalse(self._green("2026-12-22", (2026, 12, 24, 8, 35)))
        self.assertTrue(self._green("2026-12-23", (2026, 12, 24, 23, 0)))

    def test_half_day_christmas_and_weekend(self):
        self.assertFalse(self._green("2026-12-23", (2026, 12, 25, 9, 0)))      # the half day's close still counts
        for now in ((2026, 12, 25, 9, 0), (2026, 12, 26, 9, 0), (2026, 12, 27, 9, 0), (2026, 12, 28, 9, 0), (2026, 12, 29, 6, 30)):
            self.assertTrue(self._green("2026-12-24", now), now)               # no close on the 25th, 26th or 27th
        self.assertFalse(self._green("2026-12-24", (2026, 12, 29, 9, 0)))      # Monday's is due

    def test_a_long_weekend_fits_the_max_age(self):
        ok = "ok 2026-12-24 · 140 of 140 read · 0 skipped"
        self.assertTrue(self._probe(ok, (2026, 12, 29, 7, 15), age_min=73 * 60)[0])
        self.assertFalse(self._probe(ok, (2026, 12, 29, 7, 15), age_min=75 * 60)[0])

    def test_a_run_under_way_is_green_and_a_failed_one_is_red(self):
        ok = "ok 2026-12-22 · 140 of 140 read · 0 skipped"
        half = "\n".join(f"{n} of 140 · {n + 1} read · 0 skipped" for n in range(0, 121, 20))
        self.assertTrue(self._probe(f"{ok}\n{half}", (2026, 12, 24, 7, 14), age_min=1)[0])
        self.assertFalse(self._probe(f"{ok}\n{half}", (2026, 12, 24, 9, 0))[0])                 # it died half way
        self.assertFalse(self._probe(f"{ok}\nRuntimeError: Main or Opposite 3 was not read", (2026, 12, 24, 8, 0))[0])

    def test_under_half_read_is_red(self):
        for n, green in ((0, False), (1, False), (69, False), (70, True), (133, True)):
            self.assertEqual(self._probe(f"ok 2026-12-23 · {n} of 140 read · {140 - n} skipped", (2026, 12, 24, 9, 0))[0], green, n)

    def test_a_composer_error_names_no_tree_in_the_public_file(self):
        err = "requests.exceptions.HTTPError: 403 Client Error: Forbidden for url: https://api.example.trade/api/v1/symphonies/SECRETID/score"
        ok, detail = self._probe(err, (2026, 12, 24, 9, 0))
        self.assertFalse(ok)
        self.assertNotIn("SECRET", fh._public_detail(detail))

    def test_a_dead_ask_relay_goes_red(self):
        r = self._row("algos-ask (")
        for pid, green in (("412", True), ("-", False)):
            fh.subprocess.run = lambda *a, **k: fh.subprocess.CompletedProcess(a, 0, f"{pid}\t-15\tcom.jalal.algos-ask\n", "")
            self.assertEqual(fh.PROBE_FNS[r["probe"]](**dict(r, error_log=None))[0], green)

    def test_an_ask_relay_that_only_errors_goes_red(self):
        r = dict(self._row("algos-ask ("), error_log=os.path.join(tempfile.mkdtemp(), "ask.log"))
        fh.subprocess.run = lambda *a, **k: fh.subprocess.CompletedProcess(a, 0, "412\t0\tcom.jalal.algos-ask\n", "")
        at = lambda m, what: time.strftime("%m-%d %H:%M:%S", time.localtime(time.time() - m * 60)) + f" {what}\n"
        err = "error URLError <urlopen error [Errno 8] nodename nor servname provided, or not known>"
        for ages, what, green in ((range(14, -1, -1), err, False), (range(3, -1, -1), err, True),            # an outage, a blip
                                  (range(60, 20, -1), err, True), (range(14, -1, -1), "question ab working", True)):   # healed, busy
            Path(r["error_log"]).write_text("".join(at(m, what) for m in ages))
            ok, detail = fh.PROBE_FNS[r["probe"]](**r)
            self.assertEqual(ok, green, (ages, what))
            self.assertNotIn("urlopen", detail)


    def test_a_chess_relay_that_only_errors_goes_red_old_undated_lines_do_not(self):
        # fleet-health-4 / local-bin-jobs-1 (27 Dec 2026): coach-relay logged ~360 errors on 26 Dec with no row.
        # Its log moves from 'HH:MM:SS' to 'MM-DD HH:MM:SS'; the undated lines already in the log must not count.
        r = dict(self._row("coach-relay ("), error_log=os.path.join(tempfile.mkdtemp(), "relay.log"))
        self.assertEqual(r["label"], "com.jalal.coach-relay")
        fh.subprocess.run = lambda *a, **k: fh.subprocess.CompletedProcess(a, 0, "51204\t-15\tcom.jalal.coach-relay\n", "")
        old = lambda m: time.strftime("%H:%M:%S", time.localtime(time.time() - m * 60)) + " error HTTP Error 500: Internal Server Error\n"
        new = lambda m: time.strftime("%m-%d %H:%M:%S", time.localtime(time.time() - m * 60)) + " error HTTP Error 500: Internal Server Error\n"
        for body, green in (("".join(old(m) for m in range(14, -1, -1)), True),                                   # undated: ignored
                            ("".join(old(m) for m in range(30, 15, -1)) + "".join(new(m) for m in range(14, -1, -1)), False),
                            ("".join(new(m) for m in range(3, -1, -1)), True)):                                   # a blip
            Path(r["error_log"]).write_text(body)
            self.assertEqual(fh.PROBE_FNS[r["probe"]](**r)[0], green, body[:40])
        fh.subprocess.run = lambda *a, **k: fh.subprocess.CompletedProcess(a, 0, "-\t-15\tcom.jalal.coach-relay\n", "")
        self.assertFalse(fh.PROBE_FNS[r["probe"]](**r)[0])

class MainMatchCauseTest(unittest.TestCase):
    """2026-12-24: a miss of Composer's last close with no tie to blame is a fault; the other causes are the answer."""

    def test_only_unexplained_is_red(self):
        import re
        rx = next(r for r in fh.FLEET if r["name"].startswith("main-match (weekday"))["last_line"]
        line = "ok 2026-12-22 · raw 117/120 · memory 119/120 · "
        for tail, green in (("same today", True), ("different today (tie)", True), ("different today (knock-on)", True),
                            ("different today (new-tie)", True), ("different today (unexplained)", False)):
            self.assertEqual(bool(re.search(rx, line + tail)), green, tail)


@unittest.skipUnless(os.path.isdir(os.path.expanduser("~/Library/LaunchAgents")), "Mac only")
class LogTailRowHasLogTest(unittest.TestCase):
    """2026-12-09: main-match-344 got its log_tail row at 15:03, its first slot was
    15:44, so Watch paged `log missing` in between. A new log_tail job is kickstarted
    once at install, so its log exists before the row ships."""

    def test_every_log_tail_row_has_its_log(self):
        missing = [r["name"] for r in fh.FLEET if r.get("probe") == "log_tail"
                   and "{" not in r["path"] and not os.path.exists(os.path.expanduser(r["path"]))]
        self.assertEqual(missing, [], "log never written: run `launchctl kickstart gui/501/<label>` once at install")


class RetiredLaunchdRowTest(unittest.TestCase):
    """2026-09-17: a launchd job is retired by `launchctl unload` + renaming
    its plist to `<label>.plist.retired`, never by deleting it. The roster
    still carried a row for com.jalal.supervisor two days after it was
    retired that way, and the digest paged "1 of 64 FAILING — job not
    loaded" for a job Jalal had shut down on purpose. The probes must tell
    retired apart from actually-broken."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_dirs = fh.LAUNCHD_PLIST_DIRS
        fh.LAUNCHD_PLIST_DIRS = [Path(self.tmp.name)]
        self._orig_run = fh.subprocess.run

    def tearDown(self):
        fh.LAUNCHD_PLIST_DIRS = self._orig_dirs
        fh.subprocess.run = self._orig_run
        self.tmp.cleanup()

    def _mock_launchctl(self, stdout_lines):
        fh.subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="\n".join(stdout_lines), stderr="")

    def _touch(self, name):
        open(os.path.join(self.tmp.name, name), "w").close()

    # -- probe_launchd_running --------------------------------------------

    def test_label_present_with_pid_is_unchanged(self):
        self._mock_launchctl(["1234\t0\tcom.jalal.keepawake"])
        ok, detail = fh.probe_launchd_running("com.jalal.keepawake")
        self.assertTrue(ok)
        self.assertEqual(detail, "alive, pid 1234")

    def test_absent_label_with_retired_plist_is_ok_and_labelled_retired(self):
        self._mock_launchctl(["-\t0\tcom.jalal.other"])
        self._touch("com.jalal.supervisor.plist.retired")
        ok, detail = fh.probe_launchd_running("com.jalal.supervisor")
        self.assertTrue(ok, detail)
        self.assertTrue(detail.startswith("RETIRED"), detail)

    def test_absent_label_with_live_plist_says_not_loaded(self):
        self._mock_launchctl(["-\t0\tcom.jalal.other"])
        self._touch("com.jalal.stuck.plist")
        ok, detail = fh.probe_launchd_running("com.jalal.stuck")
        self.assertFalse(ok)
        self.assertIn("launchctl load", detail)

    def test_absent_label_with_no_plist_at_all_says_deleted(self):
        self._mock_launchctl(["-\t0\tcom.jalal.other"])
        ok, detail = fh.probe_launchd_running("com.jalal.ghost")
        self.assertFalse(ok)
        self.assertIn("job deleted", detail)

    # -- probe_launchd_exit (same not-loaded branch) -----------------------

    def test_launchd_exit_absent_label_with_retired_plist_is_ok(self):
        self._mock_launchctl(["-\t0\tcom.jalal.other"])
        self._touch("com.jalal.supervisor.plist.retired")
        ok, detail = fh.probe_launchd_exit("com.jalal.supervisor")
        self.assertTrue(ok, detail)
        self.assertTrue(detail.startswith("RETIRED"), detail)


class RetiredRowDigestTest(unittest.TestCase):
    """format_digest must surface a retired row honestly instead of either
    hiding it or paging it as a failure."""

    def _retired(self, name):
        return {"name": name, "repo": None, "probe": "launchd_running", "ok": True,
                "detail": "RETIRED — plist is com.jalal.supervisor.plist.retired; "
                          "delete this row from fleet_health.py",
                "cfg": "probe=launchd_running · label=com.jalal.supervisor"}

    def _failing(self, name):
        return {"name": name, "repo": "some-repo", "probe": "web_200", "ok": False,
                "detail": "HTTP 500", "cfg": "probe=web_200 · repo=some-repo"}

    def test_failure_still_fails_and_retired_is_grouped_separately(self):
        results = [self._failing("broken-thing"), self._retired("supervisor"),
                   healthy("c")]
        digest = fh.format_digest(results)
        self.assertIn("❌ broken-thing", digest)
        self.assertIn("🗂 retired (1): supervisor", digest)
        self.assertIn("delete this row", digest)
        # totals exclude the retired row: 2 counted (broken-thing, c), 1 bad
        self.assertIn("1 of 2 FAILING", digest)
        self.assertNotIn("supervisor", digest.split("🗂 retired")[0])

    def test_retired_only_day_is_not_reported_as_all_healthy(self):
        results = [self._retired("supervisor"), healthy("c")]
        digest = fh.format_digest(results)
        self.assertIn("0 of 1 FAILING", digest)
        self.assertIn("1 retired", digest)
        self.assertNotIn("🚨", digest)

    def test_all_healthy_with_no_retired_rows_is_unchanged(self):
        results = [healthy("a"), healthy("b")]
        digest = fh.format_digest(results)
        self.assertEqual(digest, f"✅ Fleet check {datetime.date.today().isoformat()} — all 2 systems healthy")

    def _annotate_from_prior_failure(self, new_result):
        fd, path = tempfile.mkstemp()
        os.close(fd)
        orig = fh.HEALTH_FILE
        fh.HEALTH_FILE = path
        try:
            json.dump({"checked": "2026-09-15 05:00",
                       "results": [{"name": "supervisor", "ok": False,
                                    "detail": "job not loaded"}]},
                      open(path, "w"))
            return fh.annotate_history([new_result])
        finally:
            fh.HEALTH_FILE = orig
            os.remove(path)

    def test_recovered_detection_does_not_count_a_retired_row(self):
        recovered = self._annotate_from_prior_failure(self._retired("supervisor"))
        self.assertEqual(recovered, [])

    def test_recovered_detection_still_fires_for_a_genuine_fix(self):
        """Contrast case: a real fix (ok=True, ordinary detail) for the same
        prior failure must still show up as recovered — proves the retired
        exclusion isn't just swallowing every case."""
        genuine_fix = {"name": "supervisor", "repo": None, "probe": "launchd_running",
                       "ok": True, "detail": "alive, pid 999", "cfg": "probe=launchd_running"}
        recovered = self._annotate_from_prior_failure(genuine_fix)
        self.assertIn("supervisor", recovered)


# ── red team 2026-09-27 ─────────────────────────────────────────────────────

def _fake_aws(events):
    """subprocess.run stand-in returning CloudWatch [timestamp, message] rows."""
    out = "\n".join(f"{ms}\t{msg}" for ms, msg in events)
    return lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=out, stderr="")


class RedTeam0927(unittest.TestCase):

    def setUp(self):
        self._run = fh.subprocess.run

    def tearDown(self):
        fh.subprocess.run = self._run

    def test_orphaned_lock_from_a_killed_run_does_not_block_the_retry(self):
        with tempfile.TemporaryDirectory() as d:
            lock = os.path.join(d, "lock")
            orig = fh.LOCK_FILE
            fh.LOCK_FILE = lock
            try:
                with open(lock, "w") as f:
                    f.write("999999")               # no such pid: the writer was SIGKILLed
                self.assertFalse(fh._lock_is_fresh())
                with open(lock, "w") as f:
                    f.write(str(os.getpid()))       # live writer: back off
                self.assertTrue(fh._lock_is_fresh())
            finally:
                fh.LOCK_FILE = orig

    def test_lint_rejects_a_marker_that_cannot_miss(self):
        for pat in ("", ".*", "a?", r"\w+", ["ok", ""]):
            row = {"name": "x", "probe": "gh_run", "log_grep": pat}
            self.assertEqual(fh.lint_roster([row]), [row], pat)
        self.assertEqual(fh.lint_roster([{"name": "y", "probe": "gh_run",
                                          "log_grep": r"Scraped \d+ deals {date}"}]), [])

    def test_real_roster_passes_the_lint(self):
        # 2026-11-23: a new file_mtime row with no weak_ok made every health run refuse to start (30 h frozen).
        # Catch it here, at commit time, not in the 05:00 run.
        self.assertEqual([i["name"] for i in fh.lint_roster()], [])

    def test_log_marker_today_ignores_yesterdays_success(self):
        today = datetime.date.today()
        yday = today - datetime.timedelta(days=1)
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f:
            f.write(f"TRACKERS_OK 5/5 date={yday}\nTRACKERS_FAIL 2/5 date={today}\n")
        try:
            ok, _ = fh.probe_log_marker(f.name, r"TRACKERS_OK 5/5 date={today}")
            self.assertFalse(ok)
            ok, _ = fh.probe_log_marker(f.name, r"TRACKERS_OK 5/5 date={date}")
            self.assertTrue(ok)                     # the old, looser token
        finally:
            os.unlink(f.name)

    def test_last_expected_tick_wraps_midnight_utc(self):
        U = datetime.timezone.utc
        w = ("14:00", "03:55")
        at = lambda h, m: datetime.datetime(2026, 9, 27, h, m, tzinfo=U)
        self.assertEqual(fh._last_expected_tick(w, at(9, 0)), at(3, 55))    # 05:00 ET check
        self.assertEqual(fh._last_expected_tick(w, at(14, 5)), at(3, 55))   # window just opened
        self.assertEqual(fh._last_expected_tick(w, at(19, 7)), at(19, 7))   # inside
        self.assertEqual(fh._last_expected_tick(w, at(1, 0)), at(1, 0))     # inside, after midnight

    def _cw(self, events, **kw):
        fh.subprocess.run = _fake_aws(events)
        return fh.probe_cloudwatch_marker("/g", r"\[app-nag\] (?:checked|sent-\d+)\s*$",
                                          today_only=False, max_age_h=14,
                                          fail_grep=r"\[app-nag\] kv-error|\[ERROR\]", **kw)

    def test_cloudwatch_newest_failure_beats_older_success(self):
        now = int(time.time() * 1000)
        ok, detail = self._cw([(now - 3600_000, "[app-nag] checked"),
                               (now - 1200_000, "[ERROR] Runtime.ExitError"),
                               (now - 600_000, "[app-nag] kv-error")])
        self.assertFalse(ok, detail)
        # Round 8: ONE failure after the last good (the night's final tick timing
        # out, nothing later to heal it) is noted, not red.
        ok, detail = self._cw([(now - 3600_000, "[app-nag] checked"),
                               (now - 600_000, "[app-nag] kv-error")])
        self.assertTrue(ok, detail)
        self.assertIn("1 failure since", detail)
        ok, _ = self._cw([(now - 3600_000, "[app-nag] kv-error"),
                          (now - 600_000, "[app-nag] sent-1")])
        self.assertTrue(ok)

    def test_cloudwatch_schedule_that_stopped_early_is_red(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        owed = fh._last_expected_tick(("14:00", "03:55"), now)
        stopped = int((owed - datetime.timedelta(hours=3)).timestamp() * 1000)
        ok, detail = self._cw([(stopped, "[app-nag] checked")], active_window=("14:00", "03:55"))
        self.assertFalse(ok, detail)
        fresh = int((owed - datetime.timedelta(minutes=5)).timestamp() * 1000)
        ok, detail = self._cw([(fresh, "[app-nag] checked")], active_window=("14:00", "03:55"))
        self.assertTrue(ok, detail)

    def test_report_delivered_grades_the_newest_line(self):
        now = int(time.time() * 1000)
        today = datetime.date.today().isoformat()
        fh.subprocess.run = _fake_aws([
            (now - 60_000, "REPORT_DELIVERED ok=false"),
            (now - 30_000, f"REPORT_DELIVERED ok=true sections=2 errors=0 Report sent at {today} 04:16:00")])
        ok, detail = fh.probe_cloudwatch_marker("/g", [r"REPORT_DELIVERED ok=true",
                                                       r"Report sent at {today} \d\d:\d\d:\d\d"])
        self.assertTrue(ok, detail)

    def test_log_tail_grace_rejects_a_stale_success(self):
        # one success, then 2.5 h of short failing cycles (each a single line)
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f:
            f.write("2026-09-27T08:00:00.000Z wrote coach: ok\n" + "".join(
                f"2026-09-27T{8 + (m + 1) * 15 // 60:02d}:{(m + 1) * 15 % 60:02d}:00.000Z ERROR boom\n"
                for m in range(10)))
        try:
            ok, detail = fh.probe_log_tail(f.name, r"wrote coach", max_age_h=1, grace_min=16)
            self.assertFalse(ok, detail)
        finally:
            os.unlink(f.name)

    def test_roster_has_rows_for_the_audit_gaps(self):
        names = " | ".join(i["name"] for i in fh.FLEET)
        for must in ("ynab-nag Lambda", "dhaka-yearly", "AM Reads", "llm-balance-check"):
            self.assertIn(must, names)


class RedTeam0927Part2(unittest.TestCase):

    def setUp(self):
        self._send, self._main, self._run = fh._telegram_send, fh.main, fh.subprocess.run
        self.sent = []
        fh._telegram_send = lambda text, silent=False: (self.sent.append((text, silent)), "direct")[1]

    def tearDown(self):
        fh._telegram_send, fh.main, fh.subprocess.run = self._send, self._main, self._run

    # crash alerts
    def test_lint_refusal_alerts_and_exits_3(self):
        fh.main = lambda argv: (_ for _ in ()).throw(SystemExit(2))
        self.assertEqual(fh.cli([]), 3)
        self.assertIn("REFUSED TO RUN", self.sent[0][0])
        self.assertFalse(self.sent[0][1])                     # loud

    def test_crash_alerts_and_exits_3(self):
        fh.main = lambda argv: 1 / 0
        self.assertEqual(fh.cli([]), 3)
        self.assertIn("CRASHED", self.sent[0][0])

    def test_clean_run_and_skip_exit_are_silent(self):
        fh.main = lambda argv: None
        self.assertEqual(fh.cli([]), 0)
        fh.main = lambda argv: (_ for _ in ()).throw(SystemExit(0))
        self.assertEqual(fh.cli([]), 0)
        self.assertEqual(self.sent, [])

    # loud reds
    def _res(self, *bad):
        return [{"name": "ok-row", "ok": True}] + [{"name": n, "ok": False} for n in bad]

    def test_no_buzz_at_5am(self):
        rec = fh.loud_alert(self._res("x"), now=datetime.datetime(2026, 9, 28, 5, 1), prev={})
        self.assertEqual(self.sent, [])
        self.assertEqual(rec, {})

    def test_buzz_once_at_630_then_quiet_for_same_names(self):
        now = datetime.datetime(2026, 9, 28, 6, 31)
        rec = fh.loud_alert(self._res("x (daily)"), now=now, prev={})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("1 of 2 red", self.sent[0][0])
        self.assertEqual(rec, {"date": "2026-09-28", "names": ["x (daily)"]})
        rec2 = fh.loud_alert(self._res("x (daily)"), now=now.replace(hour=15), prev=rec)
        self.assertEqual(len(self.sent), 1)                  # same name, same day: quiet
        self.assertEqual(rec2, rec)
        fh.loud_alert(self._res("x (daily)", "y"), now=now.replace(hour=16), prev=rec)
        self.assertEqual(len(self.sent), 2)                  # a NEW failure buzzes

    def test_undelivered_buzz_is_recorded_for_the_cloud_watchdog(self):
        # 10 Oct 2026: a failed send used to leave no trace in health.json.
        fh._telegram_send = lambda text, silent=False: (self.sent.append((text, silent)), False)[1]
        rec = fh.loud_alert(self._res("x (daily)"), now=datetime.datetime(2026, 9, 28, 6, 31), prev={})
        self.assertEqual(rec, {"date": "2026-09-28", "names": [], "undelivered": ["x (daily)"]})
        import notion_health as nh
        died, orig = [], nh.die
        nh.die = lambda msg: died.append(msg)
        try:
            nh.check_loud_delivered({"loud": rec}, "2026-09-28 06:31")
            nh.check_loud_delivered({"loud": rec}, "2026-09-29 06:31")      # stale record: quiet
            nh.check_loud_delivered({"loud": {"date": "2026-09-28", "names": ["x"]}}, "2026-09-28 06:31")
        finally:
            nh.die = orig
        self.assertEqual(len(died), 1)
        self.assertIn("x (daily)", died[0])

    def test_rows_watch_is_on_do_not_buzz_twice(self):
        # 23 Oct 2026: one message per problem — Watch red = Watch messages it; stale/off Watch = buzz as before.
        with tempfile.TemporaryDirectory() as d:
            orig = fh.WATCH_STATE_FILE
            fh.WATCH_STATE_FILE = os.path.join(d, "state.json")
            json.dump({"x": {"status": "red"}, "y": {"status": "green"}, "_w": {"last_tick": 1}},
                      open(fh.WATCH_STATE_FILE, "w"))
            try:
                self.assertEqual(fh.watch_handling(), {"x"})
                now = datetime.datetime(2026, 9, 28, 6, 31)
                rec = fh.loud_alert(self._res("x"), now=now, prev={})
                self.assertEqual((self.sent, rec), ([], {}))
                fh.loud_alert(self._res("x", "y"), now=now, prev={})       # Watch says y is green: it buzzes
                self.assertEqual(self.sent[0][0].splitlines()[1], "y")
                open(os.path.join(d, "off"), "w").close()                    # kill switch: everything buzzes
                self.assertEqual(fh.watch_handling(), set())
                os.remove(os.path.join(d, "off"))
                os.utime(fh.WATCH_STATE_FILE, (1, 1))                         # Watch stopped ticking
                self.assertEqual(fh.watch_handling(), set())
            finally:
                fh.WATCH_STATE_FILE = orig

    def test_reds_are_not_handed_to_fleet_diagnose(self):
        # 23 Oct 2026: Watch is the only fixer; the handoff stays in the code behind DIAG_HANDOFF.
        self.assertFalse(fh.DIAG_HANDOFF)

    def test_all_green_never_buzzes(self):
        fh.loud_alert(self._res(), now=datetime.datetime(2026, 9, 28, 6, 31), prev={})
        self.assertEqual(self.sent, [])

    def test_retry_slot_not_skipped_while_reds_are_unbuzzed(self):
        with tempfile.TemporaryDirectory() as d:
            orig = fh.HEALTH_FILE
            fh.HEALTH_FILE = os.path.join(d, "h.json")
            try:
                today = datetime.date.today().isoformat()
                base = {"checked": f"{today} 05:01", "telegram_mode": "direct"}
                json.dump({**base, "results": [{"name": "x", "ok": False}]}, open(fh.HEALTH_FILE, "w"))
                self.assertFalse(fh.already_ran_today())
                json.dump({**base, "results": [{"name": "x", "ok": True}]}, open(fh.HEALTH_FILE, "w"))
                self.assertTrue(fh.already_ran_today())
            finally:
                fh.HEALTH_FILE = orig

    # scrape floors
    def test_fresh_stamp_on_a_short_scrape_is_red(self):
        import http.server, threading
        body = json.dumps({"updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                           "flights": [], "sg_tickets": [1] * 40}).encode()
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(body)
            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/"
            ok, detail = fh.probe_web_fresh(url, "updated", 36, min_rows={"flights": 100, "sg_tickets": 20})
            self.assertFalse(ok)
            self.assertIn("flights=0 (min 100)", detail)
            ok, _ = fh.probe_web_fresh(url, "updated", 36, min_rows={"sg_tickets": 20})
            self.assertTrue(ok)
        finally:
            srv.shutdown()

    # flap guard
    def test_flapping_job_is_not_rescued(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        mk = lambda h, c, i: {"status": "completed", "conclusion": c, "databaseId": i, "event": "schedule",
                              "createdAt": (now - datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        runs = [mk(1, "failure", 1), mk(4, "success", 2), mk(7, "failure", 3)]
        fh.subprocess.run = lambda cmd, *a, **k: types.SimpleNamespace(
            returncode=0, stdout=json.dumps(runs) if "list" in cmd else "", stderr="")
        ok, detail = fh.probe_gh_run("r", "w.yml", 8, rescue_max_failures=1)
        self.assertFalse(ok)
        self.assertIn("flapping", detail)
        ok, _ = fh.probe_gh_run("r", "w.yml", 8)            # old behaviour, no guard
        self.assertTrue(ok)


class QueueDiagnosis(unittest.TestCase):
    """10 Oct 2026: rows that just buzzed go to ~/.local/bin/fleet-diagnose."""

    NOW = datetime.datetime(2026, 10, 11, 6, 31)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (fh.DIAG_QUEUE, fh.subprocess.run, fh.FLEET)
        fh.DIAG_QUEUE = self.tmp
        self.calls = []
        fh.subprocess.run = lambda *a, **k: self.calls.append(a[0])
        fh.FLEET = [{"name": "push me", "human_fix": True}]

    def tearDown(self):
        fh.DIAG_QUEUE, fh.subprocess.run, fh.FLEET = self.saved

    def queued(self):
        files = sorted(os.listdir(self.tmp))
        return [json.loads(Path(self.tmp, f).read_text()) for f in files]

    def test_new_real_red_is_queued_and_job_kicked(self):
        results = [{"name": "a", "ok": False, "detail": "no run in 2d", "failing_since": "2026-10-10"},
                   {"name": "b", "ok": True}]
        loud = {"date": "2026-10-11", "names": ["a"]}
        self.assertEqual(fh.queue_diagnosis(results, {}, loud, now=self.NOW), ["a"])
        job = self.queued()[0]
        self.assertEqual(job["day"], "2026-10-11")
        self.assertEqual(job["when"], "06:31")
        self.assertEqual([r["name"] for r in job["rows"]], ["a"])
        self.assertIn("kickstart", self.calls[0])

    def test_already_buzzed_probe_error_and_human_fix_are_skipped(self):
        results = [{"name": "old", "ok": False, "detail": "x"},
                   {"name": "blind", "ok": False, "detail": "probe error: timeout"},
                   {"name": "push me", "ok": False, "detail": "3 unpushed"}]
        prev = {"date": "2026-10-11", "names": ["old"]}
        loud = {"date": "2026-10-11", "names": ["old", "blind", "push me"]}
        self.assertEqual(fh.queue_diagnosis(results, prev, loud, now=self.NOW), [])
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.calls, [])

    def test_undelivered_buzz_still_gets_a_diagnosis(self):
        results = [{"name": "a", "ok": False, "detail": "x"}]
        loud = {"date": "2026-10-11", "names": [], "undelivered": ["a"]}
        self.assertEqual(fh.queue_diagnosis(results, {}, loud, now=self.NOW), ["a"])
        self.assertTrue(self.queued()[0]["buzz_failed"])     # cards make a sound instead

    def test_delivered_buzz_keeps_cards_silent(self):
        results = [{"name": "a", "ok": False, "detail": "x"}]
        fh.queue_diagnosis(results, {}, {"date": "2026-10-11", "names": ["a"]}, now=self.NOW)
        self.assertFalse(self.queued()[0]["buzz_failed"])

    def test_no_buzz_today_means_nothing_queued(self):
        results = [{"name": "a", "ok": False, "detail": "x"}]
        self.assertEqual(fh.queue_diagnosis(results, {}, {}, now=self.NOW), [])
        self.assertEqual(fh.queue_diagnosis(results, {}, {"date": "2026-10-10", "names": ["a"]},
                                            now=self.NOW), [])

    def test_never_raises(self):
        fh.DIAG_QUEUE = "/dev/null/cannot"
        results = [{"name": "a", "ok": False, "detail": "x"}]
        self.assertEqual(fh.queue_diagnosis(results, {}, {"date": "2026-10-11", "names": ["a"]},
                                            now=self.NOW), [])


class QueueNight(QueueDiagnosis):
    """18 Oct 2026: the SILENT 05:00 run queues its reds for the 05:45 Night fix."""

    EARLY = datetime.datetime(2026, 10, 18, 5, 2)

    def setUp(self):
        super().setUp()
        fh.FLEET = [{"name": "push me", "human_fix": True}, {"name": "flaky", "quiet_red": True}]

    def test_0500_reds_queued_as_a_night_job(self):
        results = [{"name": "a", "ok": False, "detail": "no run in 2d", "failing_since": "2026-10-17"},
                   {"name": "b", "ok": True}]
        self.assertEqual(fh.queue_night(results, now=self.EARLY), ["a"])
        job = self.queued()[0]
        self.assertTrue(job["night"])
        self.assertEqual((job["day"], job["when"], job["buzz_failed"]), ("2026-10-18", "05:02", False))
        self.assertEqual([r["name"] for r in job["rows"]], ["a"])
        self.assertTrue(os.listdir(self.tmp)[0].endswith("-night.json"))
        self.assertIn("kickstart", self.calls[0])

    def test_probe_error_human_fix_quiet_red_skipped(self):
        results = [{"name": "blind", "ok": False, "detail": "probe error: timeout"},
                   {"name": "push me", "ok": False, "detail": "3 unpushed"},
                   {"name": "flaky", "ok": False, "detail": "x"}]
        self.assertEqual(fh.queue_night(results, now=self.EARLY), [])
        self.assertEqual(self.queued(), [])

    def test_0630_run_never_queues_a_night_job(self):
        results = [{"name": "a", "ok": False, "detail": "x"}]
        self.assertEqual(fh.queue_night(results, now=self.NOW), [])   # 06:31: that is queue_diagnosis's job
        self.assertEqual(self.queued(), [])

    def test_never_raises(self):
        fh.DIAG_QUEUE = "/dev/null/cannot"
        self.assertEqual(fh.queue_night([{"name": "a", "ok": False, "detail": "x"}], now=self.EARLY), [])


class RepeatCounts(unittest.TestCase):
    """27 Dec 2026: the digest names rows that keep coming back (red episodes in
    the last 30 days of health.json history). The git reader is faked."""

    def setUp(self):
        self._orig = fh._health_history
        self.history = []
        fh._health_history = lambda days=30: self.history

    def tearDown(self):
        fh._health_history = self._orig

    def day(self, n):
        return (datetime.date.today() - datetime.timedelta(days=n)).isoformat()

    def rows(self, **ok):
        return [{"name": k, "ok": v, "detail": "x"} for k, v in ok.items()]

    def test_two_red_days_in_a_row_is_one_episode(self):
        self.history = [(self.day(3), self.rows(a=True)), (self.day(2), self.rows(a=False)),
                        (self.day(1), self.rows(a=False)), (self.day(1), self.rows(a=True))]
        self.assertEqual(fh.repeat_counts(self.rows(a=True))["a"], {"episodes": 1, "streak": 0})

    def test_red_green_red_is_two_episodes(self):
        self.history = [(self.day(3), self.rows(a=False)), (self.day(2), self.rows(a=True)),
                        (self.day(1), self.rows(a=False))]
        rep = fh.repeat_counts(self.rows(a=True))
        self.assertEqual(rep["a"]["episodes"], 2)
        self.assertEqual(fh.repeat_note(rep), "🔁 Keeps coming back (30 days): a ×2")

    def test_red_today_two_days_running_is_named(self):
        self.history = [(self.day(1), self.rows(**{"b (x)": False}))]
        rep = fh.repeat_counts(self.rows(**{"b (x)": False}))
        self.assertEqual(rep["b (x)"], {"episodes": 1, "streak": 2})
        self.assertEqual(fh.repeat_note(rep), "🔁 Keeps coming back (30 days): b red 2 days")

    def test_retired_rows_skipped(self):
        self.history = [(self.day(3), self.rows(a=False)), (self.day(2), self.rows(a=True)),
                        (self.day(1), self.rows(a=False))]
        rep = fh.repeat_counts([{"name": "a", "ok": True, "detail": "RETIRED — plist gone"}])
        self.assertNotIn("a", rep)
        self.assertEqual(fh.repeat_note(rep), "")

    def test_git_failure_means_no_line(self):
        fh._health_history = self._orig
        orig_run = fh.subprocess.run
        def boom(*a, **k):
            raise OSError("git missing")
        fh.subprocess.run = boom
        try:
            self.assertEqual(fh._health_history(), [])
            self.assertEqual(fh.repeat_note(fh.repeat_counts(self.rows(a=True))), "")
        finally:
            fh.subprocess.run = orig_run

    def test_no_line_when_nothing_repeats(self):
        self.history = [(self.day(2), self.rows(a=False, b=True)), (self.day(1), self.rows(a=True, b=True))]
        rep = fh.repeat_counts(self.rows(a=True, b=False))
        self.assertEqual(rep, {"a": {"episodes": 1, "streak": 0}, "b": {"episodes": 1, "streak": 1}})
        self.assertEqual(fh.repeat_note(rep), "")

    def test_green_now_has_no_streak(self):
        # red yesterday, red at today's 05:00 commit, green at the 06:30 retry
        self.history = [(self.day(1), self.rows(a=False)), (self.day(0), self.rows(a=False))]
        rep = fh.repeat_counts(self.rows(a=True))
        self.assertEqual(rep["a"], {"episodes": 1, "streak": 0})
        self.assertEqual(fh.repeat_note(rep), "")

    def test_rows_gone_from_roster_are_not_named(self):
        self.history = [(self.day(3), self.rows(old=False)), (self.day(2), self.rows(old=True)),
                        (self.day(1), self.rows(old=False))]
        rep = fh.repeat_counts(self.rows(a=True))
        self.assertNotIn("old", rep)
        self.assertEqual(fh.repeat_note(rep), "")

    def test_could_not_check_is_not_red(self):
        blind = [{"name": "a", "ok": False, "detail": "probe error: TimeoutError: x"}]
        self.history = [(self.day(3), self.rows(a=False)), (self.day(2), blind), (self.day(1), blind)]
        rep = fh.repeat_counts(blind)
        self.assertEqual(rep["a"], {"episodes": 1, "streak": 0})
        self.assertEqual(fh.repeat_note(rep), "")

    def test_a_could_not_check_day_does_not_split_an_outage(self):
        blind = [{"name": "a", "ok": False, "detail": "probe error: TimeoutError: x"}]
        self.history = [(self.day(3), self.rows(a=False)), (self.day(2), blind), (self.day(1), self.rows(a=False))]
        self.assertEqual(fh.repeat_counts(self.rows(a=False))["a"], {"episodes": 1, "streak": 3})

    def test_red_at_five_green_on_the_retry_every_day_is_named(self):
        self.history = [s for n in (3, 2, 1) for s in ((self.day(n), self.rows(a=False)), (self.day(n), self.rows(a=True)))]
        rep = fh.repeat_counts(self.rows(a=True))
        self.assertEqual(rep["a"], {"episodes": 3, "streak": 0})
        self.assertIn("a ×3", fh.repeat_note(rep))

    def test_a_bad_row_inside_a_snapshot_is_skipped(self):
        self.history = [(self.day(2), [None, {"ok": False}] + self.rows(a=False)), (self.day(1), self.rows(a=True))]
        self.assertEqual(fh.repeat_counts(self.rows(a=False))["a"], {"episodes": 2, "streak": 1})

    def test_odd_data_never_hides_the_other_rows(self):
        self.history = [(self.day(3), self.rows(a=False)), (self.day(2), None),
                        (self.day(1), [{"name": ["x"], "ok": False}] + self.rows(a=True))]
        self.assertEqual(fh.repeat_counts([None, {"ok": False}] + self.rows(a=False))["a"], {"episodes": 2, "streak": 1})

    def test_one_corrupt_snapshot_is_skipped(self):
        fh._health_history = self._orig
        orig_run = fh.subprocess.run
        good = json.dumps({"results": self.rows(a=False)})
        def fake(cmd, **k):
            if cmd[3] == "log":
                out = f"h1 {self.day(1)}\nh2 {self.day(2)}\nh3 {self.day(3)}"   # git log: newest first
            else:
                out = "{not json" if cmd[4] == "h2:health.json" else good
            return types.SimpleNamespace(stdout=out)
        fh.subprocess.run = fake
        try:
            self.assertEqual([d for d, _ in fh._health_history()], [self.day(3), self.day(1)])
        finally:
            fh.subprocess.run = orig_run


class MainRepeatLine(unittest.TestCase):
    """main() wiring: the 🔁 line reaches the sent digest, and is dropped when it
    would push the text past Telegram's 4096. Every collaborator that sends,
    pushes or probes is faked."""

    def setUp(self):
        names = ("lint_roster", "run_checks", "annotate_history", "format_digest", "offhours_note",
                 "repeat_counts", "_telegram_send", "loud_alert", "publish", "LOCK_FILE", "HEALTH_FILE")
        self._orig = {n: getattr(fh, n) for n in names}
        self.tmp = tempfile.mkdtemp()
        self.sent, self.digest = [], "digest"
        fh.lint_roster = lambda: []
        fh.run_checks = lambda: [{"name": "a", "ok": False, "detail": "x"}]
        fh.annotate_history = lambda results: []
        fh.format_digest = lambda results, recovered=(): self.digest
        fh.offhours_note = lambda results, now=None: ""
        fh.repeat_counts = lambda results: {"a": {"episodes": 3, "streak": 1}}
        fh._telegram_send = lambda text, silent=False: (self.sent.append(text), "digest")[1]
        fh.loud_alert = lambda results, now=None, prev=None: {}
        fh.publish = lambda *a, **k: None
        fh.LOCK_FILE = os.path.join(self.tmp, "lock")
        fh.HEALTH_FILE = os.path.join(self.tmp, "health.json")

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(fh, n, v)

    def test_repeat_line_is_sent(self):
        fh.main()
        self.assertEqual(self.sent, ["digest\n\n🔁 Keeps coming back (30 days): a ×3"])

    def test_repeat_line_dropped_past_telegram_cap(self):
        self.digest = "x" * 4090
        fh.main()
        self.assertEqual(self.sent, [self.digest])

    def test_a_note_leads_a_green_digest_so_the_card_shows_it(self):
        # fleet-health-1 (27 Dec 2026): a text starting with ✅ is handed over quiet and never reaches the card
        self.digest = "✅ Fleet check 2026-12-27 — all 1 systems healthy"
        fh.main()
        self.assertEqual(self.sent, ["🔁 Keeps coming back (30 days): a ×3\n\n" + self.digest])
        fh.offhours_note = lambda results, now=None: "⏰ Green now but RED at an off-hours check: b"
        fh.repeat_counts = lambda results: {}
        self.sent.clear()
        fh.main()
        self.assertEqual(self.sent, ["⏰ Green now but RED at an off-hours check: b\n\n" + self.digest])

    def test_a_green_digest_with_no_note_stays_a_quiet_heartbeat(self):
        self.digest = "✅ Fleet check 2026-12-27 — all 1 systems healthy"
        fh.repeat_counts = lambda results: {}
        fh.main()
        self.assertEqual(self.sent, [self.digest])


class DescribeCalendarHourlyTest(unittest.TestCase):
    """local-bin-jobs-2 / fleet-health-7 (27 Dec 2026): a slot with no Hour runs EVERY hour; it read as midnight."""

    def test_minute_only_slots_are_hourly(self):
        import schedule_snapshot as ss
        self.assertEqual(ss.describe_calendar({"Minute": 17}), ("hourly at :17", "Hourly"))
        self.assertEqual(ss.describe_calendar([{"Minute": 15}, {"Minute": 45}]), ("every 30 min, all day", "Hourly"))
        self.assertEqual(ss.describe_calendar([{"Minute": m} for m in (5, 20, 35, 50)]), ("every 15 min, all day", "Hourly"))
        self.assertEqual(ss.describe_calendar([{"Minute": m} for m in range(0, 60, 2)]), ("every 2 min, all day", "Hourly"))
        self.assertEqual(ss.describe_calendar([{"Minute": 0}, {"Minute": 20}]), ("hourly at :00, :20", "Hourly"))
        # jobs with an Hour keep their old text
        self.assertEqual(ss.describe_calendar({"Hour": 5, "Minute": 0}), ("5:00 AM", "Daily"))
        self.assertEqual(ss.describe_calendar([{"Hour": h, "Minute": 0} for h in (7, 8, 9, 10)]), ("every 1 h, 7:00 AM–10:00 AM", "Daily"))


class RetiredJobLogRowTest(unittest.TestCase):
    """2 Jan 2027 (Watch fc44d082): a one-shot job's work was done by hand, its state said done, so it never logged the
    marker its log_marker row wanted and the row went red. log_marker rows cannot see a .plist.retired the way the
    launchd probes do, so a retired job's log row must be deleted in the same step (AGENTS.md 1.7)."""

    @staticmethod
    def stale_rows(fleet, dirs):
        out = []
        for r in fleet:
            m = re.fullmatch(r"~/Library/Logs/([\w.-]+)\.log", r.get("log_path") or "")
            label = m and "com.jalal." + m.group(1)
            if label and any((d / f"{label}.plist.retired").exists() for d in dirs) \
                    and not any((d / f"{label}.plist").exists() for d in dirs):
                out.append(r["name"])
        return out

    def test_no_row_reads_the_log_of_a_retired_job(self):
        self.assertEqual(self.stale_rows(fh.FLEET, fh.LAUNCHD_PLIST_DIRS), [],
                         "these rows read the log of a job whose plist is .plist.retired: delete the row")

    def test_known_bad_is_caught(self):
        d = Path(tempfile.mkdtemp())
        (d / "com.jalal.gone-job.plist.retired").touch()
        row = {"name": "gone-job (x)", "probe": "log_marker", "log_path": "~/Library/Logs/gone-job.log"}
        self.assertEqual(self.stale_rows([row], [d]), ["gone-job (x)"])
        (d / "com.jalal.gone-job.plist").touch()   # re-enabled: fine
        self.assertEqual(self.stale_rows([row], [d]), [])
