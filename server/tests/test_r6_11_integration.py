"""Round-6 coordinator integration: prefetch batch cancels stale
queued downloads, confirm definitive failure records health once,
_resolve_track bounded leader wait, identity-key cache splits."""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import resolve as R
from app import song_cache


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="wy", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def key(**kw):
    return R._identity_key(req(**kw), include_duration=False)


class IdentitySplitTest(unittest.TestCase):
    def test_feat_title_split_and_unify(self):
        studio = key()
        feat_cai = key(title="晴天 (feat. 蔡依林)")
        self.assertNotEqual(feat_cai, studio)
        self.assertNotEqual(
            feat_cai, key(title="晴天 (feat. 林俊杰)"))
        # Title feat and artist-column feat are one billing.
        self.assertEqual(feat_cai, key(artists=["周杰伦", "蔡依林"]))
        self.assertEqual(
            feat_cai, key(artists=["周杰伦 feat. 蔡依林"]))
        self.assertEqual(feat_cai, key(title="晴天 feat. 蔡依林"))

    def test_english_version_markers_split(self):
        studio = key()
        for title in ("晴天 (Piano Version)", "晴天 (Guitar Version)",
                      "晴天 (Violin Version)",
                      "晴天 (Orchestral Version)",
                      "晴天 (Strings Version)",
                      "晴天 (Choir Version)", "晴天 (A Cappella)",
                      "晴天 (Karaoke Version)",
                      "晴天 (Backing Track)",
                      "晴天 (Male Version)", "晴天 (Female Version)",
                      "晴天 (Cantonese Version)",
                      "晴天 (English Version)"):
            self.assertNotEqual(key(title=title), studio, title)
        # A bare title word is not a version claim.
        self.assertEqual(
            key(title="Piano Man", artists=["Billy Joel"]).split("|")[1],
            "")

    def test_live_prefix_and_remaster_year(self):
        self.assertEqual(key(title="现场版 晴天"),
                         key(title="晴天（现场版）"))
        self.assertNotEqual(key(title="晴天 (Remastered 2024)"),
                            key(title="晴天 (Remastered 2011)"))
        self.assertNotEqual(key(title="晴天 (Remastered 2024)"),
                            key())

    def test_fallback_digest_gating(self):
        # Studio key never moved: no fallback needed.
        self.assertEqual(key(), R._identity_key(
            req(), include_duration=False, legacy=True))
        self.assertEqual(R._fallback_song_digests(req()), ())
        # Equally specific old identity: file stays findable.
        for kw in (dict(title="现场版 晴天"),
                   dict(title="吻别", artists=["張學友"])):
            digests = R._fallback_song_digests(req(**kw))
            self.assertTrue(digests, kw)
            self.assertIn(song_cache.request_digest(
                R._identity_key(req(**kw), legacy=True)), digests)
        # More specific new identity: old digest was shared with
        # the studio cut / other master, must not serve.
        for kw in (dict(title="晴天 (feat. 蔡依林)"),
                   dict(title="晴天 (Piano Version)"),
                   dict(title="晴天 (Remastered 2024)")):
            self.assertEqual(R._fallback_song_digests(req(**kw)), (),
                             kw)


class PrefetchCancelTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._fg = dict(R._foreground_digests)
        self._gen = dict(R._prefetch_generation)
        self._latest = dict(R._prefetch_latest_keys)
        self._inflight_prefetch = set(R._prefetch_inflight)

    def tearDown(self):
        R._foreground_digests.clear()
        R._foreground_digests.update(self._fg)
        R._prefetch_generation.clear()
        R._prefetch_generation.update(self._gen)
        R._prefetch_latest_keys.clear()
        R._prefetch_latest_keys.update(self._latest)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(self._inflight_prefetch)

    def test_cancel_keeps_batch_and_foreground(self):
        now = time.monotonic()
        R._foreground_digests.clear()
        R._foreground_digests["f" * 16] = now
        R._foreground_digests["e" * 16] = \
            now - R._FOREGROUND_DIGEST_TTL - 1
        captured = {}

        def fake_cancel(keep):
            captured["keep"] = set(keep)
            return 3

        with patch.object(song_cache, "cancel_queued_downloads",
                          fake_cancel):
            cancelled = R._cancel_stale_queued_downloads([req()])
        self.assertEqual(cancelled, 3)
        self.assertIn(R._song_digest(req()), captured["keep"])
        self.assertIn(R._song_digest(req(), include_duration=False),
                      captured["keep"])
        self.assertIn("f" * 16, captured["keep"])
        self.assertNotIn("e" * 16, captured["keep"])
        self.assertNotIn("e" * 16, R._foreground_digests)

    async def test_prefetch_batch_registration_cancels(self):
        captured = {}

        async def not_cached(_req):
            return False

        with patch.object(song_cache, "cancel_queued_downloads",
                          lambda keep: captured.update(
                              keep=set(keep)) or 0), \
                patch.object(R, "_already_cached", not_cached), \
                patch.object(R, "_spawn", lambda coro: coro.close()), \
                patch.object(R.runtime, "allowed",
                             lambda *a, **kw: True):
            result = await R.prefetch_tracks(
                payload={"items": [req().model_dump()]},
                user=SimpleNamespace(id=424242))
        self.assertEqual(result["queued"], 1)
        self.assertIn(R._song_digest(req()), captured["keep"])


