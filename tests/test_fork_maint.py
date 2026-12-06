import argparse
import http.server
import importlib.machinery
import importlib.util
import subprocess
import tempfile
import textwrap
import threading
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin/fork-maint"


def load_script():
    loader = importlib.machinery.SourceFileLoader("fork_maint", str(SCRIPT))
    spec = importlib.util.spec_from_loader("fork_maint", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


fm = load_script()


class MergeTest(unittest.TestCase):
    def test_mappings_merge_by_key(self):
        base = {"fork": {"branch": "main"}, "deploy": {"kind": "fdroid", "keep": 3}}
        over = {"fork": {"remote": "mine"}, "deploy": {"keep": 5}}
        self.assertEqual(fm.merge(base, over), {
            "fork": {"branch": "main", "remote": "mine"},
            "deploy": {"kind": "fdroid", "keep": 5},
        })

    def test_lists_and_scalars_are_replaced(self):
        self.assertEqual(fm.merge({"a": [1, 2], "b": None}, {"a": [3], "b": "x"}),
                         {"a": [3], "b": "x"})

    def test_base_is_not_modified(self):
        base = {"fork": {"branch": "main"}}
        fm.merge(base, {"fork": {"remote": "mine"}})
        self.assertEqual(base, {"fork": {"branch": "main"}})

    def test_null_keys(self):
        cfg = {"repo": None, "deploy": {"kind": "arch", "app_id": None}, "box": {"fetch": [None]}}
        self.assertEqual(list(fm.null_keys(cfg)), ["repo", "deploy.app_id"])


class LoadForkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.forks = Path(tmp.name)
        (self.forks / "demo").mkdir()
        (self.forks / "demo/fork.yaml").write_text(textwrap.dedent("""\
            repo: null
            fork:
              branch: main
            flake: .
            box:
              build: [make]
            """))
        self.saved = fm.FORKS
        fm.FORKS = self.forks
        self.addCleanup(setattr, fm, "FORKS", self.saved)

    def test_host_values_fill_nulls(self):
        cfg = fm.load_fork("demo", {"forks": {"demo": {"repo": "~/src/demo",
                                                       "fork": {"remote": "mine"}}}})
        self.assertEqual(cfg["repo"], str(Path.home() / "src/demo"))
        self.assertEqual(cfg["fork"], {"branch": "main", "remote": "mine"})
        self.assertEqual(cfg["flake"], str(self.forks / "demo"))

    def test_push_url_stays_out_of_the_fork_config(self):
        cfg = fm.load_fork("demo", {"forks": {"demo": {"repo": "~/src/demo",
                                                       "push_url": "https://kuma/api/push/t"}}})
        self.assertNotIn("push_url", cfg)

    def test_unset_null_is_an_error(self):
        with self.assertRaisesRegex(fm.ForkError, r"not set: repo; add under forks\.demo"):
            fm.load_fork("demo", {})

    def test_is_automated(self):
        fork_yaml = self.forks / "demo/fork.yaml"
        self.assertTrue(fm.is_automated(fork_yaml))
        fork_yaml.write_text("repo: null\nnix:\n  package: demo\n")
        self.assertTrue(fm.is_automated(fork_yaml))
        fork_yaml.write_text("repo: null\n# box: in a comment\n")
        self.assertFalse(fm.is_automated(fork_yaml))


class PushTest(unittest.TestCase):
    def setUp(self):
        self.queries = []
        queries = self.queries

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                queries.append(urllib.parse.parse_qs(query))
                self.send_response(200 if path == "/api/push/good" else 404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api/push"

    def test_sends_status_and_message(self):
        self.assertIsNone(fm.push(f"{self.base}/good", False, "x" * 300))
        self.assertIsNone(fm.push(f"{self.base}/good?ping=", True, "ok"))
        self.assertEqual(self.queries[0], {"status": ["down"], "msg": ["x" * fm.PUSH_MSG_MAX]})
        self.assertEqual(self.queries[1]["status"], ["up"])

    def test_error_does_not_name_the_token(self):
        error = fm.push(f"{self.base}/secret-token", True, "ok")
        self.assertIn("404", error)
        self.assertNotIn("secret-token", error)

    def test_only_http(self):
        self.assertEqual(fm.push("file:///etc/passwd", True, "ok"), "push_url is not an http(s) URL")
        self.assertEqual(self.queries, [])

    def run_main(self, config, *argv, forks=("loads", "unset"), root=None):
        """main() on forks whose fork.yaml leaves `repo` to the host; its exit code."""
        if root is None:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(tmp.name)
        self.root = root
        for name in forks:
            (root / "forks" / name).mkdir(parents=True)
            (root / "forks" / name / "fork.yaml").write_text(
                "repo: null\nfork:\n  branch: main\nbox:\n  build: [make]\n"
                if name == "unset" else "repo: null\nfork:\n  branch: main\n")
        self.config = root / "config.yaml"
        self.config.write_text(textwrap.dedent(config.format(root=root, base=self.base)))
        patches = {"FORKS": root / "forks", "CONFIG": self.config,
                   "STATE_ROOT": root / "state", "LOG_DIR": root / "log"}
        for key, value in patches.items():
            self.addCleanup(setattr, fm, key, getattr(fm, key))
            setattr(fm, key, value)
        with unittest.mock.patch("sys.argv", ["fork-maint", *argv]), \
                unittest.mock.patch("builtins.print"), self.assertRaises(SystemExit) as exit:
            fm.main()
        return exit.exception.code

    def test_main_pushes_each_fork(self):
        code = self.run_main("""\
            push_url: {base}/run
            forks:
              loads:
                repo: {root}
                push_url: {base}/good
              unset:
                push_url: {base}/missing
            """, "loads", "unset")
        root, config = self.root, self.config
        self.assertEqual(code, 1)
        unset = f"not set: repo; add under forks.unset in {config}"
        self.assertEqual(self.queries, [
            {"status": ["up"], "msg": ["not automated"]},
            {"status": ["down"], "msg": [unset]},
            {"status": ["down"], "msg": [f"FAILED unset: {unset}; unset: push failed: HTTP Error 404: Not Found"]},
        ])
        report = (root / "log/report.md").read_text()
        self.assertIn("- unset: push failed: HTTP Error 404", report)
        self.assertNotIn(self.base, (root / "log/loads-config.yaml").read_text())

    def test_full_run_pushes_once(self):
        code = self.run_main("""\
            push_url: {base}/good
            forks:
              unset: {{}}
            """, forks=("unset",))
        self.assertEqual(code, 1)
        self.assertEqual(self.queries, [{"status": ["down"], "msg": [
            f"FAILED unset: not set: repo; add under forks.unset in {self.config}"]}])

    def test_named_run_reports_every_forks_latest_outcome(self):
        config = """\
            push_url: {base}/good
            forks:
              unset: {{}}
              other:
                repo: {root}
            """
        self.assertEqual(self.run_main(config, forks=("unset", "other")), 1)
        self.assertEqual(len(self.queries), 1)
        self.assertEqual(self.run_main(config, "other", forks=(), root=self.root), 0)
        self.assertEqual(len(self.queries), 2)
        # The rerun of "other" keeps the stored failure of "unset".
        self.assertEqual(self.queries[1], {"status": ["down"], "msg": [
            f"FAILED unset: not set: repo; add under forks.unset in {self.config}"]})

    def test_failed_run_push_is_reported(self):
        code = self.run_main("""\
            push_url: {base}/missing
            forks: {{}}
            """, forks=())
        self.assertEqual(code, 1)
        self.assertIn("- push failed: HTTP Error 404", (self.root / "log/report.md").read_text())

    def kumatest(self, config, *argv):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        path.write_text(textwrap.dedent(config.format(base=self.base)))
        self.addCleanup(setattr, fm, "CONFIG", fm.CONFIG)
        fm.CONFIG = path
        with unittest.mock.patch("sys.argv", ["fork-maint", "kumatest", *argv]), \
                unittest.mock.patch("builtins.print") as out, self.assertRaises(SystemExit) as exit:
            fm.main()
        return exit.exception.code, [call.args[0] for call in out.call_args_list]

    def test_kumatest_pushes_every_monitor(self):
        config = """\
            push_url: {base}/good
            forks:
              a:
                push_url: {base}/good?x=1
              b:
                repo: ~/src/b
            """
        self.assertEqual(self.kumatest(config), (0, ["run: ok", "a: ok"]))
        self.assertEqual([q["status"] for q in self.queries], [["up"], ["up"]])
        self.assertEqual(self.queries[0]["msg"], ["test from fork-maint kumatest"])
        self.assertEqual(self.kumatest(config, "--down", "a"), (0, ["a: ok"]))
        self.assertEqual(self.queries[2]["status"], ["down"])
        self.assertEqual(self.kumatest(config, "b"), (1, ["b: no push_url"]))

    def test_kumatest_fails_on_a_failed_push(self):
        code, out = self.kumatest("push_url: {base}/missing\n")
        self.assertEqual(code, 1)
        self.assertEqual(out, ["run: HTTP Error 404: Not Found"])

    def test_kumatest_without_urls(self):
        self.assertEqual(self.kumatest("forks: {{}}\n")[0], 1)
        self.assertEqual(self.queries, [])

    def test_run_result(self):
        self.assertEqual(
            fm.run_push_result({"a": ("deployed", []), "b": ("up to date", [])}, []),
            (True, "ok a: deployed; b: up to date"))
        self.assertEqual(
            fm.run_push_result({"a": ("blocked", ["a: build failed"]),
                                "b": ("built, not deployed", ["b: install with x"]),
                                "c": ("blocked", ["c: not set: repo"])},
                               ["c: not set: repo"]),
            (False, "FAILED c: not set: repo; a: build failed"))

    def test_failure_names_the_command(self):
        with self.assertRaisesRegex(fm.ForkError, "^`false ` failed"):
            fm.run(["false"])
        with self.assertRaisesRegex(fm.ForkError, "^`fdroid update` failed"):
            fm.run(["false", "x"], name="fdroid update")

    def test_down_only_when_blocked(self):
        self.assertEqual(fm.push_result("blocked", ["demo: rebase failed"]),
                         (False, "blocked: demo: rebase failed"))
        self.assertEqual(fm.push_result("deployed", []), (True, "deployed"))
        self.assertEqual(fm.push_result("built, not deployed", ["demo: install with x"]),
                         (True, "built, not deployed: demo: install with x"))


class ArtifactTest(unittest.TestCase):
    def test_glob_keeps_the_name(self):
        path = Path("out/digikam-btrfrk-9.2.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(fm.artifact_name("out/digikam-*.pkg.tar.zst", path, "digikam", "26111505"),
                         path.name)

    def test_fixed_name_gets_fork_and_build_number(self):
        path = Path("build/app-release.apk")
        self.assertEqual(fm.artifact_name(str(path), path, "fluffychat", "26111505"),
                         "fluffychat-26111505.apk")

    def test_earlier_artifacts_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "out").mkdir()
            old = ws / "out/thunderbird-btrfrk-162.0a1.1-1-x86_64.pkg.tar.zst"
            other = ws / "out/notes.txt"
            old.touch()
            other.touch()
            fm.remove_artifacts(ws, "out/thunderbird-btrfrk-*.pkg.tar.zst")
            self.assertFalse(old.exists())
            self.assertTrue(other.exists())

    def test_agent_reads_the_inputs(self):
        fork = fm.Fork("demo", {"repo": "/r", "fork": {"branch": "main"},
                                "inputs": {"sdk": "/src/sdk"}},
                       argparse.Namespace())
        self.assertEqual(fork.agent_ro_binds(), [str(fm.REPO), str(fm.LOG_DIR), "/src/sdk"])

    def test_pkginfo_version(self):
        info = "pkgname = x\npkgver = 2:9.2.0.r1.abc-3\narch = x86_64\n"
        self.assertEqual(fm.pkginfo_version(info), ("2:9.2.0.r1.abc-3", "9.2.0.r1.abc", "3"))
        self.assertEqual(fm.pkginfo_version("pkgver = 1.0-1\n"), ("1.0-1", "1.0", "1"))


class StoreArtifactTest(unittest.TestCase):
    def test_out_keeps_only_the_latest_build(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR = root / "state", root / "logs"
        fork = fm.Fork("demo", {"repo": str(root), "fork": {"branch": "main"}},
                       argparse.Namespace())
        for old in ("demo-1.apk", "demo-1-signed.apk"):
            (fork.out / old).write_text("old")
        build = root / "app-release.apk"
        build.write_text("new")
        fork.store_artifact(build, "demo-2.apk")
        self.assertEqual([p.name for p in fork.out.iterdir()], ["demo-2.apk"])
        self.assertEqual(fork.artifact.read_text(), "new")



class RunForkTest(unittest.TestCase):
    """Agent rounds over scripted passes: each pass fails at the next step."""

    def run_fork(self, failing_steps, max_rounds=3, harness="claude", no_agent=False):
        passes, turns = list(failing_steps), []

        class FakeFork:
            def __init__(self, name, cfg, args):
                self.lines, self.agent = [], None
                self.old_base, self.backup = "old", "backup/main-1"

            def note(self, line):
                self.lines.append(line)

            def process(self):
                self.failed_step = passes.pop(0)
                self.status = "blocked" if self.failed_step else "deployed"

            def agent_turn(self, cfg):
                turns.append(self.failed_step)
                return f"agent on {self.failed_step}"

        agent = {"harness": harness, "max_rounds": max_rounds}
        args = argparse.Namespace(no_agent=no_agent)
        with unittest.mock.patch.object(fm, "Fork", FakeFork):
            fork = fm.run_fork("demo", {}, args, agent)
        return fork, turns

    def test_each_failing_step_gets_a_turn(self):
        fork, turns = self.run_fork(["rebase", "fetch", "build", None])
        self.assertEqual(turns, ["rebase", "fetch", "build"])
        self.assertEqual(fork.status, "deployed")
        self.assertEqual(fork.lines, ["backup: backup/main-1", "agent on rebase",
                                      "agent on fetch", "agent on build"])

    def test_a_step_failing_again_ends_the_rounds(self):
        fork, turns = self.run_fork(["rebase", "build", "build"])
        self.assertEqual(turns, ["rebase", "build"])
        self.assertEqual(fork.failed_step, "build")

    def test_rounds_are_bounded(self):
        fork, turns = self.run_fork(["rebase", "fetch", "verify"], max_rounds=2)
        self.assertEqual(turns, ["rebase", "fetch"])
        self.assertEqual(fork.failed_step, "verify")

    def test_no_turn_for_other_steps_or_without_an_agent(self):
        self.assertEqual(self.run_fork(["deploy"])[1], [])
        self.assertEqual(self.run_fork(["build"], harness="none")[1], [])
        self.assertEqual(self.run_fork(["build"], no_agent=True)[1], [])


class NewBaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR = root / "state", root / "logs"
        self.repo = root / "repo"
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        for tag in ("v1.2", "v1.10", "v1.9"):
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", tag], check=True)
            subprocess.run([*git, "tag", tag], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "tip"], check=True)

    def fork(self, track):
        cfg = {"repo": str(self.repo), "fork": {"branch": "main"},
               "upstream": {"remote": "origin", "track": track}}
        return fm.Fork("demo", cfg, argparse.Namespace())

    def rev(self, ref):
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", ref],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_tags_pick_the_highest_version(self):
        self.assertEqual(self.fork({"tags": "v1.*"}).new_base(), ("v1.10", self.rev("v1.10")))

    def test_no_matching_tag(self):
        with self.assertRaisesRegex(fm.ForkError, "no tag matches v2"):
            self.fork({"tags": "v2.*"}).new_base()

    def test_track_needs_branch_or_tags(self):
        with self.assertRaisesRegex(fm.ForkError, "needs `branch` or `tags`"):
            self.fork({}).new_base()

    def test_built_arch_package_waits_for_its_repo(self):
        subprocess.run(["git", "-C", str(self.repo), "tag", "fork-built"], check=True)

        def up_to_date(deploy):
            fork = self.fork({"tags": "v1.*"})
            fork.cfg["deploy"] = deploy
            fork.args = argparse.Namespace(force=False)
            return not fork.rebase()

        self.assertTrue(up_to_date({"kind": "arch"}))
        self.assertFalse(up_to_date({"kind": "arch", "repo_dir": "/srv/repo"}))
        subprocess.run(["git", "-C", str(self.repo), "tag", "fork-deployed"], check=True)
        self.assertTrue(up_to_date({"kind": "arch", "repo_dir": "/srv/repo"}))

    def test_pass_after_agent_rebase_reports_first_base(self):
        fork = self.fork({"tags": "v1.*"})
        fork.args = argparse.Namespace(force=False)
        fork.status = "blocked"
        fork.old_base = self.rev("v1.2")
        self.assertTrue(fork.rebase())
        self.assertEqual(fork.lines, [])
        self.assertTrue(fork.report().startswith(
            f"demo: {self.rev('v1.2')[:10]} -> {self.rev('v1.10')[:10]} (v1.10) | blocked"))

    def test_unchanged_base(self):
        fork = self.fork({"tags": "v1.*"})
        fork.args = argparse.Namespace(force=False)
        self.assertTrue(fork.rebase())
        self.assertEqual(fork.lines, [f"base unchanged at v1.10 {self.rev('v1.10')[:10]}"])


class PullTest(unittest.TestCase):
    """Commits pushed to the fork remote from elsewhere."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR = root / "state", root / "logs"
        self.repo, self.other = root / "repo", root / "other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(root / "fork.git")],
                       check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.git(self.repo, "remote", "add", "mine", str(root / "fork.git"))
        self.commit(self.repo, "base")
        self.git(self.repo, "tag", "upstream")
        self.commit(self.repo, "patch")
        self.git(self.repo, "push", "-q", "mine", "main")
        subprocess.run(["git", "clone", "-q", str(root / "fork.git"), str(self.other)], check=True)
        fork_cfg = {"branch": "main", "remote": "mine"}
        self.fork = fm.Fork("demo", {"repo": str(self.repo), "fork": fork_cfg},
                            argparse.Namespace())

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               *args], capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, repo, name, content=None):
        (repo / name).write_text(content or name)
        self.git(repo, "add", name)
        self.git(repo, "commit", "-q", "-m", name)

    def push_from_other(self, name, content=None):
        self.commit(self.other, name, content)
        self.git(self.other, "push", "-q", "origin", "main")
        self.git(self.repo, "fetch", "-q", "mine")

    def subjects(self):
        return self.git(self.repo, "log", "--format=%s", "main").split()

    def rebase_onto_new_upstream(self):
        """What a run does: the local branch moves, the remote keeps the old patches."""
        self.git(self.repo, "checkout", "-q", "upstream")
        self.commit(self.repo, "upstream2")
        self.git(self.repo, "rebase", "-q", "--onto", "HEAD", "upstream", "main")

    def test_nothing_new(self):
        self.rebase_onto_new_upstream()
        tip = self.git(self.repo, "rev-parse", "main")
        self.assertFalse(self.fork.pull())
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)

    def test_fast_forward_keeps_the_commits(self):
        self.push_from_other("remote1")
        self.assertTrue(self.fork.pull())
        self.assertEqual(self.git(self.repo, "rev-parse", "main"),
                         self.git(self.repo, "rev-parse", "mine/main"))
        self.assertEqual(self.fork.lines, ["pulled 1 commits from mine/main"])

    def test_new_commits_go_on_top_of_a_rebased_branch(self):
        self.push_from_other("remote1")
        self.rebase_onto_new_upstream()
        self.assertTrue(self.fork.pull())
        self.assertEqual(self.subjects(), ["remote1", "patch", "upstream2", "base"])
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")
        self.assertFalse(self.fork.pull())

    def test_push_after_replay(self):
        self.push_from_other("remote1")
        self.rebase_onto_new_upstream()
        self.fork.args = argparse.Namespace(no_push=False)
        self.fork.pull()
        self.fork.publish()
        self.assertEqual(self.git(self.other, "ls-remote", "origin", "main").split()[0],
                         self.git(self.repo, "rev-parse", "main"))

    def test_push_refuses_commits_after_the_pull(self):
        self.rebase_onto_new_upstream()
        self.fork.args = argparse.Namespace(no_push=False)
        self.fork.pull()
        self.push_from_other("remote1")
        with self.assertRaisesRegex(fm.ForkError, "git push"):
            self.fork.publish()

    def test_stale_submodule_checkout_is_not_a_change(self):
        sub = self.other
        self.git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                 str(sub), "sub")
        self.git(self.repo, "commit", "-q", "-m", "sub")
        self.commit(sub, "newer")
        self.git(self.repo / "sub", "-c", "protocol.file.allow=always", "pull", "-q")
        self.assertIn("sub", self.git(self.repo, "status", "--porcelain"))
        self.assertEqual(self.fork.uncommitted(), "")
        self.commit(self.repo, "patch", "edited")
        (self.repo / "patch").write_text("dirty")
        self.assertEqual(self.fork.uncommitted(), "M patch")

    def test_conflict_leaves_the_branch(self):
        self.push_from_other("patch", "theirs")
        self.git(self.repo, "checkout", "-q", "upstream")
        self.commit(self.repo, "patch", "ours")
        self.git(self.repo, "branch", "-f", "main")
        self.git(self.repo, "checkout", "-q", "main")
        tip = self.git(self.repo, "rev-parse", "main")
        with self.assertRaisesRegex(fm.ForkError, "replaying 1 commits from mine/main"):
            self.fork.pull()
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")


class SrcinfoTest(unittest.TestCase):
    SRCINFO = textwrap.dedent("""\
        pkgbase = demo
        \tpkgver = 1
        \tmakedepends = cmake
        \tmakedepends = qt6-tools>=6.5
        \tcheckdepends = python
        \tdepends = qt6-base
        \tdepends = cmake
        \tdepends_x86_64 = lib32-demo
        \tdepends_aarch64 = arm-demo
        \toptdepends = ffmpeg: video

        pkgname = demo
        """)

    def test_names_without_constraints_or_duplicates(self):
        self.assertEqual(fm.srcinfo_deps(self.SRCINFO, "x86_64"),
                         ["cmake", "qt6-tools", "python", "qt6-base", "lib32-demo"])

    def test_other_machines_entries_are_skipped(self):
        self.assertIn("arm-demo", fm.srcinfo_deps(self.SRCINFO, "aarch64"))
        self.assertNotIn("lib32-demo", fm.srcinfo_deps(self.SRCINFO, "aarch64"))


class RootfsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR", "FORKS"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR, fm.FORKS = root / "state", root / "logs", root / "forks"
        (fm.FORKS / "demo").mkdir(parents=True)

    def fork(self, **cfg):
        fork = fm.Fork("demo", {"repo": "/nonexistent", "fork": {"branch": "main"}, **cfg},
                       argparse.Namespace())
        (fork.state / "env.sh").write_text("")
        fork.shell = "/usr/bin/bash"
        return fork

    def binds(self, fork):
        with unittest.mock.patch.object(fm, "run") as run:
            fork.box("true", fork.log("test"))
        argv = run.call_args.args[0]
        return {argv[i + 2]: argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"}

    def test_box_binds_the_host_system_without_rootfs(self):
        binds = self.binds(self.fork())
        self.assertEqual(binds["/usr"], "/usr")
        self.assertEqual(binds["/etc"], "/etc")

    def test_box_binds_the_root_with_rootfs(self):
        fork = self.fork(rootfs="arch")
        (fork.root / "var/lib/pacman").mkdir(parents=True)
        binds = self.binds(fork)
        self.assertEqual(binds["/usr"], str(fork.root / "usr"))
        self.assertEqual(binds["/etc"], str(fork.root / "etc"))
        self.assertEqual(binds["/var/lib/pacman"], str(fork.root / "var/lib/pacman"))
        self.assertEqual(binds["/etc/passwd"], "/etc/passwd")
        self.assertEqual(binds["/etc/makepkg.conf"], "/etc/makepkg.conf")

    def test_rootfs_outside_the_fork_is_rejected(self):
        (fm.FORKS / "demo/fork.yaml").write_text("rootfs: ../other\n")
        with self.assertRaisesRegex(fm.ForkError, "not inside the fork's directory"):
            fm.load_fork("demo", {})

    def test_root_too_deep_for_the_agent_socket(self):
        fm.STATE_ROOT = fm.STATE_ROOT / ("d" * 60)
        fork = self.fork(rootfs="arch")
        with unittest.mock.patch.object(fm, "run") as run:
            with self.assertRaisesRegex(fm.ForkError, "too deep for gpg-agent"):
                fork.prepare_root()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class AurTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR", "FORKS"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR, fm.FORKS = root / "state", root / "logs", root / "forks"
        arch = fm.FORKS / "demo/arch"
        arch.mkdir(parents=True)
        (arch / "PKGBUILD").write_text(textwrap.dedent("""\
            pkgname=demo
            pkgver=0
            pkgrel=1
            arch=(any)
            package() { :; }
            """))
        subprocess.run(["git", "init", "-q", str(fm.FORKS)], check=True)
        subprocess.run(["git", "-C", str(fm.FORKS), "add", "."], check=True)
        (root / ".PKGINFO").write_text("pkgname = demo\npkgver = 1.0-1\n")
        self.artifact = root / "demo-1.0-1-any.pkg.tar"
        subprocess.run(["bsdtar", "-cf", str(self.artifact), "-C", str(root), ".PKGINFO"],
                       check=True)

    def bare(self, name):
        path = self.root / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(path)], check=True)
        return str(path)

    def deploy(self, url):
        fork = fm.Fork("demo", {"repo": str(self.root), "fork": {"branch": "main"},
                                "deploy": {"aur": url}},
                       argparse.Namespace(no_deploy=False, no_push=False))
        fork.artifact = self.artifact
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        with unittest.mock.patch.dict("os.environ", env):
            fork.deploy_aur()

    def files(self, url):
        return subprocess.run(["git", "-C", url, "ls-tree", "--name-only", "master"],
                              capture_output=True, text=True, check=True).stdout.split()

    def test_new_package(self):
        url = self.bare("new")
        self.deploy(url)
        self.assertEqual(self.files(url), [".SRCINFO", "PKGBUILD"])

    def test_renamed_package_goes_to_the_new_url(self):
        old, new = self.bare("old"), self.bare("new")
        self.deploy(old)
        self.deploy(new)
        self.assertEqual(self.files(new), [".SRCINFO", "PKGBUILD"])
        log = subprocess.run(["git", "-C", new, "log", "--oneline", "master"],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(len(log.splitlines()), 1)


class NixTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR = root / "state", root / "logs"
        self.git = root / "src"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.git)], check=True)
        subprocess.run(["git", "-C", str(self.git), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.fork = fm.Fork("demo", {
            "repo": str(self.git), "fork": {"branch": "main"}, "flake": "/forks/demo",
            "nix": {"package": "image"}, "deploy": {"kind": "image"}},
            argparse.Namespace(no_deploy=False, no_push=True))
        subprocess.run(["git", "clone", "-q", str(self.git), str(self.fork.ws)], check=True)
        self.calls = []
        real_run = fm.run
        store = root / "store"
        store.mkdir()

        def fake_run(argv, **kwargs):
            if argv[0] == "git":
                return real_run(argv, **kwargs)
            self.calls.append(argv)
            built = store / "0abc-demo.tar.gz"
            built.write_bytes(b"image")
            link = Path(argv[argv.index("--out-link") + 1])
            link.unlink(missing_ok=True)
            link.symlink_to(built)
            return subprocess.CompletedProcess(argv, 0, "", "")

        patch = unittest.mock.patch.object(fm, "run", fake_run)
        patch.start()
        self.addCleanup(patch.stop)

    def test_builds_the_workspace_revision(self):
        self.fork.nix_steps()
        [argv] = self.calls
        rev = subprocess.run(["git", "-C", str(self.fork.ws), "rev-parse", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertIn("/forks/demo#image", argv)
        self.assertEqual(argv[argv.index("--override-input") + 1:][:2],
                         ["src", f"git+file://{self.fork.ws}?rev={rev}"])
        build_number = fm.NOW.strftime("%y%m%d%H")
        self.assertEqual(self.fork.artifact.name, f"demo-{build_number}.tar.gz")
        self.assertEqual(self.fork.artifact.read_bytes(), b"image")


class RepoTest(unittest.TestCase):
    def setUp(self):
        # Short path: gpg-agent's socket lives in GNUPGHOME without a /run/user dir.
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        for name in ("STATE_ROOT", "LOG_DIR"):
            self.addCleanup(setattr, fm, name, getattr(fm, name))
        fm.STATE_ROOT, fm.LOG_DIR = root / "state", root / "logs"
        gnupg = root / "g"
        gnupg.mkdir(mode=0o700)
        env = unittest.mock.patch.dict("os.environ", {"GNUPGHOME": str(gnupg)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(subprocess.run, ["gpgconf", "--kill", "all"], check=False)
        subprocess.run(["gpg", "--batch", "--quiet", "--passphrase", "", "--quick-gen-key",
                        "test", "ed25519", "sign", "never"], check=True, capture_output=True)
        self.key = subprocess.run(
            ["gpg", "--list-secret-keys", "--with-colons"], capture_output=True, text=True,
            check=True).stdout.split("\nfpr:::::::::")[1].split(":")[0]
        self.repo_dir = root / "repo"
        self.repo_dir.mkdir()
        self.git = root / "src"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.git)], check=True)
        subprocess.run(["git", "-C", str(self.git), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "x"], check=True)

    def package(self, version):
        build = self.root / f"build-{version}"
        build.mkdir(exist_ok=True)
        (build / ".PKGINFO").write_text(
            f"pkgname = demo\npkgbase = demo\npkgver = {version}\narch = any\nsize = 0\n")
        artifact = self.root / f"demo-{version}-any.pkg.tar"
        subprocess.run(["bsdtar", "-cf", str(artifact), "-C", str(build), ".PKGINFO"], check=True)
        return artifact

    def deploy(self, version, no_deploy=False):
        fork = fm.Fork("demo", {"repo": str(self.git), "fork": {"branch": "main"},
                                "deploy": {"kind": "arch", "repo_dir": str(self.repo_dir),
                                           "repo_name": "demo", "repo_key": self.key}},
                       argparse.Namespace(no_deploy=no_deploy, no_push=False))
        fork.artifact = self.package(version)
        fork.deploy()
        return fork

    def db_entries(self):
        out = subprocess.run(["bsdtar", "-tf", str(self.repo_dir / "demo.db.tar.zst")],
                             capture_output=True, text=True, check=True).stdout
        return sorted(line for line in out.splitlines() if line.endswith("/"))

    def test_publish_signs_and_replaces(self):
        fork = self.deploy("1.0-1")
        self.assertEqual(fork.status, "deployed")
        pkg = self.repo_dir / "demo-1.0-1-any.pkg.tar"
        subprocess.run(["gpg", "--verify", f"{pkg}.sig", str(pkg)], check=True,
                       capture_output=True)
        subprocess.run(["gpg", "--verify", str(self.repo_dir / "demo.db.tar.zst.sig")],
                       check=True, capture_output=True)
        self.deploy("1.1-1")
        self.assertEqual(self.db_entries(), ["demo-1.1-1/"])
        self.assertEqual(sorted(p.name for p in self.repo_dir.glob("demo-*")),
                         ["demo-1.1-1-any.pkg.tar", "demo-1.1-1-any.pkg.tar.sig"])
        tag = subprocess.run(["git", "-C", str(self.git), "rev-parse", "fork-deployed"],
                             capture_output=True, check=False)
        self.assertEqual(tag.returncode, 0)

    def test_version_must_rise(self):
        self.deploy("1.1-1")
        for version in ("1.1-1", "1.0-1"):
            with self.assertRaisesRegex(fm.ForkError, "not above the repo's 1.1-1"):
                self.deploy(version)
        self.assertEqual(self.db_entries(), ["demo-1.1-1/"])

    def test_no_deploy_leaves_the_repo_alone(self):
        fork = self.deploy("1.0-1", no_deploy=True)
        self.assertEqual(fork.status, "built, not deployed")
        self.assertEqual(list(self.repo_dir.iterdir()), [])
