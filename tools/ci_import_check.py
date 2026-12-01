"""Import every integration module against a real Home Assistant install.

The unit-test suite stubs ``homeassistant`` wholesale (``tests/conftest.py``
injects auto-mock modules into ``sys.modules``), so a renamed or removed HA API
is invisible to it — every attribute access simply yields a ``MagicMock``. This
script closes that gap: it walks ``custom_components/sun_sale`` and imports each
module against the *real* HA package (installed in the CI ``import-smoke`` job).

Importing alone catches the drift that matters here — removed symbols, moved
modules, and class-definition-time signature breakage — without needing a
running HA event loop. Modules are expected to be side-effect-free at import
time; if one needs a live loop to import, that is a finding, not a script bug.

Importing does not see an attribute that is looked up on an HA *object* at run
time (a registry, the restore store, the config-entries manager), which is how
the removed ``RestoreStateData.last_states`` reached the live box. The unit
tests fake those objects from the one declaration in ``tests/ha_surface.py``;
this script also checks, against the real HA, that every declared name exists
on the real class, so the declaration cannot drift from HA unnoticed.

Run: ``python tools/ci_import_check.py`` (exits non-zero if any import fails or a
declared HA name is missing).
"""

from __future__ import annotations

import importlib
import sys
import traceback
from pathlib import Path

# Repo root = parent of this ``tools/`` directory.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE_ROOT = _REPO_ROOT / "custom_components" / "sun_sale"


def _iter_module_names() -> list[str]:
    """Return the dotted module name of every importable source file.

    Walks ``custom_components/sun_sale`` for ``*.py`` files, skips
    ``__pycache__``, and converts each path to a dotted module name relative to
    the repo root (so ``custom_components/sun_sale/orchestration/coordinator.py``
    becomes ``custom_components.sun_sale.orchestration.coordinator``). Package
    ``__init__.py`` files map to their package name.

    Returns:
        Sorted list of dotted module names.
    """
    names: list[str] = []
    for path in sorted(_PACKAGE_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(_REPO_ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names.append(".".join(parts))
    return names


def _check_ha_surfaces() -> list[str]:
    """Return one line per declared HA name the real HA class lacks.

    Returns:
        Lines like ``homeassistant.core:Config: country``; empty when every
        declared name exists (or its class cannot be imported, reported as such).
    """
    from tests.ha_surface import SURFACES, undeclared_names

    problems: list[str] = []
    for class_path, names in SURFACES.items():
        try:
            missing = undeclared_names(class_path, names)
        except Exception as err:  # noqa: BLE001 - a moved class is a finding too
            problems.append(f"{class_path}: cannot inspect ({type(err).__name__}: {err})")
            continue
        problems.extend(f"{class_path}: {name}" for name in missing)
    return problems


def main() -> int:
    """Import every integration module, then check the declared HA surfaces.

    Returns:
        Process exit code: 0 if all modules import cleanly and every declared
        HA name exists, 1 otherwise.
    """
    # Ensure the repo root is importable so ``custom_components.*`` resolves.
    sys.path.insert(0, str(_REPO_ROOT))

    failures: list[tuple[str, str]] = []
    module_names = _iter_module_names()
    for name in module_names:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - report every failure, keep going
            failures.append((name, traceback.format_exc()))

    print(f"Checked {len(module_names)} modules.")
    if failures:
        print(f"\n{len(failures)} module(s) failed to import:\n")
        for name, tb in failures:
            print(f"--- {name} ---")
            print(tb)
    else:
        print("All modules imported cleanly.")

    surface_problems = _check_ha_surfaces()
    if surface_problems:
        print(f"\n{len(surface_problems)} declared Home Assistant name(s) missing from the real HA:\n")
        print("\n".join(surface_problems))
    else:
        print("Every declared Home Assistant name exists on the real HA.")

    return 1 if failures or surface_problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