class ConfirmHealthTest(unittest.IsolatedAsyncioTestCase):
    def candidate(self, undeclared=False):
        cand = R._Candidate(
            {"id": 7, "name": "src", "script_hash": "h"},
            "wy", "flac", {"songmid": "1"})
        cand.undeclared = undeclared
        return cand

    async def run_confirm(self, verdict, undeclared=False):
        entry = {"confirmed": False,
                 "expires": time.monotonic() + 180}
        R._resolved_cache["r6-test-key"] = entry
        records = []

        async def fake_probe(url, duration_ms, timeout):
            return verdict

        try:
            with patch.object(R, "_probe", fake_probe), \
                    patch.object(
                        R, "_record_health",
                        lambda sid, ok, **kw: records.append((sid, ok))):
                cand = self.candidate(undeclared)
                await R._confirm_unconfirmed(
                    req(), cand, "https://cdn.example/x", entry)
                # Duplicate spawn after eviction: no double count.
                await R._confirm_unconfirmed(
                    req(), cand, "https://cdn.example/x", entry)
        finally:
            R._resolved_cache.pop("r6-test-key", None)
        return records, entry

    async def test_definitive_failure_records_once(self):
        records, entry = await self.run_confirm(
            {"ok": False, "kind": "dead"})
        self.assertEqual(records, [(7, False)])
        self.assertNotIn(entry, R._resolved_cache.values())

    async def test_timeout_and_undeclared_record_nothing(self):
        records, _ = await self.run_confirm(
            {"ok": False, "kind": "timeout"})
        self.assertEqual(records, [])
        records, _ = await self.run_confirm(
            {"ok": False, "kind": "dead"}, undeclared=True)
        self.assertEqual(records, [])


class BoundedLeaderWaitTest(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        for task, _bg, _at in list(R._inflight.values()):
            task.cancel()
        R._inflight.clear()

    async def test_hung_leader_times_out_with_404_shape(self):
        async def hang(*a, **kw):
            await asyncio.sleep(60)

        started = time.monotonic()
        with patch.object(R, "_resolve_track_inner", hang), \
                patch.object(R, "TOTAL_BUDGET", 0.2), \
                patch.object(R, "LEADER_WAIT_SLACK_SECONDS", 0.1):
            status, body = await asyncio.wait_for(
                R._resolve_track(req(), 1, log=False), 5)
        self.assertEqual(status, 404)
        self.assertEqual(body["detail"], "全部音源都没有返回可播地址")
        self.assertEqual(body["attempts"], [])
        self.assertLess(time.monotonic() - started, 2)
        # Leader itself was not cancelled by the follower wait.
        leader = next(iter(R._inflight.values()))[0]
        self.assertFalse(leader.cancelled())

    async def test_late_follower_races_own_after_timeout(self):
        async def hang():
            await asyncio.sleep(60)

        leader = asyncio.create_task(hang())
        dedupe = R._dedupe_key(req())
        R._inflight[dedupe] = (
            leader, False, time.monotonic() - 100)

        async def own_race(*a, **kw):
            return 200, {"url": "https://cdn.example/x",
                         "attempts": []}

        with patch.object(R, "_resolve_track_inner", own_race):
            status, _body = await asyncio.wait_for(
                R._resolve_track(req(), 1, log=False), 5)
        self.assertEqual(status, 200)
        self.assertFalse(leader.cancelled())


if __name__ == "__main__":
    unittest.main()
