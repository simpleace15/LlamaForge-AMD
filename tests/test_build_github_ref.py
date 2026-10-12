import conftest_paths  # noqa: F401
import io, json, tempfile, unittest, urllib.error
from unittest import mock

import builder


def _gh_payload(sha="f2cc728abcdef1234567890", subject="opencl: improve fa, allow dk512"):
    # the /commits endpoint returns a LIST of commit objects
    return json.dumps([{"sha": sha,
                        "commit": {"message": subject + "\n\nlong body",
                                   "committer": {"date": "2026-10-10T12:00:00Z"}}}]).encode()


class TestLatestRef(unittest.TestCase):
    """Prebuilt installs (the AMD container ships llama-server, not a git
    checkout) can't diff via git, so the upstream check goes to the GitHub API.
    Same TTL-cache contract as check_updates()."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bm = builder.BuildManager(self.tmp)

    def test_parses_latest_commit(self):
        resp = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen", return_value=resp):
            r = self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
        self.assertTrue(r["ok"])
        self.assertEqual(r["latest"]["hash"], "f2cc728")
        self.assertEqual(r["latest"]["subject"], "opencl: improve fa, allow dk512")
        self.assertEqual(r["latest"]["date"], "2026-10-10T12:00:00Z")

    def test_http_error_maps_to_ok_false(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=urllib.error.HTTPError(
                            "u", 403, "rate limit", {}, io.BytesIO(b""))):
            r = self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
        self.assertFalse(r["ok"])
        self.assertIn("403", r["error"])

    def test_transport_error_maps_to_ok_false(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=OSError("network down")):
            r = self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
        self.assertFalse(r["ok"])

    def test_empty_repo_is_rejected_before_a_request(self):
        with mock.patch("builder.urllib.request.urlopen") as u:
            r = self.bm.check_latest_ref("", now=1000)
        u.assert_not_called()
        self.assertFalse(r["ok"])

    def test_second_call_within_ttl_is_cached(self):
        resp = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen", return_value=resp) as u:
            self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
            b = self.bm.check_latest_ref("ggml-org/llama.cpp",
                                         now=1000 + builder.GH_API_TTL - 1)
        self.assertEqual(u.call_count, 1)      # one real HTTP call
        self.assertTrue(b["cached"])
        self.assertGreater(b["checked_secs_ago"], 0)

    def test_expired_ttl_refetches_and_force_bypasses(self):
        resp = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen", return_value=resp) as u:
            self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
            self.bm.check_latest_ref("ggml-org/llama.cpp",
                                     now=1000 + builder.GH_API_TTL + 1)
            self.assertEqual(u.call_count, 2)
            r = self.bm.check_latest_ref("ggml-org/llama.cpp", now=1002, force=True)
            self.assertEqual(u.call_count, 3)  # force hits the API again
        self.assertFalse(r["cached"])

    def test_failed_check_has_short_ttl(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=OSError("down")):
            self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
            mid = self.bm.check_latest_ref("ggml-org/llama.cpp",
                                           now=1000 + builder.GH_API_TTL_FAIL - 1)
            self.assertTrue(mid["cached"])    # still cached briefly
            after = self.bm.check_latest_ref("ggml-org/llama.cpp",
                                             now=1000 + builder.GH_API_TTL_FAIL + 1)
            self.assertFalse(after["cached"])  # retried after the short TTL

    def test_different_repos_cached_separately(self):
        resp = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen", return_value=resp) as u:
            self.bm.check_latest_ref("ggml-org/llama.cpp", now=1000)
            self.bm.check_latest_ref("ikawrakow/ik_llama.cpp", now=1000)
        self.assertEqual(u.call_count, 2)


def _cmp_payload(ahead, status="ahead"):
    return json.dumps({"status": status, "ahead_by": ahead, "behind_by": 0}).encode()


class TestCompare(unittest.TestCase):
    """check_compare: exact behind-count for a prebuilt binary's build commit,
    via the GitHub compare API (HEAD = default branch)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bm = builder.BuildManager(self.tmp)

    def test_counts_commits_ahead(self):
        resp = io.BytesIO(_cmp_payload(830))
        with mock.patch("builder.urllib.request.urlopen", return_value=resp):
            r = self.bm.check_compare("ggml-org/llama.cpp", "458681e" + "1" * 34, now=1000)
        self.assertTrue(r["ok"])
        self.assertEqual(r["behind"], 830)

    def test_identical_status_means_zero(self):
        for ahead in (0,):
            resp = io.BytesIO(_cmp_payload(ahead, status="identical"))
            with mock.patch("builder.urllib.request.urlopen", return_value=resp):
                r = self.bm.check_compare("ggml-org/llama.cpp", "f2cc728" + "1" * 34, now=1000)
        self.assertEqual(r["behind"], 0)

    def test_unknown_base_sha_is_not_found(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=urllib.error.HTTPError(
                            "u", 404, "Not Found", {}, io.BytesIO(b""))):
            r = self.bm.check_compare("ggml-org/llama.cpp", "deadbeef" + "0" * 33, now=1000)
        self.assertFalse(r["ok"])
        self.assertIn("not found upstream", r["error"])

    def test_rate_limit_maps_to_error(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=urllib.error.HTTPError(
                            "u", 403, "rate limit", {}, io.BytesIO(b""))):
            r = self.bm.check_compare("ggml-org/llama.cpp", "458681e" + "1" * 34, now=1000)
        self.assertFalse(r["ok"])
        self.assertIn("403", r["error"])

    def test_empty_inputs_rejected(self):
        self.assertFalse(self.bm.check_compare("", "sha", now=1000)["ok"])
        self.assertFalse(self.bm.check_compare("ggml-org/llama.cpp", "", now=1000)["ok"])

    def test_ttl_caches_per_base_sha(self):
        resp = io.BytesIO(_cmp_payload(5))
        with mock.patch("builder.urllib.request.urlopen", return_value=resp) as u:
            self.bm.check_compare("ggml-org/llama.cpp", "a" * 40, now=1000)
            self.bm.check_compare("ggml-org/llama.cpp", "a" * 40, now=1100)
            self.bm.check_compare("ggml-org/llama.cpp", "b" * 40, now=1100)
        self.assertEqual(u.call_count, 2)


