"""Async OPC UA client manager allowing scenarios to write/read tags on other OPC UA servers."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from asyncua import Client, ua

from .models import SUPPORTED_DATA_TYPES, validate_and_coerce_value

LOGGER = logging.getLogger("opcua_sim.remote_client")

VARIANT_TYPE_MAP: dict[str, ua.VariantType] = {
    "Boolean": ua.VariantType.Boolean,
    "Int32": ua.VariantType.Int32,
    "Int64": ua.VariantType.Int64,
    "Double": ua.VariantType.Double,
    "String": ua.VariantType.String,
}


def _infer_data_type(value: Any) -> str:
    if isinstance(value, bool):
        return "Boolean"
    if isinstance(value, int):
        return "Int32" if -(2**31) <= value <= 2**31 - 1 else "Int64"
    if isinstance(value, float):
        return "Double"
    return "String"


def _normalize_connect_url(endpoint: str) -> str:
    url = str(endpoint or "").strip()
    if not url.startswith("opc.tcp://"):
        raise ValueError(f"Remote OPC UA endpoint must start with 'opc.tcp://', got {url!r}")
    return url.replace("opc.tcp://0.0.0.0:", "opc.tcp://127.0.0.1:")


def resolve_remote_target(
    remote_servers: dict[str, Any] | None,
    *,
    server_name: str = "",
    endpoint: str = "",
    namespace_uri: str = "",
    timeout_seconds: float | None = None,
) -> tuple[str, str, float]:
    """Resolve (endpoint, namespace_uri, timeout_seconds) from named server profile or direct endpoint."""
    profiles = remote_servers or {}
    ep = str(endpoint or "").strip()
    ns_uri = str(namespace_uri or "").strip()
    timeout = float(timeout_seconds) if timeout_seconds is not None else 5.0

    if server_name:
        if server_name not in profiles:
            raise ValueError(f"Unknown remote server profile {server_name!r}")
        prof = profiles[server_name]
        if isinstance(prof, str):
            ep = ep or prof
        elif isinstance(prof, dict):
            ep = ep or str(prof.get("endpoint") or "")
            ns_uri = ns_uri or str(prof.get("namespaceUri") or "")
            if timeout_seconds is None and prof.get("timeoutSeconds") is not None:
                timeout = float(prof["timeoutSeconds"])
        else:
            raise ValueError(f"Invalid remote server profile for {server_name!r}")

    if not ep:
        raise ValueError("Either 'server' (configured remote profile) or 'endpoint' (opc.tcp://...) is required")
    ep = _normalize_connect_url(ep)
    return ep, ns_uri, max(0.5, timeout)


class RemoteOpcClientManager:
    """Executes OPC UA client write, read, and test-connection calls against external OPC UA servers."""

    def __init__(self, client_name: str = "OPC-UA-Simulator-Client") -> None:
        self.client_name = client_name

    def _new_client(self, endpoint: str, timeout_seconds: float) -> Client:
        client = Client(url=endpoint, timeout=max(0.5, float(timeout_seconds)))
        client.name = self.client_name
        client.description = self.client_name
        client.application_uri = f"urn:opcua:hmi-simulator:remote-client"
        return client

    @staticmethod
    async def _resolve_node_id(client: Client, node_id_str: str, namespace_uri: str = "") -> ua.NodeId:
        raw = str(node_id_str or "").strip()
        if not raw:
            raise ValueError("nodeId cannot be empty")
        if raw.startswith(("ns=", "i=", "s=", "g=", "b=")):
            return ua.NodeId.from_string(raw)
        if namespace_uri:
            ns_idx = await client.get_namespace_index(namespace_uri)
            return ua.NodeId(raw, ns_idx)
        # Default to namespace index 2 (standard server custom namespace)
        return ua.NodeId(raw, 2)

    async def test_connection(
        self,
        endpoint: str,
        *,
        namespace_uri: str = "",
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        url = _normalize_connect_url(endpoint)
        client = self._new_client(url, timeout_seconds)
        async with asyncio.timeout(max(1.0, timeout_seconds + 2.0)):
            async with client:
                namespaces = await client.get_namespace_array()
                matched_ns_idx: int | None = None
                if namespace_uri:
                    matched_ns_idx = namespaces.index(namespace_uri) if namespace_uri in namespaces else None
                return {
                    "ok": True,
                    "endpoint": url,
                    "namespaces": namespaces,
                    "matchedNamespaceIndex": matched_ns_idx,
                }

    async def write_node(
        self,
        endpoint: str,
        node_id_str: str,
        value: Any,
        data_type: str | None = None,
        *,
        namespace_uri: str = "",
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        url = _normalize_connect_url(endpoint)
        dt_norm = str(data_type or "auto").strip()
        if dt_norm.lower() == "auto" or dt_norm == "":
            dt_norm = _infer_data_type(value)
        if dt_norm not in SUPPORTED_DATA_TYPES:
            raise ValueError(f"Unsupported dataType {dt_norm!r}; expected one of {', '.join(SUPPORTED_DATA_TYPES)} or 'auto'")
        ok, coerced, err = validate_and_coerce_value(value, dt_norm)
        if not ok:
            raise ValueError(f"Value incompatible with {dt_norm}: {err}")

        client = self._new_client(url, timeout_seconds)
        async with asyncio.timeout(max(1.0, timeout_seconds + 2.0)):
            async with client:
                nid = await self._resolve_node_id(client, node_id_str, namespace_uri)
                node = client.get_node(nid)
                vtype = VARIANT_TYPE_MAP[dt_norm]
                await node.write_value(coerced, vtype)
                LOGGER.info("Remote write OK: %s | %s = %r (%s)", url, nid.to_string(), coerced, dt_norm)
                return {
                    "endpoint": url,
                    "nodeId": nid.to_string(),
                    "dataType": dt_norm,
                    "value": coerced,
                    "statusCode": "Good",
                }

    async def read_node(
        self,
        endpoint: str,
        node_id_str: str,
        *,
        namespace_uri: str = "",
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        url = _normalize_connect_url(endpoint)
        client = self._new_client(url, timeout_seconds)
        async with asyncio.timeout(max(1.0, timeout_seconds + 2.0)):
            async with client:
                nid = await self._resolve_node_id(client, node_id_str, namespace_uri)
                node = client.get_node(nid)
                dv = await node.read_data_value(raise_on_bad_status=False)
                sc_name = str(dv.StatusCode.name or "Unknown") if dv.StatusCode else "Good"
                is_bad = bool(dv.StatusCode.is_bad()) if dv.StatusCode else False
                val = dv.Value.Value if (dv.Value is not None and not is_bad) else None
                return {
                    "endpoint": url,
                    "nodeId": nid.to_string(),
                    "value": val,
                    "statusCode": sc_name,
                    "quality": "Bad" if is_bad else ("Good" if dv.StatusCode.is_good() else "Uncertain"),
                    "isBadQuality": is_bad,
                }
