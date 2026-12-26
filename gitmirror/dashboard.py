"""Build a compact, linkable GitLab Wiki snapshot from sanitized report fields."""
from datetime import datetime, timedelta, timezone
import re

from .config import NAME, Problem

MODES = {"sync": "同步", "dry-run": "预演", "validate": "校验", "missing": "报告缺失"}
LABELS = {"valid": "通过", "paused": "已暂停", "invalid": "配置错误", "failed": "失败",
          "blocked": "已拦截", "unchanged": "一致", "updated": "已更新", "planned": "待更新"}
BAD = {"invalid", "failed", "blocked"}
ZONE = timezone(timedelta(hours=8))


def timestamp(iso):
    dt = datetime.fromisoformat(iso)
    if not dt.tzinfo:
        raise Problem("missing report time zone")
    return dt.astimezone(ZONE).strftime("%Y-%m-%d %H:%M")


def stats(row):
    # No raw errors, Git refs, URLs, commit IDs or credentials in the Wiki.
    status = row["status"]
    if status not in LABELS:
        raise Problem("unknown result status")
    if status in ("updated", "unchanged") and row.get("verified") is not True:
        status = "failed"
    actions = [change["action"] for change in row.get("changes", [])]
    return dict(status=status, refs=int(row.get("source_refs", 0)),
                created=actions.count("create"), advanced=actions.count("fast-forward"),
                conflicts=actions.count("tag-conflict") + actions.count("non-fast-forward"),
                retained=len(row.get("retained", [])), attempts=int(row.get("attempts", 0)))


def detail(s):
    status = s["status"]
    if status == "unchanged":
        text = f"{s['refs']} 个引用一致，无需更新"
    elif status in ("planned", "updated"):
        text = ("预计" if status == "planned" else "已验证 · ") + f"新增 {s['created']}，快进 {s['advanced']}"
    elif status == "blocked":
        text = f"历史或标签冲突 {s['conflicts']}，未推送"
    elif status == "failed":
        text = "未能确认一致，请查日志"
    else:
        text = LABELS[status]
    if s["retained"]:
        text += f" · 保留 {s['retained']}"
    if s["attempts"] > 1:
        text += f" · 尝试 {s['attempts']} 次"
    return text


def snapshot(old, report, pipeline, job, source):
    """Retain the latest real sync per mirror across previews and partial runs."""
    history = old.get("history", [])
    if history and (pipeline, job) <= (history[0]["pipeline"], history[0]["job"]):
        return None
    mode = report["mode"]
    if mode not in MODES:
        raise Problem("unknown report mode")
    run = dict(pipeline=pipeline, job=job, mode=mode, time=timestamp(report["time"]),
               scheduled=source == "schedule", total=len(report["results"]), failed=0)
    sha = report.get("config_sha", "")
    if sha and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise Problem("bad config revision")
    catalog = {}
    for name, info in report["catalog"].items():
        if not NAME.fullmatch(name) or info["status"] not in ("valid", "paused", "invalid"):
            raise Problem("invalid report catalog")
        catalog[name] = dict(status=info["status"], line=int(info.get("line") or 0))
    syncs = {n: s for n, s in old.get("syncs", {}).items() if not catalog or n in catalog}
    for row in report["results"]:
        name = row["name"]
        if name == "_config":
            run["problem"] = "selection" if catalog else "config"
            run["failed"] += 1
            continue
        if name not in catalog:
            raise Problem("result outside catalog")
        result = stats(row)
        run["failed"] += int(result["status"] in BAD)
        if run["total"] == 1:
            run.update(name=name, result=result)
        if mode == "sync" and result["status"] not in ("invalid", "paused"):
            syncs[name] = dict(job=job, time=run["time"], sha=sha, result=result)
    if mode == "missing":
        run.update(problem="missing", failed=1)
    return dict(history=[run, *history[:5]], catalog=catalog, sha=sha, syncs=syncs)


