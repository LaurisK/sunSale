"""Local toolchain equals GitHub's: same pinned test tools, same Node major.

These tests read no product code and rely on none of the stubs in conftest.py.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_REQUIREMENTS_TEST = _ROOT / "requirements_test.txt"
_NODE_VERSION_FILE = _ROOT / ".node-version"
_NODE_TIMEOUT_S = 10
_INSTALL_FIX = "venv/bin/pip install -r requirements_dev.txt"


def _pins(requirements_file: Path) -> dict[str, str]:
    """Return the ``name==version`` pins of a requirements file."""
    pins: dict[str, str] = {}
    for line in requirements_file.read_text().splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry == "":
            continue
        name, separator, version = entry.partition("==")
        assert separator == "==", f"{requirements_file.name}: '{entry}' is not an exact pin (name==version)"
        pins[name.strip()] = version.strip()
    return pins


def _major(version_text: str) -> int:
    """Return the major number of ``24``, ``24.22.3`` or ``v24.22.3``."""
    return int(version_text.strip().lstrip("v").split(".", 1)[0])


@pytest.mark.parametrize("name, pinned", sorted(_pins(_REQUIREMENTS_TEST).items()))
def test_installed_package_equals_the_pin_in_requirements_test(name: str, pinned: str) -> None:
    try:
        installed = metadata.version(name)
    except metadata.PackageNotFoundError:
        pytest.fail(f"{name} is not installed; the pin is {pinned}. Run: {_INSTALL_FIX}")
    assert installed == pinned, (
        f"{name} {installed} is installed but requirements_test.txt pins {pinned}, "
        f"the version GitHub runs. Run: {_INSTALL_FIX}"
    )


def test_node_major_equals_the_one_in_node_version_file() -> None:
    required_major = _major(_NODE_VERSION_FILE.read_text())
    node = shutil.which("node")
    assert node is not None, (
        f"node is not on PATH; this machine needs Node {required_major} "
        f"(.node-version), the major GitHub's test job runs"
    )
    output = subprocess.run(
        [node, "--version"], capture_output=True, text=True, check=True, timeout=_NODE_TIMEOUT_S
    ).stdout
    assert _major(output) == required_major, (
        f"node {output.strip()} is on PATH but .node-version asks for Node {required_major}, "
        f"the major GitHub's test job runs; this machine needs Node {required_major}"
    )


def test_homeassistant_test_plugin_is_not_installed() -> None:
    assert importlib.util.find_spec("pytest_homeassistant_custom_component") is None, (
        "pytest-homeassistant-custom-component is installed: it imports real Home Assistant "
        "at plugin init and shadows the stubs in tests/conftest.py, so the suite no longer "
        "tests what GitHub tests. Run: venv/bin/pip uninstall pytest-homeassistant-custom-component"
    )
