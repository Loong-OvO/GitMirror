"""Stateless Git transport. Bare fetches only; no checkout of mirrored code."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time

from .config import Problem


class Retryable(Problem):
    pass


def environment(ep):
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "SSL_CERT_FILE", "GIT_SSL_CAINFO",
                                      "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy") if k in os.environ}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="https", GIT_LFS_SKIP_SMUDGE="1")
    if ep and ep.token_env:
        token = os.environ.get(ep.token_env)
        if not token or any(x in token for x in "\r\n\x00"):
            raise Problem("missing or invalid credential: " + ep.token_env)
        env["GIT_ASKPASS"] = shlex.quote(str(Path(__file__).with_name("askpass.py").resolve()))
        env["GITMIRROR_PASSWORD"] = token
    return env


class Git:
    def __init__(self, path, task):
        self.path, self.task = path, task

    def exec(self, op, *args, ep=None, stdin=None, probe=False):
        env = environment(ep)
        env["GIT_CEILING_DIRECTORIES"] = str(Path(self.path).parent.resolve())
        opts = ["-c", "http.followRedirects=false", "-c", "credential.helper=",
                "-c", "core.hooksPath=" + os.devnull, "-c", "gc.auto=0",
                "-c", "fetch.fsckObjects=true"]
        if ep and ep.token_env:
            opts.extend(["-c", "credential.username=" + ep.user])
        try:
            result = subprocess.run(["git", *opts, op, *args], env=env, cwd=self.path,
                                    capture_output=True, timeout=self.task.timeout,
                                    input=stdin.encode() if stdin is not None else None)
        except subprocess.TimeoutExpired:
            raise Retryable(op + ": timeout") from None
        except OSError:
            raise Problem(op + ": cannot run Git") from None
        if probe:
            return result.returncode == 0
        if result.returncode:
            # Never echo remote-controlled stderr, userinfo, URLs or tokens to CI.
            err = result.stderr.lower()
            for pattern, reason in [(rb"authentication failed|403|401|access denied|permission denied|not allowed", "permission denied"),
                                    (rb"repository .*not found|404", "repository inaccessible"),
                                    (rb"hook declined|protected branch|protected tag|non-fast-forward|\[rejected\]", "update rejected"),
                                    (rb"certificate problem|ssl certificate", "TLS certificate error"),
                                    (rb"atomic push is not supported|does not support --atomic", "atomic push unsupported")]:
                if re.search(pattern, err):
                    raise Problem(op + ": " + reason)
            raise Retryable(op + ": transport or Git error")
        return result.stdout.decode("utf-8", "strict")

    def refs(self, ep):
        flags = (["--heads"] if self.task.branches else []) + (["--tags"] if self.task.tags else [])
        raw = self.exec("ls-remote", "--refs", *flags, ep.url, ep=ep)
        refs = {}
        for line in raw.split("\n"):
            if not line:
                continue
            oid, _, ref = line.partition("\t")
            if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) or
                    not re.fullmatch(r"refs/(heads|tags)/[^\x00-\x20\x7f:]+", ref) or ref in refs):
                raise Problem("invalid remote advertisement")
            refs[ref] = oid
        return refs

    def sync(self, dry_run):
        task = self.task
        try:
            source = self.refs(task.source)
        except Problem as exc:
            raise type(exc)("source " + str(exc)) from None
        try:
            target = self.refs(task.target)
        except Problem as exc:
            raise type(exc)("target " + str(exc)) from None
        changed = sorted(r for r in source if target.get(r) != source[r])
        kept = sorted(target.keys() - source.keys())
        report = dict(source_refs=len(source), target_before=len(target), retained=kept,
                      changes=[], verified=False)
        if not changed:
            return dict(report, status="unchanged", verified=True)
        if len({len(v) for v in (*source.values(), *target.values())}) > 1:
            raise Problem("object format mismatch")
        fmt = "sha256" if len(next(iter(source.values()))) == 64 else "sha1"
        self.exec("init", "--bare", "--quiet", "--object-format=" + fmt, ".")
        # Only fetch changed tips and their reachable history. No persistent cache.
        fetch = [r for r in changed if r not in target or r.startswith("refs/heads/")]
        if fetch:
            self.exec("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                      task.source.url, "--stdin", ep=task.source,
                      stdin="".join(f"{r}:refs/stage/{i}\n" for i, r in enumerate(fetch)))
            actual = self.exec("for-each-ref", "--format=%(refname) %(objectname)", "refs/stage/")
            fetched = dict(line.split() for line in actual.splitlines())
            if any(fetched.get(f"refs/stage/{i}") != source[r] for i, r in enumerate(fetch)):
                raise Retryable("source moved during fetch")
        blocked = False
        for ref in changed:
            old, new = target.get(ref), source[ref]
            if old is None:
                action = "create"
            elif ref.startswith("refs/tags/"):
                action = "tag-conflict"
                blocked = True
            elif self.exec("merge-base", "--is-ancestor", old, new, probe=True):
                action = "fast-forward"
            else:
                action = "non-fast-forward"
                blocked = True
            report["changes"].append(dict(ref=ref, old=old, new=new, action=action))
        if blocked:
            return dict(report, status="blocked", error="history or tag conflict; no refs pushed")
        if dry_run:
            return dict(report, status="planned")
        if self.refs(task.target) != target:
            raise Retryable("target moved during planning")
        # Explicit destinations, one transaction. No force, deletes, mirror or prune.
        specs = [f"{source[r]}:{r}" for r in changed]
        try:
            self.exec("push", "--atomic", "--porcelain", task.target.url, *specs, ep=task.target)
        except Retryable:
            if self.refs(task.target) != {**target, **source}:
                raise
        if self.refs(task.target) != {**target, **source}:
            raise Problem("post-push verification failed; inspect target")
        return dict(report, status="updated", verified=True)


def execute(task, dry_run):
    for i in range(task.retries + 1):
        try:
            with tempfile.TemporaryDirectory(prefix="gitmirror-") as path:
                return dict(Git(path, task).sync(dry_run), attempts=i + 1)
        except Retryable as exc:
            if i == task.retries:
                return dict(status="failed", attempts=i + 1, error=str(exc))
            time.sleep(2 ** i)
        except Problem as exc:
            return dict(status="failed", attempts=i + 1, error=str(exc))
