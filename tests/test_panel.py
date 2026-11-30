"""Tests for the sidebar panel (www/sun-sale-panel.js): syntax, bundled ECharts, behaviour.

The behaviour tests are ``tests/panel/panel.test.js``, run with ``node --test``;
the whole module is skipped when Node is not installed.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_WWW = _ROOT / "custom_components" / "sun_sale" / "www"
_PANEL = _WWW / "sun-sale-panel.js"
_NODE = shutil.which("node")

needs_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")


@needs_node
def test_panel_parses_as_javascript():
    result = subprocess.run([_NODE, "--check", str(_PANEL)], capture_output=True, text=True, check=False)
    assert 0 == result.returncode, result.stderr


@needs_node
def test_panel_behaviour_suite_passes():
    files = sorted((_ROOT / "tests" / "panel").glob("*.test.js"))
    assert files, "no panel behaviour test files found"
    result = subprocess.run(
        [_NODE, "--test", *map(str, files)],
        capture_output=True, text=True, check=False, cwd=_ROOT,
    )
    assert 0 == result.returncode, result.stdout + result.stderr


def test_panel_loads_no_script_from_another_origin():
    source = _PANEL.read_text(encoding="utf-8")
    assert not re.search(r"https?://[^'\"\s]*\.js", source), "the panel must not fetch scripts from elsewhere"


def test_panel_echarts_url_points_at_the_vendored_file_under_the_static_path():
    source = _PANEL.read_text(encoding="utf-8")
    init_source = (_ROOT / "custom_components" / "sun_sale" / "__init__.py").read_text(encoding="utf-8")
    static_path = re.search(r'^_STATIC_PATH = "([^"]+)"', init_source, re.MULTILINE)
    assert static_path is not None
    url = re.search(r"ECHARTS_URL\s*=\s*'([^'?]+)", source)
    assert url is not None
    assert url.group(1).startswith(static_path.group(1) + "/")
    assert (_WWW / url.group(1).removeprefix(static_path.group(1) + "/")).is_file()


def test_vendored_echarts_is_the_version_the_panel_names():
    source = _PANEL.read_text(encoding="utf-8")
    pinned = re.search(r"ECHARTS_URL\s*=\s*'[^']*\?v=([\d.]+)'", source)
    assert pinned is not None
    library = (_WWW / "echarts.min.js").read_text(encoding="utf-8")
    assert f't.version="{pinned.group(1)}"' in library
