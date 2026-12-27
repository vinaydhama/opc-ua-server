#!/usr/bin/env python3
"""
Standalone Python scenario runner CLI (SIM-05, SIM-06, SIM-08).

Supports:
  - Listing scenarios and reusable sequences
  - Pre-run validation and flattened execution preview (before any tag changes)
  - Executing against a live running simulator via HTTP API (--api http://127.0.0.1:8080)
  - Or executing standalone against local config/TagStore (dry-run / automated CI)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from simulator.scenario_engine import ScenarioEngine
from simulator.scenario_validator import load_scenario_file
from simulator.tag_store import TagStore, load_project_mapping

BASE_DIR = Path(__file__).parent


def http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"error": body}


def print_validation(res: dict[str, Any]) -> None:
    if res["valid"]:
        print(f"VALID: '{res['scenario']}' ({len(res['preview'])} expanded steps, ~{res['totalEstimatedDelayMs']} ms delay)")
    else:
        print(f"INVALID: '{res['scenario']}' ({res['issueCount']} issue(s))")
        for issue in res["issues"]:
            step_txt = f" step #{issue['step']}" if issue.get("step") else ""
            print(f"  - [{issue['code']}] {issue['location']}{step_txt}: {issue['message']}")
    if res["preview"]:
        print("\nExecution preview:")
        for p in res["preview"]:
            delay = f" [{p['delayMs']} ms]" if p.get("delayMs") is not None else ""
            print(f"  {p['order']:>3}. ({p['source']} #{p['step']}) {p['summary']}{delay}")


async def run_remote(api_base: str, scenario: str, args_dict: dict[str, Any], time_scale: float | None, no_reset: bool) -> int:
    api_base = api_base.rstrip("/")
    code, res = http_json(
        f"{api_base}/api/scenarios/start",
        method="POST",
        payload={
            "scenario": scenario,
            "args": args_dict,
            "resetFirst": not no_reset,
            "timeScale": time_scale,
        },
    )
    if code >= 400:
        if "validation" in res:
            print_validation(res["validation"])
        else:
            print(f"ERROR ({code}): {res.get('error', res)}")
        return 1

    print_validation(res["validation"])
    print("\nRunning scenario on live simulator...")
    seen = 0
    while True:
        _, st = http_json(f"{api_base}/api/status")
        _, log_res = http_json(f"{api_base}/api/logs?since={seen}")
        for entry in log_res.get("logs", []):
            print(f"  [{entry['timestamp']}] {entry['status'].upper():7s} {entry['op']:10s} {entry['message']}")
        seen = log_res.get("total", seen)
        status = st["engine"]["status"]
        if status != "running":
            print(f"\nFinal status: {status}")
            return 0 if status == "passed" else 1
        await asyncio.sleep(0.25)


async def run_local(
    tags_path: Path,
    mapping_path: Path,
    scenarios_path: Path,
    scenario: str,
    args_dict: dict[str, Any],
    time_scale: float,
    no_reset: bool,
    log_dir: Path | None,
) -> int:
    store = TagStore.from_json_file(tags_path)
    mapping = load_project_mapping(mapping_path)
    doc = load_scenario_file(scenarios_path)
    engine = ScenarioEngine(store, mapping, doc, log_dir=log_dir, time_scale=time_scale)
    val, status = await engine.run_to_completion(scenario, args_dict, reset_first=not no_reset)
    print_validation(val.to_dict())
    print("\nRun log:")
    for entry in engine.logs:
        print(f"  [{entry.timestamp}] {entry.status.upper():7s} {entry.op:10s} {entry.message}")
    print(f"\nFinal status: {status}")
    return 0 if status == "passed" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate, preview, or run JSON HMI test scenarios")
    parser.add_argument("--tags", type=Path, default=BASE_DIR / "config/tags.json")
    parser.add_argument("--mapping", type=Path, default=BASE_DIR / "config/project_mapping.json")
    parser.add_argument("--scenarios", type=Path, default=BASE_DIR / "scenarios/default_scenarios.json")
    parser.add_argument("--log-dir", type=Path, default=BASE_DIR / "logs")
    parser.add_argument("--api", type=str, default=None, help="Run against a live simulator web API (e.g. http://127.0.0.1:8080)")
    parser.add_argument("--list", action="store_true", help="List available scenarios and sequences")
    parser.add_argument("--validate", type=str, metavar="SCENARIO", help="Validate and preview a scenario without executing")
    parser.add_argument("--run", type=str, metavar="SCENARIO", help="Execute a scenario")
    parser.add_argument("--args", type=str, default="{}", help="JSON object of scenario parameters")
    parser.add_argument("--time-scale", type=float, default=1.0, help="Delay scale multiplier (e.g. 0.1 = 10x faster)")
    parser.add_argument("--no-reset", action="store_true", help="Do not reset tags to initial values before running")
    args = parser.parse_args()

    args_dict = json.loads(args.args)

    if args.list:
        doc = load_scenario_file(args.scenarios)
        print("Scenarios:")
        for name in sorted(doc.get("scenarios", {})):
            print(f"  - {name}")
        print("Reusable Sequences:")
        for name, seq in sorted(doc.get("sequences", {}).items()):
            params = ", ".join(f"{k}: {v}" for k, v in (seq.get("parameters") or {}).items())
            print(f"  - {name}({params})")
        return

    if args.validate:
        if args.api:
            _, res = http_json(
                f"{args.api.rstrip('/')}/api/scenarios/validate",
                method="POST",
                payload={"scenario": args.validate, "args": args_dict},
            )
        else:
            store = TagStore.from_json_file(args.tags)
            mapping = load_project_mapping(args.mapping)
            doc = load_scenario_file(args.scenarios)
            engine = ScenarioEngine(store, mapping, doc)
            res = engine.validate(args.validate, args_dict).to_dict()
        print_validation(res)
        sys.exit(0 if res.get("valid") else 1)

    if args.run:
        if args.api:
            rc = asyncio.run(run_remote(args.api, args.run, args_dict, args.time_scale, args.no_reset))
        else:
            rc = asyncio.run(run_local(args.tags, args.mapping, args.scenarios, args.run, args_dict, args.time_scale, args.no_reset, args.log_dir))
        sys.exit(rc)

    parser.print_help()


if __name__ == "__main__":
    main()
