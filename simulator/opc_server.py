"""asyncua 3.x OPC UA server wired to the shared TagStore (OPC-01, OPC-02, OPC-03)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from asyncua import Server, ua
from asyncua.common.manage_nodes import create_folder_with_id
from asyncua.common.methods import uamethod
from asyncua.common.node import Node
from asyncua.server.internal_session import InternalSession, SessionCloseReason
from asyncua.crypto.permission_rules import User, UserRole

from .client_traffic_log import ClientTrafficLog, classify_quality
from .models import TagDef, parse_opcua_root_path, values_equal
from .tag_store import TagStore

LOGGER = logging.getLogger("opcua_sim.opcua")


def _format_peer(name: Any) -> str:
    if isinstance(name, tuple) and len(name) >= 2:
        return f"{name[0]}:{name[1]}"
    return str(name or "")


def _attr_name(attr_id: Any) -> str:
    try:
        return ua.AttributeIds(attr_id).name
    except Exception:
        return str(attr_id)


def _status_info(sc: ua.StatusCode | None) -> tuple[str, str, bool, bool]:
    if sc is None:
        return "Good", "Good", True, False
    try:
        name = str(sc.name or "")
    except Exception:
        name = f"0x{int(sc.value):08X}"
    is_good = bool(sc.is_good())
    is_bad = bool(sc.is_bad())
    quality = classify_quality(name, is_good=is_good, is_bad=is_bad)
    return name, quality, is_good, is_bad


_STOP_ROOT_IDS = {
    ua.NodeId(ua.ObjectIds.ObjectsFolder),
    ua.NodeId(ua.ObjectIds.TypesFolder),
    ua.NodeId(ua.ObjectIds.ViewsFolder),
    ua.NodeId(ua.ObjectIds.RootFolder),
}

_PARENT_REF_PRIORITY: dict[int, int] = {
    ua.ObjectIds.Organizes: 0,
    ua.ObjectIds.HasComponent: 1,
    ua.ObjectIds.HasProperty: 2,
    ua.ObjectIds.HasOrderedComponent: 3,
    ua.ObjectIds.HasChild: 4,
    ua.ObjectIds.Aggregates: 5,
    ua.ObjectIds.HasSubtype: 6,
    ua.ObjectIds.HasEventSource: 7,
    ua.ObjectIds.HasNotifier: 8,
}

_MAX_PATH_CACHE = 5000


def _ref_type_name(aspace: Any, ref_type_id: ua.NodeId | None) -> str:
    if ref_type_id is None or (ref_type_id.NamespaceIndex == 0 and ref_type_id.Identifier == 0):
        return "HierarchicalReferences"
    try:
        nd = aspace.get(ref_type_id)
        if nd is not None and ua.AttributeIds.BrowseName in nd.attributes:
            bn = nd.attributes[ua.AttributeIds.BrowseName].value.Value.Value
            if bn and bn.Name:
                return str(bn.Name)
    except Exception:
        pass
    if ref_type_id.NamespaceIndex == 0 and isinstance(ref_type_id.Identifier, int):
        known = ua.ObjectIdNames.get(ref_type_id.Identifier)
        if known:
            return str(known)
    return ref_type_id.to_string()


def _resolve_node_plug_path(aspace: Any, node_id: ua.NodeId, cache: dict[str, str]) -> str:
    """Resolve a NodeId to its full <RefType>ns:BrowseName path from Objects/Types/Views/Root."""
    if node_id in _STOP_ROOT_IDS:
        return ""
    nid_str = node_id.to_string()
    cached = cache.get(nid_str)
    if cached:
        return cached
    parts: list[str] = []
    cur = node_id
    seen: set[ua.NodeId] = set()
    while cur not in _STOP_ROOT_IDS and cur not in seen and len(parts) < 24:
        seen.add(cur)
        nd = aspace.get(cur)
        if nd is None:
            return ""
        inv_refs = [
            r for r in nd.references
            if not r.IsForward and r.ReferenceTypeId.Identifier not in (ua.ObjectIds.HasTypeDefinition, ua.ObjectIds.HasModellingRule)
        ]
        if not inv_refs:
            break
        inv_refs.sort(
            key=lambda r: _PARENT_REF_PRIORITY.get(r.ReferenceTypeId.Identifier, 50)
            if r.ReferenceTypeId.NamespaceIndex == 0 and isinstance(r.ReferenceTypeId.Identifier, int)
            else 40
        )
        parent_ref = inv_refs[0]
        bn_attr = nd.attributes.get(ua.AttributeIds.BrowseName)
        if bn_attr is None or bn_attr.value is None or bn_attr.value.Value is None:
            return ""
        bn = bn_attr.value.Value.Value
        rname = _ref_type_name(aspace, parent_ref.ReferenceTypeId)
        parts.append(f"<{rname}>{bn.NamespaceIndex}:{bn.Name}")
        cur = parent_ref.NodeId
    path = "".join(reversed(parts))
    if path and len(cache) < _MAX_PATH_CACHE:
        cache[nid_str] = path
    return path


def _format_browse_path(aspace: Any, bp: ua.BrowsePath, cache: dict[str, str]) -> str:
    """Format an OPC UA BrowsePath request as <RefType>ns:TargetName..."""
    start_id = bp.StartingNode
    if start_id in _STOP_ROOT_IDS:
        prefix = ""
    else:
        resolved_start = _resolve_node_plug_path(aspace, start_id, cache)
        prefix = resolved_start if resolved_start else f"[{start_id.to_string()}]"
    parts: list[str] = []
    elements = (bp.RelativePath.Elements if bp.RelativePath else None) or []
    for el in elements:
        rname = _ref_type_name(aspace, el.ReferenceTypeId)
        if getattr(el, "IsInverse", False):
            rname = f"!{rname}"
        t_ns = el.TargetName.NamespaceIndex if el.TargetName else 0
        t_name = (el.TargetName.Name if el.TargetName else "") or ""
        parts.append(f"<{rname}>{t_ns}:{t_name}")
    return prefix + "".join(parts)


def _normalize_target_node_id(target_id: ua.ExpandedNodeId) -> ua.NodeId:
    """Convert an ExpandedNodeId (serverIndex 0) into a plain NodeId matching Read/Write/Subscribe logs."""
    return ua.NodeId(target_id.Identifier, target_id.NamespaceIndex)


def _make_logging_session_class(
    tag_store: TagStore,
    traffic_log: ClientTrafficLog,
    path_cache: dict[str, str],
) -> type[InternalSession]:
    """Build an InternalSession subclass that logs external client requests/responses."""

    class _TrafficLoggingSession(InternalSession):
        def _peer_str(self) -> str:
            return _format_peer(self.name)

        def _client_id(self) -> str:
            if getattr(self, "_cached_client_id", ""):
                return self._cached_client_id
            peer = self._peer_str()
            app_name = getattr(self, "_client_app_name", "") or ""
            sess_name = getattr(self, "_client_session_name", "") or ""
            app_uri = self.client_application_uri or ""
            sid = self.session_id.to_string()
            label = sess_name or app_name or app_uri or f"session-{sid}"
            if peer:
                cid = f"{label} ({peer})"
            else:
                cid = f"{label} [{sid}]"
            self._cached_client_id = cid
            return cid

        def _tag_meta(self, node_id: ua.NodeId) -> tuple[str, str, str, str, bool]:
            ident = str(node_id.Identifier) if node_id.Identifier is not None else ""
            if tag_store.has_tag(ident):
                tdef = tag_store.get_def(ident)
                return tdef.id, tdef.equipment, tdef.property_key, tdef.opcua_relative_path, True
            return ident, "", "", "", False

        def _plug_path(self, node_id: ua.NodeId) -> str:
            return _resolve_node_plug_path(self.aspace, node_id, path_cache)

        async def create_session(
            self, parameters: ua.CreateSessionParameters, sockname: Any = None
        ) -> ua.CreateSessionResult:
            res = await super().create_session(parameters, sockname=sockname)
            if self.external:
                self._client_session_name = str(parameters.SessionName or "").strip()
                app_desc = parameters.ClientDescription
                self._client_app_name = str(
                    (app_desc.ApplicationName.Text if app_desc and app_desc.ApplicationName else "") or ""
                ).strip()
                self._cached_client_id = ""
                cid = self._client_id()
                peer = self._peer_str()
                sid = self.session_id.to_string()
                uri = str(self.client_application_uri or "")
                traffic_log.register_client(
                    cid,
                    session_id=sid,
                    session_name=self._client_session_name,
                    client_name=self._client_app_name,
                    client_app_uri=uri,
                    peer=peer,
                    connected=True,
                )
                traffic_log.record(
                    client_id=cid,
                    op="Connect",
                    request_data={
                        "sessionName": self._client_session_name,
                        "applicationName": self._client_app_name,
                        "applicationUri": uri,
                        "endpointUrl": str(parameters.EndpointUrl or ""),
                    },
                    response_data={"sessionId": sid, "statusCode": "Good"},
                    status_code="Good",
                    quality="Good",
                    tag_available=True,
                    message=f"Client connected ({cid})",
                    session_id=sid,
                    peer=peer,
                    client_app_uri=uri,
                )
            return res

        async def close_session(
            self, delete_subs: bool = True, reason: SessionCloseReason = SessionCloseReason.NORMAL
        ) -> None:
            if self.external:
                cid = self._client_id()
                traffic_log.mark_client_disconnected(cid)
                traffic_log.record(
                    client_id=cid,
                    op="Disconnect",
                    request_data={"deleteSubscriptions": delete_subs},
                    response_data={"reason": str(reason.name if hasattr(reason, "name") else reason)},
                    status_code="Good",
                    quality="Good",
                    tag_available=True,
                    message=f"Client disconnected ({cid})",
                    session_id=self.session_id.to_string(),
                    peer=self._peer_str(),
                    client_app_uri=str(self.client_application_uri or ""),
                )
            await super().close_session(delete_subs=delete_subs, reason=reason)

        async def read(self, parameters: ua.ReadParameters) -> list[ua.DataValue]:
            t0 = time.monotonic()
            results = await super().read(parameters)
            if not self.external:
                return results
            # Ensure unavailable nodes explicitly carry BadNodeIdUnknown quality
            normalized: list[ua.DataValue] = []
            for rv, dv in zip(parameters.NodesToRead, results):
                sc_name, quality, _good, is_bad = _status_info(dv.StatusCode)
                if sc_name == "BadNodeIdUnknown" and not is_bad:
                    dv = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown))
                normalized.append(dv)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            cid = self._client_id()
            sid = self.session_id.to_string()
            peer = self._peer_str()
            uri = str(self.client_application_uri or "")
            per_item_ms = elapsed_ms / max(1, len(parameters.NodesToRead))
            for rv, dv in zip(parameters.NodesToRead, normalized):
                nid_str = rv.NodeId.to_string()
                plug_path = self._plug_path(rv.NodeId)
                display_target = plug_path or nid_str
                attr = _attr_name(rv.AttributeId)
                sc_name, quality, _good, is_bad = _status_info(dv.StatusCode)
                tag_id, eq, prop, rel_path, known_tag = self._tag_meta(rv.NodeId)
                tag_available = sc_name != "BadNodeIdUnknown"
                val = dv.Value.Value if (dv.Value is not None and not is_bad) else None
                msg = (
                    f"Read {display_target} [{attr}] -> {val!r} ({sc_name})"
                    if tag_available and not is_bad
                    else (
                        f"Unavailable tag requested: {display_target} [{attr}] -> BadQuality ({sc_name})"
                        if not tag_available
                        else f"Read {display_target} [{attr}] -> {sc_name}"
                    )
                )
                traffic_log.record(
                    client_id=cid,
                    op="Read",
                    node_id=nid_str,
                    plug_path=plug_path,
                    tag_id=tag_id,
                    equipment=eq,
                    property_key=prop,
                    opcua_relative_path=rel_path,
                    attribute=attr,
                    request_data={"nodeId": nid_str, "plugPath": plug_path, "attribute": attr, "indexRange": rv.IndexRange or ""},
                    response_data={"value": val, "statusCode": sc_name, "quality": quality},
                    value=val,
                    status_code=sc_name,
                    quality=quality,
                    tag_available=tag_available,
                    duration_ms=per_item_ms,
                    message=msg,
                    session_id=sid,
                    peer=peer,
                    client_app_uri=uri,
                )
            return normalized

        async def write(self, parameters: ua.WriteParameters) -> list[ua.StatusCode]:
            t0 = time.monotonic()
            results = await super().write(parameters)
            if not self.external:
                return results
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            cid = self._client_id()
            sid = self.session_id.to_string()
            peer = self._peer_str()
            uri = str(self.client_application_uri or "")
            per_item_ms = elapsed_ms / max(1, len(parameters.NodesToWrite))
            for wv, sc in zip(parameters.NodesToWrite, results):
                nid_str = wv.NodeId.to_string()
                plug_path = self._plug_path(wv.NodeId)
                display_target = plug_path or nid_str
                attr = _attr_name(wv.AttributeId)
                sc_name, quality, _good, is_bad = _status_info(sc)
                tag_id, eq, prop, rel_path, _known = self._tag_meta(wv.NodeId)
                tag_available = sc_name != "BadNodeIdUnknown"
                req_val = wv.Value.Value.Value if (wv.Value is not None and wv.Value.Value is not None) else None
                msg = (
                    f"Write {display_target} [{attr}] = {req_val!r} -> {sc_name}"
                    if tag_available
                    else f"Write to unavailable tag: {display_target} = {req_val!r} -> BadQuality ({sc_name})"
                )
                traffic_log.record(
                    client_id=cid,
                    op="Write",
                    node_id=nid_str,
                    plug_path=plug_path,
                    tag_id=tag_id,
                    equipment=eq,
                    property_key=prop,
                    opcua_relative_path=rel_path,
                    attribute=attr,
                    request_data={"nodeId": nid_str, "plugPath": plug_path, "attribute": attr, "value": req_val},
                    response_data={"statusCode": sc_name, "quality": quality},
                    requested_value=req_val,
                    value=req_val if not is_bad else None,
                    status_code=sc_name,
                    quality=quality,
                    tag_available=tag_available,
                    duration_ms=per_item_ms,
                    message=msg,
                    session_id=sid,
                    peer=peer,
                    client_app_uri=uri,
                )
            return results

        async def create_monitored_items(
            self, parameters: ua.CreateMonitoredItemsParameters
        ) -> list[ua.MonitoredItemCreateResult]:
            t0 = time.monotonic()
            results = await super().create_monitored_items(parameters)
            if not self.external:
                return results
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            cid = self._client_id()
            sid = self.session_id.to_string()
            peer = self._peer_str()
            uri = str(self.client_application_uri or "")
            per_item_ms = elapsed_ms / max(1, len(parameters.ItemsToCreate))
            for item_req, item_res in zip(parameters.ItemsToCreate, results):
                nid = item_req.ItemToMonitor.NodeId
                nid_str = nid.to_string()
                plug_path = self._plug_path(nid)
                display_target = plug_path or nid_str
                attr = _attr_name(item_req.ItemToMonitor.AttributeId)
                sc_name, quality, _good, is_bad = _status_info(item_res.StatusCode)
                tag_id, eq, prop, rel_path, _known = self._tag_meta(nid)
                tag_available = sc_name != "BadNodeIdUnknown"
                samp = float(item_req.RequestedParameters.SamplingInterval or 0)
                msg = (
                    f"Subscribe {display_target} [{attr}] ({samp:.0f} ms) -> {sc_name}"
                    if tag_available
                    else f"Subscribe unavailable tag: {display_target} [{attr}] -> BadQuality ({sc_name})"
                )
                traffic_log.record(
                    client_id=cid,
                    op="Subscribe",
                    node_id=nid_str,
                    plug_path=plug_path,
                    tag_id=tag_id,
                    equipment=eq,
                    property_key=prop,
                    opcua_relative_path=rel_path,
                    attribute=attr,
                    request_data={
                        "nodeId": nid_str,
                        "plugPath": plug_path,
                        "attribute": attr,
                        "subscriptionId": int(parameters.SubscriptionId),
                        "samplingIntervalMs": samp,
                    },
                    response_data={
                        "monitoredItemId": int(item_res.MonitoredItemId),
                        "revisedSamplingIntervalMs": float(item_res.RevisedSamplingInterval or 0),
                        "statusCode": sc_name,
                        "quality": quality,
                    },
                    status_code=sc_name,
                    quality=quality,
                    tag_available=tag_available,
                    duration_ms=per_item_ms,
                    message=msg,
                    session_id=sid,
                    peer=peer,
                    client_app_uri=uri,
                )
            return results

        async def translate_browsepaths_to_nodeids(
            self, parameters: list[ua.BrowsePath]
        ) -> list[ua.BrowsePathResult]:
            t0 = time.monotonic()
            results = await super().translate_browsepaths_to_nodeids(parameters)
            if not self.external:
                return results
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            cid = self._client_id()
            sid = self.session_id.to_string()
            peer = self._peer_str()
            uri = str(self.client_application_uri or "")
            per_item_ms = elapsed_ms / max(1, len(parameters))
            for bp, res in zip(parameters, results):
                plug_path = _format_browse_path(self.aspace, bp, path_cache)
                sc_name, quality, is_good, _is_bad = _status_info(res.StatusCode)
                targets = res.Targets or []
                resolved_nid_str: str | None = None
                tag_id = ""
                eq = ""
                prop = ""
                rel_path = ""
                if is_good and targets:
                    target_nid = _normalize_target_node_id(targets[0].TargetId)
                    resolved_nid_str = target_nid.to_string()
                    if plug_path and len(path_cache) < _MAX_PATH_CACHE:
                        path_cache[resolved_nid_str] = plug_path
                    tag_id, eq, prop, rel_path, _known = self._tag_meta(target_nid)
                tag_available = is_good and bool(targets)
                msg = (
                    f"TranslateBrowsePath {plug_path} -> {resolved_nid_str} ({sc_name})"
                    if tag_available
                    else f"Unavailable plug path requested: {plug_path} -> BadQuality ({sc_name})"
                )
                traffic_log.record(
                    client_id=cid,
                    op="TranslateBrowsePath",
                    node_id=resolved_nid_str,
                    plug_path=plug_path,
                    tag_id=tag_id,
                    equipment=eq,
                    property_key=prop,
                    opcua_relative_path=rel_path,
                    attribute="",
                    request_data={
                        "startingNode": bp.StartingNode.to_string(),
                        "plugPath": plug_path,
                        "elementCount": len((bp.RelativePath.Elements if bp.RelativePath else None) or []),
                    },
                    response_data={
                        "nodeId": resolved_nid_str,
                        "targetCount": len(targets),
                        "statusCode": sc_name,
                        "quality": quality,
                    },
                    status_code=sc_name,
                    quality=quality,
                    tag_available=tag_available,
                    duration_ms=per_item_ms,
                    message=msg,
                    session_id=sid,
                    peer=peer,
                    client_app_uri=uri,
                )
            return results

    return _TrafficLoggingSession

VARIANT_TYPE_MAP: dict[str, ua.VariantType] = {
    "Boolean": ua.VariantType.Boolean,
    "Int32": ua.VariantType.Int32,
    "Int64": ua.VariantType.Int64,
    "Double": ua.VariantType.Double,
    "String": ua.VariantType.String,
}


def _to_variant(value: Any, data_type: str) -> ua.Variant:
    vtype = VARIANT_TYPE_MAP[data_type]
    if data_type == "Boolean":
        return ua.Variant(bool(value), vtype)
    if data_type in ("Int32", "Int64"):
        return ua.Variant(int(value), vtype)
    if data_type == "Double":
        return ua.Variant(float(value), vtype)
    return ua.Variant(str(value), vtype)


class _ClientWriteHandler:
    """Forwards external OPC UA client writes on writable nodes back to TagStore."""

    def __init__(self, opc_server: "OpcUaSimulatorServer") -> None:
        self._opc = opc_server

    def datachange_notification(self, node: Node, val: Any, _data: Any) -> None:
        tag_id = str(node.nodeid.Identifier)
        if not self._opc.tag_store.has_tag(tag_id):
            return
        tdef = self._opc.tag_store.get_def(tag_id)
        if not tdef.writable:
            return
        current = self._opc.tag_store.get_value(tag_id)
        # Skip echoes of writes that originated from TagStore (sim/reset/api)
        if values_equal(current, val, tdef.data_type):
            return
        try:
            self._opc.tag_store.set_value(tag_id, val, source="opcua_client", enforce_writable=True)
            LOGGER.info("OPC UA client wrote %s = %r", tag_id, val)
        except Exception as exc:
            LOGGER.warning("Rejected invalid OPC UA client write %s = %r: %s", tag_id, val, exc)


class OpcUaSimulatorServer:
    """Hosts the OPC UA address space backed by TagStore."""

    def __init__(
        self,
        tag_store: TagStore,
        endpoint: str,
        server_name: str,
        application_uri: str,
        namespace_uri: str,
        traffic_log: ClientTrafficLog | None = None,
    ) -> None:
        self.tag_store = tag_store
        self.endpoint = endpoint
        self.server_name = server_name
        self.application_uri = application_uri
        self.namespace_uri = namespace_uri
        self.traffic_log = traffic_log or ClientTrafficLog()
        self._path_cache: dict[str, str] = {}

        self.server = Server()
        self.ns_idx: int = 2
        self._nodes: dict[str, Node] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._write_sub: Any = None

    async def init(self) -> None:
        await self.server.init()
        self.server.set_endpoint(self.endpoint)
        self.server.set_server_name(self.server_name)
        await self.server.set_application_uri(self.application_uri)
        # Anonymous NoSecurity policy keeps HMI/test-bench setup simple.
        self.server.set_security_policy([ua.SecurityPolicyType.NoSecurity])

        # Hook external client session creation to log every plug request/response & bad-quality reply.
        session_cls = _make_logging_session_class(self.tag_store, self.traffic_log, self._path_cache)
        iserver = self.server.iserver

        def _create_logged_session(
            name: str, user: User = User(role=UserRole.Anonymous), external: bool = False
        ) -> InternalSession:
            return session_cls(iserver, iserver.aspace, iserver.subscription_service, name, user=user, external=external)

        iserver.create_session = _create_logged_session  # type: ignore[method-assign]

        self.ns_idx = await self.server.register_namespace(self.namespace_uri)
        anchor_nodes: dict[str, Node] = {
            "Root": self.server.nodes.root,
            "Objects": self.server.nodes.objects,
            "Types": self.server.get_node(ua.NodeIds.TypesFolder),
            "Views": self.server.get_node(ua.NodeIds.ViewsFolder),
        }
        objects = anchor_nodes["Objects"]
        root = await objects.add_object_with_id(
            ua.NodeId("Simulator", self.ns_idx),
            ua.QualifiedName("Simulator", self.ns_idx),
        )

        root_folders: dict[tuple[str, tuple[str, ...]], Node] = {}
        groups: dict[str, Node] = {}
        equipment_nodes: dict[tuple[str, str, str], Node] = {}
        used_eq_nids: set[str] = set()

        async def _ensure_root_folder(root_path: str) -> Node:
            anchor, segments = parse_opcua_root_path(root_path)
            parent_node = anchor_nodes.get(anchor, objects)
            acc: list[str] = []
            for seg in segments:
                acc.append(seg)
                fkey = (anchor, tuple(acc))
                if fkey not in root_folders:
                    prefix = f"{anchor}." if anchor != "Objects" else ""
                    folder_id = ua.NodeId(f"Root.{prefix}{'.'.join(acc)}", self.ns_idx)
                    root_folders[fkey] = await create_folder_with_id(
                        parent_node,
                        folder_id,
                        ua.QualifiedName(seg, self.ns_idx),
                    )
                parent_node = root_folders[fkey]
            return parent_node

        for tdef in self.tag_store.list_defs():
            if tdef.root_path:
                parent = await _ensure_root_folder(tdef.root_path)
            else:
                if tdef.group not in groups:
                    groups[tdef.group] = await root.add_object_with_id(
                        ua.NodeId(f"Group.{tdef.group}", self.ns_idx),
                        ua.QualifiedName(tdef.group, self.ns_idx),
                    )
                parent = groups[tdef.group]
            if tdef.equipment:
                eq_key = (tdef.root_path, tdef.group, tdef.equipment)
                if eq_key not in equipment_nodes:
                    base_nid = f"Equipment.{tdef.group}.{tdef.equipment}"
                    eq_node_id = base_nid
                    if eq_node_id in used_eq_nids:
                        _anc, segs = parse_opcua_root_path(tdef.root_path)
                        suffix = ".".join(segs) if segs else "default"
                        eq_node_id = f"{base_nid}.{suffix}"
                    used_eq_nids.add(eq_node_id)
                    equipment_nodes[eq_key] = await parent.add_object_with_id(
                        ua.NodeId(eq_node_id, self.ns_idx),
                        ua.QualifiedName(tdef.equipment, self.ns_idx),
                    )
                parent = equipment_nodes[eq_key]
            short_name = tdef.property_key or tdef.id.split(".")[-1]
            node = await parent.add_variable_with_id(
                ua.NodeId(tdef.id, self.ns_idx),
                ua.QualifiedName(short_name, self.ns_idx),
                _to_variant(self.tag_store.get_value(tdef.id), tdef.data_type),
            )
            desc = tdef.description
            if tdef.opcua_relative_path and tdef.opcua_relative_path not in desc:
                desc = f"{desc} ({tdef.opcua_relative_path})".strip()
            if tdef.cluster_name and tdef.cluster_name not in desc:
                desc = f"{desc} [{tdef.cluster_name}]".strip()
            if tdef.unit:
                desc = f"{desc} [{tdef.unit}]".strip()
            if desc:
                await node.write_attribute(
                    ua.AttributeIds.Description,
                    ua.DataValue(ua.Variant(ua.LocalizedText(desc), ua.VariantType.LocalizedText)),
                )
            if tdef.writable:
                await node.set_writable(True)
            self._nodes[tdef.id] = node

        controls = await root.add_object_with_id(
            ua.NodeId("Controls", self.ns_idx),
            ua.QualifiedName("Controls", self.ns_idx),
        )

        @uamethod
        async def reset_all(_parent: ua.NodeId) -> str:
            self.tag_store.reset_all()
            return "All tags reset to initial values"

        out_arg = ua.Argument(
            Name="Result",
            DataType=ua.NodeIds.String,
            ValueRank=-1,
            Description=ua.LocalizedText("Operation result"),
        )
        await controls.add_method_with_id(
            ua.NodeId("Controls.ResetAll", self.ns_idx),
            ua.QualifiedName("ResetAll", self.ns_idx),
            reset_all,
            [],
            [out_arg],
        )

    def _on_tag_change(self, tag: TagDef, new_value: Any, _old_value: Any, source: str) -> None:
        if source == "opcua_client" or self._loop is None:
            return
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(
            lambda t=tag, v=new_value: asyncio.create_task(self._push_to_opcua(t, v))
        )

    async def _push_to_opcua(self, tag: TagDef, value: Any) -> None:
        node = self._nodes.get(tag.id)
        if node is None:
            return
        dv = ua.DataValue(
            _to_variant(value, tag.data_type),
            SourceTimestamp=datetime.now(timezone.utc),
        )
        try:
            await self.server.write_attribute_value(node.nodeid, dv)
        except Exception:
            LOGGER.exception("Failed pushing %s = %r to OPC UA node", tag.id, value)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.tag_store.add_listener(self._on_tag_change)
        await self.server.start()

        # Monitor writable nodes so external HMI writes sync back to TagStore.
        rw_nodes = [
            self._nodes[tdef.id]
            for tdef in self.tag_store.list_defs()
            if tdef.writable and tdef.id in self._nodes
        ]
        if rw_nodes:
            self._write_sub = await self.server.create_subscription(100, _ClientWriteHandler(self))
            for node in rw_nodes:
                await self._write_sub.subscribe_data_change(node)

        LOGGER.info(
            "OPC UA server listening at %s (ns=%d, tags=%d, rw=%d)",
            self.endpoint,
            self.ns_idx,
            len(self._nodes),
            len(rw_nodes),
        )

    async def stop(self) -> None:
        if self._write_sub is not None:
            try:
                await self._write_sub.delete()
            except Exception:
                pass
            self._write_sub = None
        await self.server.stop()
        LOGGER.info("OPC UA server stopped.")
