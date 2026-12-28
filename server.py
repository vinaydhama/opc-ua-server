#!/usr/bin/env python3
"""
Scripted OPC UA / DA Simulator for HMI Testing.

Starts:
  1. Shared TagStore loaded from config/tags.json (OPC-03)
  2. asyncua 3.x OPC UA server exposing the tags with ro/rw enforcement (OPC-01)
  3. Safe JSON Scenario Engine (SIM-01..SIM-06, SIM-08)
  4. Zero-dependency Web UI No-Code Step Editor & REST API (SIM-07)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
from pathlib import Path
from typing import Any

from simulator.da_adapter import export_da_proxy_map
from simulator.opc_server import OpcUaSimulatorServer
from simulator.scenario_engine import ScenarioEngine
from simulator.scenario_validator import load_scenario_file
from simulator.tag_store import TagStore, load_project_mapping
from simulator.web_server import SimulatorWebServer

LOGGER = logging.getLogger("opcua_sim")
BASE_DIR = Path(__file__).parent
DEFAULT_CONFIG = BASE_DIR / "config.json"


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_path(base: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    return p if p.is_absolute() else (base / p)


async def run_simulator(config: dict[str, Any], base_dir: Path, *, enable_web: bool = True) -> None:
    tags_path = resolve_path(base_dir, config.get("tags_file", "config/tags.json"))
    mapping_path = resolve_path(base_dir, config.get("mapping_file", "config/project_mapping.json"))
    scenarios_path = resolve_path(base_dir, config.get("scenarios_file", "scenarios/default_scenarios.json"))
    log_dir = resolve_path(base_dir, config.get("log_dir", "logs"))

    tag_store = TagStore.from_json_file(tags_path)
    base_mapping = load_project_mapping(mapping_path) if mapping_path.exists() else {"equipment": {}, "routes": {}}
    mapping = tag_store.merge_equipment_mapping(base_mapping)
    scenario_doc = load_scenario_file(scenarios_path)

    opc_server = OpcUaSimulatorServer(
        tag_store=tag_store,
        endpoint=config["endpoint"],
        server_name=config.get("server_name", "OPC UA HMI Test Simulator"),
        application_uri=config.get("application_uri", "urn:opcua:hmi-simulator:server"),
        namespace_uri=config.get("namespace_uri", "urn:opcua:hmi-simulator"),
    )
    await opc_server.init()

    engine = ScenarioEngine(
        tag_store=tag_store,
        mapping=mapping,
        scenario_doc=scenario_doc,
        log_dir=log_dir,
        time_scale=float(config.get("time_scale", 1.0)),
    )

    web_server: SimulatorWebServer | None = None
    if enable_web:
        web_host = config.get("web_host", "127.0.0.1")
        web_port = int(config.get("web_port", 8080))
        web_server = SimulatorWebServer(
            host=web_host,
            port=web_port,
            web_dir=base_dir / "web",
            tag_store=tag_store,
            engine=engine,
            scenarios_path=scenarios_path,
            opc_endpoint=config["endpoint"],
            namespace_uri=config.get("namespace_uri", "urn:opcua:hmi-simulator"),
            get_namespace_index=lambda: opc_server.ns_idx,
        )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await opc_server.start()
    if config.get("enable_opc_da_proxy_map", True):
        da_map_path = log_dir / "opc_da_proxy_map.json"
        export_da_proxy_map(
            tag_store,
            config["endpoint"],
            config.get("namespace_uri", "urn:opcua:hmi-simulator"),
            opc_server.ns_idx,
            da_map_path,
        )
    if web_server is not None:
        await web_server.start()

    LOGGER.info("============================================================")
    LOGGER.info("OPC UA HMI Test Simulator Ready")
    LOGGER.info("OPC UA Endpoint : %s (ns=%d)", config["endpoint"], opc_server.ns_idx)
    if web_server is not None:
        LOGGER.info("No-Code Editor  : http://%s:%d", web_server.host, web_server.port)
    LOGGER.info("Tags Loaded     : %d (%s)", len(tag_store.list_defs()), tags_path.name)
    LOGGER.info("Scenarios       : %d | Sequences: %d", len(scenario_doc.get("scenarios", {})), len(scenario_doc.get("sequences", {})))
    LOGGER.info("============================================================")

    try:
        await stop_event.wait()
    finally:
        engine.stop()
        if web_server is not None:
            await web_server.stop()
        await opc_server.stop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scripted OPC UA / DA Simulator for HMI Testing")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to config.json")
    parser.add_argument("--endpoint", type=str, default=None, help="Override OPC UA endpoint URL")
    parser.add_argument("--web-host", type=str, default=None, help="Override web editor host")
    parser.add_argument("--web-port", type=int, default=None, help="Override web editor port")
    parser.add_argument("--no-web", action="store_true", help="Disable the web no-code editor")
    parser.add_argument("--time-scale", type=float, default=None, help="Scenario delay multiplier (e.g. 0.1 = 10x faster)")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if args.log_level != "DEBUG":
        logging.getLogger("asyncua").setLevel(logging.WARNING)

    config = load_config(args.config)
    if args.endpoint:
        config["endpoint"] = args.endpoint
    if args.web_host:
        config["web_host"] = args.web_host
    if args.web_port is not None:
        config["web_port"] = args.web_port
    if args.time_scale is not None:
        config["time_scale"] = args.time_scale

    try:
        asyncio.run(run_simulator(config, args.config.parent, enable_web=not args.no_web))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
