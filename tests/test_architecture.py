"""Architecture guard - enforces the layer order the code actually has.

The integration is a stack of units. A unit is a top-level sub-package or a
top-level module. A unit may import units of a lower rank and itself, never a
unit of its own rank or a higher one:

    rank 0  contract                          vocabulary: types, constants, pure
                                              rules; imports nothing internal
    rank 1  ha_state, currency                shared helpers over contract
    rank 2  inbound                           HA-edge readers, translators,
                                              config parsing (tariff)
    rank 3  pipeline, outbound                pure computation / inverter writers;
                                              peers, neither imports the other
    rank 4  orchestration, setup_flow         runtime glue / config UI; peers
    rank 5  __init__, config_flow, sensor,    Home Assistant entry points; none
            binary_sensor, switch, number,    imports another

Two further invariants are checked over every import statement, function-level
and `TYPE_CHECKING` ones included (a lazy import hides a cycle from a reader,
not from this scan):

  * the module graph has no cycle;
  * `homeassistant` is imported only from a reviewed allow-list of modules, and
    never by `contract/` or `pipeline/`.

A new top-level module or package fails `test_every_unit_has_a_rank` until it is
given a rank here, which is the point: the order is a decision, not a default.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

# --- Package geography -------------------------------------------------------

PKG_ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "sun_sale"
PKG_NAME = "custom_components.sun_sale"

# Unit -> rank. An import is legal when the target's rank is lower than the
# importer's, or when both are the same unit.
UNIT_RANK = {
    "contract": 0,
    "ha_state": 1,
    "currency": 1,
    "inbound": 2,
    "pipeline": 3,
    "outbound": 3,
    "orchestration": 4,
    "setup_flow": 4,
    "__init__": 5,
    "config_flow": 5,
    "sensor": 5,
    "binary_sensor": 5,
    "switch": 5,
    "number": 5,
    "select": 5,
}

# Modules below `orchestration/` that are permitted to import `homeassistant`.
# This is the reviewed HA-boundary surface: inbound resolvers (read the entity
# registry at setup), the recorder resampler, and the outbound writers. Keep it
# minimal — a new entry means a pure layer just grew a Home Assistant dependency.
HA_IMPORT_ALLOWLIST = {
    "inbound.forecast_resolver",
    "inbound.inverter_discovery",
    "inbound.inverter_entity_resolver",
    "inbound.inverter_sources",
    "inbound.observer.recorder_resample",
    "inbound.platform_profiles",
    "inbound.solis_entity_resolver",
    "outbound.entity_control",
    "outbound.heartbeat",
    "outbound.inverter_control_module",
    "outbound.inverter",
    "outbound.solis_dispatch_driver",
    "outbound.solis_driver",
}


def _iter_modules():
    """Yield every integration `.py` file as (dotted module, unit, AST).

    The dotted module is relative to the package root ("pipeline.nodes.tier1");
    a package's `__init__` is the package itself, the root `__init__` is
    "__init__". The unit is the first path component.
    """
    for path in sorted(PKG_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(PKG_ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__" and len(parts) > 1:
            parts = parts[:-1]
        yield ".".join(parts), parts[0], ast.parse(path.read_text(), filename=str(path))


def _known_modules() -> set[str]:
    return {module for module, _, _ in _iter_modules()}


def _imported_modules(module: str, tree: ast.Module, known: set[str]) -> set[str]:
    """Return the integration modules `module` imports, by any statement.

    Resolves relative and absolute (`custom_components.sun_sale...`) forms, and
    `from pkg import submodule` to the submodule. Names that are not modules
    (classes, functions) resolve to the module that defines them.
    """
    is_package = module in known and any(k.startswith(module + ".") for k in known)
    own_package = module.split(".") if is_package else module.split(".")[:-1]
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = own_package[: len(own_package) - (node.level - 1)]
            elif node.module and node.module.startswith(PKG_NAME):
                base = []
                stripped = node.module[len(PKG_NAME):].lstrip(".")
                node = ast.ImportFrom(
                    module=stripped or None, names=node.names, level=0,
                )
            else:
                continue
            base_module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            for alias in node.names:
                candidate = f"{base_module}.{alias.name}" if base_module else alias.name
                if candidate in known:
                    targets.add(candidate)
                elif base_module in known:
                    targets.add(base_module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(PKG_NAME + "."):
                    candidate = alias.name[len(PKG_NAME) + 1:]
                    if candidate in known:
                        targets.add(candidate)
    targets.discard(module)
    return targets


def _imports_homeassistant(tree: ast.Module) -> bool:
    """Return True if the module imports the `homeassistant` package in any form."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name.split(".")[0] == "homeassistant" for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and node.module.split(".")[0] == "homeassistant":
                return True
    return False


