"""Lightweight zero-dependency asyncio HTTP API and No-Code Step Editor server (SIM-07, SIM-08)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .client_traffic_log import ClientTrafficLog
from .da_adapter import export_da_proxy_map
from .opcua_export import export_opcua_client_json_bytes, export_opcua_nodeset_xml
from .scenario_engine import ScenarioEngine
from .scenario_validator import save_scenario_file
from .tag_store import TagStore, TagStoreError

LOGGER = logging.getLogger("opcua_sim.web")

HTTP_REASONS = {
    200: "OK",
    202: "Accepted",
    204: "No Content",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    422: "Unprocessable Entity",
    500: "Internal Server Error",
}

MAX_BODY_BYTES = 25 * 1024 * 1024  # 25 MB for large schemaVersion 2 tags.json uploads


class SimulatorWebServer:
    """Serves the HTML no-code editor, settings page, and REST/external execution API over asyncio streams."""

    def __init__(
        self,
        host: str,
        port: int,
        web_dir: Path,
        tag_store: TagStore,
        engine: ScenarioEngine,
        scenarios_path: Path,
        opc_endpoint: str,
        namespace_uri: str,
        get_namespace_index: Any,
        runtime: Any = None,
        traffic_log: ClientTrafficLog | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.web_dir = web_dir
        self.tag_store = tag_store
        self.engine = engine
        self.scenarios_path = scenarios_path
        self.opc_endpoint = opc_endpoint
        self.namespace_uri = namespace_uri
        self.get_namespace_index = get_namespace_index
        self.runtime = runtime
        self.traffic_log = traffic_log or (runtime.traffic_log if runtime is not None else ClientTrafficLog())
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        LOGGER.info("Web editor & API listening at http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            LOGGER.info("Web server stopped.")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        try:
            head_text = raw_head.decode("iso-8859-1")
            lines = head_text.split("\r\n")
            request_line = lines[0].split(" ")
            if len(request_line) < 2:
                await self._send_json(writer, 400, {"error": "Malformed HTTP request"})
                return
            method, target = request_line[0].upper(), request_line[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            body = b""
            content_len = int(headers.get("content-length", "0") or "0")
            if content_len > 0:
                if content_len > MAX_BODY_BYTES:
                    await self._send_json(writer, 400, {"error": f"Payload too large (max {MAX_BODY_BYTES // (1024 * 1024)} MB)"})
                    return
                body = await asyncio.wait_for(reader.readexactly(content_len), timeout=30.0)

            parsed = urlsplit(target)
            path = parsed.path
            query = parse_qs(parsed.query)

            await self._dispatch(writer, method, path, query, body)
        except Exception as exc:
            LOGGER.exception("HTTP handler error")
            await self._send_json(writer, 500, {"error": str(exc)})
        finally:
            try:
                await writer.drain()
            except Exception:
                pass
            writer.close()

    async def _dispatch(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: bytes,
    ) -> None:
        if method == "OPTIONS":
            await self._send_raw(writer, 204, b"", "text/plain")
            return

        # Static HTML UI
        if method == "GET" and path in ("/", "/index.html"):
            index_file = self.web_dir / "index.html"
            if not index_file.exists():
                await self._send_json(writer, 404, {"error": "index.html not found"})
                return
            await self._send_raw(writer, 200, index_file.read_bytes(), "text/html; charset=utf-8")
            return

        if method == "GET" and path in ("/live-tags", "/live_tags.html"):
            live_file = self.web_dir / "live_tags.html"
            if not live_file.exists():
                await self._send_json(writer, 404, {"error": "live_tags.html not found"})
                return
            await self._send_raw(writer, 200, live_file.read_bytes(), "text/html; charset=utf-8")
            return

        if method == "GET" and path in ("/settings", "/settings.html"):
            settings_file = self.web_dir / "settings.html"
            if not settings_file.exists():
                await self._send_json(writer, 404, {"error": "settings.html not found"})
                return
            await self._send_raw(writer, 200, settings_file.read_bytes(), "text/html; charset=utf-8")
            return

        if method == "GET" and path in ("/client-logs", "/client_logs.html"):
            cl_file = self.web_dir / "client_logs.html"
            if not cl_file.exists():
                await self._send_json(writer, 404, {"error": "client_logs.html not found"})
                return
            await self._send_raw(writer, 200, cl_file.read_bytes(), "text/html; charset=utf-8")
            return

        if method == "GET" and path == "/api/tags":
            grp = (query.get("group") or [None])[0]
            eq = (query.get("equipment") or [None])[0]
            search = (query.get("search") or [None])[0]
            await self._send_json(writer, 200, {
                "schemaVersion": self.tag_store.schema_version,
                "totalTags": len(self.tag_store.list_defs()),
                "tags": self.tag_store.snapshot(group=grp, equipment=eq, search=search),
                "focusedScenario": self.engine.focused_scenario,
                "affectedTags": list(self.engine.affected_tags),
                "affectedPlugs": list(self.engine.affected_plugs),
            })
            return

        if method == "GET" and path == "/api/schema":
            include_unres = (query.get("includeUnresolved") or ["0"])[0] in ("1", "true", "yes")
            summary = self.tag_store.schema_summary()
            if include_unres:
                grp = (query.get("group") or [None])[0]
                unres = self.tag_store.unresolved_statuses
                if grp:
                    unres = [u for u in unres if u.get("equipmentType") == grp]
                summary["unresolvedStatuses"] = unres
            await self._send_json(writer, 200, summary)
            return

        if method == "GET" and path == "/api/tags/export":
            fmt = (query.get("format") or ["xml"])[0].lower()
            scope = (query.get("scope") or ["focused"])[0].lower()
            req_scenario = (query.get("scenario") or [None])[0]

            tag_ids: list[str] | None = None
            scenario_label: str | None = self.engine.focused_scenario
            affected_plugs: list[dict[str, Any]] = list(self.engine.affected_plugs)

            if req_scenario:
                val = self.engine.validate(str(req_scenario))
                scenario_label = str(req_scenario)
                affected_plugs = val.affected_plugs
                if scope != "all":
                    tag_ids = val.affected_tags
            elif scope != "all" and self.engine.affected_tags:
                tag_ids = list(self.engine.affected_tags)

            safe_label = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (scenario_label or "all_tags"))
            ns_idx = int(self.get_namespace_index())
            if fmt == "json":
                payload_bytes = export_opcua_client_json_bytes(
                    tag_store=self.tag_store,
                    endpoint=self.opc_endpoint,
                    namespace_uri=self.namespace_uri,
                    namespace_index=ns_idx,
                    tag_ids=tag_ids,
                    scenario_name=scenario_label if tag_ids else None,
                    affected_plugs=affected_plugs,
                )
                filename = f"opcua_tags_{safe_label}.json"
                await self._send_raw(
                    writer,
                    200,
                    payload_bytes,
                    "application/json; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                return

            if fmt == "xml":
                xml_bytes = export_opcua_nodeset_xml(
                    tag_store=self.tag_store,
                    endpoint=self.opc_endpoint,
                    namespace_uri=self.namespace_uri,
                    tag_ids=tag_ids,
                    scenario_name=scenario_label if tag_ids else None,
                )
                filename = f"opcua_nodeset_{safe_label}.xml"
                await self._send_raw(
                    writer,
                    200,
                    xml_bytes,
                    "application/xml; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                return

            await self._send_json(writer, 400, {"error": f"Unsupported export format {fmt!r} (use 'xml' or 'json')"})
            return

        if method == "POST" and path == "/api/tags/write":
            payload = self._parse_json(body)
            if payload is None or "tagId" not in payload or "value" not in payload:
                await self._send_json(writer, 400, {"error": "Required fields: tagId, value"})
                return
            enforce = bool(payload.get("enforceWritable", False))
            try:
                prev, new_val = self.tag_store.set_value(
                    str(payload["tagId"]),
                    payload["value"],
                    source="sim" if not enforce else "opcua_client",
                    enforce_writable=enforce,
                )
            except PermissionError as exc:
                await self._send_json(writer, 403, {"error": str(exc)})
                return
            except TagStoreError as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            await self._send_json(writer, 200, {"tagId": payload["tagId"], "previousValue": prev, "value": new_val})
            return

        if method == "GET" and path == "/api/da-map":
            ns_idx = int(self.get_namespace_index())
            manifest = export_da_proxy_map(self.tag_store, self.opc_endpoint, self.namespace_uri, ns_idx)
            await self._send_json(writer, 200, manifest)
            return

        if method == "GET" and path == "/api/mapping":
            await self._send_json(writer, 200, self.engine.mapping)
            return

        if method == "GET" and path == "/api/scenarios":
            await self._send_json(writer, 200, self.engine.scenario_doc)
            return

        if method == "GET" and path == "/api/scenarios/affected":
            await self._send_json(writer, 200, {
                "scenario": self.engine.focused_scenario,
                "affectedTags": list(self.engine.affected_tags),
                "affectedPlugs": list(self.engine.affected_plugs),
            })
            return

        if method == "POST" and path == "/api/scenarios/focus":
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            if payload.get("clear"):
                self.engine.clear_focus()
                await self._send_json(writer, 200, {"cleared": True, "state": self.engine.state_dict()})
                return
            scenario_name = str(payload.get("scenario") or "")
            if not scenario_name:
                await self._send_json(writer, 400, {"error": "Required field: scenario (or clear=true)"})
                return
            if "affectedTags" in payload and isinstance(payload["affectedTags"], list):
                self.engine.set_focus(
                    scenario_name,
                    [str(t) for t in payload["affectedTags"]],
                    list(payload.get("affectedPlugs") or []),
                )
            else:
                self.engine.validate(scenario_name, payload.get("args"), publish_focus=True)
            await self._send_json(writer, 200, {
                "scenario": self.engine.focused_scenario,
                "affectedTags": list(self.engine.affected_tags),
                "affectedPlugs": list(self.engine.affected_plugs),
            })
            return

        if method == "PUT" and path == "/api/scenarios":
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            if payload.get("schemaVersion") != 1:
                await self._send_json(writer, 400, {"error": "schemaVersion must be 1"})
                return
            if not isinstance(payload.get("sequences"), dict) or not isinstance(payload.get("scenarios"), dict):
                await self._send_json(writer, 400, {"error": "Expected 'sequences' and 'scenarios' objects"})
                return
            save_scenario_file(self.scenarios_path, payload)
            self.engine.reload(scenario_doc=payload)
            await self._send_json(writer, 200, {"saved": True, "path": str(self.scenarios_path)})
            return

        if method == "POST" and path == "/api/scenarios/validate":
            payload = self._parse_json(body)
            if not isinstance(payload, dict) or not payload.get("scenario"):
                await self._send_json(writer, 400, {"error": "Required field: scenario"})
                return
            publish = bool(payload.get("publishFocus", True))
            # Allow validating an unsaved draft scenario document
            if isinstance(payload.get("document"), dict):
                from .scenario_validator import ScenarioValidator
                validator = ScenarioValidator(
                    self.tag_store,
                    self.engine.mapping,
                    payload["document"],
                    remote_servers=self.engine.remote_servers,
                )
                res = validator.validate_scenario(str(payload["scenario"]), payload.get("args"))
                if publish:
                    self.engine.set_focus(str(payload["scenario"]), res.affected_tags, res.affected_plugs)
            else:
                res = self.engine.validate(str(payload["scenario"]), payload.get("args"), publish_focus=publish)
            await self._send_json(writer, 200, res.to_dict())
            return

        if method == "POST" and path == "/api/scenarios/start":
            payload = self._parse_json(body)
            if not isinstance(payload, dict) or not payload.get("scenario"):
                await self._send_json(writer, 400, {"error": "Required field: scenario"})
                return
            time_scale: float | None = None
            try:
                if payload.get("speed") is not None:
                    sp = float(payload["speed"])
                    if sp <= 0:
                        raise ValueError("speed must be > 0 (e.g. 0.5 for 2x slow motion)")
                    time_scale = 1.0 / sp
                elif payload.get("timeScale") is not None:
                    ts = float(payload["timeScale"])
                    if ts <= 0:
                        raise ValueError("timeScale must be > 0")
                    time_scale = ts
            except (TypeError, ValueError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            try:
                res = await self.engine.start(
                    str(payload["scenario"]),
                    payload.get("args"),
                    reset_first=bool(payload.get("resetFirst", True)),
                    time_scale=time_scale,
                    restart_if_running=bool(payload.get("restartIfRunning", True)),
                )
            except RuntimeError as exc:
                await self._send_json(writer, 409, {"error": str(exc)})
                return
            status_code = 200 if res.valid else 400
            await self._send_json(writer, status_code, {"validation": res.to_dict(), "state": self.engine.state_dict()})
            return

        if method == "POST" and path == "/api/scenarios/pause":
            changed = self.engine.pause()
            await self._send_json(writer, 200, {"paused": changed or self.engine.status == "paused", "state": self.engine.state_dict()})
            return

        if method == "POST" and path == "/api/scenarios/resume":
            changed = self.engine.resume()
            await self._send_json(writer, 200, {"resumed": changed, "state": self.engine.state_dict()})
            return

        if method == "POST" and path == "/api/scenarios/stop":
            self.engine.stop()
            await self._send_json(writer, 200, {"state": self.engine.state_dict()})
            return

        if method == "POST" and path == "/api/scenarios/reset":
            self.engine.reset()
            await self._send_json(writer, 200, {"state": self.engine.state_dict()})
            return

        if method == "GET" and path == "/api/status":
            await self._send_json(writer, 200, {
                "opcuaEndpoint": self.opc_endpoint,
                "namespaceUri": self.namespace_uri,
                "namespaceIndex": int(self.get_namespace_index()),
                "schemaVersion": self.tag_store.schema_version,
                "tagCount": len(self.tag_store.list_defs()),
                "equipmentCount": sum(len(v) for v in self.tag_store.equipment.values()) or len(self.engine.mapping.get("equipment", {})),
                "unresolvedStatusCount": len(self.tag_store.unresolved_statuses),
                "engine": self.engine.state_dict(),
            })
            return

        if method == "GET" and path == "/api/logs":
            since = int((query.get("since") or ["0"])[0] or "0")
            entries = self.engine.logs[since:]
            await self._send_json(writer, 200, {
                "total": len(self.engine.logs),
                "since": since,
                "logs": [e.to_dict() for e in entries],
            })
            return

        if method == "POST" and path == "/api/logs/clear":
            self.engine.clear_logs()
            await self._send_json(writer, 200, {"cleared": True})
            return

        # --- OPC UA Client Request/Response Traffic Log APIs ---
        if method == "GET" and path == "/api/client-logs":
            since_seq = int((query.get("sinceSeq") or ["0"])[0] or "0")
            limit = int((query.get("limit") or ["500"])[0] or "500")
            client_id = (query.get("clientId") or [None])[0]
            op_filter = (query.get("op") or [None])[0]
            quality_filter = (query.get("quality") or [None])[0]
            value_only = (query.get("valueOnly") or ["0"])[0] in ("1", "true", "yes")
            search = (query.get("search") or [None])[0]
            data = self.traffic_log.query(
                since_seq=since_seq,
                limit=limit,
                client_id=client_id,
                op=op_filter,
                quality=quality_filter,
                value_only=value_only,
                search=search,
            )
            await self._send_json(writer, 200, data)
            return

        if method == "GET" and path == "/api/client-logs/export":
            client_id = (query.get("clientId") or [None])[0]
            op_filter = (query.get("op") or [None])[0]
            quality_filter = (query.get("quality") or [None])[0]
            value_only = (query.get("valueOnly") or ["0"])[0] in ("1", "true", "yes")
            search = (query.get("search") or [None])[0]
            payload_bytes = self.traffic_log.export_json_bytes(
                client_id=client_id,
                op=op_filter,
                quality=quality_filter,
                value_only=value_only,
                search=search,
            )
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            filename = f"opcua_client_traffic_{stamp}.json"
            await self._send_raw(
                writer,
                200,
                payload_bytes,
                "application/json; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
            return

        if method == "POST" and path == "/api/client-logs/clear":
            self.traffic_log.clear()
            await self._send_json(writer, 200, {"cleared": True})
            return

        # --- Remote OPC UA Client Server Profiles & Test/Write/Read APIs ---
        if method == "GET" and path == "/api/remote-servers":
            await self._send_json(writer, 200, {
                "remoteServers": dict(self.engine.remote_servers),
            })
            return

        if method == "POST" and path == "/api/remote-servers/test":
            from .remote_opc_client import resolve_remote_target
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            try:
                ep, ns_uri, timeout_s = resolve_remote_target(
                    self.engine.remote_servers,
                    server_name=str(payload.get("server") or ""),
                    endpoint=str(payload.get("endpoint") or ""),
                    namespace_uri=str(payload.get("namespaceUri") or ""),
                    timeout_seconds=float(payload["timeoutSeconds"]) if payload.get("timeoutSeconds") is not None else None,
                )
                res = await self.engine.remote_client.test_connection(
                    ep, namespace_uri=ns_uri, timeout_seconds=timeout_s
                )
            except Exception as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, res)
            return

        if method == "POST" and path == "/api/remote-servers/write":
            from .remote_opc_client import resolve_remote_target
            payload = self._parse_json(body)
            if not isinstance(payload, dict) or not payload.get("nodeId") or "value" not in payload:
                await self._send_json(writer, 400, {"error": "Required fields: nodeId, value (plus server or endpoint)"})
                return
            try:
                ep, ns_uri, timeout_s = resolve_remote_target(
                    self.engine.remote_servers,
                    server_name=str(payload.get("server") or ""),
                    endpoint=str(payload.get("endpoint") or ""),
                    namespace_uri=str(payload.get("namespaceUri") or ""),
                    timeout_seconds=float(payload["timeoutSeconds"]) if payload.get("timeoutSeconds") is not None else None,
                )
                res = await self.engine.remote_client.write_node(
                    ep,
                    str(payload["nodeId"]),
                    payload["value"],
                    payload.get("dataType"),
                    namespace_uri=ns_uri,
                    timeout_seconds=timeout_s,
                )
            except Exception as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": True, **res})
            return

        if method == "POST" and path == "/api/remote-servers/read":
            from .remote_opc_client import resolve_remote_target
            payload = self._parse_json(body)
            if not isinstance(payload, dict) or not payload.get("nodeId"):
                await self._send_json(writer, 400, {"error": "Required fields: nodeId (plus server or endpoint)"})
                return
            try:
                ep, ns_uri, timeout_s = resolve_remote_target(
                    self.engine.remote_servers,
                    server_name=str(payload.get("server") or ""),
                    endpoint=str(payload.get("endpoint") or ""),
                    namespace_uri=str(payload.get("namespaceUri") or ""),
                    timeout_seconds=float(payload["timeoutSeconds"]) if payload.get("timeoutSeconds") is not None else None,
                )
                res = await self.engine.remote_client.read_node(
                    ep,
                    str(payload["nodeId"]),
                    namespace_uri=ns_uri,
                    timeout_seconds=timeout_s,
                )
            except Exception as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            await self._send_json(writer, 200, {"ok": not res.get("isBadQuality"), **res})
            return

        # --- Settings & Import APIs ---
        if method == "GET" and path == "/api/settings":
            if self.runtime is not None:
                await self._send_json(writer, 200, self.runtime.get_settings())
                return
            await self._send_json(writer, 200, {
                "endpoint": self.opc_endpoint,
                "namespace_uri": self.namespace_uri,
                "log_level": "INFO",
                "log_dir": str(self.engine.log_dir) if self.engine.log_dir else "logs",
                "scenarios_file": str(self.scenarios_path),
                "time_scale": self.engine.time_scale,
                "validLogLevels": ["DEBUG", "INFO", "WARNING", "ERROR"],
                "tagCount": len(self.tag_store.list_defs()),
                "schemaVersion": self.tag_store.schema_version,
                "scenarioCount": len(self.engine.scenario_doc.get("scenarios", {})),
                "sequenceCount": len(self.engine.scenario_doc.get("sequences", {})),
            })
            return

        if method == "PUT" and path == "/api/settings":
            if self.runtime is None:
                await self._send_json(writer, 400, {"error": "Runtime settings controller not available"})
                return
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            apply_restart = bool(payload.pop("applyRestart", False))
            updates = payload.get("settings") if isinstance(payload.get("settings"), dict) else payload
            try:
                res = await self.runtime.update_settings(updates, apply_restart=apply_restart)
            except (ValueError, OSError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            await self._send_json(writer, 200, res)
            return

        if method == "POST" and path == "/api/server/restart":
            if self.runtime is None:
                await self._send_json(writer, 400, {"error": "Runtime restart controller not available"})
                return
            try:
                res = await self.runtime.restart_opc_server()
            except Exception as exc:
                LOGGER.exception("OPC UA server restart failed")
                await self._send_json(writer, 500, {"error": str(exc)})
                return
            await self._send_json(writer, 200, res)
            return

        if method == "POST" and path == "/api/tags/import":
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            raw_doc = payload.get("document") if isinstance(payload.get("document"), dict) else payload
            target_path = payload.get("path") if "document" in payload else None
            restart_opc = bool(payload.get("restartOpc", True)) if "document" in payload else True
            if self.runtime is None:
                await self._send_json(writer, 400, {"error": "Runtime import controller not available"})
                return
            try:
                res = await self.runtime.import_tags_json(
                    raw_doc,
                    target_path=str(target_path) if target_path else None,
                    restart_opc=restart_opc,
                )
            except (ValueError, OSError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            await self._send_json(writer, 200, res)
            return

        if method == "POST" and path == "/api/scenarios/import":
            payload = self._parse_json(body)
            if not isinstance(payload, dict):
                await self._send_json(writer, 400, {"error": "Expected JSON object"})
                return
            if isinstance(payload.get("document"), dict):
                raw_doc = payload["document"]
                mode = str(payload.get("mode") or "replace")
                target_path = payload.get("path")
            else:
                raw_doc = payload
                mode = (query.get("mode") or ["replace"])[0]
                target_path = (query.get("path") or [None])[0]
            try:
                if self.runtime is not None:
                    res = self.runtime.import_scenarios_json(
                        raw_doc,
                        mode=mode,
                        target_path=str(target_path) if target_path else None,
                    )
                else:
                    if raw_doc.get("schemaVersion") != 1:
                        raise ValueError("schemaVersion must be 1")
                    if not isinstance(raw_doc.get("sequences"), dict) or not isinstance(raw_doc.get("scenarios"), dict):
                        raise ValueError("Expected 'sequences' and 'scenarios' objects")
                    mode_norm = mode.lower()
                    if mode_norm == "merge":
                        doc_to_save = {
                            **self.engine.scenario_doc,
                            "schemaVersion": 1,
                            "sequences": {**(self.engine.scenario_doc.get("sequences") or {}), **raw_doc["sequences"]},
                            "scenarios": {**(self.engine.scenario_doc.get("scenarios") or {}), **raw_doc["scenarios"]},
                        }
                    elif mode_norm == "replace":
                        doc_to_save = {**raw_doc, "schemaVersion": 1}
                    else:
                        raise ValueError(f"Unsupported mode {mode!r} (use 'replace' or 'merge')")
                    save_scenario_file(self.scenarios_path, doc_to_save)
                    self.engine.reload(scenario_doc=doc_to_save)
                    res = {
                        "imported": True,
                        "mode": mode_norm,
                        "path": str(self.scenarios_path),
                        "importedScenarioCount": len(raw_doc["scenarios"]),
                        "importedSequenceCount": len(raw_doc["sequences"]),
                        "totalScenarioCount": len(doc_to_save["scenarios"]),
                        "totalSequenceCount": len(doc_to_save["sequences"]),
                    }
            except (ValueError, OSError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            await self._send_json(writer, 200, res)
            return

        # --- External Software Execution API ---
        if method == "GET" and path == "/api/external/scenarios":
            from .scenario_validator import extract_scenario_steps
            items = []
            for sc_name in sorted((self.engine.scenario_doc.get("scenarios") or {}).keys()):
                entry = self.engine.scenario_doc["scenarios"][sc_name]
                steps, params = extract_scenario_steps(entry)
                val = self.engine.validate(sc_name, publish_focus=False) if not params else None
                items.append({
                    "name": sc_name,
                    "parameters": params,
                    "stepCount": len(steps),
                    "valid": val.valid if val is not None else None,
                    "estimatedDelayMs": val.total_estimated_delay_ms if val is not None else None,
                    "affectedTags": val.affected_tags if val is not None else [],
                })
            await self._send_json(writer, 200, {
                "scenarioCount": len(items),
                "sequenceCount": len(self.engine.scenario_doc.get("sequences") or {}),
                "sequences": sorted((self.engine.scenario_doc.get("sequences") or {}).keys()),
                "scenarios": items,
            })
            return

        if method == "POST" and path in ("/api/external/execute", "/api/scenarios/execute"):
            payload = self._parse_json(body)
            if not isinstance(payload, dict) or not payload.get("scenario"):
                await self._send_json(writer, 400, {"error": "Required field: scenario"})
                return
            scenario_name = str(payload["scenario"])
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            wait = bool(payload.get("wait", True))
            timeout_seconds = float(payload.get("timeoutSeconds", 60.0))
            stop_on_timeout = bool(payload.get("stopOnTimeout", False))
            reset_first = bool(payload.get("resetFirst", True))
            restart_if_running = bool(payload.get("restartIfRunning", True))
            time_scale: float | None = None
            try:
                if payload.get("speed") is not None:
                    sp = float(payload["speed"])
                    if sp <= 0:
                        raise ValueError("speed must be > 0 (e.g. 0.5 for 2x slow motion)")
                    time_scale = 1.0 / sp
                elif payload.get("timeScale") is not None:
                    ts = float(payload["timeScale"])
                    if ts <= 0:
                        raise ValueError("timeScale must be > 0")
                    time_scale = ts
            except (TypeError, ValueError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return

            try:
                val = await self.engine.start(
                    scenario_name,
                    args,
                    reset_first=reset_first,
                    time_scale=time_scale,
                    restart_if_running=restart_if_running,
                )
            except RuntimeError as exc:
                await self._send_json(writer, 409, {"error": str(exc)})
                return

            exec_id = self.engine.active_execution_id or ""
            speed_meta = {
                "timeScale": self.engine.time_scale,
                "speed": round(1.0 / self.engine.time_scale, 4) if self.engine.time_scale > 0 else 1.0,
            }
            if not val.valid:
                exec_rec = self.engine.get_execution(exec_id, include_logs=True, include_preview=False) or {}
                await self._send_json(writer, 400, {
                    **exec_rec,
                    **speed_meta,
                    "error": self.engine.last_error or "Validation failed",
                })
                return

            if not wait:
                exec_rec = self.engine.get_execution(exec_id, include_logs=False, include_preview=False) or {}
                await self._send_json(writer, 202, {
                    **exec_rec,
                    **speed_meta,
                    "pollUrl": f"/api/external/executions/{exec_id}",
                })
                return

            timed_out, exec_rec = await self.engine.wait_for_execution(
                exec_id,
                timeout_seconds=timeout_seconds,
                stop_on_timeout=stop_on_timeout,
            )
            exec_rec = exec_rec or {"executionId": exec_id, "scenario": scenario_name, "status": self.engine.status}
            if timed_out:
                await self._send_json(writer, 408, {
                    **exec_rec,
                    **speed_meta,
                    "status": "timeout",
                    "error": f"Execution timed out after {timeout_seconds}s",
                    "pollUrl": f"/api/external/executions/{exec_id}",
                })
                return
            http_code = 200 if exec_rec.get("status") == "passed" else 422
            await self._send_json(writer, http_code, {**exec_rec, **speed_meta})
            return

        if method == "GET" and path == "/api/external/executions":
            limit = int((query.get("limit") or ["25"])[0] or "25")
            await self._send_json(writer, 200, {
                "executions": self.engine.list_executions(limit=limit),
            })
            return

        if method == "GET" and path.startswith("/api/external/executions/"):
            exec_id = path.split("/api/external/executions/", 1)[1].strip("/")
            include_logs = (query.get("includeLogs") or ["1"])[0] not in ("0", "false", "no")
            rec = self.engine.get_execution(exec_id, include_logs=include_logs, include_preview=False)
            if rec is None:
                await self._send_json(writer, 404, {"error": f"Unknown executionId: {exec_id!r}"})
                return
            await self._send_json(writer, 200, rec)
            return

        if method == "GET" and path == "/api/external/openapi":
            await self._send_json(writer, 200, {
                "openapi": "3.0.3",
                "info": {
                    "title": "OPC UA HMI Simulator — External Control API",
                    "version": "1.0.0",
                },
                "servers": [{"url": f"http://{self.host}:{self.port}"}],
                "paths": {
                    "/api/external/scenarios": {"get": {"summary": "List available scenarios, parameters, and affected tags"}},
                    "/api/external/execute": {"post": {"summary": "Execute a scenario synchronously (wait:true) or asynchronously (wait:false)"}},
                    "/api/external/executions": {"get": {"summary": "List recent scenario executions"}},
                    "/api/external/executions/{executionId}": {"get": {"summary": "Get status and run logs for a specific execution"}},
                    "/api/settings": {"get": {"summary": "Read simulator settings"}, "put": {"summary": "Update simulator settings"}},
                    "/api/tags/import": {"post": {"summary": "Validate and import Plugs/Tags JSON (v1 or v2)"}},
                    "/api/scenarios/import": {"post": {"summary": "Validate and import Scenarios JSON (replace or merge)"}},
                    "/api/server/restart": {"post": {"summary": "Hot-restart the OPC UA server with latest settings and tags"}},
                    "/api/client-logs": {"get": {"summary": "Live query of OPC UA client plug requests/responses with Client ID and bad-quality status"}},
                    "/api/client-logs/export": {"get": {"summary": "Download OPC UA client traffic log as JSON"}},
                    "/api/client-logs/clear": {"post": {"summary": "Clear in-memory client traffic log buffer"}},
                },
            })
            return

        await self._send_json(writer, 404, {"error": f"Unknown endpoint: {method} {path}"})

    @staticmethod
    def _parse_json(body: bytes) -> Any:
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, data: Any) -> None:
        encoded = json.dumps(data).encode("utf-8")
        await self._send_raw(writer, status, encoded, "application/json; charset=utf-8")

    async def _send_raw(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        reason = HTTP_REASONS.get(status, "OK")
        extra_lines = "".join(f"{k}: {v}\r\n" for k, v in (extra_headers or {}).items())
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"{extra_lines}"
            f"Cache-Control: no-store\r\n"
            f"Access-Control-Allow-Origin: *\r\n"
            f"Access-Control-Allow-Methods: GET, POST, PUT, OPTIONS\r\n"
            f"Access-Control-Allow-Headers: Content-Type\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("iso-8859-1")
        writer.write(header + body)
