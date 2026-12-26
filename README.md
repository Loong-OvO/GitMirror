# GitMirror

A small, one-way Git archive for GitLab CE. Python 3.11+, Git 2.39+ and TOML.
No package installation, database, web server or host scheduler. GitLab runs the
jobs, stores the reports and provides the controls. [中文指南](docs/guide.zh-CN.md)

```text
public upstream ── HTTPS ──► protected controller job ── atomic push ──► private archive
                                   ▲
                  main: program    │    instance: mirrors.toml only
```

## Install

1. Create an **empty private controller project** in GitLab. Disable shared runners
   if they are not trusted. Use a project-locked **protected**, non-privileged
   Docker runner accepting untagged jobs, with no socket bind or host mounts inside
   jobs. The default image is pinned and includes Python and Git. Allow outbound
   HTTPS only to trusted forges. Set the minimum role for pipeline variables to
   **No one allowed**; use pipeline inputs. No mirrored repository code is checked out or run.
2. Clone the public code and push **only main**. Use a second, private working
   directory with **no public remote** for configuration:

   ```sh
   git clone https://github.com/Loong-OvO/GitMirror.git
   cd GitMirror
   git remote rename origin upstream
   git remote add origin https://gitlab.example.org/team/controller.git
   git push -u origin main:main
   git init -b instance ../controller-config
   cp mirrors.example.toml ../controller-config/mirrors.toml
   cd ../controller-config
   git remote add origin https://gitlab.example.org/team/controller.git
   # Edit mirrors.toml, set enabled=true, review token scope before committing.
   git add mirrors.toml
   git commit -m 'Configure mirror targets'
   git push -u origin instance:instance
   ```

   Protect both branches; only maintainers should push or merge. Disable Auto DevOps.
   `instance` is an independent data branch, never merged. The controller fetches
   only `mirrors.toml` from that branch, not CI configuration. The example is paused.
3. Create each target privately **without a README**, or adopt an existing archive.
   Disable CI/CD, Auto DevOps and shared runners on the **target**, not the controller.
   Never add target commits by hand. Check initial default branch and protections.
