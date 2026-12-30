"""Thread-safe OPC UA client plug request/response traffic logger with bad-quality tracking."""

from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .models import utc_now_iso

DEFAULT_MAX_ENTRIES = 5000


def _to_jsonable(value: Any) -> Any:
    """Safely convert OPC UA / Python values into JSON-serializable structures."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat(timespec="milliseconds") + "Z"
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    # asyncua Variant / LocalizedText / QualifiedName / NodeId helpers
    if hasattr(value, "to_string") and callable(value.to_string):
        try:
            return value.to_string()
        except Exception:
            pass
    if hasattr(value, "Text") and not callable(value.Text):
        return str(value.Text)
    if hasattr(value, "Name") and hasattr(value, "NamespaceIndex"):
        return f"{value.NamespaceIndex}:{value.Name}"
    return str(value)


def classify_quality(status_name: str, *, is_good: bool, is_bad: bool) -> str:
    if is_good:
        return "Good"
    if is_bad or status_name.startswith("Bad"):
        return "Bad"
    return "Uncertain"


class ClientTrafficLog:
    """In-memory ring buffer + JSONL logger for OPC UA client requests and responses."""

    def __init__(self, *, log_dir: Path | None = None, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._lock = threading.RLock()
        self._max_entries = max(100, int(max_entries))
        self._entries: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        self._seq: int = 0
        self._clients: dict[str, dict[str, Any]] = {}
        self._log_dir: Path | None = log_dir
        self._log_file: Path | None = (log_dir / "opcua_client_traffic.jsonl") if log_dir else None

        self._total_count = 0
        self._good_count = 0
        self._bad_count = 0
        self._uncertain_count = 0
        self._unavailable_count = 0

    @property
    def log_file(self) -> Path | None:
        with self._lock:
            return self._log_file

    def set_log_dir(self, log_dir: Path | None) -> None:
        with self._lock:
            self._log_dir = log_dir
            self._log_file = (log_dir / "opcua_client_traffic.jsonl") if log_dir else None

    def register_client(
        self,
        client_id: str,
        *,
        session_id: str = "",
        session_name: str = "",
        client_name: str = "",
        client_app_uri: str = "",
        peer: str = "",
        connected: bool = True,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            info = self._clients.get(client_id) or {
                "clientId": client_id,
                "sessionId": session_id,
                "sessionName": session_name,
                "clientName": client_name,
                "clientApplicationUri": client_app_uri,
                "peer": peer,
                "firstSeen": now,
                "requestCount": 0,
                "badQualityCount": 0,
            }
            if session_id:
                info["sessionId"] = session_id
            if session_name:
                info["sessionName"] = session_name
            if client_name:
                info["clientName"] = client_name
            if client_app_uri:
                info["clientApplicationUri"] = client_app_uri
            if peer:
                info["peer"] = peer
            info["lastSeen"] = now
            info["connected"] = connected
            self._clients[client_id] = info

    def mark_client_disconnected(self, client_id: str) -> None:
        with self._lock:
            if client_id in self._clients:
                self._clients[client_id]["connected"] = False
                self._clients[client_id]["lastSeen"] = utc_now_iso()

    def record(
        self,
        *,
        client_id: str,
        op: str,
        node_id: str | None = None,
        tag_id: str | None = None,
        equipment: str = "",
        property_key: str = "",
        opcua_relative_path: str = "",
        plug_path: str = "",
        attribute: str = "",
        request_data: dict[str, Any] | None = None,
        response_data: dict[str, Any] | None = None,
        value: Any = None,
        requested_value: Any = None,
        status_code: str = "Good",
        quality: str = "Good",
        tag_available: bool = True,
        duration_ms: float = 0.0,
        message: str = "",
        session_id: str = "",
        peer: str = "",
        client_app_uri: str = "",
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        is_bad = quality == "Bad"
        with self._lock:
            self._seq += 1
            entry: dict[str, Any] = {
                "seq": self._seq,
                "timestamp": ts,
                "clientId": client_id,
                "sessionId": session_id,
                "peer": peer,
                "clientApplicationUri": client_app_uri,
                "op": op,
                "nodeId": node_id,
                "plugPath": plug_path,
                "tagId": tag_id,
                "equipment": equipment,
                "property": property_key,
                "opcUaRelativePath": opcua_relative_path,
                "attribute": attribute,
                "request": _to_jsonable(request_data or {}),
                "response": _to_jsonable(response_data or {}),
                "requestedValue": _to_jsonable(requested_value),
                "value": _to_jsonable(value),
                "statusCode": status_code,
                "quality": quality,
                "isBadQuality": is_bad,
                "tagAvailable": tag_available,
                "durationMs": round(float(duration_ms), 2),
                "message": message,
            }
            self._entries.append(entry)

            self._total_count += 1
            if quality == "Good":
                self._good_count += 1
            elif is_bad:
                self._bad_count += 1
            else:
                self._uncertain_count += 1
            if not tag_available:
                self._unavailable_count += 1

            c_info = self._clients.get(client_id)
            if c_info is None:
                c_info = {
                    "clientId": client_id,
                    "sessionId": session_id,
                    "sessionName": "",
                    "clientName": "",
                    "clientApplicationUri": client_app_uri,
                    "peer": peer,
                    "firstSeen": ts,
                    "lastSeen": ts,
                    "connected": op != "Disconnect",
                    "requestCount": 0,
                    "badQualityCount": 0,
                }
                self._clients[client_id] = c_info
            c_info["lastSeen"] = ts
            if op in ("Read", "Write", "Subscribe", "TranslateBrowsePath"):
                c_info["requestCount"] = int(c_info.get("requestCount", 0)) + 1
                if is_bad:
                    c_info["badQualityCount"] = int(c_info.get("badQualityCount", 0)) + 1

            log_file = self._log_file

        if log_file is not None:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        return entry

    def _filter_locked(
        self,
        *,
        since_seq: int = 0,
        client_id: str | None = None,
        op: str | None = None,
        quality: str | None = None,
        value_only: bool = False,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        q_norm = (quality or "").strip().lower()
        op_norm = (op or "").strip().lower()
        cid = (client_id or "").strip()
        s = (search or "").strip().lower()

        out: list[dict[str, Any]] = []
        for entry in self._entries:
            if since_seq and entry["seq"] <= since_seq:
                continue
            if cid and entry["clientId"] != cid:
                continue
            if op_norm and entry["op"].lower() != op_norm:
                continue
            if q_norm == "bad" and not entry["isBadQuality"]:
                continue
            if q_norm == "good" and entry["quality"] != "Good":
                continue
            if q_norm == "uncertain" and entry["quality"] != "Uncertain":
                continue
            if q_norm == "unavailable" and entry["tagAvailable"]:
                continue
            if value_only and entry["op"] in ("Read", "Write", "Subscribe") and entry["attribute"] not in ("", "Value"):
                continue
            if s:
                hay = " ".join(
                    str(entry.get(k) or "")
                    for k in (
                        "clientId", "op", "plugPath", "nodeId", "tagId", "equipment",
                        "property", "opcUaRelativePath", "statusCode", "quality", "message", "peer",
                    )
                ).lower()
                if s not in hay:
                    continue
            out.append(entry)
        return out

    def query(
        self,
        *,
        since_seq: int = 0,
        limit: int = 500,
        client_id: str | None = None,
        op: str | None = None,
        quality: str | None = None,
        value_only: bool = False,
        search: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            matched = self._filter_locked(
                since_seq=since_seq,
                client_id=client_id,
                op=op,
                quality=quality,
                value_only=value_only,
                search=search,
            )
            max_items = max(1, min(int(limit), self._max_entries))
            if since_seq:
                entries = matched[:max_items]
            else:
                entries = matched[-max_items:]
            clients = sorted(self._clients.values(), key=lambda c: c.get("lastSeen", ""), reverse=True)
            active_clients = sum(1 for c in clients if c.get("connected"))
            return {
                "nextSeq": self._seq,
                "bufferedCount": len(self._entries),
                "matchedCount": len(matched),
                "entries": entries,
                "clients": clients,
                "logFile": str(self._log_file) if self._log_file else None,
                "stats": {
                    "total": self._total_count,
                    "good": self._good_count,
                    "bad": self._bad_count,
                    "uncertain": self._uncertain_count,
                    "unavailable": self._unavailable_count,
                    "activeClients": active_clients,
                    "seenClients": len(clients),
                },
            }

    def export_json_bytes(
        self,
        *,
        client_id: str | None = None,
        op: str | None = None,
        quality: str | None = None,
        value_only: bool = False,
        search: str | None = None,
    ) -> bytes:
        with self._lock:
            entries = self._filter_locked(
                client_id=client_id,
                op=op,
                quality=quality,
                value_only=value_only,
                search=search,
            )
            payload = {
                "format": "opcua-client-traffic-log",
                "schemaVersion": 1,
                "exportedAt": utc_now_iso(),
                "filters": {
                    "clientId": client_id or None,
                    "op": op or None,
                    "quality": quality or None,
                    "valueOnly": value_only,
                    "search": search or None,
                },
                "stats": {
                    "total": self._total_count,
                    "good": self._good_count,
                    "bad": self._bad_count,
                    "uncertain": self._uncertain_count,
                    "unavailable": self._unavailable_count,
                    "exportedCount": len(entries),
                },
                "clients": sorted(self._clients.values(), key=lambda c: c.get("clientId", "")),
                "entries": entries,
            }
        return (json.dumps(payload, indent=2) + "\n").encode("utf-8")

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_count = 0
            self._good_count = 0
            self._bad_count = 0
            self._uncertain_count = 0
            self._unavailable_count = 0
            for c_info in self._clients.values():
                c_info["requestCount"] = 0
                c_info["badQualityCount"] = 0
