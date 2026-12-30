"""Core data models, strict type checking, and value coercion for the simulator."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SUPPORTED_DATA_TYPES = ("Boolean", "Int32", "Int64", "Double", "String")
SUPPORTED_PARAM_TYPES = (
    "equipmentId",
    "routeId",
    "tag",
    "integer",
    "number",
    "string",
    "boolean",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class TagDef:
    """Definition of a single simulated tag exposed over OPC UA (and OPC DA proxy)."""

    id: str
    data_type: str
    initial_value: Any
    access: str = "ro"  # "ro" or "rw"
    da_item_id: str = ""
    group: str = "General"
    description: str = ""
    unit: str = ""
    enum_values: tuple[str, ...] = ()
    # schemaVersion 2 metadata (populated for equipment-definition-generated plugs)
    equipment: str = ""
    property_key: str = ""
    opcua_relative_path: str = ""
    cluster_name: str = ""
    auto_subscription: bool = False
    system_db_id: str = ""
    ghil_symbol: str = ""
    root_path: str = ""

    @property
    def writable(self) -> bool:
        return self.access.lower() == "rw"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "daItemId": self.da_item_id or self.id,
            "group": self.group,
            "dataType": self.data_type,
            "initialValue": self.initial_value,
            "access": self.access,
            "description": self.description,
        }
        if self.unit:
            data["unit"] = self.unit
        if self.enum_values:
            data["enumValues"] = list(self.enum_values)
        if self.equipment:
            data["equipment"] = self.equipment
        if self.property_key:
            data["property"] = self.property_key
        if self.opcua_relative_path:
            data["opcUaRelativePath"] = self.opcua_relative_path
        if self.cluster_name:
            data["clusterName"] = self.cluster_name
        if self.auto_subscription:
            data["autoSubscription"] = True
        if self.system_db_id:
            data["systemDbId"] = self.system_db_id
        if self.ghil_symbol:
            data["ghilSymbol"] = self.ghil_symbol
        if self.root_path:
            data["root"] = self.root_path
        return data


def parse_opcua_root_path(root_path: str) -> tuple[str, tuple[str, ...]]:
    """Parse a tags.json Root path like 'Root/Objects/S2KListGroupServers/S2KServer/2561'.

    Returns (anchor, segments) where anchor is one of 'Objects', 'Types', 'Views', or 'Root'.
    Returns ('Objects', ()) when root_path is empty.
    """
    raw = str(root_path or "").strip().replace("\\", "/")
    parts = [seg.strip() for seg in raw.split("/") if seg.strip()]
    if not parts:
        return "Objects", ()
    first_low = parts[0].lower()
    if first_low == "root":
        parts = parts[1:]
        if not parts:
            return "Root", ()
        sec_low = parts[0].lower()
        if sec_low in ("objects", "types", "views"):
            return sec_low.capitalize(), tuple(parts[1:])
        return "Root", tuple(parts)
    if first_low in ("objects", "types", "views"):
        return first_low.capitalize(), tuple(parts[1:])
    return "Objects", tuple(parts)


@dataclass
class ValidationIssue:
    """A pre-run validation error or warning with precise location context."""

    code: str
    message: str
    location: str  # e.g. "scenario:ReplayTwoPoints" or "sequence:MovePointNormal"
    step_index: int | None = None  # 1-based step index
    severity: str = "error"  # "error" or "warning"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "location": self.location,
            "step": self.step_index,
            "message": self.message,
        }


@dataclass
class PreviewStep:
    """A single expanded and resolved step shown before execution."""

    order: int
    source: str
    step_index: int
    op: str
    summary: str
    resolved_tag: str | None = None
    equipment: str | None = None
    plug: str | None = None
    resolved_value: Any = None
    delay_ms: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "source": self.source,
            "step": self.step_index,
            "op": self.op,
            "summary": self.summary,
            "resolvedTag": self.resolved_tag,
            "equipment": self.equipment,
            "plug": self.plug,
            "resolvedValue": self.resolved_value,
            "delayMs": self.delay_ms,
            "details": self.details,
        }


@dataclass
class LogEntry:
    """Structured run log entry (SIM-02)."""

    timestamp: str
    scenario: str
    sequence: str
    step: int | None
    op: str
    tag: str | None
    value: Any
    previous_value: Any
    status: str  # "ok", "info", "error", "stopped", "reset"
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "scenario": self.scenario,
            "sequence": self.sequence,
            "step": self.step,
            "op": self.op,
            "tag": self.tag,
            "value": self.value,
            "previousValue": self.previous_value,
            "status": self.status,
            "message": self.message,
        }


def validate_and_coerce_value(
    value: Any,
    data_type: str,
    enum_values: tuple[str, ...] = (),
) -> tuple[bool, Any, str]:
    """Strictly validate that `value` is compatible with `data_type` and optional enumValues.

    Rejects mismatched types (e.g. bool for Int32/Double, arbitrary string for Double/Boolean).
    Returns (ok, coerced_value, error_message).
    """
    if data_type == "Boolean":
        if isinstance(value, bool):
            return True, value, ""
        return False, None, f"expected Boolean (true/false), got {type(value).__name__} ({value!r})"

    if data_type in ("Int32", "Int64"):
        if isinstance(value, bool):
            return False, None, f"expected {data_type}, got Boolean ({value!r})"
        if isinstance(value, int):
            if data_type == "Int32" and not (-(2**31) <= value <= 2**31 - 1):
                return False, None, f"Int32 value {value} out of range"
            if data_type == "Int64" and not (-(2**63) <= value <= 2**63 - 1):
                return False, None, f"Int64 value {value} out of range"
            return True, value, ""
        return False, None, f"expected {data_type}, got {type(value).__name__} ({value!r})"

    if data_type == "Double":
        if isinstance(value, bool):
            return False, None, f"expected Double, got Boolean ({value!r})"
        if isinstance(value, (int, float)):
            fval = float(value)
            if fval != fval or fval in (float("inf"), float("-inf")):
                return False, None, f"Double value must be finite, got {value!r}"
            return True, fval, ""
        return False, None, f"expected Double (number), got {type(value).__name__} ({value!r})"

    if data_type == "String":
        if not isinstance(value, str):
            return False, None, f"expected String, got {type(value).__name__} ({value!r})"
        if enum_values and value not in enum_values:
            allowed = ", ".join(repr(v) for v in enum_values)
            return False, None, f"value {value!r} is not in allowed enum values: [{allowed}]"
        return True, value, ""

    return False, None, f"unsupported data type {data_type!r}"


def validate_param_value(value: Any, param_type: str) -> tuple[bool, Any, str]:
    """Validate a parameter value against a declared sequence parameter type."""
    if param_type in ("equipmentId", "routeId", "tag", "string"):
        if isinstance(value, str) and value.strip() != "":
            return True, value, ""
        return False, None, f"expected non-empty {param_type} string, got {value!r}"
    if param_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return False, None, f"expected integer, got {type(value).__name__} ({value!r})"
        return True, value, ""
    if param_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, f"expected number, got {type(value).__name__} ({value!r})"
        return True, float(value), ""
    if param_type == "boolean":
        if isinstance(value, bool):
            return True, value, ""
        return False, None, f"expected boolean, got {type(value).__name__} ({value!r})"
    return False, None, f"unknown parameter type {param_type!r}"


def values_equal(actual: Any, expected: Any, data_type: str) -> bool:
    """Compare simulated tag values with tiny floating-point tolerance for Doubles."""
    if data_type == "Double":
        try:
            return abs(float(actual) - float(expected)) <= 1e-6
        except (TypeError, ValueError):
            return False
    return actual == expected and type(actual) is type(expected)
