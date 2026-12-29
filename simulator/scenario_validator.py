"""Pre-run validation, recursion detection, and flattened preview builder (SIM-02, SIM-06, SIM-08)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import (
    SUPPORTED_DATA_TYPES,
    SUPPORTED_PARAM_TYPES,
    PreviewStep,
    ValidationIssue,
    validate_and_coerce_value,
    validate_param_value,
)
from .remote_opc_client import resolve_remote_target
from .tag_store import TagStore

SUPPORTED_OPS = frozenset({
    "getTag",
    "setTag",
    "setTags",
    "setPlug",
    "wait",
    "waitUntil",
    "rampTag",
    "repeat",
    "assertTag",
    "log",
    "call",
    "setRoute",
    "remoteWrite",
    "remoteRead",
})


@dataclass
class ValidationResult:
    """Outcome of validating and expanding a scenario before execution."""

    valid: bool
    scenario_name: str
    issues: list[ValidationIssue] = field(default_factory=list)
    preview: list[PreviewStep] = field(default_factory=list)
    total_estimated_delay_ms: int = 0
    affected_tags: list[str] = field(default_factory=list)
    affected_plugs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "scenario": self.scenario_name,
            "issueCount": len(self.issues),
            "issues": [i.to_dict() for i in self.issues],
            "preview": [p.to_dict() for p in self.preview],
            "totalEstimatedDelayMs": self.total_estimated_delay_ms,
            "affectedTags": list(self.affected_tags),
            "affectedPlugs": list(self.affected_plugs),
        }


def load_scenario_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected JSON object")
    if data.get("schemaVersion") != 1:
        raise ValueError(f"{path}: unsupported schemaVersion {data.get('schemaVersion')!r} (expected 1)")
    data.setdefault("sequences", {})
    data.setdefault("scenarios", {})
    return data


def save_scenario_file(path: Path, data: dict[str, Any]) -> None:
    if data.get("schemaVersion") != 1:
        data = {**data, "schemaVersion": 1}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    tmp_path.replace(path)


def extract_scenario_steps(scenario_entry: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Support both array form (SIM-06 example) and object form ({parameters, steps})."""
    if isinstance(scenario_entry, list):
        return scenario_entry, {}
    if isinstance(scenario_entry, dict):
        steps = scenario_entry.get("steps", [])
        params = scenario_entry.get("parameters", {})
        if not isinstance(steps, list) or not isinstance(params, dict):
            return [], {}
        return steps, {str(k): str(v) for k, v in params.items()}
    return [], {}


def format_safe_template(text: str, env: dict[str, Any]) -> str:
    """Safely substitute {paramName} placeholders without eval/format exploits."""
    result = str(text)
    for k, v in env.items():
        result = result.replace("{" + str(k) + "}", str(v))
    return result


