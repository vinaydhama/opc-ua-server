"""Lightweight zero-dependency asyncio HTTP API and No-Code Step Editor server (SIM-07, SIM-08)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .da_adapter import export_da_proxy_map
from .opcua_export import export_opcua_client_json_bytes, export_opcua_nodeset_xml
from .scenario_engine import ScenarioEngine
from .scenario_validator import save_scenario_file
from .tag_store import TagStore, TagStoreError

LOGGER = logging.getLogger("opcua_sim.web")

HTTP_REASONS = {
    200: "OK",
    204: "No Content",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    500: "Internal Server Error",
}


class SimulatorWebServer:
    """Serves the HTML no-code editor and REST API over asyncio streams."""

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
                if content_len > 5 * 1024 * 1024:
                    await self._send_json(writer, 400, {"error": "Payload too large"})
                    return
                body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0)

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
                validator = ScenarioValidator(self.tag_store, self.engine.mapping, payload["document"])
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
            try:
                res = await self.engine.start(
                    str(payload["scenario"]),
                    payload.get("args"),
                    reset_first=bool(payload.get("resetFirst", True)),
                    time_scale=float(payload["timeScale"]) if payload.get("timeScale") is not None else None,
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
