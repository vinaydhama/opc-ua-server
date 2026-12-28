"""asyncua 3.x OPC UA server wired to the shared TagStore (OPC-01, OPC-02, OPC-03)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from asyncua import Server, ua
from asyncua.common.methods import uamethod
from asyncua.common.node import Node

from .models import TagDef, values_equal
from .tag_store import TagStore

LOGGER = logging.getLogger("opcua_sim.opcua")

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
    ) -> None:
        self.tag_store = tag_store
        self.endpoint = endpoint
        self.server_name = server_name
        self.application_uri = application_uri
        self.namespace_uri = namespace_uri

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

        self.ns_idx = await self.server.register_namespace(self.namespace_uri)
        objects = self.server.nodes.objects
        root = await objects.add_object_with_id(
            ua.NodeId("Simulator", self.ns_idx),
            ua.QualifiedName("Simulator", self.ns_idx),
        )

        groups: dict[str, Node] = {}
        equipment_nodes: dict[tuple[str, str], Node] = {}
        for tdef in self.tag_store.list_defs():
            if tdef.group not in groups:
                groups[tdef.group] = await root.add_object_with_id(
                    ua.NodeId(f"Group.{tdef.group}", self.ns_idx),
                    ua.QualifiedName(tdef.group, self.ns_idx),
                )
            parent = groups[tdef.group]
            if tdef.equipment:
                eq_key = (tdef.group, tdef.equipment)
                if eq_key not in equipment_nodes:
                    eq_node_id = f"Equipment.{tdef.group}.{tdef.equipment}"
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