def _unit_of(module: str) -> str:
    return module.split(".")[0]


# --- The layer order ---------------------------------------------------------

def test_every_unit_has_a_rank():
    """A new package or top-level module must be placed in UNIT_RANK first."""
    units = {unit for _, unit, _ in _iter_modules()}
    assert units == set(UNIT_RANK), (
        f"unranked units: {sorted(units - set(UNIT_RANK))}; "
        f"ranked but absent: {sorted(set(UNIT_RANK) - units)}"
    )


def test_imports_only_point_to_a_lower_rank():
    """No unit imports a unit of its own rank or above (other than itself)."""
    known = _known_modules()
    violations = []
    for module, unit, tree in _iter_modules():
        for target in sorted(_imported_modules(module, tree, known)):
            target_unit = _unit_of(target)
            if target_unit == unit:
                continue
            if UNIT_RANK[target_unit] >= UNIT_RANK[unit]:
                violations.append(
                    f"{module} (rank {UNIT_RANK[unit]}) imports {target} "
                    f"(rank {UNIT_RANK[target_unit]})"
                )
    assert not violations, (
        "an import points sideways or up the layer order (see the module "
        "docstring):\n  " + "\n  ".join(violations)
    )


def test_module_graph_has_no_cycle():
    """No import cycle between modules, function-level imports included."""
    known = _known_modules()
    graph = {
        module: _imported_modules(module, tree, known)
        for module, _, tree in _iter_modules()
    }
    finished: set[str] = set()
    cycles: list[str] = []

    def visit(node: str, path: list[str]) -> None:
        if node in finished:
            return
        if node in path:
            cycles.append(" -> ".join([*path[path.index(node):], node]))
            return
        for target in sorted(graph[node]):
            visit(target, [*path, node])
        finished.add(node)

    for module in sorted(graph):
        visit(module, [])
    assert not cycles, "import cycle between modules:\n  " + "\n  ".join(cycles)


# --- Home Assistant boundary --------------------------------------------------

def test_contract_does_not_import_homeassistant():
    """`contract/` holds pure data types and must never touch Home Assistant."""
    violations = [
        module
        for module, unit, tree in _iter_modules()
        if unit == "contract" and _imports_homeassistant(tree)
    ]
    assert not violations, (
        "contract/ must not import homeassistant:\n  " + "\n  ".join(violations)
    )


def test_ha_imports_confined_to_allowlist():
    """Pure/edge layers import `homeassistant` only from reviewed modules.

    A failure here means either a new module legitimately grew an HA dependency
    (add it to HA_IMPORT_ALLOWLIST as a conscious decision) or a pure module
    reached for `hass` where it should have used the inbound/outbound seam.
    """
    offenders = set()
    for module, unit, tree in _iter_modules():
        if unit not in {"inbound", "pipeline", "outbound"}:
            continue
        if _imports_homeassistant(tree):
            offenders.add(module)
    unexpected = offenders - HA_IMPORT_ALLOWLIST
    stale = HA_IMPORT_ALLOWLIST - offenders
    assert not unexpected, (
        "Unexpected homeassistant import in a pure/edge layer. If intentional, "
        "add it to HA_IMPORT_ALLOWLIST:\n  " + "\n  ".join(sorted(unexpected))
    )
    assert not stale, (
        "HA_IMPORT_ALLOWLIST lists modules that no longer import homeassistant; "
        "remove them to keep the boundary tight:\n  " + "\n  ".join(sorted(stale))
    )


def test_pipeline_never_imports_homeassistant():
    """`pipeline/` is the pure computation core - it must stay HA-free.

    (Stricter than the allow-list: no pipeline module is on it, and none should
    ever be - the DAG nodes compute over already-translated domain types.)
    """
    violations = [
        module
        for module, unit, tree in _iter_modules()
        if unit == "pipeline" and _imports_homeassistant(tree)
    ]
    assert not violations, (
        "pipeline/ must remain pure Python with no homeassistant imports:\n  "
        + "\n  ".join(violations)
    )


if __name__ == "__main__":  # pragma: no cover - manual invocation convenience
    raise SystemExit(pytest.main([__file__, "-v"]))
