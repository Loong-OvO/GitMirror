import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from gitmirror import config, engine
from gitmirror.__main__ import main
from gitmirror.config import Endpoint, Mirror, Problem


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source, self.target = self.root / "from", self.root / "to.git"
        self.cfg = self.root / "settings.toml"
        self.out = self.root / "out"
        self.env = dict(PATH=os.environ["PATH"], LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1")
        self.git(self.root, "init", "-b", "main", str(self.source))
        self.git(self.root, "init", "-b", "main", "--bare", str(self.target))
        self.commit("one")
        self.git(self.source, "tag", "-a", "v1", "-m", "first tag")
        # Only the test harness permits local transports. Run real Git, including pushes.
        orig = engine.environment

        def local(ep):
            return dict(orig(ep), GIT_ALLOW_PROTOCOL="file")

        p = patch.object(engine, "environment", local)
        p.start()
        self.addCleanup(p.stop)
        self.task = Mirror("demo", Endpoint(str(self.source)), Endpoint(str(self.target)), retries=0)

    def git(self, directory, *args):
        return subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                               *args], cwd=directory, env=self.env, capture_output=True,
                              check=True, text=True).stdout.strip()

    def commit(self, message):
        self.git(self.source, "commit", "--allow-empty", "-m", message)

    def refs(self, directory):
        return self.git(self.root, "ls-remote", "--refs", str(directory))

    def apply(self, status, dry=False, **kwargs):
        item = Mirror(**{**self.task.__dict__, **kwargs})
        result = engine.execute(item, dry)
        self.assertEqual(result["status"], status, result)
        return result

    def test_bootstrap_preview_and_noop(self):
        self.git(self.source, "branch", "team/topic")
        self.git(self.source, "tag", "light")
        self.git(self.source, "update-ref", "refs/changes/42", "HEAD")
        self.apply("planned", dry=True)
        self.assertFalse(self.refs(self.target))
        self.assertTrue(self.apply("updated")["verified"])
        self.assertEqual(self.refs(self.target), "\n".join(l for l in self.refs(self.source).splitlines()
                                                          if "refs/changes/" not in l))
        called = []
        original = engine.Git.exec

        def trace(obj, op, *args, **kw):
            called.append(op)
            return original(obj, op, *args, **kw)

        with patch.object(engine.Git, "exec", trace):
            self.apply("unchanged")
        self.assertEqual(called, ["ls-remote", "ls-remote"])

    def test_increment_and_deletes(self):
        self.git(self.source, "branch", "old")
        self.apply("updated")
        self.git(self.source, "branch", "-D", "old")
        self.git(self.source, "tag", "-d", "v1")
        self.commit("second")
        self.git(self.source, "tag", "v2")
        r = self.apply("updated")
        self.assertEqual(r["retained"], ["refs/heads/old", "refs/tags/v1"])
        self.assertEqual([x["action"] for x in r["changes"]], ["fast-forward", "create"])
        self.assertIn("refs/tags/v1", self.refs(self.target))
        self.assertIn("refs/heads/old", self.refs(self.target))
        self.apply("unchanged")

    def test_conflicts_block_entire_repo(self):
        self.commit("old tip")
        self.apply("updated")
        before = self.refs(self.target)
        self.git(self.source, "commit", "--allow-empty", "--amend", "-m", "replaced")
        self.git(self.source, "tag", "-f", "v1")
        self.git(self.source, "branch", "other")
        for dry in [True, False]:
            r = self.apply("blocked", dry=dry)
            self.assertEqual({c["action"] for c in r["changes"]},
                             {"non-fast-forward", "tag-conflict", "create"})
            self.assertEqual(before, self.refs(self.target))

    def test_filters(self):
        self.apply("updated", tags=False)
        self.assertNotIn("refs/tags/", self.refs(self.target))
        self.apply("updated", branches=False)
        self.assertEqual(self.refs(self.target), self.refs(self.source))

    def test_atomic_server_rejection(self):
        hook = self.target / "hooks" / "update"
        hook.write_text('#!/bin/sh\ntest "$1" != refs/tags/v1\n')
        hook.chmod(0o700)
        self.apply("failed")
        self.assertFalse(self.refs(self.target))

    def test_race_and_verification(self):
        original = engine.Git.refs
        for n, expected in [(3, "target moved"), (4, "post-push")]:
            calls = []

            def changed(obj, ep):
                calls.append(ep)
                data = original(obj, ep)
                if len(calls) == n:
                    data["refs/heads/moved"] = "a" * 40
                return data

            with patch.object(engine.Git, "refs", changed):
                self.assertIn(expected, self.apply("failed")["error"])

    def test_retries(self):
        original = engine.Git.sync
        calls = []

        def fail_once(obj, dry):
            calls.append(dry)
            if len(calls) == 1:
                raise engine.Retryable("timeout")
            return original(obj, dry)

        with patch.object(engine.Git, "sync", fail_once), patch.object(engine.time, "sleep"):
            self.assertEqual(self.apply("updated", retries=2)["attempts"], 2)

    def test_partial_failure_and_reports(self):
        broken = Mirror("broken", Endpoint(str(self.root / "missing")), self.task.target, retries=0)
        with patch("gitmirror.__main__.load", return_value={"broken": broken, "demo": self.task}):
            self.assertEqual(main(["sync", "--reports", str(self.out)]), 1)
        self.assertEqual(self.refs(self.target), self.refs(self.source))
        summary = json.loads((self.out / "summary.json").read_text())
        self.assertEqual([r["status"] for r in summary["results"]], ["failed", "updated"])
        self.assertEqual(len(list((self.out / "mirrors").glob("*.json"))), 2)
        self.assertEqual(len(ET.parse(self.out / "junit.xml").findall("testcase/failure")), 1)