class TestPrebuilt(unittest.TestCase):
    """check_prebuilt composes tip + compare; result is shaped for the UI."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bm = builder.BuildManager(self.tmp)

    def test_with_build_sha_reports_exact_behind(self):
        tip = io.BytesIO(_gh_payload())
        cmp = io.BytesIO(_cmp_payload(12))
        with mock.patch("builder.urllib.request.urlopen", side_effect=[tip, cmp]):
            r = self.bm.check_prebuilt("ggml-org/llama.cpp", "b" * 40, now=1000)
        self.assertTrue(r["ok"])
        self.assertEqual(r["behind"], 12)
        self.assertFalse(r["up_to_date"])
        self.assertEqual(r["build_sha"], "b" * 40)
        self.assertNotIn("note", r)

    def test_up_to_date_when_behind_zero(self):
        tip = io.BytesIO(_gh_payload())
        cmp = io.BytesIO(_cmp_payload(0, status="identical"))
        with mock.patch("builder.urllib.request.urlopen", side_effect=[tip, cmp]):
            r = self.bm.check_prebuilt("ggml-org/llama.cpp", "b" * 40, now=1000)
        self.assertTrue(r["ok"])
        self.assertTrue(r["up_to_date"])
        self.assertEqual(r["behind"], 0)

    def test_unknown_sha_degrades_to_tip_only(self):
        tip = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=[tip, urllib.error.HTTPError(
                            "u", 404, "Not Found", {}, io.BytesIO(b""))]):
            r = self.bm.check_prebuilt("ggml-org/llama.cpp", "b" * 40, now=1000)
        self.assertTrue(r["ok"])                # tip still shown
        self.assertIsNone(r["behind"])
        self.assertIn("not found upstream", r["note"])

    def test_no_build_sha_shows_tip_only(self):
        tip = io.BytesIO(_gh_payload())
        with mock.patch("builder.urllib.request.urlopen", return_value=tip):
            r = self.bm.check_prebuilt("ggml-org/llama.cpp", "", now=1000)
        self.assertTrue(r["ok"])
        self.assertIsNone(r["behind"])
        self.assertIn("does not report a build commit", r["note"])

    def test_tip_failure_propagates(self):
        with mock.patch("builder.urllib.request.urlopen",
                        side_effect=OSError("down")):
            r = self.bm.check_prebuilt("ggml-org/llama.cpp", "b" * 40, now=1000)
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()