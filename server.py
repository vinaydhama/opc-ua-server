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

from simulator.client_traffic_log import ClientTrafficLog
from simulator.da_adapter import export_da_proxy_map
from simulator.opc_server import OpcUaSimulatorServer
from simulator.runtime import SimulatorRuntime, apply_log_level, resolve_path, validate_opcua_endpoint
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


async def run_simulator(
    config: dict[str, Any],
    base_dir: Path,
    *,
    config_path: Path | None = None,
    enable_web: bool = True,
) -> None:
    cfg_path = config_path or (base_dir / "config.json")
    try:
        config["endpoint"] = validate_opcua_endpoint(str(config.get("endpoint", "")))
    except ValueError as exc:
        LOGGER.error("Invalid OPC UA endpoint in %s: %s", cfg_path, exc)
        raise SystemExit(1) from exc

    tags_path = resolve_path(base_dir, config.get("tags_file", "config/tags.json"))
    mapping_path = resolve_path(base_dir, config.get("mapping_file", "config/project_mapping.json"))
    scenarios_path = resolve_path(base_dir, config.get("scenarios_file", "scenarios/sgp_scenarios.json"))
    log_dir = resolve_path(base_dir, config.get("log_dir", "logs"))

    if config.get("log_level"):
        apply_log_level(str(config["log_level"]))

    tag_store = TagStore.from_json_file(tags_path)
    base_mapping = load_project_mapping(mapping_path) if mapping_path.exists() else {"equipment": {}, "routes": {}}
    mapping = tag_store.merge_equipment_mapping(base_mapping)
    scenario_doc = load_scenario_file(scenarios_path)
    traffic_log = ClientTrafficLog(log_dir=log_dir)

    opc_server = OpcUaSimulatorServer(
        tag_store=tag_store,
        endpoint=config["endpoint"],
        server_name=config.get("server_name", "OPC UA HMI Test Simulator"),
        application_uri=config.get("application_uri", "urn:opcua:hmi-simulator:server"),
        namespace_uri=config.get("namespace_uri", "urn:opcua:hmi-simulator"),
        traffic_log=traffic_log,
    )
    await opc_server.init()

    engine = ScenarioEngine(
        tag_store=tag_store,
        mapping=mapping,
        scenario_doc=scenario_doc,
        log_dir=log_dir,
        time_scale=float(config.get("time_scale", 1.0)),
        remote_servers=config.get("remote_servers") if isinstance(config.get("remote_servers"), dict) else {},
    )

    runtime = SimulatorRuntime(
        config=config,
        config_path=cfg_path,
        base_dir=base_dir,
        tag_store=tag_store,
        mapping=mapping,
        scenario_doc=scenario_doc,
        opc_server=opc_server,
        engine=engine,
        traffic_log=traffic_log,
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
            get_namespace_index=lambda: runtime.opc_server.ns_idx,
            runtime=runtime,
            traffic_log=traffic_log,
        )
        runtime.web_server = web_server

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await runtime.opc_server.start()
    if config.get("enable_opc_da_proxy_map", True):
        da_map_path = log_dir / "opc_da_proxy_map.json"
        export_da_proxy_map(
            tag_store,
            config["endpoint"],
            config.get("namespace_uri", "urn:opcua:hmi-simulator"),
            runtime.opc_server.ns_idx,
            da_map_path,
        )
    if web_server is not None:
        await web_server.start()

    client_url = str(config["endpoint"]).replace("opc.tcp://0.0.0.0:", "opc.tcp://127.0.0.1:")
    LOGGER.info("============================================================")
    LOGGER.info("%s Ready", config.get("server_name", "OPC UA HMI Test Simulator"))
    LOGGER.info("OPC UA Bind     : %s (ns=%d)", config["endpoint"], runtime.opc_server.ns_idx)
    LOGGER.info("OPC UA Client   : %s (Security: None, Auth: Anonymous)", client_url)
    if web_server is not None:
        LOGGER.info("No-Code Editor  : http://%s:%d", web_server.host, web_server.port)
        LOGGER.info("Live Tags       : http://%s:%d/live-tags", web_server.host, web_server.port)
        LOGGER.info("Client Traffic  : http://%s:%d/client-logs", web_server.host, web_server.port)
        LOGGER.info("Settings Page   : http://%s:%d/settings", web_server.host, web_server.port)
        LOGGER.info("External API    : POST http://%s:%d/api/external/execute", web_server.host, web_server.port)
    LOGGER.info("Tags Loaded     : %d (%s)", len(tag_store.list_defs()), tags_path.name)
    LOGGER.info("Scenarios       : %d | Sequences: %d", len(scenario_doc.get("scenarios", {})), len(scenario_doc.get("sequences", {})))
    LOGGER.info("============================================================")

    try:
        await stop_event.wait()
    finally:
        engine.stop()
        if web_server is not None:
            await web_server.stop()
        await runtime.opc_server.stop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scripted OPC UA / DA Simulator for HMI Testing")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to config.json")
    parser.add_argument("--endpoint", type=str, default=None, help="Override OPC UA endpoint URL")
    parser.add_argument("--server-name", type=str, default=None, help="Override OPC UA server display name")
    parser.add_argument("--namespace-uri", type=str, default=None, help="Override OPC UA namespace URI")
    parser.add_argument("--tags", type=str, default=None, help="Override tags/plugs JSON path")
    parser.add_argument("--scenarios", type=str, default=None, help="Override scenarios JSON path")
    parser.add_argument("--log-dir", type=str, default=None, help="Override log directory path")
    parser.add_argument("--web-host", type=str, default=None, help="Override web editor host")
    parser.add_argument("--web-port", type=int, default=None, help="Override web editor port")
    parser.add_argument("--no-web", action="store_true", help="Disable the web no-code editor")
    parser.add_argument("--time-scale", type=float, default=None, help="Scenario delay multiplier (e.g. 2.0 = 0.5x slow, 0.1 = 10x fast)")
    parser.add_argument("--log-level", default=None, choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config(args.config)
    effective_level = str(args.log_level or config.get("log_level") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, effective_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if effective_level != "DEBUG":
        logging.getLogger("asyncua").setLevel(logging.WARNING)
    config["log_level"] = effective_level

    if args.endpoint:
        config["endpoint"] = args.endpoint
    if args.server_name:
        config["server_name"] = args.server_name
    if args.namespace_uri:
        config["namespace_uri"] = args.namespace_uri
    if args.tags:
        config["tags_file"] = args.tags
    if args.scenarios:
        config["scenarios_file"] = args.scenarios
    if args.log_dir:
        config["log_dir"] = args.log_dir
    if args.web_host:
        config["web_host"] = args.web_host
    if args.web_port is not None:
        config["web_port"] = args.web_port
    if args.time_scale is not None:
        config["time_scale"] = args.time_scale

    try:
        asyncio.run(
            run_simulator(
                config,
                args.config.resolve().parent,
                config_path=args.config.resolve(),
                enable_web=not args.no_web,
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