4. For GitLab **19.1+**, in the target's Settings → CI/CD → Job token permissions,
   enable repository push and cross-project push. Keep the allowlist enforced;
   add just the controller project with **Repositories: Read and write**. Configure
   before disabling target CI/CD if its settings UI is hidden. The user starting
   a job (for schedules: the owner) must also have push rights, including protected
   branches/tags. Test actual writes on an isolated fixture. See [GitLab docs](https://docs.gitlab.com/ci/jobs/ci_job_token/#allow-cross-project-git-push-requests-from-allowlisted-projects).
   For older servers use separate masked, protected **project access tokens** with
   `write_repository` on each target; set `target_token_env` to their variable names.
5. In **Build → Pipelines → New pipeline**, choose protected `main`. Run `validate`,
   then `dry-run`, then `sync`. Set `mirror` to a name or leave blank for all.
   In **Pipeline schedules**, target `main` with input `mode=sync`, e.g. `*/15 * * * *`.
   Without that input it only previews. GitLab's scheduler frequency and runner capacity
   determine actual latency. Requires pipeline inputs (GitLab 18.1+ recommended).

## Controls

Each `[[mirror]]` table requires a unique `name` (lowercase slug, up to 63 chars),
`source` and unique `target` (clean HTTPS Git URLs, no embedded credentials or redirects).
`enabled`, `branches`, `tags` default true; `timeout` is per Git command in seconds
(5–1800, default 180); `retries` is 0–4 (default 2). Public sources need no secret.
Use `source_token_env` for private reads, `target_token_env` for writes. Built-in
`CI_JOB_TOKEN` is restricted to the same `CI_SERVER_URL` origin, username
`gitlab-ci-token`. Custom variable names start with `GM_`; configure `source_user`
or `target_user` if the default `oauth2` is unsuitable. Never put credentials in Git.
See [example](mirrors.example.toml). Each Git subprocess receives only its endpoint's
credential via an askpass helper. This is not isolation against a malicious maintainer:
use separate controllers/runners for different trust boundaries.

```sh
python3 -m unittest discover -s tests -v
# Local validation with a non-secret example server identity:
CI_SERVER_URL=https://gitlab.example.org python3 -m gitmirror validate --config mirrors.example.toml
# With a private config using your own GM_* secret variables:
python3 -m gitmirror dry-run --config ../controller-config/mirrors.toml --only demo
python3 -m gitmirror sync --config ../controller-config/mirrors.toml
```

`validate` checks structure, not connectivity. `dry-run` is the default and never
pushes. `sync` compares branch and raw tag object IDs with two `ls-remote` calls.
Equal refs need no object transfer. New and changed refs are fetched into a disposable
bare repo with no checkout or persistent cache. Changed tips can require downloading
their full reachable history; pushes transfer only missing objects. Annotated tags are
preserved. A divergent branch or changed tag blocks **that whole target**. Upstream
deletions are retained. No force, prune or ref deletion. State is checked again before
an atomic push and read back afterwards. Other mirrors run even after a conflict.
A single resource group serializes jobs. Independent writers are unsupported.

## Optional private Wiki dashboard

Enable the controller Wiki **for project members only**. Start with an empty Wiki or
one without a home page. Protect the default and configuration branches (maintainers
only). Create an expiring **controller project access token**, Developer role with
only `write_repository`. This is Git write access, not a Wiki-only permission.
Save it as `GITMIRROR_WIKI_TOKEN`, protected, masked and hidden, expansion off,
environment scope **`gitmirror/wiki`**. Do not put it in TOML, grant API scope or
reuse an archive credential. Keep untrusted users off protected refs and runners.

Run a pipeline on the protected default branch. **Plan → Wiki → home** shows the
configuration snapshot, last real sync per repository, six recent runs, and links
to configuration lines, jobs, schedules and manual runs. The separate `wiki` job
runs after the mirror job, even on failure. Validate and dry-run can refresh the
Wiki but never write to an archive. Push-only tests do not publish. Without the
variable, publication is skipped. The generated page uses Chinese and UTC+8.

The publisher shallow-fetches the Wiki via Git, updates `home.md` and `.gitmirror.json`
without checking files out, then verifies the remote tip. Other pages are preserved.
Do not edit either generated file. Review manual changes or conflicting pushes before
retrying; never force. Wiki history retains summaries (including mirror names) after
job artifacts expire. A publication failure is a separate pipeline warning; runner
outages can leave stale data. Check timestamps and Jobs. To disable, remove the
variable and revoke its token; the last snapshot remains until removed separately.

## Operate

- See **Build → Jobs**, the **Tests** tab, `reports/summary.json` and
  `reports/mirrors/<name>.json` (maintainer artifacts, seven days). Logs omit raw
  transport errors, URLs and passwords. Ref names and commit IDs are visible in
  reports. Enable GitLab failed pipeline notifications. Optional native badge URL:
  `https://gitlab.example.org/team/controller/badges/main/pipeline.svg` (latest
  pipeline, **not** a freshness guarantee). Failures return non-zero after all tasks.
- Invalid TOML, duplicate targets/names or invalid identifiers stop the batch. A bad
  individual record is reported separately. Transient transport errors retry with
  backoff and a fresh plan. Authentication, policy and history failures require review.
- Change `instance` only to add, pause (`enabled=false`) or remove a task. Removing
  a task never deletes its archive. Do not rewrite conflicting refs automatically:
  retain backups and investigate the exact old/new object IDs before manual recovery.
- To upgrade: `git switch main`, `git pull --ff-only upstream main`, run tests,
  then `git push origin main:main`. To roll back pause the schedule and revert the
  specific change in the relevant branch. Verify with dry-run before resuming.
- Scope: Git heads and tags only. LFS payloads, submodule repositories, issues,
  releases, packages and PR/MR refs need separate backups. A mirror is not immutable
  storage; take independent snapshots. No user-supplied shell or custom Git flags.

[MIT](LICENSE)
