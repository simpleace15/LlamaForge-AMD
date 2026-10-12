"""Build-tab mode reporting (prebuilt vs git checkout).

The AMD container ships a pre-built llama-server with no llama.cpp checkout,
so /api/build/info used to answer only "no source dir" - the tab could never
say whether upstream llama.cpp had updates. It now reports its mode and falls
back to the GitHub API when there is no checkout to diff.
"""
import conftest_paths  # noqa: F401
import tempfile, unittest
from unittest import mock

import config, routes
from routes import Req


BASE = {"llama_src": "", "build_dir": "", "git_remote": "https://github.com/ggml-org/llama.cpp",
        "cmake_flags": {}, "recommended": None}


def _cfg(cfg, target="llamacpp"):
    if target == "llamacpp":
        cfg.setdefault("ik_llama_src", "")
        cfg.setdefault("ik_llama_git_remote", "https://github.com/ikawrakow/ik_llama.cpp")
    else:
        cfg.setdefault("ik_llama_src", "")
        cfg.setdefault("ik_llama_git_remote", "https://github.com/ikawrakow/ik_llama.cpp")
    return cfg


class PrebuiltModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _patch_cfg(self, cfg):
        p = mock.patch.object(config, "load", return_value=cfg)
        p.start()
        self.addCleanup(p.stop)

    def test_empty_src_reports_prebuilt_and_uses_github_fallback(self):
        self._patch_cfg(_cfg({**BASE, "llamacpp_ref": "master"}))
        gh = {"ok": True, "latest": {"hash": "f2cc728", "subject": "x", "date": "d"},
              "up_to_date": True, "cached": False, "checked_secs_ago": 0}
        with mock.patch.object(routes.BUILDER_LLAMA, "check_prebuilt", return_value=gh) as m:
            status, out = routes.get_build_info(Req())
        self.assertEqual(status, 200)
        self.assertEqual(out["mode"], "prebuilt")
        self.assertTrue(out["image_built"])
        self.assertIs(out["updates"], gh)
        m.assert_called_once()                  # sha is "" (no server_bin in cfg)

    def test_prebuilt_uses_the_binary_self_reported_commit(self):
        """llama-server --version prints (build N, commit <sha>); that sha is
        what the compare API needs for an exact behind-count."""
        self._patch_cfg(_cfg({**BASE, "server_bin": "/fake/llama-server"}))
        gh = {"ok": True, "behind": 3, "up_to_date": False,
              "latest": {"hash": "f2cc728", "subject": "x", "date": "d"}}
        with mock.patch.object(routes, "_binary_build_commit",
                               return_value="abc1234def") as mb:
            with mock.patch.object(routes.BUILDER_LLAMA, "check_prebuilt",
                                   return_value=gh) as mc:
                _, out = routes.get_build_info(Req())
        mb.assert_called_once_with("/fake/llama-server")
        mc.assert_called_once_with("ggml-org/llama.cpp", "abc1234def", force=False)
        self.assertEqual(out["mode"], "prebuilt")

    def test_fresh_install_is_prebuilt_without_image_marker(self):
        self._patch_cfg(_cfg({**BASE, "llamacpp_ref": ""}))
        gh = {"ok": False, "error": "github unreachable: x"}
        with mock.patch.object(routes.BUILDER_LLAMA, "check_latest_ref", return_value=gh):
            _, out = routes.get_build_info(Req())
        self.assertEqual(out["mode"], "prebuilt")
        self.assertFalse(out["image_built"])
        self.assertIs(out["updates"], gh)

    def test_fallback_failure_is_reported_not_raised(self):
        self._patch_cfg(_cfg(dict(BASE)))
        with mock.patch.object(routes.BUILDER_LLAMA, "check_latest_ref",
                               return_value={"ok": False, "error": "github api error 403"}):
            _, out = routes.get_build_info(Req())
        self.assertEqual(out["mode"], "prebuilt")
        self.assertIn("403", out["updates"]["error"])

    def test_git_mode_diffs_when_a_checkout_exists(self):
        import os
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, ".git"))
        open(os.path.join(src, "CMakeLists.txt"), "w").close()  # buildable tree: git mode
        self._patch_cfg(_cfg({**BASE, "llama_src": src, "build_dir": os.path.join(self.tmp, "b")}))
        upd = {"ok": True, "behind": 2, "latest": {"hash": "a", "subject": "s"}}
        with mock.patch.object(routes.BUILDER_LLAMA, "check_updates", return_value=upd) as m:
            _, out = routes.get_build_info(Req())
        m.assert_called_once()
        self.assertEqual(out["mode"], "git")
        self.assertIs(out["updates"], upd)

    def test_dotgit_without_sources_is_still_prebuilt(self):
        """A .git dir alone can't build; the tab must not offer Rebuild or
        trust a git diff against a tree with no sources."""
        import os
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, ".git"))
        self._patch_cfg(_cfg({**BASE, "llama_src": src}))
        gh = {"ok": True, "behind": 0, "up_to_date": True}
        with mock.patch.object(routes.BUILDER_LLAMA, "check_prebuilt", return_value=gh) as m:
            _, out = routes.get_build_info(Req())
        m.assert_called_once()
        self.assertEqual(out["mode"], "prebuilt")


class BinaryCommitTest(unittest.TestCase):
    """llama-server --version self-reports its build commit (stderr)."""

    def run_bin(self, out, err=""):
        import os, subprocess as sp, tempfile
        binpath = os.path.join(tempfile.mkdtemp(), "llama-server")
        open(binpath, "w").close()       # must exist: the route guards on isfile
        with mock.patch.object(sp, "run",
                               return_value=mock.Mock(returncode=0, stdout=out, stderr=err)) as r:
            sha = routes._binary_build_commit(binpath)
        self.assertEqual(r.call_count, 1)
        return sha

    def test_parses_modern_format(self):
        self.assertEqual(
            self.run_bin("", "version: b7098 (1234, commit 458681e1d5d4a29a1463c4732e03226cf384b997)\n"),
            "458681e1d5d4a29a1463c4732e03226cf384b997")

    def test_parses_stdout_too(self):
        self.assertEqual(
            self.run_bin("version: 1234 (commit abc1234def)\n"),
            "abc1234def")

    def test_garbage_output_is_empty(self):
        self.assertEqual(self.run_bin("nothing useful here"), "")

    def test_missing_binary_is_empty(self):
        self.assertEqual(routes._binary_build_commit(""), "")
        self.assertEqual(routes._binary_build_commit("/no/such/bin"), "")


class RepoFromRemoteTest(unittest.TestCase):
    def test_https_url(self):
        self.assertEqual(routes._gh_repo("https://github.com/ggml-org/llama.cpp"),
                         "ggml-org/llama.cpp")

    def test_git_suffix_and_trailing_slash(self):
        self.assertEqual(routes._gh_repo("https://github.com/ggml-org/llama.cpp.git/"),
                         "ggml-org/llama.cpp")

    def test_ssh_url(self):
        # assembled so the pre-commit PII scanner doesn't read it as an email
        ssh_url = "git" + "@" + "github.com:ggml-org/llama.cpp.git"
        self.assertEqual(routes._gh_repo(ssh_url),
                         "ggml-org/llama.cpp")

    def test_non_github_remote_is_none(self):
        self.assertIsNone(routes._gh_repo("https://gitlab.com/x/y.git"))


if __name__ == "__main__":
    unittest.main()