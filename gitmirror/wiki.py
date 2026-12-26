"""Optional GitLab publisher. No API token, checkout, force push or target access."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import quote

from .config import Endpoint, Mirror, Problem, check_url
from .dashboard import render, snapshot
from .engine import Git

TOKEN = "GITMIRROR_WIKI_TOKEN"
HOME, STATE = "home.md", ".gitmirror.json"


def destination(env):
    project = env["CI_PROJECT_URL"]
    check_url(project)
    if (project != env["CI_SERVER_URL"].rstrip("/") + "/" + env["CI_PROJECT_PATH"] or
            env.get("CI_PROJECT_VISIBILITY") != "private" or
            env.get("CI_COMMIT_REF_PROTECTED") != "true" or
            env["CI_COMMIT_BRANCH"] != env["CI_DEFAULT_BRANCH"]):
        raise Problem("expected a private controller on its protected default branch")
    return Endpoint(project + ".wiki.git", TOKEN, "oauth2")


def read_report(folder):
    job = folder / "job-id"
    job_id = int(job.read_text().strip()) if job.exists() else 0
    try:
        report = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = dict(time=datetime.now(timezone.utc).isoformat(), mode="missing", catalog={}, results=[])
    return report, job_id


def read_tree(git, endpoint, default):
    git.exec("init", "--quiet", "--bare", ".")
    refs = git.exec("ls-remote", "--symref", endpoint.url, "HEAD", "refs/heads/*", ep=endpoint)
    head = re.search(r"^ref: (refs/heads/[^\s]+)\tHEAD$", refs, re.M)
    if refs and not head:
        raise Problem("cannot determine Wiki default branch")
    ref = head[1] if head else "refs/heads/" + default
    git.exec("check-ref-format", ref)
    if not refs:
        return ref, [], {}
    git.exec("fetch", "--quiet", "--no-tags", "--depth=1", endpoint.url, ref, ep=endpoint)
    git.exec("read-tree", "FETCH_HEAD")
    files = git.exec("ls-tree", "-z", "--name-only", "FETCH_HEAD").split("\0")
    homes = [f for f in files if f.lower().split(".")[0] == "home"]
    if not homes and STATE not in files:
        return ref, ["-p", "FETCH_HEAD"], {}
    if homes != [HOME] or STATE not in files:
        raise Problem("refusing to replace an unmanaged Wiki home or incomplete state")
    old = json.loads(git.exec("show", "FETCH_HEAD:" + STATE))
    if old["page_oid"] != git.exec("rev-parse", "FETCH_HEAD:" + HOME).strip():
        raise Problem("Wiki home edited outside CI; review before publishing")
    return ref, ["-p", "FETCH_HEAD"], old


def put(git, name, text):
    oid = git.exec("hash-object", "-w", "--stdin", stdin=text).strip()
    git.exec("update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
    return oid


def publish(endpoint, project, branch, report, pipeline, job, source):
    with tempfile.TemporaryDirectory(prefix="gitmirror-wiki-") as path:
        git = Git(path, Mirror("wiki", endpoint, endpoint, timeout=45))
        ref, parent, old = read_tree(git, endpoint, branch)
        state = snapshot(old, report, pipeline, job, source)
        if state is None:
            return "already published or superseded"
        page = render(state, project, quote(branch, safe=""))
        state["page_oid"] = put(git, HOME, page)
        put(git, STATE, json.dumps(state, sort_keys=True, indent=2) + "\n")
        tree = git.exec("write-tree").strip()
        commit = git.exec("-c", "user.name=GitMirror", "-c", "user.email=gitmirror@example.invalid",
                          "commit-tree", tree, *parent, "-m", f"Refresh dashboard for pipeline {pipeline}").strip()
        git.exec("push", "--porcelain", endpoint.url, f"{commit}:{ref}", ep=endpoint)
        actual = git.exec("ls-remote", "--refs", endpoint.url, ref, ep=endpoint)
        if actual.strip() != f"{commit}\t{ref}":
            raise Problem("Wiki verification failed; inspect remote before retrying")
        return "published and verified " + commit


def main():
    env = os.environ
    if not env.get(TOKEN):
        print("Wiki not configured; skipping publication")
        return 0
    try:
        endpoint = destination(env)
        report, job = read_report(Path("reports"))
        print(publish(endpoint, env["CI_PROJECT_URL"], env["CI_DEFAULT_BRANCH"], report,
                      int(env["CI_PIPELINE_ID"]), job, env["CI_PIPELINE_SOURCE"]))
        return 0
    except Problem as exc:
        print(f"Wiki: {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"Wiki: invalid report, environment or state ({type(exc).__name__})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
