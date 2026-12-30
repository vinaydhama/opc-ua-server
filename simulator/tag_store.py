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

    def __init__(
        self,
        tags: list[TagDef],
        *,
        schema_version: int = 1,
        description: str = "",
        sources: dict[str, Any] | None = None,
        equipment_types: dict[str, Any] | None = None,
        equipment: dict[str, list[dict[str, Any]]] | None = None,
        equipment_lists: dict[str, list[str]] | None = None,
        unresolved_statuses: list[dict[str, Any]] | None = None,
        generation_notes: list[str] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._defs: dict[str, TagDef] = {}
        self._da_to_id: dict[str, str] = {}
        self._values: dict[str, Any] = {}
        self._timestamps: dict[str, str] = {}
        self._listeners: list[TagChangeListener] = []

        self.schema_version = schema_version
        self.description = description
        self.sources: dict[str, Any] = dict(sources or {})
        self.equipment_types: dict[str, Any] = dict(equipment_types or {})
        self.equipment: dict[str, list[dict[str, Any]]] = dict(equipment or {})
        self.equipment_lists: dict[str, list[str]] = dict(equipment_lists or {})
        self.unresolved_statuses: list[dict[str, Any]] = list(unresolved_statuses or [])
        self.generation_notes: list[str] = list(generation_notes or [])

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
                equipment=tag.equipment,
                property_key=tag.property_key,
                opcua_relative_path=tag.opcua_relative_path,
                cluster_name=tag.cluster_name,
                auto_subscription=tag.auto_subscription,
                system_db_id=tag.system_db_id,
                ghil_symbol=tag.ghil_symbol,
                root_path=str(tag.root_path or "").strip(),
            )
            self._defs[normalized.id] = normalized
            self._da_to_id[da_id] = normalized.id
            self._values[normalized.id] = coerced
            self._timestamps[normalized.id] = now

        if not self.equipment_lists and self.equipment:
            self.equipment_lists = {
                eq_type: [str(item.get("name", "")) for item in items if item.get("name")]
                for eq_type, items in self.equipment.items()
            }

    @staticmethod
    def _resolve_relative_path(template: str | None, equipment_name: str) -> str:
        if not template:
            return ""
        return str(template).replace("[IDENTIFIER]", equipment_name)

    @staticmethod
    def _extract_root(obj: dict[str, Any] | None) -> str:
        if not isinstance(obj, dict):
            return ""
        val = obj.get("Root")
        if val is None or str(val).strip() == "":
            val = obj.get("root")
        return str(val or "").strip()

    @classmethod
    def _tag_from_entry(
        cls,
        entry: dict[str, Any],
        source_label: str,
        *,
        prop_defaults: dict[str, Any] | None = None,
        eq_meta: dict[str, Any] | None = None,
    ) -> TagDef:
        if not isinstance(entry, dict) or "id" not in entry or "dataType" not in entry:
            raise TagStoreError(f"{source_label}: each tag entry requires 'id' and 'dataType'")
        enum_raw = entry.get("enumValues") or ()
        eq_name = str(entry.get("equipment") or (eq_meta or {}).get("name") or "")
        prop_key = str(entry.get("property") or (prop_defaults or {}).get("key") or "")
        raw_rel = entry.get("opcUaRelativePath")
        if raw_rel is None and prop_defaults is not None:
            raw_rel = prop_defaults.get("opcUaRelativePath")
        rel_path = cls._resolve_relative_path(raw_rel, eq_name) if eq_name else str(raw_rel or "")
        cluster = str(entry.get("clusterName") if entry.get("clusterName") is not None else (prop_defaults or {}).get("clusterName") or "")
        if "autoSubscription" in entry:
            auto_sub = bool(entry.get("autoSubscription"))
        else:
            auto_sub = bool((prop_defaults or {}).get("autoSubscription", False))
        system_db_id = str(entry.get("systemDbId") or (eq_meta or {}).get("systemDbId") or "")
        ghil_symbol = str(entry.get("ghilSymbol") or (eq_meta or {}).get("ghilSymbol") or "")
        root_path = cls._extract_root(entry) or cls._extract_root(prop_defaults) or str((eq_meta or {}).get("rootPath") or "").strip()
        return TagDef(
            id=str(entry["id"]),
            data_type=str(entry["dataType"]),
            initial_value=entry.get("initialValue"),
            access=str(entry.get("access", "ro")).lower(),
            da_item_id=str(entry.get("daItemId") or entry["id"]),
            group=str(entry.get("group", "General")),
            description=str(entry.get("description", "")),
            unit=str(entry.get("unit", "")),
            enum_values=tuple(str(v) for v in enum_raw),
            equipment=eq_name,
            property_key=prop_key,
            opcua_relative_path=rel_path,
            cluster_name=cluster,
            auto_subscription=auto_sub,
            system_db_id=system_db_id,
            ghil_symbol=ghil_symbol,
            root_path=root_path,
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, source_label: str = "tags.json") -> "TagStore":
        if not isinstance(raw, dict):
            raise TagStoreError(f"{source_label}: expected top-level JSON object")

        schema_version = int(raw.get("schemaVersion", 1) or 1)
        if schema_version == 2:
            return cls._from_schema_v2(raw, source_label=source_label)

        tags_raw = raw.get("tags")
        if not isinstance(tags_raw, list):
            raise TagStoreError(f"{source_label}: expected top-level object with 'tags' array")
        defs = [cls._tag_from_entry(entry, source_label) for entry in tags_raw]
        return cls(
            defs,
            schema_version=schema_version,
            description=str(raw.get("description", "")),
            sources=raw.get("sources") if isinstance(raw.get("sources"), dict) else None,
        )

    @classmethod
    def _from_schema_v2(cls, raw: dict[str, Any], *, source_label: str) -> "TagStore":
        eq_types = raw.get("equipmentTypes")
        equipment = raw.get("equipment")
        if not isinstance(eq_types, dict) or not isinstance(equipment, dict):
            raise TagStoreError(
                f"{source_label}: schemaVersion 2 requires 'equipmentTypes' and 'equipment' objects"
            )

        tags_raw = raw.get("tags")
        if tags_raw is None:
            tags_raw = []
        if not isinstance(tags_raw, list):
            raise TagStoreError(f"{source_label}: 'tags' must be an array when provided")

        explicit_by_id: dict[str, dict[str, Any]] = {}
        for entry in tags_raw:
            if not isinstance(entry, dict) or "id" not in entry or "dataType" not in entry:
                raise TagStoreError(f"{source_label}: each tag entry requires 'id' and 'dataType'")
            explicit_by_id[str(entry["id"])] = entry

        unresolved_raw = raw.get("unresolvedStatuses")
        unresolved_list: list[dict[str, Any]] = list(unresolved_raw) if isinstance(unresolved_raw, list) else []
        unresolved_keys: set[tuple[str, str, str]] = {
            (str(u.get("equipmentType", "")), str(u.get("equipment", "")), str(u.get("property", "")))
            for u in unresolved_list
            if isinstance(u, dict)
        }

        defs: list[TagDef] = []
        seen_ids: set[str] = set()
        normalized_equipment: dict[str, list[dict[str, Any]]] = {}

        # Generate separate plugs for every equipment instance based on its equipmentTypes definition.
        for eq_type, eq_items in equipment.items():
            if not isinstance(eq_items, list):
                raise TagStoreError(f"{source_label}: equipment.{eq_type} must be an array")
            type_def = eq_types.get(eq_type) if isinstance(eq_types.get(eq_type), dict) else {}
            ghil_symbol = str(type_def.get("ghilSymbol") or eq_type)
            type_root = cls._extract_root(type_def)
            properties = type_def.get("properties") if isinstance(type_def.get("properties"), list) else []

            out_items: list[dict[str, Any]] = []
            for item in eq_items:
                if not isinstance(item, dict) or not item.get("name"):
                    raise TagStoreError(f"{source_label}: each equipment entry in {eq_type} requires 'name'")
                eq_name = str(item["name"])
                system_db_id = str(item.get("systemDbId") or (item.get("attributes") or {}).get("id") or "")
                eq_root = cls._extract_root(item) or type_root
                eq_meta = {
                    "name": eq_name,
                    "systemDbId": system_db_id,
                    "ghilSymbol": ghil_symbol,
                    "rootPath": eq_root,
                }
                generated_plug_ids: list[str] = []

                for prop in properties:
                    if not isinstance(prop, dict) or not prop.get("key"):
                        continue
                    prop_key = str(prop["key"])
                    tag_id = f"{eq_type}.{eq_name}.{prop_key}"
                    raw_rel = prop.get("opcUaRelativePath")

                    if raw_rel is None or str(raw_rel).strip() == "":
                        # Honor explicit override if caller listed this tag explicitly in tags[].
                        if tag_id in explicit_by_id:
                            tdef = cls._tag_from_entry(
                                explicit_by_id[tag_id],
                                source_label,
                                prop_defaults=prop,
                                eq_meta=eq_meta,
                            )
                            defs.append(tdef)
                            seen_ids.add(tdef.id)
                            generated_plug_ids.append(tdef.id)
                        else:
                            ukey = (eq_type, eq_name, prop_key)
                            if ukey not in unresolved_keys:
                                unresolved_keys.add(ukey)
                                unresolved_list.append({
                                    "equipmentType": eq_type,
                                    "equipment": eq_name,
                                    "property": prop_key,
                                    "reason": "No explicit OPC UA relative path in GHLICSchema definition",
                                })
                        continue

                    if tag_id in explicit_by_id:
                        tdef = cls._tag_from_entry(
                            explicit_by_id[tag_id],
                            source_label,
                            prop_defaults=prop,
                            eq_meta=eq_meta,
                        )
                    else:
                        rel_path = cls._resolve_relative_path(str(raw_rel), eq_name)
                        cluster = str(prop.get("clusterName") or "")
                        desc = f"{ghil_symbol} {eq_name} - {prop_key} ({rel_path})"
                        if cluster:
                            desc = f"{desc} [{cluster}]"
                        prop_root = cls._extract_root(prop) or eq_root
                        tdef = TagDef(
                            id=tag_id,
                            data_type=str(prop.get("dataType", "String")),
                            initial_value=prop.get("defaultValue"),
                            access="ro",
                            da_item_id=tag_id,
                            group=eq_type,
                            description=desc,
                            equipment=eq_name,
                            property_key=prop_key,
                            opcua_relative_path=rel_path,
                            cluster_name=cluster,
                            auto_subscription=bool(prop.get("autoSubscription", False)),
                            system_db_id=system_db_id,
                            ghil_symbol=ghil_symbol,
                            root_path=prop_root,
                        )
                    if tdef.id not in seen_ids:
                        defs.append(tdef)
                        seen_ids.add(tdef.id)
                        generated_plug_ids.append(tdef.id)

                item_copy = dict(item)
                # Preserve explicit order if present, otherwise use generated per-equipment plug IDs.
                existing_plugs = item.get("plugs")
                if isinstance(existing_plugs, list) and existing_plugs:
                    merged_plugs = list(existing_plugs)
                    for pid in generated_plug_ids:
                        if pid not in merged_plugs:
                            merged_plugs.append(pid)
                    item_copy["plugs"] = merged_plugs
                else:
                    item_copy["plugs"] = generated_plug_ids
                out_items.append(item_copy)

            normalized_equipment[eq_type] = out_items

        # Include any extra standalone tags explicitly declared in tags[] (e.g. hybrid test tags).
        for entry in tags_raw:
            tid = str(entry["id"])
            if tid not in seen_ids:
                tdef = cls._tag_from_entry(entry, source_label)
                defs.append(tdef)
                seen_ids.add(tid)

        eq_lists_raw = raw.get("equipmentLists")
        eq_lists: dict[str, list[str]] = {}
        if isinstance(eq_lists_raw, dict):
            for k, v in eq_lists_raw.items():
                if isinstance(v, list):
                    eq_lists[str(k)] = [str(x) for x in v]
        for eq_type, items in normalized_equipment.items():
            eq_lists.setdefault(eq_type, [str(it["name"]) for it in items])

        return cls(
            defs,
            schema_version=2,
            description=str(raw.get("description", "")),
            sources=raw.get("sources") if isinstance(raw.get("sources"), dict) else None,
            equipment_types=eq_types,
            equipment=normalized_equipment,
            equipment_lists=eq_lists,
            unresolved_statuses=unresolved_list,
            generation_notes=[str(n) for n in (raw.get("generationNotes") or [])],
        )

    @classmethod
    def from_json_file(cls, path: Path) -> "TagStore":
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return cls.from_dict(raw, source_label=str(path))

    def schema_summary(self) -> dict[str, Any]:
        """Lightweight summary of schemaVersion, equipment counts, and plug counts."""
        with self._lock:
            counts_by_type: dict[str, dict[str, Any]] = {}
            unresolved_by_type: dict[str, int] = {}
            for u in self.unresolved_statuses:
                et = str(u.get("equipmentType", ""))
                unresolved_by_type[et] = unresolved_by_type.get(et, 0) + 1

            published_by_type: dict[str, int] = {}
            for tag in self._defs.values():
                published_by_type[tag.group] = published_by_type.get(tag.group, 0) + 1

            for eq_type, items in self.equipment.items():
                type_def = self.equipment_types.get(eq_type) if isinstance(self.equipment_types.get(eq_type), dict) else {}
                type_root = self._extract_root(type_def)
                info: dict[str, Any] = {
                    "equipmentCount": len(items),
                    "publishedPlugCount": published_by_type.get(eq_type, 0),
                    "unresolvedStatusCount": unresolved_by_type.get(eq_type, 0),
                }
                if type_root:
                    info["root"] = type_root
                counts_by_type[eq_type] = info

            return {
                "schemaVersion": self.schema_version,
                "description": self.description,
                "sources": self.sources,
                "equipmentCount": sum(len(items) for items in self.equipment.values()),
                "publishedPlugCount": len(self._defs),
                "unresolvedStatusCount": len(self.unresolved_statuses),
                "countsByType": counts_by_type,
                "generationNotes": self.generation_notes,
            }

    def build_equipment_mapping(self) -> dict[str, dict[str, Any]]:
        """Derive logical equipment -> plug -> tagId mapping from loaded v2 equipment & tags."""
        with self._lock:
            eq_map: dict[str, dict[str, Any]] = {}
            if self.equipment:
                for eq_type, items in self.equipment.items():
                    type_def = self.equipment_types.get(eq_type) if isinstance(self.equipment_types.get(eq_type), dict) else {}
                    ghil_symbol = str(type_def.get("ghilSymbol") or eq_type)
                    for item in items:
                        eq_name = str(item.get("name") or "")
                        if not eq_name:
                            continue
                        plugs: dict[str, str] = {}
                        for pid in item.get("plugs") or []:
                            pid_str = str(pid)
                            tdef = self._defs.get(pid_str)
                            if tdef is None:
                                continue
                            pkey = tdef.property_key or pid_str.split(".")[-1]
                            plugs[pkey] = tdef.id
                        if not plugs:
                            # Include equipment even with 0 published plugs so UI/validation knows it exists
                            pass
                        eq_map[eq_name] = {
                            "type": eq_type,
                            "ghilSymbol": ghil_symbol,
                            "systemDbId": str(item.get("systemDbId") or ""),
                            "attributes": item.get("attributes") if isinstance(item.get("attributes"), dict) else {},
                            "plugs": plugs,
                        }
            # Ensure any tag with explicit `equipment` & `property_key` is also mapped
            for tag in self._defs.values():
                if not tag.equipment:
                    continue
                entry = eq_map.setdefault(tag.equipment, {
                    "type": tag.group,
                    "ghilSymbol": tag.ghil_symbol or tag.group,
                    "systemDbId": tag.system_db_id,
                    "attributes": {},
                    "plugs": {},
                })
                pkey = tag.property_key or tag.id.split(".")[-1]
                entry["plugs"].setdefault(pkey, tag.id)
            return eq_map

    def merge_equipment_mapping(self, base_mapping: dict[str, Any]) -> dict[str, Any]:
        """Return a combined project mapping containing both v2 derived equipment and file overrides/routes."""
        merged: dict[str, Any] = {
            "schemaVersion": base_mapping.get("schemaVersion", 1),
            "projectName": base_mapping.get("projectName", "HMI-TestBench"),
            "description": base_mapping.get("description", ""),
            "equipment": {},
            "routes": dict(base_mapping.get("routes") or {}),
            "equipmentTypes": {},
        }
        derived = self.build_equipment_mapping()
        merged["equipment"].update(derived)

        # Merge explicit mappings from project_mapping.json ONLY when their referenced tags exist in TagStore
        # (or when there are no derived v2 tags, keep them so validation reports exact missing tags).
        file_eq = base_mapping.get("equipment") if isinstance(base_mapping.get("equipment"), dict) else {}
        with self._lock:
            for eq_name, eq_info in file_eq.items():
                if not isinstance(eq_info, dict):
                    continue
                plugs = eq_info.get("plugs") if isinstance(eq_info.get("plugs"), dict) else {}
                if self.schema_version == 2 and derived and plugs:
                    valid_plugs = {k: v for k, v in plugs.items() if str(v) in self._defs}
                    if not valid_plugs:
                        continue
                    existing = merged["equipment"].get(eq_name)
                    if existing:
                        combined_plugs = dict(existing.get("plugs") or {})
                        combined_plugs.update(valid_plugs)
                        merged["equipment"][eq_name] = {**existing, **eq_info, "plugs": combined_plugs}
                    else:
                        merged["equipment"][eq_name] = {**eq_info, "plugs": valid_plugs}
                else:
                    merged["equipment"][eq_name] = eq_info

        # Build sorted equipmentTypes -> [eqNames] index for fast UI filtering
        by_type: dict[str, list[str]] = {}
        for eq_name, info in merged["equipment"].items():
            et = str(info.get("type") or "Other")
            by_type.setdefault(et, []).append(eq_name)
        merged["equipmentTypes"] = {k: sorted(v) for k, v in sorted(by_type.items())}
        return merged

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

    def snapshot(self, *, group: str | None = None, equipment: str | None = None, search: str | None = None) -> list[dict[str, Any]]:
        """Return serializable tag state including OPC DA mapping metadata, with optional filters."""
        q = (search or "").strip().lower()
        with self._lock:
            out: list[dict[str, Any]] = []
            for tag_id, tag in self._defs.items():
                if group and tag.group != group:
                    continue
                if equipment and tag.equipment != equipment:
                    continue
                if q:
                    hay = f"{tag_id} {tag.equipment} {tag.property_key} {tag.opcua_relative_path} {tag.cluster_name} {tag.root_path} {tag.description}".lower()
                    if q not in hay:
                        continue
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
                    **({"equipment": tag.equipment} if tag.equipment else {}),
                    **({"property": tag.property_key} if tag.property_key else {}),
                    **({"opcUaRelativePath": tag.opcua_relative_path} if tag.opcua_relative_path else {}),
                    **({"clusterName": tag.cluster_name} if tag.cluster_name else {}),
                    **({"root": tag.root_path} if tag.root_path else {}),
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