ROW = '''[[mirror]]
name = "demo"
source = "https://example.org/group/source.git"
target = "https://forge.example.org/team/archive.git"
'''


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = Path(tmp.name) / "test.toml"
        self.out = Path(tmp.name) / "out"
        p = patch.dict(os.environ, {"CI_SERVER_URL": "https://forge.example.org",
                                   "CI_JOB_TOKEN": "secret-target", "GM_READ": "secret-source"}, clear=False)
        p.start()
        self.addCleanup(p.stop)

    def test_validation(self):
        for text in ["", "[[mirror]]", ROW + "invalid=true", ROW * 2,
                     ROW + 'branches=false\ntags=false', ROW + 'retries=-1', ROW + 'timeout="20"',
                     ROW.replace('demo', '../path'), ROW + ROW.replace('demo', 'other'),
                     ROW.replace('example.org/group/source', 'forge.example.org/team/archive'),
                     ROW.replace('example.org/group', 'secret@example.org/group'),
                     ROW.replace('forge.example.org', 'another.example.org'),
                     ROW.replace('https://example.org', 'file:///tmp'),
                     ROW + 'source_token_env="CI_JOB_TOKEN"']:
            with self.subTest(text=text):
                self.settings.write_text(text)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["validate", "--config", str(self.settings), "--reports", str(self.out)]), 1)

    def test_credentials(self):
        self.settings.write_text(ROW + 'source_token_env="GM_READ"')
        item = config.load(self.settings)["demo"]
        for ep, secret, excluded in [(item.source, "secret-source", "secret-target"),
                                     (item.target, "secret-target", "secret-source")]:
            env = engine.environment(ep)
            self.assertEqual(env["GITMIRROR_PASSWORD"], secret)
            self.assertNotIn(excluded, env.values())
            self.assertNotIn("CI_JOB_TOKEN", env)
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertNotIn(secret, ep.url)
            self.assertEqual(subprocess.check_output([str(Path(engine.__file__).with_name("askpass.py")),
                                                      "Password for test:"], env=env, text=True).strip(), secret)
        with self.assertRaises(Problem):
            engine.environment(Endpoint(item.source.url, "GM_MISSING_404"))

    def test_select_pause_and_redaction(self):
        self.settings.write_text(ROW + 'enabled=false\n' + ROW.replace('demo', 'bad').replace(
            'https://example.org', 'https://secret-source@example.org'))
        args = ["sync", "--config", str(self.settings), "--reports", str(self.out)]
        console = io.StringIO()
        with contextlib.redirect_stdout(console):
            self.assertEqual(main(args + ["--only=demo"]), 0)
            self.assertEqual(main(args), 1)
            self.assertEqual(main(args + ["--only=missing"]), 1)
        self.assertIn("paused", console.getvalue())
        self.assertNotIn("secret-source", console.getvalue() + "".join(
            p.read_text() for p in self.out.rglob("*") if p.is_file()))
