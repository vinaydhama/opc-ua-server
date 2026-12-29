"""Runtime settings, atomic JSON imports, logging control, and OPC UA server hot-restart."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .client_traffic_log import ClientTrafficLog
from .da_adapter import export_da_proxy_map
from .opc_server import OpcUaSimulatorServer
from .scenario_engine import ScenarioEngine
from .scenario_validator import load_scenario_file, save_scenario_file
from .tag_store import TagStore, TagStoreError, load_project_mapping

LOGGER = logging.getLogger("opcua_sim.runtime")
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def validate_opcua_endpoint(endpoint: str) -> str:
    """Validate an opc.tcp://host:port/path URL and catch missing colons or invalid ports."""
    ep = str(endpoint or "").strip()
    if not ep.startswith("opc.tcp://"):
        raise ValueError(f"OPC UA endpoint must start with 'opc.tcp://', got {ep!r}")
    parsed = urlsplit(ep)
    if not parsed.hostname:
        raise ValueError(f"OPC UA endpoint is missing a valid host/IP: {ep!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"OPC UA endpoint has an invalid port in {ep!r}: {exc}") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError(
            f"OPC UA endpoint is missing a valid ':port' (check for a missing ':' between IP and port, e.g. "
            f"opc.tcp://10.108.254.193:4840/HMIHelperUA/server/): got {ep!r}"
        )
    return ep


def apply_log_level(level_name: str) -> str:
    """Apply log level immediately to simulator loggers (and asyncua on DEBUG)."""
    level = str(level_name or "INFO").upper()
    if level not in VALID_LOG_LEVELS:
        raise ValueError(f"Invalid log_level {level_name!r}; expected one of {', '.join(VALID_LOG_LEVELS)}")
    numeric = getattr(logging, level)
    logging.getLogger().setLevel(numeric)
    logging.getLogger("opcua_sim").setLevel(numeric)
    logging.getLogger("asyncua").setLevel(logging.DEBUG if level == "DEBUG" else logging.WARNING)
    return level


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    tmp_path.replace(path)


