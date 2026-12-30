"""Export focused/used simulated tags as OPC UA files for OPC UA client applications.

Supports:
  1. Standard OPC UA NodeSet2 XML (http://opcfoundation.org/UA/2011/03/UANodeSet.xsd)
     compatible with UaExpert, Prosys, open62541, asyncua, Ignition, etc.
  2. Lightweight OPC UA Client Tag List JSON for custom client applications.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

from .models import TagDef, parse_opcua_root_path
from .tag_store import TagStore

UANODESET_NS = "http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"
UATYPES_NS = "http://opcfoundation.org/UA/2008/02/Types.xsd"

DATA_TYPE_TO_UA_BUILTIN = {
    "Boolean": ("Boolean", "i=1"),
    "Int32": ("Int32", "i=6"),
    "Int64": ("Int64", "i=8"),
    "Double": ("Double", "i=11"),
    "String": ("String", "i=12"),
}


def _select_tags(tag_store: TagStore, tag_ids: list[str] | None) -> list[TagDef]:
    if not tag_ids:
        return tag_store.list_defs()
    seen: set[str] = set()
    selected: list[TagDef] = []
    for tid in tag_ids:
        if tid in seen or not tag_store.has_tag(tid):
            continue
        seen.add(tid)
        selected.append(tag_store.get_def(tid))
    return selected


def export_opcua_client_json(
    tag_store: TagStore,
    endpoint: str,
    namespace_uri: str,
    namespace_index: int,
    *,
    tag_ids: list[str] | None = None,
    scenario_name: str | None = None,
    affected_plugs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a JSON tag-list descriptor consumable by OPC UA client applications."""
    selected = _select_tags(tag_store, tag_ids)
    plug_by_tag: dict[str, list[str]] = {}
    for entry in (affected_plugs or []):
        tid = entry.get("tagId")
        eq = entry.get("equipment")
        plug = entry.get("plug")
        if tid and eq and plug:
            plug_by_tag.setdefault(str(tid), []).append(f"{eq}.{plug}")

    return {
        "format": "opcua-client-tag-list",
        "schemaVersion": 1,
        "exportedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "opcuaEndpoint": endpoint,
        "namespaceUri": namespace_uri,
        "namespaceIndex": namespace_index,
        "scenario": scenario_name,
        "scope": "focused" if tag_ids else "all",
        "nodeCount": len(selected),
        "nodes": [
            {
                "nodeId": f"ns={namespace_index};s={t.id}",
                "identifier": t.id,
                "browseName": t.property_key or t.id.split(".")[-1],
                "displayName": t.id,
                "group": t.group,
                "daItemId": t.da_item_id,
                "dataType": t.data_type,
                "access": t.access,
                "accessLevel": 3 if t.writable else 1,
                "initialValue": t.initial_value,
                "currentValue": tag_store.get_value(t.id),
                "unit": t.unit,
                "enumValues": list(t.enum_values),
                "plugs": plug_by_tag.get(t.id, []),
                "description": t.description,
                **({"equipment": t.equipment} if t.equipment else {}),
                **({"property": t.property_key} if t.property_key else {}),
                **({"opcUaRelativePath": t.opcua_relative_path} if t.opcua_relative_path else {}),
                **({"clusterName": t.cluster_name} if t.cluster_name else {}),
                **({"autoSubscription": True} if t.auto_subscription else {}),
                **({"systemDbId": t.system_db_id} if t.system_db_id else {}),
                **({"root": t.root_path} if t.root_path else {}),
            }
            for t in selected
        ],
    }


