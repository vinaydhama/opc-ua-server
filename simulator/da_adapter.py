"""OPC DA compatibility helper and COM UA proxy mapping exporter (OPC-02).

Classic OPC DA relies on Windows COM/DCOM and cannot run natively on Linux/macOS.
Per OPC UA Part 8, Annex A.4 (COM UA Proxy for DA Client), an OPC DA HMI connects
through a Windows OPC UA-to-DA proxy/wrapper pointing at this server's OPC UA
endpoint. Every tag in TagStore carries a stable 1-to-1 `daItemId` -> OPC UA
NodeId mapping exported here so both interfaces always reflect the exact same
underlying tag values.
"""

from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Any

from .tag_store import TagStore


def export_da_proxy_map(
    store: TagStore,
    endpoint: str,
    namespace_uri: str,
    namespace_index: int,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Generate an OPC UA-to-DA item mapping manifest for proxy configuration."""
    mapping = {
        "specReference": "https://reference.opcfoundation.org/specs/OPC-10000-8/a-4",
        "hostPlatform": platform.system(),
        "nativeOpcDaAvailable": platform.system() == "Windows",
        "opcuaEndpoint": endpoint,
        "namespaceUri": namespace_uri,
        "namespaceIndex": namespace_index,
        "items": [
            {
                "daItemId": tag.da_item_id,
                "opcuaNodeId": f"ns={namespace_index};s={tag.id}",
                "tagId": tag.id,
                "dataType": tag.data_type,
                "access": tag.access,
                "unit": tag.unit,
                "description": tag.description,
                **({"equipment": tag.equipment} if tag.equipment else {}),
                **({"property": tag.property_key} if tag.property_key else {}),
                **({"opcUaRelativePath": tag.opcua_relative_path} if tag.opcua_relative_path else {}),
                **({"clusterName": tag.cluster_name} if tag.cluster_name else {}),
                **({"autoSubscription": True} if tag.auto_subscription else {}),
            }
            for tag in store.list_defs()
        ],
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as fh:
            json.dump(mapping, fh, indent=2)
    return mapping
