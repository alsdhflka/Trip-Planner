"""Deterministic JSON Patch helpers for trip-plan edits."""

from __future__ import annotations

from typing import Any, Iterable, List, Mapping, MutableMapping

from pydantic import BaseModel, ValidationError

from ..models.schemas import Budget, PatchOperation, TripPlan, VerificationReport


SUPPORTED_OPS = {"add", "remove", "replace"}
PROTECTED_ROOTS = {"city", "start_date", "end_date"}
MAX_PATCH_OPERATIONS = 10


def plan_to_dict(plan: TripPlan | Mapping[str, Any]) -> dict[str, Any]:
    """Convert a TripPlan or plain mapping to a root-detached dict."""
    if isinstance(plan, BaseModel):
        return plan.model_dump(mode="json")
    return dict(plan)


def normalize_patch(patch: Iterable[PatchOperation | Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert patch operations to simple dicts and normalize op names."""
    normalized: list[dict[str, Any]] = []
    for item in patch:
        operation = item.model_dump(exclude_none=True) if isinstance(item, BaseModel) else dict(item)
        if "op" in operation and isinstance(operation["op"], str):
            operation["op"] = operation["op"].lower()
        normalized.append(operation)
    return normalized


def validate_patch(
    plan: TripPlan | Mapping[str, Any],
    patch: Iterable[PatchOperation | Mapping[str, Any]],
    *,
    allow_identity_changes: bool = False,
) -> VerificationReport:
    """Validate patch safety without mutating the input plan."""
    plan_dict = plan_to_dict(plan)
    patch_list = normalize_patch(patch)
    issues: list[str] = []

    if not patch_list:
        issues.append("Patch is empty.")

    if len(patch_list) > MAX_PATCH_OPERATIONS:
        issues.append(f"Patch has too many operations: {len(patch_list)} > {MAX_PATCH_OPERATIONS}.")

    for index, operation in enumerate(patch_list):
        issues.extend(_validate_operation_shape(index, operation, allow_identity_changes))
        if issues:
            continue
        issues.extend(_validate_operation_path(plan_dict, index, operation))

    if issues:
        return _report(False, issues)

    try:
        updated_plan = apply_patch(plan_dict, patch_list, validate=False)
    except ValueError as exc:
        return _report(False, [str(exc)])

    return verify_plan(updated_plan)


def apply_patch(
    plan: TripPlan | Mapping[str, Any],
    patch: Iterable[PatchOperation | Mapping[str, Any]],
    *,
    validate: bool = True,
) -> dict[str, Any]:
    """Apply a small RFC6902-style patch subset to a detached plan dict."""
    plan_dict = plan_to_dict(plan)
    patch_list = normalize_patch(patch)

    if validate:
        report = validate_patch(plan_dict, patch_list)
        if not report.valid:
            raise ValueError("; ".join(report.issues))

    updated = dict(plan_dict)
    for operation in patch_list:
        op = operation["op"]
        path = operation["path"]
        if op == "remove":
            _remove_value(updated, path)
        elif op == "replace":
            _replace_value(updated, path, operation.get("value"))
        elif op == "add":
            _add_value(updated, path, operation.get("value"))
        else:
            raise ValueError(f"Unsupported patch operation: {op}")

    return updated


def recalculate_budget(plan: TripPlan | Mapping[str, Any]) -> dict[str, Any]:
    """Recalculate budget totals from attractions, hotels, and meals."""
    plan_dict = plan_to_dict(plan)
    total_attractions = 0
    total_hotels = 0
    total_meals = 0

    for day in plan_dict.get("days", []):
        for attraction in day.get("attractions", []):
            total_attractions += _as_int(attraction.get("ticket_price", 0))
        hotel = day.get("hotel")
        if hotel:
            total_hotels += _as_int(hotel.get("estimated_cost", 0))
        for meal in day.get("meals", []):
            total_meals += _as_int(meal.get("estimated_cost", 0))

    existing_transportation = _as_int((plan_dict.get("budget") or {}).get("total_transportation", 0))
    plan_dict["budget"] = Budget(
        total_attractions=total_attractions,
        total_hotels=total_hotels,
        total_meals=total_meals,
        total_transportation=existing_transportation,
        total=total_attractions + total_hotels + total_meals + existing_transportation,
    ).model_dump(mode="json")

    return plan_dict


def verify_plan(plan: TripPlan | Mapping[str, Any]) -> VerificationReport:
    """Verify structural and business constraints for an edited plan."""
    plan_dict = plan_to_dict(plan)
    issues: list[str] = []

    try:
        TripPlan(**plan_dict)
    except ValidationError as exc:
        issues.append(f"Updated plan does not match TripPlan schema: {exc}")

    days = plan_dict.get("days", [])
    if not days:
        issues.append("Plan must contain at least one day.")

    for day_index, day in enumerate(days):
        attractions = day.get("attractions", [])
        if not attractions:
            issues.append(f"Day {day_index + 1} must keep at least one attraction.")
        for attr_index, attraction in enumerate(attractions):
            duration = _as_int(attraction.get("visit_duration", 0))
            if duration <= 0:
                issues.append(f"Day {day_index + 1} attraction {attr_index + 1} has invalid visit_duration.")
            location = attraction.get("location") or {}
            if not location.get("longitude") or not location.get("latitude"):
                issues.append(f"Day {day_index + 1} attraction {attr_index + 1} is missing location.")

    budget = plan_dict.get("budget")
    if budget:
        budget_total = _as_int(budget.get("total", 0))
        if budget_total < 0:
            issues.append("Budget total cannot be negative.")

    return _report(not issues, issues)


def _validate_operation_shape(
    index: int,
    operation: Mapping[str, Any],
    allow_identity_changes: bool,
) -> list[str]:
    issues: list[str] = []
    op = operation.get("op")
    path = operation.get("path")

    if op not in SUPPORTED_OPS:
        issues.append(f"Operation {index} has unsupported op: {op}.")
    if not isinstance(path, str) or not path.startswith("/"):
        issues.append(f"Operation {index} has invalid JSON Pointer path: {path}.")
    if op in {"add", "replace"} and "value" not in operation:
        issues.append(f"Operation {index} with op={op} must include value.")

    if isinstance(path, str) and path.startswith("/"):
        root = _split_path(path)[0] if _split_path(path) else ""
        if root in PROTECTED_ROOTS and not allow_identity_changes:
            issues.append(f"Operation {index} cannot modify protected field: /{root}.")

    return issues


def _validate_operation_path(
    plan: Mapping[str, Any],
    index: int,
    operation: Mapping[str, Any],
) -> list[str]:
    issues: list[str] = []
    try:
        parent, token = _resolve_parent(plan, operation["path"], allow_list_append=operation["op"] == "add")
        if operation["op"] == "add":
            _validate_add_target(parent, token)
        else:
            _get_child(parent, token)
    except ValueError as exc:
        issues.append(f"Operation {index} path error: {exc}")
    return issues


def _split_path(path: str) -> list[str]:
    return [part.replace("~1", "/").replace("~0", "~") for part in path.strip("/").split("/") if part != ""]


def _resolve_parent(
    root: Mapping[str, Any],
    path: str,
    *,
    allow_list_append: bool = False,
) -> tuple[Any, str]:
    parts = _split_path(path)
    if not parts:
        raise ValueError("Patch path cannot target the root document.")

    current: Any = root
    for token in parts[:-1]:
        current = _get_child(current, token)

    last = parts[-1]
    if isinstance(current, list) and last == "-" and not allow_list_append:
        raise ValueError("List append token '-' is only valid for add operations.")
    return current, last


def _resolve_detached_parent(
    root: MutableMapping[str, Any],
    path: str,
    *,
    allow_list_append: bool = False,
) -> tuple[Any, str]:
    """Return a mutable parent after cloning containers along the patch path."""
    parts = _split_path(path)
    if not parts:
        raise ValueError("Patch path cannot target the root document.")

    current: Any = root
    for token in parts[:-1]:
        child = _get_child(current, token)
        if not isinstance(child, (Mapping, list)):
            raise ValueError(f"Cannot traverse into scalar value at token: {token}.")
        child_copy = _clone_container(child)
        _set_child(current, token, child_copy)
        current = child_copy

    last = parts[-1]
    if isinstance(current, list) and last == "-" and not allow_list_append:
        raise ValueError("List append token '-' is only valid for add operations.")
    return current, last


def _get_child(parent: Any, token: str) -> Any:
    if isinstance(parent, list):
        index = _parse_index(token)
        if index < 0 or index >= len(parent):
            raise ValueError(f"List index out of range: {token}.")
        return parent[index]

    if isinstance(parent, Mapping):
        if token not in parent:
            raise ValueError(f"Field does not exist: {token}.")
        return parent[token]

    raise ValueError(f"Cannot traverse into scalar value at token: {token}.")


def _set_child(parent: Any, token: str, value: Any) -> None:
    if isinstance(parent, list):
        parent[_parse_existing_index(parent, token)] = value
        return
    if isinstance(parent, MutableMapping):
        parent[token] = value
        return
    raise ValueError(f"Cannot assign under scalar value at token: {token}.")


def _clone_container(value: Mapping[str, Any] | list[Any]) -> dict[str, Any] | list[Any]:
    if isinstance(value, list):
        return list(value)
    return dict(value)


def _validate_add_target(parent: Any, token: str) -> None:
    if isinstance(parent, list):
        if token == "-":
            return
        index = _parse_index(token)
        if index < 0 or index > len(parent):
            raise ValueError(f"List add index out of range: {token}.")
        return

    if isinstance(parent, Mapping):
        if token not in parent:
            raise ValueError(f"Adding new object fields is not allowed: {token}.")
        return

    raise ValueError(f"Cannot add under scalar value at token: {token}.")


def _remove_value(root: MutableMapping[str, Any], path: str) -> None:
    parent, token = _resolve_detached_parent(root, path)
    if isinstance(parent, list):
        index = _parse_existing_index(parent, token)
        del parent[index]
        return
    if isinstance(parent, MutableMapping):
        del parent[token]
        return
    raise ValueError(f"Cannot remove value at path: {path}.")


def _replace_value(root: MutableMapping[str, Any], path: str, value: Any) -> None:
    parent, token = _resolve_detached_parent(root, path)
    if isinstance(parent, list):
        index = _parse_existing_index(parent, token)
        parent[index] = value
        return
    if isinstance(parent, MutableMapping):
        parent[token] = value
        return
    raise ValueError(f"Cannot replace value at path: {path}.")


def _add_value(root: MutableMapping[str, Any], path: str, value: Any) -> None:
    parent, token = _resolve_detached_parent(root, path, allow_list_append=True)
    if isinstance(parent, list):
        if token == "-":
            parent.append(value)
        else:
            parent.insert(_parse_index(token), value)
        return
    if isinstance(parent, MutableMapping):
        parent[token] = value
        return
    raise ValueError(f"Cannot add value at path: {path}.")


def _parse_index(token: str) -> int:
    try:
        return int(token)
    except ValueError as exc:
        raise ValueError(f"Invalid list index: {token}.") from exc


def _parse_existing_index(values: list[Any], token: str) -> int:
    index = _parse_index(token)
    if index < 0 or index >= len(values):
        raise ValueError(f"List index out of range: {token}.")
    return index


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _report(valid: bool, issues: List[str]) -> VerificationReport:
    if valid:
        return VerificationReport(valid=True, score=100, issues=[], summary="Patch verification passed.")
    score = max(0, 100 - len(issues) * 15)
    return VerificationReport(valid=False, score=score, issues=issues, summary="Patch verification failed.")