class ScenarioValidator:
    """Validates schema, parameters, tags, plug mappings, routes, delays, and recursion."""

    def __init__(
        self,
        tag_store: TagStore,
        mapping: dict[str, Any],
        scenario_doc: dict[str, Any],
        remote_servers: dict[str, Any] | None = None,
    ) -> None:
        self.tag_store = tag_store
        self.mapping = mapping
        self.scenario_doc = scenario_doc
        self.equipment_map: dict[str, Any] = mapping.get("equipment", {})
        self.routes_map: dict[str, Any] = mapping.get("routes", {})
        self.remote_servers: dict[str, Any] = dict(remote_servers or {})
        self.sequences: dict[str, Any] = scenario_doc.get("sequences", {})
        self.scenarios: dict[str, Any] = scenario_doc.get("scenarios", {})

    def validate_scenario(
        self,
        scenario_name: str,
        runtime_args: dict[str, Any] | None = None,
    ) -> ValidationResult:
        issues: list[ValidationIssue] = []
        preview: list[PreviewStep] = []
        total_delay_ms = 0

        if self.scenario_doc.get("schemaVersion") != 1:
            issues.append(ValidationIssue(
                code="INVALID_SCHEMA_VERSION",
                message=f"Unsupported schemaVersion: {self.scenario_doc.get('schemaVersion')!r} (expected 1)",
                location=f"scenario:{scenario_name}",
            ))
            return ValidationResult(False, scenario_name, issues, preview, 0)

        if scenario_name not in self.scenarios:
            issues.append(ValidationIssue(
                code="UNKNOWN_SCENARIO",
                message=f"Scenario {scenario_name!r} does not exist",
                location=f"scenario:{scenario_name}",
            ))
            return ValidationResult(False, scenario_name, issues, preview, 0)

        entry = self.scenarios[scenario_name]
        if not isinstance(entry, (list, dict)):
            issues.append(ValidationIssue(
                code="INVALID_SCENARIO_FORMAT",
                message="Scenario must be an array of steps or an object containing 'steps'",
                location=f"scenario:{scenario_name}",
            ))
            return ValidationResult(False, scenario_name, issues, preview, 0)

        steps, declared_params = extract_scenario_steps(entry)
        env: dict[str, Any] = {}
        supplied_args = runtime_args or {}

        for pname, ptype in declared_params.items():
            if ptype not in SUPPORTED_PARAM_TYPES:
                issues.append(ValidationIssue(
                    code="INVALID_PARAM_TYPE",
                    message=f"Parameter {pname!r} has unsupported type {ptype!r}",
                    location=f"scenario:{scenario_name}",
                ))
                continue
            if pname not in supplied_args:
                issues.append(ValidationIssue(
                    code="MISSING_PARAM",
                    message=f"Missing required scenario parameter {pname!r} ({ptype})",
                    location=f"scenario:{scenario_name}",
                ))
                continue
            ok, coerced, err = validate_param_value(supplied_args[pname], ptype)
            if not ok:
                issues.append(ValidationIssue(
                    code="INVALID_PARAM_VALUE",
                    message=f"Parameter {pname!r}: {err}",
                    location=f"scenario:{scenario_name}",
                ))
            else:
                env[pname] = coerced

        def add_preview(
            source: str,
            step_index: int,
            op: str,
            summary: str,
            *,
            resolved_tag: str | None = None,
            equipment: str | None = None,
            plug: str | None = None,
            resolved_value: Any = None,
            delay_ms: int | None = None,
            details: dict[str, Any] | None = None,
        ) -> None:
            nonlocal total_delay_ms
            if delay_ms is not None and delay_ms > 0:
                total_delay_ms += delay_ms
            preview.append(PreviewStep(
                order=len(preview) + 1,
                source=source,
                step_index=step_index,
                op=op,
                summary=summary,
                resolved_tag=resolved_tag,
                equipment=equipment,
                plug=plug,
                resolved_value=resolved_value,
                delay_ms=delay_ms,
                details=details or {},
            ))

        def resolve_str_field(
            step: dict[str, Any],
            direct_key: str,
            param_key: str,
            local_env: dict[str, Any],
            location: str,
            idx: int,
            label: str,
        ) -> str | None:
            if param_key in step and step[param_key] not in (None, ""):
                pname = str(step[param_key])
                if pname not in local_env:
                    issues.append(ValidationIssue(
                        code="MISSING_PARAM",
                        message=f"{label} references undeclared/missing parameter {pname!r}",
                        location=location,
                        step_index=idx,
                    ))
                    return None
                val = local_env[pname]
                if not isinstance(val, str) or not val:
                    issues.append(ValidationIssue(
                        code="INVALID_PARAM_VALUE",
                        message=f"Parameter {pname!r} for {label} must be a non-empty string, got {val!r}",
                        location=location,
                        step_index=idx,
                    ))
                    return None
                return val
            if direct_key in step and step[direct_key] not in (None, ""):
                val = step[direct_key]
                if not isinstance(val, str) or not val:
                    issues.append(ValidationIssue(
                        code="INVALID_STEP_FIELD",
                        message=f"Field {direct_key!r} must be a non-empty string",
                        location=location,
                        step_index=idx,
                    ))
                    return None
                return val
            issues.append(ValidationIssue(
                code="MISSING_FIELD",
                message=f"Missing required field {direct_key!r} or {param_key!r}",
                location=location,
                step_index=idx,
            ))
            return None

        def resolve_int_field(
            step: dict[str, Any],
            direct_key: str,
            param_key: str,
            local_env: dict[str, Any],
            location: str,
            idx: int,
            label: str,
            *,
            min_value: int = 0,
            allow_missing: bool = False,
            default_value: int | None = None,
        ) -> int | None:
            if param_key in step and step[param_key] not in (None, ""):
                pname = str(step[param_key])
                if pname not in local_env:
                    issues.append(ValidationIssue(
                        code="MISSING_PARAM",
                        message=f"{label} references undeclared/missing parameter {pname!r}",
                        location=location,
                        step_index=idx,
                    ))
                    return None
                raw = local_env[pname]
            elif direct_key in step and step[direct_key] is not None:
                raw = step[direct_key]
            elif allow_missing:
                return default_value
            else:
                issues.append(ValidationIssue(
                    code="MISSING_FIELD",
                    message=f"Missing required field {direct_key!r} or {param_key!r}",
                    location=location,
                    step_index=idx,
                ))
                return None

            if isinstance(raw, bool) or not isinstance(raw, int):
                issues.append(ValidationIssue(
                    code="INVALID_DELAY" if "duration" in direct_key.lower() or "timeout" in direct_key.lower() or "interval" in direct_key.lower() else "INVALID_INT",
                    message=f"{label} must be an integer, got {type(raw).__name__} ({raw!r})",
                    location=location,
                    step_index=idx,
                ))
                return None
            if raw < min_value:
                issues.append(ValidationIssue(
                    code="INVALID_DELAY" if "duration" in direct_key.lower() or "timeout" in direct_key.lower() or "interval" in direct_key.lower() else "INVALID_INT",
                    message=f"{label} must be >= {min_value}, got {raw}",
                    location=location,
                    step_index=idx,
                ))
                return None
            return raw

        def resolve_raw_value(
            step: dict[str, Any],
            direct_key: str,
            param_key: str,
            local_env: dict[str, Any],
            location: str,
            idx: int,
        ) -> tuple[bool, Any]:
            if param_key in step and step[param_key] not in (None, ""):
                pname = str(step[param_key])
                if pname not in local_env:
                    issues.append(ValidationIssue(
                        code="MISSING_PARAM",
                        message=f"Value references undeclared/missing parameter {pname!r}",
                        location=location,
                        step_index=idx,
                    ))
                    return False, None
                return True, local_env[pname]
            if direct_key in step:
                return True, step[direct_key]
            issues.append(ValidationIssue(
                code="MISSING_FIELD",
                message=f"Missing required field {direct_key!r} or {param_key!r}",
                location=location,
                step_index=idx,
            ))
            return False, None

        def check_tag_and_value(
            tag_id: str,
            value: Any,
            location: str,
            idx: int,
            *,
            numeric_only: bool = False,
        ) -> tuple[bool, Any]:
            if not self.tag_store.has_tag(tag_id):
                issues.append(ValidationIssue(
                    code="UNKNOWN_TAG",
                    message=f"Unknown simulated tag {tag_id!r}",
                    location=location,
                    step_index=idx,
                ))
                return False, None
            tdef = self.tag_store.get_def(tag_id)
            if numeric_only and tdef.data_type not in ("Int32", "Int64", "Double"):
                issues.append(ValidationIssue(
                    code="INCOMPATIBLE_TYPE",
                    message=f"Tag {tag_id!r} has type {tdef.data_type}; numeric tag required for rampTag",
                    location=location,
                    step_index=idx,
                ))
                return False, None
            ok, coerced, err = validate_and_coerce_value(value, tdef.data_type, tdef.enum_values)
            if not ok:
                issues.append(ValidationIssue(
                    code="INCOMPATIBLE_VALUE",
                    message=f"Tag {tag_id!r}: {err}",
                    location=location,
                    step_index=idx,
                ))
                return False, None
            return True, coerced

        def walk_steps(
            step_list: list[Any],
            local_env: dict[str, Any],
            location: str,
            call_stack: tuple[str, ...],
        ) -> None:
            for idx, step in enumerate(step_list, start=1):
                if not isinstance(step, dict):
                    issues.append(ValidationIssue(
                        code="INVALID_STEP",
                        message="Each step must be a JSON object",
                        location=location,
                        step_index=idx,
                    ))
                    continue

                op = step.get("op")
                if not isinstance(op, str) or op not in SUPPORTED_OPS:
                    issues.append(ValidationIssue(
                        code="UNSUPPORTED_OP",
                        message=f"Unsupported step operation {op!r}; allowed: {sorted(SUPPORTED_OPS)}",
                        location=location,
                        step_index=idx,
                    ))
                    continue

                if op == "getTag":
                    tag_id = resolve_str_field(step, "tag", "tagParam", local_env, location, idx, "tag")
                    if tag_id is not None:
                        if not self.tag_store.has_tag(tag_id):
                            issues.append(ValidationIssue(
                                code="UNKNOWN_TAG",
                                message=f"Unknown simulated tag {tag_id!r}",
                                location=location,
                                step_index=idx,
                            ))
                        else:
                            store_as = step.get("storeAs")
                            add_preview(
                                location, idx, op,
                                f"GetTag({tag_id})" + (f" -> {store_as}" if store_as else ""),
                                resolved_tag=tag_id,
                                details={"storeAs": store_as} if store_as else {},
                            )

                elif op == "setTag":
                    tag_id = resolve_str_field(step, "tag", "tagParam", local_env, location, idx, "tag")
                    has_val, raw_val = resolve_raw_value(step, "value", "valueParam", local_env, location, idx)
                    if tag_id is not None and has_val:
                        ok, coerced = check_tag_and_value(tag_id, raw_val, location, idx)
                        if ok:
                            add_preview(
                                location, idx, op,
                                f"SetTag({tag_id} = {coerced!r})",
                                resolved_tag=tag_id,
                                resolved_value=coerced,
                            )

                elif op == "setTags":
                    values = step.get("values")
                    if not isinstance(values, dict) or not values:
                        issues.append(ValidationIssue(
                            code="INVALID_STEP_FIELD",
                            message="setTags requires a non-empty 'values' object mapping tag -> value",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    coerced_batch: dict[str, Any] = {}
                    for tag_id, raw_val in values.items():
                        ok, coerced = check_tag_and_value(str(tag_id), raw_val, location, idx)
                        if ok:
                            coerced_batch[str(tag_id)] = coerced
                    if coerced_batch:
                        pairs = ", ".join(f"{k}={v!r}" for k, v in coerced_batch.items())
                        add_preview(
                            location, idx, op,
                            f"SetTags({pairs})",
                            details={"values": coerced_batch},
                        )

                elif op == "setPlug":
                    eq_id = resolve_str_field(step, "equipment", "equipmentParam", local_env, location, idx, "equipment")
                    plug_name = resolve_str_field(step, "plug", "plugParam", local_env, location, idx, "plug")
                    has_val, raw_val = resolve_raw_value(step, "value", "valueParam", local_env, location, idx)
                    if eq_id is None or plug_name is None or not has_val:
                        continue
                    eq_entry = self.equipment_map.get(eq_id)
                    if not isinstance(eq_entry, dict):
                        issues.append(ValidationIssue(
                            code="UNKNOWN_EQUIPMENT",
                            message=f"Unknown equipment ID {eq_id!r} in project mapping",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    plugs = eq_entry.get("plugs", {})
                    if plug_name not in plugs:
                        issues.append(ValidationIssue(
                            code="UNKNOWN_PLUG",
                            message=f"Plug {plug_name!r} is not mapped for equipment {eq_id!r}",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    tag_id = str(plugs[plug_name])
                    ok, coerced = check_tag_and_value(tag_id, raw_val, location, idx)
                    if ok:
                        add_preview(
                            location, idx, op,
                            f"SetPlug({eq_id}.{plug_name} -> {tag_id} = {coerced!r})",
                            resolved_tag=tag_id,
                            equipment=eq_id,
                            plug=plug_name,
                            resolved_value=coerced,
                        )

                elif op == "wait":
                    ms = resolve_int_field(step, "durationMs", "durationMsParam", local_env, location, idx, "durationMs", min_value=0)
                    if ms is not None:
                        add_preview(location, idx, op, f"Wait({ms} ms)", delay_ms=ms)

                elif op == "waitUntil":
                    tag_id = resolve_str_field(step, "tag", "tagParam", local_env, location, idx, "tag")
                    has_val, raw_val = resolve_raw_value(step, "expected", "expectedParam", local_env, location, idx)
                    timeout_ms = resolve_int_field(step, "timeoutMs", "timeoutMsParam", local_env, location, idx, "timeoutMs", min_value=1)
                    poll_ms = resolve_int_field(step, "pollMs", "pollMsParam", local_env, location, idx, "pollMs", min_value=10, allow_missing=True, default_value=100)
                    if tag_id is not None and has_val and timeout_ms is not None and poll_ms is not None:
                        ok, coerced = check_tag_and_value(tag_id, raw_val, location, idx)
                        if ok:
                            add_preview(
                                location, idx, op,
                                f"WaitUntil({tag_id} == {coerced!r}, timeout={timeout_ms} ms)",
                                resolved_tag=tag_id,
                                resolved_value=coerced,
                                details={"timeoutMs": timeout_ms, "pollMs": poll_ms},
                            )

                elif op == "rampTag":
                    tag_id = resolve_str_field(step, "tag", "tagParam", local_env, location, idx, "tag")
                    has_val, raw_target = resolve_raw_value(step, "target", "targetParam", local_env, location, idx)
                    duration_ms = resolve_int_field(step, "durationMs", "durationMsParam", local_env, location, idx, "durationMs", min_value=0)
                    interval_ms = resolve_int_field(step, "intervalMs", "intervalMsParam", local_env, location, idx, "intervalMs", min_value=10)
                    if tag_id is not None and has_val and duration_ms is not None and interval_ms is not None:
                        ok, coerced = check_tag_and_value(tag_id, raw_target, location, idx, numeric_only=True)
                        if ok:
                            add_preview(
                                location, idx, op,
                                f"RampTag({tag_id} -> {coerced!r} over {duration_ms} ms every {interval_ms} ms)",
                                resolved_tag=tag_id,
                                resolved_value=coerced,
                                delay_ms=duration_ms,
                                details={"durationMs": duration_ms, "intervalMs": interval_ms},
                            )

                elif op == "repeat":
                    count = resolve_int_field(step, "count", "countParam", local_env, location, idx, "count", min_value=0)
                    nested = step.get("steps")
                    if not isinstance(nested, list):
                        issues.append(ValidationIssue(
                            code="INVALID_STEP_FIELD",
                            message="repeat requires a 'steps' array",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    if count is not None:
                        if count == 0:
                            walk_steps(nested, local_env, f"{location}#repeat", call_stack)
                        else:
                            # Validate and expand every iteration up to a safety cap for preview clarity
                            max_expand = min(count, 100)
                            for iteration in range(1, max_expand + 1):
                                walk_steps(nested, local_env, f"{location}#repeat[{iteration}/{count}]", call_stack)

                elif op == "assertTag":
                    tag_id = resolve_str_field(step, "tag", "tagParam", local_env, location, idx, "tag")
                    has_val, raw_val = resolve_raw_value(step, "expected", "expectedParam", local_env, location, idx)
                    if tag_id is not None and has_val:
                        ok, coerced = check_tag_and_value(tag_id, raw_val, location, idx)
                        if ok:
                            add_preview(
                                location, idx, op,
                                f"AssertTag({tag_id} == {coerced!r})",
                                resolved_tag=tag_id,
                                resolved_value=coerced,
                            )

                elif op == "log":
                    msg = step.get("message")
                    if not isinstance(msg, str):
                        issues.append(ValidationIssue(
                            code="INVALID_STEP_FIELD",
                            message="log requires a string 'message'",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    formatted = format_safe_template(msg, local_env)
                    add_preview(location, idx, op, f"Log({formatted!r})", details={"message": formatted})

                elif op == "setRoute":
                    route_id = resolve_str_field(step, "routeId", "routeIdParam", local_env, location, idx, "routeId")
                    if route_id is None:
                        continue
                    route = self.routes_map.get(route_id)
                    if not isinstance(route, dict):
                        issues.append(ValidationIssue(
                            code="INVALID_ROUTE",
                            message=f"Set Route failed: unknown route {route_id!r}",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    track_map = route.get("trackSetValues")
                    sig_tag = route.get("sourceSignalTag")
                    sig_aspect = route.get("sourceSignalAspect", "Green")
                    if not isinstance(track_map, dict) or not track_map or not sig_tag:
                        issues.append(ValidationIssue(
                            code="INVALID_ROUTE",
                            message=f"Set Route failed: incomplete track or sourceSignalTag mapping for {route_id!r}",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    ok_all = True
                    coerced_tracks: dict[str, Any] = {}
                    for t_id, t_val in track_map.items():
                        ok, coerced = check_tag_and_value(str(t_id), t_val, location, idx)
                        if ok:
                            coerced_tracks[str(t_id)] = coerced
                        else:
                            ok_all = False
                    ok_sig, coerced_sig = check_tag_and_value(str(sig_tag), sig_aspect, location, idx)
                    route_state_tag = route.get("routeStateTag")
                    if route_state_tag:
                        ok_rs, coerced_rs = check_tag_and_value(str(route_state_tag), "Set", location, idx)
                        ok_all = ok_all and ok_rs
                    else:
                        coerced_rs = None
                    if ok_all and ok_sig:
                        add_preview(
                            location, idx, "setTags",
                            f"SetRoute[{route_id}] SetTags({coerced_tracks})",
                            details={"values": coerced_tracks, "routeId": route_id},
                        )
                        for t_id, coerced in coerced_tracks.items():
                            add_preview(
                                location, idx, "assertTag",
                                f"SetRoute[{route_id}] AssertTag({t_id} == {coerced!r})",
                                resolved_tag=t_id,
                                resolved_value=coerced,
                            )
                        add_preview(
                            location, idx, "setTag",
                            f"SetRoute[{route_id}] SetTag({sig_tag} = {coerced_sig!r})",
                            resolved_tag=str(sig_tag),
                            resolved_value=coerced_sig,
                        )
                        if route_state_tag:
                            add_preview(
                                location, idx, "setTag",
                                f"SetRoute[{route_id}] SetTag({route_state_tag} = {coerced_rs!r})",
                                resolved_tag=str(route_state_tag),
                                resolved_value=coerced_rs,
                            )
                        add_preview(
                            location, idx, "log",
                            f"Log('Set Route completed: {route_id}')",
                            details={"message": f"Set Route completed: {route_id}"},
                        )

                elif op == "remoteWrite":
                    has_srv = bool(step.get("server") or step.get("serverParam"))
                    has_ep = bool(step.get("endpoint") or step.get("endpointParam"))
                    server_name = resolve_str_field(step, "server", "serverParam", env, location, idx, "server") if has_srv else ""
                    endpoint = resolve_str_field(step, "endpoint", "endpointParam", env, location, idx, "endpoint") if has_ep else ""
                    node_id = resolve_str_field(step, "nodeId", "nodeIdParam", env, location, idx, "nodeId")
                    if not node_id or (has_srv and server_name is None) or (has_ep and endpoint is None):
                        continue
                    try:
                        resolved_ep, resolved_ns, _to = resolve_remote_target(
                            self.remote_servers,
                            server_name=server_name or "",
                            endpoint=endpoint or "",
                            namespace_uri=str(step.get("namespaceUri") or ""),
                        )
                    except ValueError as exc:
                        issues.append(ValidationIssue(
                            code="INVALID_REMOTE_SERVER",
                            message=str(exc),
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    dt = str(step.get("dataType") or "auto").strip()
                    if dt.lower() != "auto" and dt != "" and dt not in SUPPORTED_DATA_TYPES:
                        issues.append(ValidationIssue(
                            code="INVALID_DATA_TYPE",
                            message=f"Unsupported remoteWrite dataType {dt!r}; allowed: {list(SUPPORTED_DATA_TYPES)} or 'auto'",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    has_val, raw_val = resolve_raw_value(step, "value", "valueParam", env, location, idx)
                    if not has_val:
                        continue
                    coerced_val = raw_val
                    if dt.lower() != "auto" and dt != "":
                        ok, coerced_val, err = validate_and_coerce_value(raw_val, dt)
                        if not ok:
                            issues.append(ValidationIssue(
                                code="TYPE_MISMATCH",
                                message=f"remoteWrite value invalid for {dt}: {err}",
                                location=location,
                                step_index=idx,
                            ))
                            continue
                    target_label = f"{server_name} ({resolved_ep})" if server_name else resolved_ep
                    add_preview(
                        location, idx, op,
                        f"RemoteWrite({target_label} | {node_id} = {coerced_val!r})",
                        resolved_value=coerced_val,
                        details={"server": server_name, "endpoint": resolved_ep, "namespaceUri": resolved_ns, "nodeId": node_id, "dataType": dt},
                    )

                elif op == "remoteRead":
                    has_srv = bool(step.get("server") or step.get("serverParam"))
                    has_ep = bool(step.get("endpoint") or step.get("endpointParam"))
                    server_name = resolve_str_field(step, "server", "serverParam", env, location, idx, "server") if has_srv else ""
                    endpoint = resolve_str_field(step, "endpoint", "endpointParam", env, location, idx, "endpoint") if has_ep else ""
                    node_id = resolve_str_field(step, "nodeId", "nodeIdParam", env, location, idx, "nodeId")
                    if not node_id or (has_srv and server_name is None) or (has_ep and endpoint is None):
                        continue
                    try:
                        resolved_ep, resolved_ns, _to = resolve_remote_target(
                            self.remote_servers,
                            server_name=server_name or "",
                            endpoint=endpoint or "",
                            namespace_uri=str(step.get("namespaceUri") or ""),
                        )
                    except ValueError as exc:
                        issues.append(ValidationIssue(
                            code="INVALID_REMOTE_SERVER",
                            message=str(exc),
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    store_as = str(step.get("storeAs") or "")
                    target_label = f"{server_name} ({resolved_ep})" if server_name else resolved_ep
                    suffix = f" -> {store_as}" if store_as else ""
                    add_preview(
                        location, idx, op,
                        f"RemoteRead({target_label} | {node_id}{suffix})",
                        details={"server": server_name, "endpoint": resolved_ep, "namespaceUri": resolved_ns, "nodeId": node_id, "storeAs": store_as},
                    )

                elif op == "call":
                    seq_name = step.get("sequence")
                    if not isinstance(seq_name, str) or not seq_name:
                        issues.append(ValidationIssue(
                            code="MISSING_FIELD",
                            message="call requires a non-empty 'sequence' string",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    if seq_name not in self.sequences:
                        issues.append(ValidationIssue(
                            code="UNKNOWN_SEQUENCE",
                            message=f"Unknown reusable sequence {seq_name!r}",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    if seq_name in call_stack:
                        cycle = " -> ".join((*call_stack, seq_name))
                        issues.append(ValidationIssue(
                            code="RECURSIVE_CALL",
                            message=f"Recursive sequence call detected: {cycle}",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    seq_def = self.sequences[seq_name]
                    if not isinstance(seq_def, dict):
                        issues.append(ValidationIssue(
                            code="INVALID_SEQUENCE",
                            message=f"Sequence {seq_name!r} definition must be an object",
                            location=location,
                            step_index=idx,
                        ))
                        continue
                    seq_params = seq_def.get("parameters", {})
                    seq_steps = seq_def.get("steps", [])
                    if not isinstance(seq_params, dict) or not isinstance(seq_steps, list):
                        issues.append(ValidationIssue(
                            code="INVALID_SEQUENCE",
                            message=f"Sequence {seq_name!r} must have 'parameters' object and 'steps' array",
                            location=location,
                            step_index=idx,
                        ))
                        continue

                    args = step.get("args", {})
                    if not isinstance(args, dict):
                        issues.append(ValidationIssue(
                            code="INVALID_STEP_FIELD",
                            message=f"call to {seq_name!r} requires an 'args' object",
                            location=location,
                            step_index=idx,
                        ))
                        continue

                    child_env: dict[str, Any] = {}
                    for pname, ptype in seq_params.items():
                        if ptype not in SUPPORTED_PARAM_TYPES:
                            issues.append(ValidationIssue(
                                code="INVALID_PARAM_TYPE",
                                message=f"Sequence {seq_name!r} parameter {pname!r} has unsupported type {ptype!r}",
                                location=f"sequence:{seq_name}",
                            ))
                            continue
                        if pname not in args:
                            issues.append(ValidationIssue(
                                code="MISSING_PARAM",
                                message=f"Call to {seq_name!r} is missing required parameter {pname!r} ({ptype})",
                                location=location,
                                step_index=idx,
                            ))
                            continue
                        ok, coerced, err = validate_param_value(args[pname], ptype)
                        if not ok:
                            issues.append(ValidationIssue(
                                code="INVALID_PARAM_VALUE",
                                message=f"Call to {seq_name!r} parameter {pname!r}: {err}",
                                location=location,
                                step_index=idx,
                            ))
                            continue
                        child_env[pname] = coerced

                    for extra in set(args.keys()) - set(seq_params.keys()):
                        issues.append(ValidationIssue(
                            code="UNKNOWN_PARAM",
                            message=f"Call to {seq_name!r} supplied unexpected parameter {extra!r}",
                            location=location,
                            step_index=idx,
                        ))

                    walk_steps(seq_steps, child_env, f"sequence:{seq_name}", (*call_stack, seq_name))

        walk_steps(steps, env, f"scenario:{scenario_name}", (f"scenario:{scenario_name}",))

        # Build reverse lookup: tagId -> [(equipment, plug), ...]
        reverse_plugs: dict[str, list[tuple[str, str]]] = {}
        for eq_id, eq_entry in self.equipment_map.items():
            if not isinstance(eq_entry, dict):
                continue
            for plug_name, mapped_tag in (eq_entry.get("plugs") or {}).items():
                reverse_plugs.setdefault(str(mapped_tag), []).append((str(eq_id), str(plug_name)))

        affected_tags: list[str] = []
        seen_tags: set[str] = set()
        plug_records: dict[tuple[str, str, str], dict[str, Any]] = {}

        def register_tag(tag_id: str, op_name: str, eq: str | None = None, plug: str | None = None) -> None:
            if not self.tag_store.has_tag(tag_id):
                return
            if tag_id not in seen_tags:
                seen_tags.add(tag_id)
                affected_tags.append(tag_id)
            da_item_id = self.tag_store.get_def(tag_id).da_item_id
            pairs = [(eq, plug)] if (eq and plug) else reverse_plugs.get(tag_id, [])
            for p_eq, p_name in pairs:
                key = (p_eq, p_name, tag_id)
                rec = plug_records.get(key)
                if rec is None:
                    rec = {
                        "equipment": p_eq,
                        "plug": p_name,
                        "tagId": tag_id,
                        "daItemId": da_item_id,
                        "ops": [],
                    }
                    plug_records[key] = rec
                if op_name not in rec["ops"]:
                    rec["ops"].append(op_name)

        for pstep in preview:
            if pstep.resolved_tag:
                register_tag(pstep.resolved_tag, pstep.op, pstep.equipment, pstep.plug)
            batch = (pstep.details or {}).get("values")
            if isinstance(batch, dict):
                for t_id in batch.keys():
                    register_tag(str(t_id), pstep.op)

        return ValidationResult(
            valid=not any(i.severity == "error" for i in issues),
            scenario_name=scenario_name,
            issues=issues,
            preview=preview,
            total_estimated_delay_ms=total_delay_ms,
            affected_tags=affected_tags,
            affected_plugs=list(plug_records.values()),
        )