def export_opcua_nodeset_xml(
    tag_store: TagStore,
    endpoint: str,
    namespace_uri: str,
    *,
    tag_ids: list[str] | None = None,
    scenario_name: str | None = None,
) -> bytes:
    """Serialize selected tags as a standards-compliant OPC UA NodeSet2 XML document."""
    ET.register_namespace("", UANODESET_NS)
    ET.register_namespace("uax", UATYPES_NS)

    selected = _select_tags(tag_store, tag_ids)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    root = ET.Element(f"{{{UANODESET_NS}}}UANodeSet")
    root.append(ET.Comment(
        f" OPC UA Client Export | Endpoint: {endpoint} | Scenario: {scenario_name or 'ALL'} | Tags: {len(selected)} "
    ))

    ns_uris = ET.SubElement(root, f"{{{UANODESET_NS}}}NamespaceUris")
    uri_el = ET.SubElement(ns_uris, f"{{{UANODESET_NS}}}Uri")
    uri_el.text = namespace_uri

    models = ET.SubElement(root, f"{{{UANODESET_NS}}}Models")
    ET.SubElement(
        models,
        f"{{{UANODESET_NS}}}Model",
        {"ModelUri": namespace_uri, "Version": "1.0.0", "PublicationDate": now_iso},
    )

    aliases = ET.SubElement(root, f"{{{UANODESET_NS}}}Aliases")
    for alias_name, nid in (
        ("Boolean", "i=1"),
        ("Int32", "i=6"),
        ("Int64", "i=8"),
        ("Double", "i=11"),
        ("String", "i=12"),
        ("Organizes", "i=35"),
        ("HasTypeDefinition", "i=40"),
        ("HasComponent", "i=47"),
        ("BaseDataVariableType", "i=63"),
        ("FolderType", "i=61"),
    ):
        a_el = ET.SubElement(aliases, f"{{{UANODESET_NS}}}Alias", {"Alias": alias_name})
        a_el.text = nid

    anchor_node_ids = {
        "Root": "i=84",
        "Objects": "i=85",
        "Types": "i=86",
        "Views": "i=87",
    }

    sim_refs: ET.Element | None = None

    def ensure_simulator_root() -> ET.Element:
        nonlocal sim_refs
        if sim_refs is not None:
            return sim_refs
        sim_obj = ET.SubElement(
            root,
            f"{{{UANODESET_NS}}}UAObject",
            {"NodeId": "ns=1;s=Simulator", "BrowseName": "1:Simulator"},
        )
        dn = ET.SubElement(sim_obj, f"{{{UANODESET_NS}}}DisplayName")
        dn.text = "Simulator"
        refs = ET.SubElement(sim_obj, f"{{{UANODESET_NS}}}References")
        r_org = ET.SubElement(refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "Organizes", "IsForward": "false"})
        r_org.text = "i=85"
        r_td = ET.SubElement(refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "HasTypeDefinition"})
        r_td.text = "FolderType"
        sim_refs = refs
        return sim_refs

    # Deduplicated custom Root folders, legacy Simulator Group folders, and Equipment folders
    created_root_folders: dict[tuple[str, tuple[str, ...]], tuple[str, ET.Element]] = {}
    created_groups: dict[str, ET.Element] = {}
    created_equipment: dict[tuple[str, str, str], tuple[str, ET.Element]] = {}
    used_eq_nids: set[str] = set()

    def ensure_root_folder(root_path: str) -> tuple[str, ET.Element | None]:
        anchor, segments = parse_opcua_root_path(root_path)
        parent_id = anchor_node_ids.get(anchor, "i=85")
        parent_refs: ET.Element | None = None
        acc: list[str] = []
        for seg in segments:
            acc.append(seg)
            fkey = (anchor, tuple(acc))
            if fkey not in created_root_folders:
                prefix = f"{anchor}." if anchor != "Objects" else ""
                fid = f"ns=1;s=Root.{prefix}{'.'.join(acc)}"
                f_el = ET.SubElement(
                    root,
                    f"{{{UANODESET_NS}}}UAObject",
                    {"NodeId": fid, "BrowseName": f"1:{seg}", "ParentNodeId": parent_id},
                )
                f_dn = ET.SubElement(f_el, f"{{{UANODESET_NS}}}DisplayName")
                f_dn.text = seg
                f_refs = ET.SubElement(f_el, f"{{{UANODESET_NS}}}References")
                f_parent = ET.SubElement(f_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "Organizes", "IsForward": "false"})
                f_parent.text = parent_id
                f_td = ET.SubElement(f_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "HasTypeDefinition"})
                f_td.text = "FolderType"
                if parent_refs is not None:
                    pf = ET.SubElement(parent_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "Organizes"})
                    pf.text = fid
                created_root_folders[fkey] = (fid, f_refs)
            parent_id, parent_refs = created_root_folders[fkey]
        return parent_id, parent_refs

    for t in selected:
        if t.root_path:
            parent_id, parent_refs = ensure_root_folder(t.root_path)
            eq_parent_ref_type = "Organizes"
        else:
            s_refs = ensure_simulator_root()
            if t.group not in created_groups:
                gid = f"ns=1;s=Group.{t.group}"
                g_el = ET.SubElement(
                    root,
                    f"{{{UANODESET_NS}}}UAObject",
                    {"NodeId": gid, "BrowseName": f"1:{t.group}", "ParentNodeId": "ns=1;s=Simulator"},
                )
                g_dn = ET.SubElement(g_el, f"{{{UANODESET_NS}}}DisplayName")
                g_dn.text = t.group
                g_refs = ET.SubElement(g_el, f"{{{UANODESET_NS}}}References")
                g_parent = ET.SubElement(g_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "Organizes", "IsForward": "false"})
                g_parent.text = "ns=1;s=Simulator"
                g_td = ET.SubElement(g_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "HasTypeDefinition"})
                g_td.text = "FolderType"
                created_groups[t.group] = g_refs

                s_ref = ET.SubElement(s_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "Organizes"})
                s_ref.text = gid
            parent_id = f"ns=1;s=Group.{t.group}"
            parent_refs = created_groups[t.group]
            eq_parent_ref_type = "Organizes"

        parent_ref_type = "HasComponent"
        if t.equipment:
            eq_key = (t.root_path, t.group, t.equipment)
            if eq_key not in created_equipment:
                base_nid = f"ns=1;s=Equipment.{t.group}.{t.equipment}"
                eq_id = base_nid
                if eq_id in used_eq_nids:
                    _anc, segs = parse_opcua_root_path(t.root_path)
                    suffix = ".".join(segs) if segs else "default"
                    eq_id = f"{base_nid}.{suffix}"
                used_eq_nids.add(eq_id)
                eq_el = ET.SubElement(
                    root,
                    f"{{{UANODESET_NS}}}UAObject",
                    {"NodeId": eq_id, "BrowseName": f"1:{t.equipment}", "ParentNodeId": parent_id},
                )
                eq_dn = ET.SubElement(eq_el, f"{{{UANODESET_NS}}}DisplayName")
                eq_dn.text = t.equipment
                eq_refs = ET.SubElement(eq_el, f"{{{UANODESET_NS}}}References")
                eq_parent = ET.SubElement(eq_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": eq_parent_ref_type, "IsForward": "false"})
                eq_parent.text = parent_id
                eq_td = ET.SubElement(eq_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "HasTypeDefinition"})
                eq_td.text = "FolderType"
                created_equipment[eq_key] = (eq_id, eq_refs)

                if parent_refs is not None:
                    g_eq_fwd = ET.SubElement(parent_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": eq_parent_ref_type})
                    g_eq_fwd.text = eq_id
            parent_id, parent_refs = created_equipment[eq_key]

        dt_alias, _ = DATA_TYPE_TO_UA_BUILTIN.get(t.data_type, ("String", "i=12"))
        node_id = f"ns=1;s={t.id}"
        access_level = "3" if t.writable else "1"
        short_name = t.property_key or t.id.split(".")[-1]

        v_el = ET.SubElement(
            root,
            f"{{{UANODESET_NS}}}UAVariable",
            {
                "NodeId": node_id,
                "BrowseName": f"1:{short_name}",
                "ParentNodeId": parent_id,
                "DataType": dt_alias,
                "AccessLevel": access_level,
                "UserAccessLevel": access_level,
            },
        )
        v_dn = ET.SubElement(v_el, f"{{{UANODESET_NS}}}DisplayName")
        v_dn.text = t.id
        desc_parts = [
            p for p in (
                t.description,
                f"Root: {t.root_path}" if t.root_path else "",
                f"OPC UA Path: {t.opcua_relative_path}" if t.opcua_relative_path and t.opcua_relative_path not in t.description else "",
                f"Cluster: {t.cluster_name}" if t.cluster_name and t.cluster_name not in t.description else "",
                f"DA Item: {t.da_item_id}" if t.da_item_id else "",
            ) if p
        ]
        if desc_parts:
            v_desc = ET.SubElement(v_el, f"{{{UANODESET_NS}}}Description")
            v_desc.text = " | ".join(desc_parts)

        v_refs = ET.SubElement(v_el, f"{{{UANODESET_NS}}}References")
        vp = ET.SubElement(v_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": parent_ref_type, "IsForward": "false"})
        vp.text = parent_id
        vt = ET.SubElement(v_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": "HasTypeDefinition"})
        vt.text = "BaseDataVariableType"

        if parent_refs is not None:
            p_fwd = ET.SubElement(parent_refs, f"{{{UANODESET_NS}}}Reference", {"ReferenceType": parent_ref_type})
            p_fwd.text = node_id

        val_wrap = ET.SubElement(v_el, f"{{{UANODESET_NS}}}Value")
        cur_val = tag_store.get_value(t.id)
        val_el = ET.SubElement(val_wrap, f"{{{UATYPES_NS}}}{dt_alias}")
        if t.data_type == "Boolean":
            val_el.text = "true" if cur_val else "false"
        else:
            val_el.text = str(cur_val)

    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def export_opcua_client_json_bytes(**kwargs: Any) -> bytes:
    return (json.dumps(export_opcua_client_json(**kwargs), indent=2) + "\n").encode("utf-8")
