"""GitMirror CLI and CI reports."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

from .config import Problem, load
from .engine import execute

BAD = {"failed", "blocked", "invalid"}


def one(item, mode):
    if isinstance(item, Problem):
        return dict(status="invalid", error=str(item))
    if not item.enabled:
        return dict(status="paused")
    if mode == "validate":
        return dict(status="valid")
    try:
        return execute(item, mode == "dry-run")
    except Exception as exc:
        return dict(status="failed", error="internal error: " + type(exc).__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description="One-way Git mirror; default is dry-run")
    parser.add_argument("mode", nargs="?", choices=("validate", "dry-run", "sync"), default="dry-run")
    parser.add_argument("--config", type=Path, default=Path("mirrors.toml"))
    parser.add_argument("--only", default="", help="one mirror name; default: all")
    parser.add_argument("--reports", type=Path, default=Path("reports"))
    args = parser.parse_args(argv)
    try:
        items = load(args.config)
        if args.only:
            if args.only not in items:
                raise Problem("unknown mirror selection")
            items = {args.only: items[args.only]}
    except Problem as exc:
        items = {"_config": exc}
    args.reports.mkdir(parents=True, exist_ok=True)
    details = args.reports / "mirrors"
    details.mkdir(exist_ok=True)
    results = []
    suite = ET.Element("testsuite", name="GitMirror", tests=str(len(items)))
    for name, task in items.items():
        result = dict(name=name, mode=args.mode, **one(task, args.mode))
        results.append(result)
        status = result["status"]
        case = ET.SubElement(suite, "testcase", classname="mirror", name=name)
        if status in BAD:
            ET.SubElement(case, "failure", message=result["error"]).text = result["error"]
        if status == "paused":
            ET.SubElement(case, "skipped")
        print(f"{name}: {status}; changes={len(result.get('changes', []))}; "
              f"retained={len(result.get('retained', []))}; attempts={result.get('attempts', 0)} "
              f"{result.get('error', '')}", flush=True)
        (details / (name + ".json")).write_text(json.dumps(result, indent=2) + "\n")
    failures = sum(r["status"] in BAD for r in results)
    summary = dict(time=datetime.now(timezone.utc).isoformat(), mode=args.mode,
                   total=len(results), failures=failures, results=results)
    (args.reports / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    suite.set("failures", str(failures))
    ET.ElementTree(suite).write(args.reports / "junit.xml", encoding="utf-8", xml_declaration=True)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
