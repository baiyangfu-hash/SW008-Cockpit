"""Controlled project business-type registry (additive, fail-closed on unknown types)."""

from __future__ import annotations

from dataclasses import dataclass

from auto_pm.contracts.execution_adapter import ExecutionRole


class InvalidBusinessTypeError(ValueError):
    """Raised when a requested or recorded controlled business type is unknown."""


@dataclass(frozen=True)
class BusinessTypeSpec:
    """Explicit behavioral policy bound to a controlled business type."""

    type_id: str
    label: str
    change_domain: str
    spec_domains: frozenset[str]
    execution_role: ExecutionRole


CONTROLLED_BUSINESS_TYPES: dict[str, BusinessTypeSpec] = {
    "spec_center": BusinessTypeSpec(
        type_id="spec_center",
        label="规范中心",
        change_domain="SPEC",
        spec_domains=frozenset({"spec"}),
        execution_role=ExecutionRole.SPEC_GOVERNANCE,
    ),
}


def get_business_type(raw: str) -> BusinessTypeSpec | None:
    """Return the controlled business-type specification, or None for unknown values."""
    return CONTROLLED_BUSINESS_TYPES.get(raw.strip().lower())


def normalize_business_type(raw: str) -> str:
    """Validate and canonicalize a controlled business-type id; unknown values fail closed."""
    spec = get_business_type(raw)
    if spec is None:
        allowed = "、".join(
            f"{item.type_id}={item.label}" for item in CONTROLLED_BUSINESS_TYPES.values()
        )
        raise InvalidBusinessTypeError(
            f"未登记的受控业务类型 {raw!r}（仅允许：{allowed}）；未知类型不会自动放宽检查。"
        )
    return spec.type_id


def business_type_label(raw: str) -> str:
    """Display label for a registered controlled business type, else empty string."""
    spec = get_business_type(raw)
    return spec.label if spec is not None else ""


__all__ = [
    "CONTROLLED_BUSINESS_TYPES",
    "BusinessTypeSpec",
    "InvalidBusinessTypeError",
    "business_type_label",
    "get_business_type",
    "normalize_business_type",
]