def render(state, project, branch):
    base = project + "/-/"
    config = base + "blob/instance/mirrors.toml"
    latest = state["history"][0]
    catalog, syncs, sha = state["catalog"], state["syncs"], state["sha"]
    issue = {"selection": "指定的镜像不存在", "config": "无法解析配置，请检查 TOML 和重复项",
             "missing": "没有收到同步报告，请检查流水线"}

    def log(run, text="日志"):
        dest = f"jobs/{run['job']}" if run["job"] else f"pipelines/{run['pipeline']}"
        return f"[{text}]({base}{dest})"

    def problem(name):
        return (catalog[name]["status"] == "invalid" or
                (catalog[name]["status"] == "valid" and name in syncs and
                 syncs[name]["result"]["status"] in BAD))

    invalid = sum(c["status"] == "invalid" for c in catalog.values())
    overview = (f"{len(catalog)} 项 · {invalid} 项配置错误" if invalid else
                f"{len(catalog)} 项配置通过" if catalog else "配置未确认")
    if sha:
        overview += f" · [本次配置 `{sha[:8]}`]({base}blob/{sha}/mirrors.toml)"
    alert = latest["failed"] or any(map(problem, catalog))
    lines = ["# GitMirror · 镜像管理", "",
             f"**{'⚠️ 需要检查' if alert else '最近检查'}** · {latest['time']}（UTC+8） · {overview}", "",
             f"[管理配置]({config}) · [手动运行]({base}pipelines/new?ref={branch}) · "
             f"[定时计划]({base}pipeline_schedules) · [所有流水线]({base}pipelines)", ""]
    if latest["failed"]:
        msg = issue.get(latest.get("problem"), f"{MODES[latest['mode']]}有 {latest['failed']} 项未通过")
        lines.extend([f"> **{msg}** · {log(latest, '查看本次日志')}", ""])
    if catalog:
        lines.extend(["## 镜像状态", "", "| 镜像 | 配置 | 最近实际同步 | 同步摘要 | 详情 |",
                      "| --- | --- | --- | --- | --- |"])
        for name in sorted(catalog, key=lambda n: (not problem(n), n)):
            cfg, last = catalog[name], syncs.get(name)
            anchor = f"#L{cfg['line']}" if cfg["line"] else ""
            links = f"[配置]({config}{anchor})"
            label = LABELS[cfg["status"]]
            if cfg["status"] == "invalid":
                label = "❌ " + label
            when, summary = "—", "尚无实际同步记录"
            if last:
                result = last["result"]
                icon = "⚠️" if result["status"] in BAD else "✅"
                when = f"{icon} {LABELS[result['status']]} · {last['time'][5:]}"
                summary = detail(result)
                if last["sha"] != sha:
                    when = "旧配置 · " + last["time"]
                links += " · " + log(last, "同步日志")
            if cfg["status"] == "invalid":
                links += " · " + log(latest, "检查日志")
            lines.append(f"| `{name}` | {label} | {when} | {summary} | {links} |")
    lines.extend(["", "## 最近运行", "", "| 时间（UTC+8） | 操作 | 结果 | 流水线与日志 |",
                  "| --- | --- | --- | --- |"])
    for run in state["history"]:
        action = ("定时" if run["scheduled"] else "手动") + MODES[run["mode"]]
        if run.get("problem"):
            text = issue[run["problem"]]
        elif "name" in run:
            text = f"`{run['name']}` · {detail(run['result'])}"
        else:
            text = f"共 {run['total']} 项，异常 {run['failed']} 项"
        if run["failed"]:
            text = "⚠️ " + text
        pipeline = f"[#{run['pipeline']}]({base}pipelines/{run['pipeline']})"
        lines.append(f"| {run['time']} | {action} | {text} | {pipeline} · {log(run)} |")
    lines.extend(["", "配置只校验格式与规则。预演、校验不改写实际同步记录。",
                  "此页由 CI 自动生成；若长时间未刷新，请检查流水线和 Wiki 作业。", ""])
    return "\n".join(lines)
