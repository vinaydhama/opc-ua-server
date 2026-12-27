"""Shared in-memory TagStore backing OPC UA and (optionally) OPC DA proxy interfaces (OPC-02, OPC-03)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

from .models import SUPPORTED_DATA_TYPES, TagDef, utc_now_iso, validate_and_coerce_value

TagChangeListener = Callable[[TagDef, Any, Any, str], None]
# callback(tag_def, new_value, old_value, source) where source is "sim" | "opcua_client" | "opcda_client" | "reset" | "init"


class TagStoreError(ValueError):
    """Raised when tag configuration or a tag operation is invalid."""


class TagStore:
    """Thread-safe single source of truth for all simulated tag definitions and values."""

    def __init__(self, tags: list[TagDef]) -> None:
        self._lock = threading.RLock()
        self._defs: dict[str, TagDef] = {}
        self._da_to_id: dict[str, str] = {}
        self._values: dict[str, Any] = {}
        self._timestamps: dict[str, str] = {}
        self._listeners: list[TagChangeListener] = []

        now = utc_now_iso()
        for tag in tags:
            if tag.id in self._defs:
                raise TagStoreError(f"Duplicate tag id: {tag.id!r}")
            if tag.data_type not in SUPPORTED_DATA_TYPES:
                raise TagStoreError(f"Tag {tag.id!r} has unsupported dataType {tag.data_type!r}")
            if tag.access not in ("ro", "rw"):
                raise TagStoreError(f"Tag {tag.id!r} has invalid access {tag.access!r} (use 'ro' or 'rw')")
            ok, coerced, err = validate_and_coerce_value(tag.initial_value, tag.data_type, tag.enum_values)
            if not ok:
                raise TagStoreError(f"Tag {tag.id!r} initialValue invalid: {err}")

            da_id = tag.da_item_id or tag.id
            if da_id in self._da_to_id:
                raise TagStoreError(f"Duplicate OPC DA itemId {da_id!r} on tag {tag.id!r}")

            normalized = TagDef(
                id=tag.id,
                data_type=tag.data_type,
                initial_value=coerced,
                access=tag.access,
                da_item_id=da_id,
                group=tag.group,
                description=tag.description,
                unit=tag.unit,
                enum_values=tag.enum_values,
            )
            self._defs[normalized.id] = normalized
            self._da_to_id[da_id] = normalized.id
            self._values[normalized.id] = coerced
            self._timestamps[normalized.id] = now

    @classmethod
    def from_json_file(cls, path: Path) -> "TagStore":
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        tags_raw = raw.get("tags") if isinstance(raw, dict) else None
        if not isinstance(tags_raw, list):
            raise TagStoreError(f"{path}: expected top-level object with 'tags' array")
        defs: list[TagDef] = []
        for entry in tags_raw:
            if not isinstance(entry, dict) or "id" not in entry or "dataType" not in entry:
                raise TagStoreError(f"{path}: each tag entry requires 'id' and 'dataType'")
            enum_raw = entry.get("enumValues") or ()
            defs.append(
                TagDef(
                    id=str(entry["id"]),
                    data_type=str(entry["dataType"]),
                    initial_value=entry.get("initialValue"),
                    access=str(entry.get("access", "ro")).lower(),
                    da_item_id=str(entry.get("daItemId") or entry["id"]),
                    group=str(entry.get("group", "General")),
                    description=str(entry.get("description", "")),
                    unit=str(entry.get("unit", "")),
                    enum_values=tuple(str(v) for v in enum_raw),
                )
            )
        return cls(defs)

    def add_listener(self, listener: TagChangeListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def has_tag(self, tag_id: str) -> bool:
        with self._lock:
            return tag_id in self._defs

    def get_def(self, tag_id: str) -> TagDef:
        with self._lock:
            if tag_id not in self._defs:
                raise TagStoreError(f"Unknown tag: {tag_id!r}")
            return self._defs[tag_id]

    def resolve_da_item(self, da_item_id: str) -> str:
        with self._lock:
            if da_item_id not in self._da_to_id:
                raise TagStoreError(f"Unknown OPC DA itemId: {da_item_id!r}")
            return self._da_to_id[da_item_id]

    def list_defs(self) -> list[TagDef]:
        with self._lock:
            return list(self._defs.values())

    def get_value(self, tag_id: str) -> Any:
        with self._lock:
            if tag_id not in self._values:
                raise TagStoreError(f"Unknown tag: {tag_id!r}")
            return self._values[tag_id]

    def set_value(self, tag_id: str, value: Any, *, source: str = "sim", enforce_writable: bool = False) -> tuple[Any, Any]:
        """Update a tag value, returning (previous_value, coerced_new_value).

        When `enforce_writable=True` (used for external HMI/client writes), read-only tags raise PermissionError.
        Simulator/scenario writes pass `enforce_writable=False` so simulated field feedback tags can be updated.
        """
        listeners: list[TagChangeListener]
        with self._lock:
            if tag_id not in self._defs:
                raise TagStoreError(f"Unknown tag: {tag_id!r}")
            tag = self._defs[tag_id]
            if enforce_writable and not tag.writable:
                raise PermissionError(f"Tag {tag_id!r} is read-only")
            ok, coerced, err = validate_and_coerce_value(value, tag.data_type, tag.enum_values)
            if not ok:
                raise TagStoreError(f"Invalid value for tag {tag_id!r}: {err}")
            prev = self._values[tag_id]
            self._values[tag_id] = coerced
            self._timestamps[tag_id] = utc_now_iso()
            listeners = list(self._listeners)

        for listener in listeners:
            listener(tag, coerced, prev, source)
        return prev, coerced

    def set_many(self, updates: dict[str, Any], *, source: str = "sim") -> list[tuple[str, Any, Any]]:
        """Atomically validate all updates before applying any change."""
        results: list[tuple[str, Any, Any]] = []
        listeners: list[TagChangeListener]
        with self._lock:
            coerced_map: dict[str, tuple[TagDef, Any]] = {}
            for tag_id, raw_val in updates.items():
                if tag_id not in self._defs:
                    raise TagStoreError(f"Unknown tag: {tag_id!r}")
                tag = self._defs[tag_id]
                ok, coerced, err = validate_and_coerce_value(raw_val, tag.data_type, tag.enum_values)
                if not ok:
                    raise TagStoreError(f"Invalid value for tag {tag_id!r}: {err}")
                coerced_map[tag_id] = (tag, coerced)

            now = utc_now_iso()
            for tag_id, (tag, coerced) in coerced_map.items():
                prev = self._values[tag_id]
                self._values[tag_id] = coerced
                self._timestamps[tag_id] = now
                results.append((tag_id, prev, coerced))
            listeners = list(self._listeners)

        for tag_id, prev, coerced in results:
            tag = coerced_map[tag_id][0]
            for listener in listeners:
                listener(tag, coerced, prev, source)
        return results

    def reset_all(self) -> list[tuple[str, Any, Any]]:
        """Restore every tag to its configured initialValue."""
        changed: list[tuple[str, Any, Any]] = []
        listeners: list[TagChangeListener]
        with self._lock:
            now = utc_now_iso()
            for tag_id, tag in self._defs.items():
                prev = self._values[tag_id]
                self._values[tag_id] = tag.initial_value
                self._timestamps[tag_id] = now
                changed.append((tag_id, prev, tag.initial_value))
            listeners = list(self._listeners)

        for tag_id, prev, new_val in changed:
            tag = self._defs[tag_id]
            for listener in listeners:
                listener(tag, new_val, prev, "reset")
        return changed

    def snapshot(self) -> list[dict[str, Any]]:
        """Return full serializable tag state including OPC DA mapping metadata."""
        with self._lock:
            out: list[dict[str, Any]] = []
            for tag_id, tag in self._defs.items():
                item = tag.to_dict()
                item["value"] = self._values[tag_id]
                item["timestamp"] = self._timestamps[tag_id]
                out.append(item)
            return out

    def da_mapping_table(self) -> dict[str, dict[str, Any]]:
        """Return OPC DA itemId <-> OPC UA NodeId mapping table (OPC-02, OPC-03)."""
        with self._lock:
            return {
                tag.da_item_id: {
                    "opcuaNodeId": f"s={tag.id}",
                    "tagId": tag.id,
                    "dataType": tag.data_type,
                    "access": tag.access,
                    "value": self._values[tag.id],
                }
                for tag in self._defs.values()
            }


def load_project_mapping(path: Path) -> dict[str, Any]:
    """Load equipment->plug->tag mappings and route definitions."""
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected JSON object")
    data.setdefault("equipment", {})
    data.setdefault("routes", {})
    return data