def resolve_path(base: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    return p if p.is_absolute() else (base / p)


class SimulatorRuntime:
    """Coordinates live config updates, Plugs/Scenarios JSON imports, and OPC UA restarts."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        config_path: Path,
        base_dir: Path,
        tag_store: TagStore,
        mapping: dict[str, Any],
        scenario_doc: dict[str, Any],
        opc_server: OpcUaSimulatorServer,
        engine: ScenarioEngine,
        traffic_log: ClientTrafficLog | None = None,
    ) -> None:
        self.config = dict(config)
        self.config.setdefault("log_level", "INFO")
        self.config.setdefault("log_dir", "logs")
        self.config.setdefault("tags_file", "config/tags.json")
        self.config.setdefault("mapping_file", "config/project_mapping.json")
        self.config.setdefault("scenarios_file", "scenarios/sgp_scenarios.json")
        self.config.setdefault("time_scale", 1.0)
        self.config.setdefault("enable_opc_da_proxy_map", True)
        self.config.setdefault("remote_servers", {})
        self.config_path = config_path
        self.base_dir = base_dir

        self.tag_store = tag_store
        self.mapping = mapping
        self.scenario_doc = scenario_doc
        self.opc_server = opc_server
        self.engine = engine
        self.traffic_log = traffic_log or opc_server.traffic_log
        self.web_server: Any = None
        self._restart_lock = asyncio.Lock()

    def _tags_path(self) -> Path:
        return resolve_path(self.base_dir, str(self.config.get("tags_file", "config/tags.json")))

    def _mapping_path(self) -> Path:
        return resolve_path(self.base_dir, str(self.config.get("mapping_file", "config/project_mapping.json")))

    def _scenarios_path(self) -> Path:
        return resolve_path(self.base_dir, str(self.config.get("scenarios_file", "scenarios/sgp_scenarios.json")))

    def _log_dir(self) -> Path:
        return resolve_path(self.base_dir, str(self.config.get("log_dir", "logs")))

    def save_config(self) -> None:
        atomic_write_json(self.config_path, self.config)

    def get_settings(self) -> dict[str, Any]:
        return {
            "configFile": str(self.config_path),
            "endpoint": self.config.get("endpoint", "opc.tcp://0.0.0.0:4840/freeopcua/server/"),
            "server_name": self.config.get("server_name", "OPC UA HMI Test Simulator"),
            "application_uri": self.config.get("application_uri", "urn:opcua:hmi-simulator:server"),
            "namespace_uri": self.config.get("namespace_uri", "urn:opcua:hmi-simulator"),
            "web_host": self.config.get("web_host", "127.0.0.1"),
            "web_port": int(self.config.get("web_port", 8080)),
            "log_level": str(self.config.get("log_level", "INFO")).upper(),
            "log_dir": str(self.config.get("log_dir", "logs")),
            "resolvedLogDir": str(self._log_dir()),
            "tags_file": str(self.config.get("tags_file", "config/tags.json")),
            "resolvedTagsFile": str(self._tags_path()),
            "mapping_file": str(self.config.get("mapping_file", "config/project_mapping.json")),
            "scenarios_file": str(self.config.get("scenarios_file", "scenarios/sgp_scenarios.json")),
            "resolvedScenariosFile": str(self._scenarios_path()),
            "time_scale": float(self.config.get("time_scale", 1.0)),
            "speed": round(1.0 / float(self.config.get("time_scale", 1.0)), 4),
            "enable_opc_da_proxy_map": bool(self.config.get("enable_opc_da_proxy_map", True)),
            "remote_servers": dict(self.config.get("remote_servers") or {}),
            "validLogLevels": list(VALID_LOG_LEVELS),
            "tagCount": len(self.tag_store.list_defs()),
            "schemaVersion": self.tag_store.schema_version,
            "scenarioCount": len(self.scenario_doc.get("scenarios", {})),
            "sequenceCount": len(self.scenario_doc.get("sequences", {})),
        }

    def _sync_web_refs(self) -> None:
        if self.web_server is None:
            return
        self.web_server.tag_store = self.tag_store
        self.web_server.scenarios_path = self._scenarios_path()
        self.web_server.opc_endpoint = str(self.config["endpoint"])
        self.web_server.namespace_uri = str(self.config.get("namespace_uri", "urn:opcua:hmi-simulator"))
        self.web_server.get_namespace_index = lambda: self.opc_server.ns_idx

    async def update_settings(self, updates: dict[str, Any], *, apply_restart: bool = False) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("Settings payload must be a JSON object")

        restart_keys = ("endpoint", "server_name", "application_uri", "namespace_uri", "tags_file", "mapping_file")
        restart_required = False
        new_cfg = dict(self.config)

        if "endpoint" in updates:
            ep = validate_opcua_endpoint(str(updates["endpoint"]))
            if ep != new_cfg.get("endpoint"):
                restart_required = True
            new_cfg["endpoint"] = ep

        if "log_level" in updates:
            lvl = apply_log_level(str(updates["log_level"]))
            new_cfg["log_level"] = lvl

        if "log_dir" in updates:
            ld = str(updates["log_dir"]).strip()
            if not ld:
                raise ValueError("log_dir cannot be empty")
            new_cfg["log_dir"] = ld
            resolved_ld = resolve_path(self.base_dir, ld)
            resolved_ld.mkdir(parents=True, exist_ok=True)
            self.engine.reload(log_dir=resolved_ld)
            self.traffic_log.set_log_dir(resolved_ld)

        for str_key in ("server_name", "application_uri", "namespace_uri", "tags_file", "mapping_file", "scenarios_file"):
            if str_key in updates:
                val = str(updates[str_key]).strip()
                if not val:
                    raise ValueError(f"{str_key} cannot be empty")
                if str_key in restart_keys and val != new_cfg.get(str_key):
                    restart_required = True
                new_cfg[str_key] = val

        if "speed" in updates:
            sp = float(updates["speed"])
            if sp <= 0:
                raise ValueError("speed must be > 0 (e.g. 0.5 for 2x slow motion, 2.0 for 2x faster)")
            ts = round(1.0 / sp, 6)
            new_cfg["time_scale"] = ts
            self.engine.time_scale = max(0.01, ts)
        elif "time_scale" in updates:
            ts = float(updates["time_scale"])
            if ts <= 0:
                raise ValueError("time_scale must be > 0")
            new_cfg["time_scale"] = ts
            self.engine.time_scale = max(0.01, ts)

        if "enable_opc_da_proxy_map" in updates:
            new_cfg["enable_opc_da_proxy_map"] = bool(updates["enable_opc_da_proxy_map"])

        if "remote_servers" in updates:
            rs_raw = updates["remote_servers"]
            if not isinstance(rs_raw, dict):
                raise ValueError("remote_servers must be a JSON object mapping name -> profile")
            clean_rs: dict[str, dict[str, Any]] = {}
            for name, prof in rs_raw.items():
                key = str(name).strip()
                if not key:
                    raise ValueError("Remote server name cannot be empty")
                if isinstance(prof, str):
                    ep = prof.strip()
                    ns_uri = ""
                    timeout_s = 5.0
                elif isinstance(prof, dict):
                    ep = str(prof.get("endpoint") or "").strip()
                    ns_uri = str(prof.get("namespaceUri") or "").strip()
                    timeout_s = max(0.5, float(prof.get("timeoutSeconds", 5.0)))
                else:
                    raise ValueError(f"Invalid profile for remote server {key!r}")
                ep = validate_opcua_endpoint(ep)
                clean_rs[key] = {
                    "endpoint": ep,
                    "namespaceUri": ns_uri,
                    "timeoutSeconds": timeout_s,
                }
            new_cfg["remote_servers"] = clean_rs
            self.engine.reload(remote_servers=clean_rs)

        # Validate new scenarios_file immediately if changed (before persisting)
        if "scenarios_file" in updates and new_cfg["scenarios_file"] != self.config.get("scenarios_file"):
            sc_path = resolve_path(self.base_dir, new_cfg["scenarios_file"])
            if not sc_path.exists():
                raise ValueError(f"scenarios_file does not exist: {sc_path}")
            self.scenario_doc = load_scenario_file(sc_path)
            self.engine.reload(scenario_doc=self.scenario_doc)

        # Validate new tags_file immediately if changed (before persisting)
        if "tags_file" in updates and new_cfg["tags_file"] != self.config.get("tags_file"):
            tg_path = resolve_path(self.base_dir, new_cfg["tags_file"])
            if not tg_path.exists():
                raise ValueError(f"tags_file does not exist: {tg_path}")
            TagStore.from_json_file(tg_path)  # dry-validate

        self.config = new_cfg
        self.save_config()
        self._sync_web_refs()

        restarted = False
        if apply_restart:
            await self.restart_opc_server()
            restarted = True
            restart_required = False

        return {
            "saved": True,
            "restarted": restarted,
            "restartRequired": restart_required,
            "settings": self.get_settings(),
        }

    async def restart_opc_server(self) -> dict[str, Any]:
        """Stop old OPC UA server, reload tags/mapping from disk, and start new server."""
        async with self._restart_lock:
            self.engine.stop()
            tags_path = self._tags_path()
            mapping_path = self._mapping_path()
            log_dir = self._log_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            self.traffic_log.set_log_dir(log_dir)

            new_store = TagStore.from_json_file(tags_path)
            base_mapping = load_project_mapping(mapping_path) if mapping_path.exists() else {"equipment": {}, "routes": {}}
            new_mapping = new_store.merge_equipment_mapping(base_mapping)

            new_opc = OpcUaSimulatorServer(
                tag_store=new_store,
                endpoint=str(self.config["endpoint"]),
                server_name=str(self.config.get("server_name", "OPC UA HMI Test Simulator")),
                application_uri=str(self.config.get("application_uri", "urn:opcua:hmi-simulator:server")),
                namespace_uri=str(self.config.get("namespace_uri", "urn:opcua:hmi-simulator")),
                traffic_log=self.traffic_log,
            )
            await new_opc.init()

            old_opc = self.opc_server
            await old_opc.stop()

            self.tag_store = new_store
            self.mapping = new_mapping
            self.opc_server = new_opc
            self.engine.reload(tag_store=new_store, mapping=new_mapping, log_dir=log_dir)
            self._sync_web_refs()

            await new_opc.start()
            if self.config.get("enable_opc_da_proxy_map", True):
                export_da_proxy_map(
                    new_store,
                    str(self.config["endpoint"]),
                    str(self.config.get("namespace_uri", "urn:opcua:hmi-simulator")),
                    new_opc.ns_idx,
                    log_dir / "opc_da_proxy_map.json",
                )

            LOGGER.info(
                "OPC UA server restarted at %s (ns=%d, tags=%d)",
                self.config["endpoint"],
                new_opc.ns_idx,
                len(new_store.list_defs()),
            )
            return {
                "restarted": True,
                "endpoint": str(self.config["endpoint"]),
                "namespaceIndex": new_opc.ns_idx,
                "schemaSummary": new_store.schema_summary(),
            }

    async def import_tags_json(
        self,
        raw_doc: dict[str, Any],
        *,
        target_path: str | None = None,
        restart_opc: bool = True,
    ) -> dict[str, Any]:
        """Validate a Plugs/Tags JSON (v1 or v2), write atomically, and optionally hot-restart OPC UA."""
        try:
            validated_store = TagStore.from_dict(raw_doc, source_label="imported tags JSON")
        except TagStoreError as exc:
            raise ValueError(str(exc)) from exc

        rel_target = (target_path or str(self.config.get("tags_file", "config/tags.json"))).strip()
        abs_target = resolve_path(self.base_dir, rel_target)
        atomic_write_json(abs_target, raw_doc)

        if target_path:
            self.config["tags_file"] = rel_target
            self.save_config()

        restarted = False
        if restart_opc:
            await self.restart_opc_server()
            restarted = True
        else:
            mapping_path = self._mapping_path()
            base_mapping = load_project_mapping(mapping_path) if mapping_path.exists() else {"equipment": {}, "routes": {}}
            self.tag_store = validated_store
            self.mapping = validated_store.merge_equipment_mapping(base_mapping)
            self.engine.reload(tag_store=validated_store, mapping=self.mapping)
            self._sync_web_refs()

        return {
            "imported": True,
            "path": str(abs_target),
            "restarted": restarted,
            "schemaSummary": validated_store.schema_summary(),
        }

    def import_scenarios_json(
        self,
        raw_doc: dict[str, Any],
        *,
        mode: str = "replace",
        target_path: str | None = None,
    ) -> dict[str, Any]:
        """Validate and import a scenarios JSON file (replace or merge) and hot-reload engine."""
        if not isinstance(raw_doc, dict):
            raise ValueError("Expected a JSON object for scenarios")
        if raw_doc.get("schemaVersion") != 1:
            raise ValueError(f"Unsupported schemaVersion {raw_doc.get('schemaVersion')!r} (expected 1)")
        sequences = raw_doc.get("sequences")
        scenarios = raw_doc.get("scenarios")
        if not isinstance(sequences, dict) or not isinstance(scenarios, dict):
            raise ValueError("Scenarios JSON must contain 'sequences' and 'scenarios' objects")

        mode_norm = str(mode or "replace").lower()
        if mode_norm not in ("replace", "merge"):
            raise ValueError(f"Unsupported import mode {mode!r} (use 'replace' or 'merge')")

        if mode_norm == "merge":
            merged = {
                **self.scenario_doc,
                "schemaVersion": 1,
                "sequences": {**(self.scenario_doc.get("sequences") or {}), **sequences},
                "scenarios": {**(self.scenario_doc.get("scenarios") or {}), **scenarios},
            }
            doc_to_save = merged
        else:
            doc_to_save = {**raw_doc, "schemaVersion": 1}

        rel_target = (target_path or str(self.config.get("scenarios_file", "scenarios/sgp_scenarios.json"))).strip()
        abs_target = resolve_path(self.base_dir, rel_target)
        save_scenario_file(abs_target, doc_to_save)

        if target_path:
            self.config["scenarios_file"] = rel_target
            self.save_config()

        self.scenario_doc = doc_to_save
        self.engine.reload(scenario_doc=doc_to_save)
        self._sync_web_refs()

        return {
            "imported": True,
            "mode": mode_norm,
            "path": str(abs_target),
            "importedScenarioCount": len(scenarios),
            "importedSequenceCount": len(sequences),
            "totalScenarioCount": len(doc_to_save["scenarios"]),
            "totalSequenceCount": len(doc_to_save["sequences"]),
        }
