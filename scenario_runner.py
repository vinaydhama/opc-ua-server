#!/usr/bin/env python3
"""
Standalone Python scenario runner CLI (SIM-05, SIM-06, SIM-08).

Supports:
  - Listing scenarios and reusable sequences
  - Pre-run validation, affected plugs/tags publishing, and flattened preview
  - Exporting affected scenario tags as OPC UA NodeSet2 XML or client JSON (--export-opcua)
  - Executing against a live running simulator via HTTP API (--api http://127.0.0.1:8080)
  - Pausing, resuming, and stopping a live scenario (--pause, --resume, --stop)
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

from simulator.opcua_export import export_opcua_client_json_bytes, export_opcua_nodeset_xml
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

    affected_plugs = res.get("affectedPlugs") or []
    affected_tags = res.get("affectedTags") or []
    if affected_plugs:
        print(f"\nAffected plugs ({len(affected_plugs)}):")
        for p in affected_plugs:
            ops = ",".join(p.get("ops") or [])
            print(f"  - {p['equipment']}.{p['plug']} -> {p['tagId']} ({ops})")
    if affected_tags:
        print(f"\nAffected tags ({len(affected_tags)}):")
        for tid in affected_tags:
            print(f"  - {tid}")

    if res["preview"]:
        print("\nExecution preview:")
        for p in res["preview"]:
            delay = f" [{p['delayMs']} ms]" if p.get("delayMs") is not None else ""
            print(f"  {p['order']:>3}. ({p['source']} #{p['step']}) {p['summary']}{delay}")


def write_opcua_export(
    output_path: Path,
    fmt: str | None,
    store: TagStore,
    endpoint: str,
    namespace_uri: str,
    namespace_index: int,
    scenario_name: str,
    affected_tags: list[str],
    affected_plugs: list[dict[str, Any]],
) -> None:
    resolved_fmt = (fmt or output_path.suffix.lstrip(".") or "xml").lower()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if resolved_fmt == "json":
        payload = export_opcua_client_json_bytes(
            tag_store=store,
            endpoint=endpoint,
            namespace_uri=namespace_uri,
            namespace_index=namespace_index,
            tag_ids=affected_tags or None,
            scenario_name=scenario_name,
            affected_plugs=affected_plugs,
        )
    elif resolved_fmt == "xml":
        payload = export_opcua_nodeset_xml(
            tag_store=store,
            endpoint=endpoint,
            namespace_uri=namespace_uri,
            tag_ids=affected_tags or None,
            scenario_name=scenario_name,
        )
    else:
        raise ValueError(f"Unsupported export format: {resolved_fmt!r} (use 'xml' or 'json')")
    output_path.write_bytes(payload)
    print(f"\nExported {len(affected_tags)} OPC UA tag(s) to {output_path} ({resolved_fmt.upper()})")


async def run_remote(
    api_base: str,
    scenario: str,
    args_dict: dict[str, Any],
    time_scale: float | None,
    no_reset: bool,
) -> int:
    api_base = api_base.rstrip("/")
    code, res = http_json(
        f"{api_base}/api/scenarios/start",
        method="POST",
        payload={
            "scenario": scenario,
            "args": args_dict,
            "resetFirst": not no_reset,
            "timeScale": time_scale,
            "restartIfRunning": True,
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
        if status not in ("running", "paused"):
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
    export_path: Path | None,
    export_fmt: str | None,
) -> int:
    store = TagStore.from_json_file(tags_path)
    base_mapping = load_project_mapping(mapping_path) if mapping_path.exists() else {"equipment": {}, "routes": {}}
    mapping = store.merge_equipment_mapping(base_mapping)
    doc = load_scenario_file(scenarios_path)
    engine = ScenarioEngine(store, mapping, doc, log_dir=log_dir, time_scale=time_scale)
    val, status = await engine.run_to_completion(scenario, args_dict, reset_first=not no_reset)
    print_validation(val.to_dict())
    print("\nRun log:")
    for entry in engine.logs:
        print(f"  [{entry.timestamp}] {entry.status.upper():7s} {entry.op:10s} {entry.message}")
    print(f"\nFinal status: {status}")
    if export_path is not None and val.valid:
        write_opcua_export(
            export_path, export_fmt, store,
            "opc.tcp://127.0.0.1:4840/freeopcua/server/",
            "urn:opcua:hmi-simulator", 2,
            scenario, val.affected_tags, val.affected_plugs,
        )
    return 0 if status == "passed" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate, preview, export, or run JSON HMI test scenarios")
    parser.add_argument("--tags", type=Path, default=BASE_DIR / "config/tags.json")
    parser.add_argument("--mapping", type=Path, default=BASE_DIR / "config/project_mapping.json")
    parser.add_argument("--scenarios", type=Path, default=BASE_DIR / "scenarios/default_scenarios.json")
    parser.add_argument("--log-dir", type=Path, default=BASE_DIR / "logs")
    parser.add_argument("--api", type=str, default=None, help="Live simulator web API (e.g. http://127.0.0.1:8080)")
    parser.add_argument("--list", action="store_true", help="List available scenarios and sequences")
    parser.add_argument("--validate", type=str, metavar="SCENARIO", help="Validate, preview, and publish affected plugs")
    parser.add_argument("--run", type=str, metavar="SCENARIO", help="Execute a scenario")
    parser.add_argument("--pause", action="store_true", help="Pause running scenario on live simulator (--api)")
    parser.add_argument("--resume", action="store_true", help="Resume paused scenario on live simulator (--api)")
    parser.add_argument("--stop", action="store_true", help="Stop scenario on live simulator (--api)")
    parser.add_argument("--export-opcua", type=Path, default=None, metavar="PATH", help="Export affected tags to NodeSet2 XML or client JSON")
    parser.add_argument("--export-format", choices=["xml", "json"], default=None, help="Override export format")
    parser.add_argument("--args", type=str, default="{}", help="JSON object of scenario parameters")
    parser.add_argument("--time-scale", type=float, default=1.0, help="Delay scale multiplier (e.g. 2.0 = 0.5x slow motion, 0.1 = 10x faster)")
    parser.add_argument("--speed", type=float, default=None, help="Playback speed (e.g. 0.5 = 2x slow motion, 1.0 = real-time, 2.0 = 2x faster)")
    parser.add_argument("--no-reset", action="store_true", help="Do not reset tags to initial values before running")
    args = parser.parse_args()

    if args.speed is not None:
        if args.speed <= 0:
            print("ERROR: --speed must be > 0 (e.g. 0.5 for 2x slow motion)")
            sys.exit(1)
        args.time_scale = 1.0 / args.speed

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

    if args.pause or args.resume or args.stop:
        if not args.api:
            print("ERROR: --pause, --resume, and --stop require --api")
            sys.exit(1)
        action = "pause" if args.pause else ("resume" if args.resume else "stop")
        code, res = http_json(f"{args.api.rstrip('/')}/api/scenarios/{action}", method="POST")
        print(json.dumps(res, indent=2))
        sys.exit(0 if code < 400 else 1)

    if args.validate:
        if args.api:
            _, res = http_json(
                f"{args.api.rstrip('/')}/api/scenarios/validate",
                method="POST",
                payload={"scenario": args.validate, "args": args_dict, "publishFocus": True},
            )
            print_validation(res)
            if args.export_opcua and res.get("valid"):
                store = TagStore.from_json_file(args.tags)
                _, st = http_json(f"{args.api.rstrip('/')}/api/status")
                write_opcua_export(
                    args.export_opcua, args.export_format, store,
                    st["opcuaEndpoint"], st["namespaceUri"], st["namespaceIndex"],
                    args.validate, res.get("affectedTags") or [], res.get("affectedPlugs") or [],
                )
        else:
            store = TagStore.from_json_file(args.tags)
            base_mapping = load_project_mapping(args.mapping) if args.mapping.exists() else {"equipment": {}, "routes": {}}
            mapping = store.merge_equipment_mapping(base_mapping)
            doc = load_scenario_file(args.scenarios)
            engine = ScenarioEngine(store, mapping, doc, log_dir=args.log_dir)
            val_obj = engine.validate(args.validate, args_dict, publish_focus=True)
            res = val_obj.to_dict()
            print_validation(res)
            if args.export_opcua and val_obj.valid:
                write_opcua_export(
                    args.export_opcua, args.export_format, store,
                    "opc.tcp://127.0.0.1:4840/freeopcua/server/",
                    "urn:opcua:hmi-simulator", 2,
                    args.validate, val_obj.affected_tags, val_obj.affected_plugs,
                )
        sys.exit(0 if res.get("valid") else 1)

    if args.run:
        if args.api:
            rc = asyncio.run(run_remote(args.api, args.run, args_dict, args.time_scale, args.no_reset))
            if args.export_opcua and rc == 0:
                store = TagStore.from_json_file(args.tags)
                _, aff = http_json(f"{args.api.rstrip('/')}/api/scenarios/affected")
                _, st = http_json(f"{args.api.rstrip('/')}/api/status")
                write_opcua_export(
                    args.export_opcua, args.export_format, store,
                    st["opcuaEndpoint"], st["namespaceUri"], st["namespaceIndex"],
                    args.run, aff.get("affectedTags") or [], aff.get("affectedPlugs") or [],
                )
        else:
            rc = asyncio.run(run_local(
                args.tags, args.mapping, args.scenarios, args.run, args_dict,
                args.time_scale, args.no_reset, args.log_dir, args.export_opcua, args.export_format,
            ))
        sys.exit(rc)

    parser.print_help()


if __name__ == "__main__":
    main()
