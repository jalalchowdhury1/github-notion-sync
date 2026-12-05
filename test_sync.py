"""Tests for sync.py's pure status logic.

Run: python3 -m unittest test_sync -v   (stdlib only, no deps)

The archived case matters more than it looks. compute_status has always had an
`is_archived -> "Archived"` branch, but until 2026-08-29 it was UNREACHABLE in
production: main() listed repos with include_archived=False, so an archived repo
fell out of `seen_urls` and hit the "vanished from GitHub" sweep instead, landing
in Notion as Status=Deleted. Archived is not deleted -- the repo is still there,
deliberately frozen. These tests pin the intended labelling now that the branch
is actually reachable.
"""
import unittest
from datetime import datetime, timedelta, timezone

import sync


def repo(*, archived=False, pushed_days_ago=1):
    pushed = datetime.now(tz=timezone.utc) - timedelta(days=pushed_days_ago)
    return sync.Repo(
        name="r", full_name="o/r", url="https://github.com/o/r", description="",
        language="Python", is_private=True, is_archived=archived,
        pushed_at=pushed.strftime("%Y-%m-%dT%H:%M:%SZ"), default_branch="main",
    )


def iso(days_ago):
    return (datetime.now(tz=timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class ComputeStatus(unittest.TestCase):
    def test_archived_repo_is_archived_not_deleted(self):
        self.assertEqual(sync.compute_status(repo(archived=True)), "Archived")

    def test_archived_wins_over_staleness(self):
        """A repo frozen years ago is Archived, never Stale -- archiving is the fact."""
        self.assertEqual(sync.compute_status(repo(archived=True, pushed_days_ago=900)), "Archived")

    def test_archived_wins_over_a_recent_actions_run(self):
        """Keepalive workflows can outlive the archive flag; the flag still wins."""
        self.assertEqual(
            sync.compute_status(repo(archived=True, pushed_days_ago=900), iso(0)), "Archived")

    def test_recent_push_is_active(self):
        self.assertEqual(sync.compute_status(repo(pushed_days_ago=3)), "Active")

    def test_old_push_is_stale(self):
        self.assertEqual(
            sync.compute_status(repo(pushed_days_ago=sync.STALE_AFTER_DAYS + 30)), "Stale")

    def test_recent_actions_run_rescues_an_old_push(self):
        """A cron-only repo pushes rarely but still runs -- that counts as alive."""
        self.assertEqual(
            sync.compute_status(repo(pushed_days_ago=sync.STALE_AFTER_DAYS + 30), iso(2)),
            "Active")

    def test_unparseable_actions_timestamp_falls_back_to_push_date(self):
        self.assertEqual(
            sync.compute_status(repo(pushed_days_ago=3), "not-a-date"), "Active")


class HubCheck(unittest.TestCase):
    def test_flags_only_live_aoife_apps_the_hub_never_names(self):
        def r(name, archived=False):
            x = repo(archived=archived)
            x.name = name
            return x
        repos = [r("aoife-math"), r("aoife-new"), r("aoife-old", True), r("aoife-school-bot"), r("nuts")]
        self.assertEqual(sync.hub_missing(repos, '{"code": "aoife-math"}'), ["aoife-new"])

    def test_a_longer_name_on_the_hub_does_not_hide_a_shorter_one(self):
        def r(name):
            x = repo()
            x.name = name
            return x
        repos = [r("aoife-math"), r("aoife-mathcamp")]
        hub = '"https://aoife-mathcamp.vercel.app/k" <code>aoife-mathcamp</code>'
        self.assertEqual(sync.hub_missing(repos, hub), ["aoife-math"])
        self.assertEqual(sync.hub_missing(repos, hub + ' "https://aoife-math.vercel.app"'), [])

    def test_description_is_kept_only_when_present_and_no_push_since(self):
        r = repo(pushed_days_ago=0)
        day = r.pushed_at[:10]
        def page(text, date):
            return {"properties": {"Description": {"rich_text": [{"plain_text": text}] if text else []},
                                   "Last updated": {"date": {"start": date} if date else None}}}
        self.assertTrue(sync.keep_description(page("what it is", day), r))
        self.assertFalse(sync.keep_description(page("what it is", "2020-01-01"), r))   # pushed since
        self.assertFalse(sync.keep_description(page("", day), r))                      # empty
        self.assertFalse(sync.keep_description(page("what it is", None), r))
        self.assertFalse(sync.keep_description(None, r))                               # new repo

    def test_page_text_reads_nested_blocks_and_later_pages(self):
        pages = {
            "hub": {"results": [{"id": "t", "has_children": True, "x": "top"}], "has_more": True, "next_cursor": "c"},
            "hub&c": {"results": [{"id": "u", "x": "second-page"}], "has_more": False},
            "t": {"results": [{"id": "v", "x": "nested"}], "has_more": False},
        }

        def fake(method, url, headers, body=None):
            block = url.split("/blocks/")[1].split("/")[0]
            return 200, pages[block + ("&c" if "start_cursor=c" in url else "")]

        real, sync.http = sync.http, fake
        try:
            text = sync.notion_page_text("tok", "hub")
        finally:
            sync.http = real
        for word in ("top", "nested", "second-page"):
            self.assertIn(word, text)


class NotionRateLimit(unittest.TestCase):
    """4 Dec 2026: Notion said 429 retry_after 11; we waited 1 s + 2 s and crashed the sync."""

    def test_429_waits_the_retry_after_notion_asks_for_then_succeeds(self):
        import io
        from email.message import Message
        from unittest import mock
        from urllib import error as uerr

        hdrs = Message(); hdrs["Retry-After"] = "11"
        calls = {"n": 0}

        class Ok:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true}'

        def fake_urlopen(req, timeout=30):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise uerr.HTTPError(req.full_url, 429, "rate", hdrs, io.BytesIO(b'{"retry_after":"11"}'))
            return Ok()

        with mock.patch.object(sync.request, "urlopen", fake_urlopen), \
             mock.patch.object(sync.time, "sleep") as slept:
            status, body = sync.http("PATCH", "https://api.notion.com/v1/pages/x", {}, {"a": 1})
        self.assertEqual((status, body), (200, {"ok": True}), "three 429s in a row must not end the sync")
        self.assertEqual([c.args[0] for c in slept.call_args_list], [11.0, 11.0, 11.0],
                         "429 must wait Notion's Retry-After, not 1-2 s")


if __name__ == "__main__":
    unittest.main()
