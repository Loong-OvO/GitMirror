import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gitmirror import dashboard, engine, wiki
from gitmirror.__main__ import main
from gitmirror.config import Endpoint, Problem


PROJECT = "https://forge.example.org/group/controller"
ENV = dict(CI_SERVER_URL="https://forge.example.org", CI_PROJECT_URL=PROJECT,
           CI_PROJECT_PATH="group/controller", CI_PROJECT_VISIBILITY="private",
           CI_COMMIT_REF_PROTECTED="true", CI_COMMIT_BRANCH="main", CI_DEFAULT_BRANCH="main")


def report(mode="sync", name="demo", status="unchanged"):
    row = dict(name=name, status=status, verified=True, source_refs=7, attempts=1,
               error="secret-string", retained=["refs/heads/secret-string"])
    return dict(time="2025-10-01T20:15:00+00:00", mode=mode, results=[row], config_sha="a" * 40,
                catalog={"demo": dict(status="valid", line=1), "other": dict(status="valid", line=6)})


def update(old, result, pipeline=1):
    return dashboard.snapshot(old, result, pipeline, pipeline * 10, "schedule")


def page(state):
    return dashboard.render(state, PROJECT, "main")


class Dashboard(unittest.TestCase):
    def test_real_cli_catalog_and_link_targets(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, ENV):
            path = Path(folder) / "mirrors.toml"
            body = ('[[mirror]] # config\nname="demo"\nsource="https://example.org/group/source"\n'
                    'target="https://forge.example.org/group/target"\n')
            path.write_text(body + '\n[[mirror]]\nname="bad"\nunknown="secret-string"\n')
            args = ["validate", "--config", str(path), "--reports", folder]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(args + ["--only=demo"]), 0)
            data, _ = wiki.read_report(Path(folder))
            rendered = page(update({}, data))
            self.assertIn(PROJECT + "/-/blob/instance/mirrors.toml#L6", rendered)
            self.assertIn(PROJECT + "/-/jobs/10", rendered)
            self.assertIn(PROJECT + "/-/pipelines/1", rendered)
            self.assertLess(rendered.index("`bad`"), rendered.index("`demo`"))
            self.assertIn("配置错误", rendered)
            self.assertNotIn("secret-string", rendered)
            self.assertNotIn("/group/target", rendered)

    def test_preview_validate_and_partial_sync(self):
        state = update({}, report())
        state = update(state, report("sync", "other", "failed"), 2)
        state = update(state, report("dry-run", status="planned"), 3)
        state = update(state, report("validate", status="valid"), 4)
        self.assertEqual(state["syncs"]["demo"]["job"], 10)
        self.assertEqual(state["syncs"]["other"]["job"], 20)
        body = page(state)
        self.assertIn("7 个引用一致", body)
        self.assertIn("保留 1", body)
        self.assertIn("2025-10-02 04:15", body)
        self.assertLess(body.index("`other`"), body.index("`demo`"))
        self.assertNotIn("secret-string", json.dumps(state) + body)
        self.assertIsNone(update(state, report(), 3))
        cfg = report("validate", status="valid")
        cfg["config_sha"] = "b" * 40
        del cfg["catalog"]["other"]
        state = update(state, cfg, 5)
        self.assertNotIn("other", state["syncs"])
        self.assertIn("旧配置", page(state))
        for i in range(6, 12):
            state = update(state, cfg, i)
        self.assertEqual(len(state["history"]), 6)

    def test_conflict_and_unverified(self):
        data = report(status="blocked")
        data["results"][0]["changes"] = [dict(action="tag-conflict", ref="secret-string")]
        rendered = page(update({}, data))
        self.assertIn("冲突 1，未推送", rendered)
        self.assertNotIn("secret-string", rendered)
        data = report(status="updated")
        data["results"][0].update(verified=False)
        self.assertIn("未能确认一致", page(update({}, data)))

    def test_config_failure_missing_report_and_recovery(self):
        old = update({}, report())
        data = report(name="_config", status="invalid")
        self.assertIn("指定的镜像不存在", page(update(old, data, 2)))
        data["catalog"] = {}
        state = update(old, data, 2)
        self.assertIn("无法解析配置", page(state))
        with tempfile.TemporaryDirectory() as folder:
            missing, job = wiki.read_report(Path(folder))
            self.assertEqual(job, 0)
        state = dashboard.snapshot(state, missing, 3, 0, "api")
        self.assertIn("没有收到同步报告", page(state))
        self.assertNotIn("jobs/0", page(state))
        state = update(state, report("validate", status="valid"), 4)
        self.assertEqual(state["syncs"]["demo"]["job"], 10)

    def test_isolated_credentials_and_project(self):
        ep = wiki.destination(ENV)
        self.assertEqual(ep.url, PROJECT + ".wiki.git")
        for key, value in [("CI_PROJECT_VISIBILITY", "public"), ("CI_COMMIT_REF_PROTECTED", "false"),
                           ("CI_PROJECT_PATH", "group/other"), ("CI_COMMIT_BRANCH", "topic"),
                           ("CI_PROJECT_URL", "https://other.example.org/group/controller")]:
            with self.assertRaises(Problem):
                wiki.destination({**ENV, key: value})
        with patch.dict(os.environ, {wiki.TOKEN: "secret-wiki", "CI_JOB_TOKEN": "secret-archive"}):
            self.assertNotIn("secret-wiki", engine.environment(Endpoint(PROJECT, "CI_JOB_TOKEN")).values())
            self.assertNotIn("secret-archive", engine.environment(ep).values())
        with patch.dict(os.environ, {}, clear=True), patch.object(wiki, "publish") as send:
            self.assertEqual(wiki.main(), 0)
            send.assert_not_called()


class WikiGit(unittest.TestCase):
    """Exercise real bare Git servers, including the shallow second update."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "wiki.git"
        self.ep = Endpoint(self.repo.as_uri())
        self.git("init", "--bare", "-b", "main", str(self.repo), cwd=folder.name)
        original = engine.environment
        p = patch.object(engine, "environment", lambda ep: dict(original(ep), GIT_ALLOW_PROTOCOL="file"))
        p.start()
        self.addCleanup(p.stop)

    def git(self, *args, cwd=None, text=None):
        return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                              cwd=cwd or self.repo, env=engine.environment(None), input=text, capture_output=True,
                              check=True, text=True).stdout.strip()

    def manual(self, name):
        if self.git("branch", "--list"):
            self.git("read-tree", "HEAD")
        oid = self.git("hash-object", "-w", "--stdin", text="human notes")
        self.git("update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
        parents = ["-p", "HEAD"] if self.git("branch", "--list") else []
        commit = self.git("commit-tree", self.git("write-tree"), *parents, "-m", "edit")
        self.git("update-ref", "HEAD", commit)

    def send(self, pipeline, data):
        return wiki.publish(self.ep, PROJECT, "main", data, pipeline, pipeline * 10, "api")

    def test_first_and_partial_run_and_retry(self):
        self.assertIn("verified", self.send(1, report()))
        self.assertIn("verified", self.send(2, report("dry-run", status="planned")))
        self.assertIn("superseded", self.send(1, report()))
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        text = self.git("show", "HEAD:home.md")
        self.assertIn("jobs/10", text)
        self.assertIn("jobs/20", text)
        self.assertNotIn("secret-string", self.git("show", "HEAD:.gitmirror.json"))
        self.git("fsck", "--strict")

    def test_other_pages_preserved_and_edits_stop_publisher(self):
        self.manual("notes.md")
        self.send(1, report())
        self.assertEqual(self.git("show", "HEAD:notes.md"), "human notes")
        self.manual("home.md")
        with self.assertRaisesRegex(Problem, "edited"):
            self.send(2, report())
        self.assertEqual(self.git("show", "HEAD:home.md"), "human notes")

    def test_existing_home_never_replaced(self):
        self.manual("Home.md")
        with self.assertRaisesRegex(Problem, "unmanaged"):
            self.send(1, report())
        self.assertEqual(self.git("show", "HEAD:Home.md"), "human notes")
