"""The Home Assistant runtime surface sunSale's code relies on, one declaration per class.

``tests/conftest.py`` stubs ``homeassistant.*`` with auto-mock modules and the
tests fake HA runtime objects with ``MagicMock``. A bare ``MagicMock`` accepts
any attribute, so a call on a name the real class lacks (the retired
``RestoreStateData.last_states``) passes the suite and fails on the live box.

This module is the one place that lists the names sunSale uses on each HA
runtime class. It serves two readers:

* the tests, through :func:`fake`, :func:`make_hass` and :func:`make_config_entry`,
  which build fakes that raise ``AttributeError`` for any other name;
* ``tools/ci_import_check.py``, which runs against a real Home Assistant and
  fails when a declared name is missing from the real class, so a declaration
  cannot silently drift from HA.

Adding a call on an HA object to production code means adding its name here
first; the real-HA check then proves the name exists.
"""
from __future__ import annotations

import importlib
import inspect
import re
from unittest.mock import MagicMock

# Dotted ``module:Class`` -> the attribute and method names sunSale uses on an
# instance of it. A key without a colon is a module: the names are the functions
# and classes sunSale reaches through the module object (``er.async_get`` ...),
# which an ``import`` check does not see. Only the names production code uses
# belong here.
SURFACES: dict[str, frozenset[str]] = {
    "homeassistant.core:HomeAssistant": frozenset({
        "async_add_executor_job", "async_create_task", "bus", "config",
        "config_entries", "data", "http", "is_running", "services", "states",
    }),
    "homeassistant.core_config:Config": frozenset({"country", "latitude", "longitude", "time_zone"}),
    "homeassistant.core:EventBus": frozenset({"async_listen_once"}),
    "homeassistant.core:ServiceRegistry": frozenset({
        "async_call", "async_register", "async_remove", "has_service",
    }),
    "homeassistant.core:StateMachine": frozenset({"async_all", "get"}),
    "homeassistant.config_entries:ConfigEntries": frozenset({
        "async_entries", "async_forward_entry_setups", "async_get_entry",
        "async_reload", "async_unload_platforms", "async_update_entry",
    }),
    "homeassistant.config_entries:ConfigEntry": frozenset({
        "add_update_listener", "async_on_unload", "data", "domain", "entry_id",
        "minor_version", "options", "title",
    }),
    "homeassistant.helpers.entity_registry:EntityRegistry": frozenset({
        "async_get", "async_get_entity_id", "async_remove",
    }),
    "homeassistant.helpers.entity_registry:RegistryEntry": frozenset({
        "capabilities", "config_entry_id", "device_class", "device_id",
        "disabled_by", "domain", "entity_id", "hidden_by", "name",
        "original_device_class", "original_name", "platform", "unique_id",
    }),
    "homeassistant.helpers.restore_state:RestoreStateData": frozenset({
        "async_get_stored_states",
    }),
    "homeassistant.helpers.restore_state:StoredState": frozenset({"state"}),
    "homeassistant.helpers.storage:Store": frozenset({
        "async_delay_save", "async_load", "async_remove", "async_save",
    }),
    "homeassistant.core:State": frozenset({
        "attributes", "entity_id", "last_updated", "state",
    }),
    "homeassistant.components.http:HomeAssistantHTTP": frozenset({
        "async_register_static_paths", "register_view",
    }),
    "homeassistant.helpers.device_registry:DeviceRegistry": frozenset({"async_get"}),
    "homeassistant.helpers.device_registry:DeviceEntry": frozenset({"id", "model", "name", "name_by_user"}),
    "homeassistant.helpers.entity_registry": frozenset({
        "async_entries_for_config_entry", "async_entries_for_device", "async_get",
    }),
    "homeassistant.helpers.device_registry": frozenset({"async_entries_for_config_entry", "async_get"}),
    "homeassistant.helpers.issue_registry": frozenset({"IssueSeverity", "async_create_issue", "async_delete_issue"}),
    "homeassistant.components.persistent_notification": frozenset({"async_create"}),
    "homeassistant.util.dt": frozenset({"now"}),
}


def _surface_of(class_name: str) -> frozenset[str]:
    """Return the declared names of the class called ``class_name``."""
    matches = [names for path, names in SURFACES.items() if path.endswith(f":{class_name}")]
    if len(matches) != 1:
        raise KeyError(f"{class_name!r} is not exactly one declared Home Assistant class")
    return matches[0]


def fake(class_name: str) -> MagicMock:
    """Return a mock of one HA runtime class that accepts only its declared names.

    Reading or assigning any name outside the class's declared surface raises
    ``AttributeError``. Nested objects (``hass.states`` ...) stay unset until
    the test assigns another :func:`fake`; :func:`make_hass` wires the usual ones.

    Args:
        class_name: Class name as keyed in :data:`SURFACES`, e.g. ``"RestoreStateData"``.

    Returns:
        A ``MagicMock`` whose attribute set is exactly the declared surface.
    """
    return MagicMock(spec_set=sorted(_surface_of(class_name)))


def make_hass() -> MagicMock:
    """Return a ``HomeAssistant`` fake with its runtime sub-objects as limited fakes."""
    hass = fake("HomeAssistant")
    hass.config = fake("Config")
    hass.bus = fake("EventBus")
    hass.services = fake("ServiceRegistry")
    hass.states = fake("StateMachine")
    hass.config_entries = fake("ConfigEntries")
    hass.http = fake("HomeAssistantHTTP")
    return hass


def make_config_entry() -> MagicMock:
    """Return a ``ConfigEntry`` fake limited to the declared surface."""
    return fake("ConfigEntry")


def _annotations_of(klass: type) -> dict[str, object]:
    """Return ``klass``'s own class-level annotations without evaluating them.

    Python 3.14 evaluates annotations lazily and raises ``NameError`` for a
    name that is only imported under ``TYPE_CHECKING`` (HA's ``HomeAssistant``
    has one), so there the forward-reference format is requested.
    """
    try:
        from annotationlib import Format, get_annotations
    except ImportError:  # Python < 3.14: annotations are plain strings or objects.
        return dict(klass.__dict__.get("__annotations__", {}))
    return get_annotations(klass, format=Format.FORWARDREF)


def undeclared_names(class_path: str, names: frozenset[str]) -> list[str]:
    """Return the declared ``names`` that the real class at ``class_path`` lacks.

    Meant to run against a real Home Assistant install (the CI import-smoke
    job). A name counts as present when the class has it as an attribute, a
    property or a slot, carries a class-level annotation for it, or assigns it
    as ``self.<name> = ...`` in an ``__init__`` (how HA declares most instance
    attributes, so the class object alone does not show them).

    Args:
        class_path: Dotted ``module:Class`` key of :data:`SURFACES`, or a bare
            module name for a module-level surface.
        names: Names declared for that class.

    Returns:
        Sorted names missing from the real class; empty when all exist.
    """
    module_name, _, class_name = class_path.partition(":")
    module = importlib.import_module(module_name)
    if class_name == "":
        return sorted(name for name in names if not hasattr(module, name))
    cls = getattr(module, class_name)
    declared_on_class: set[str] = set()
    init_sources = []
    for klass in cls.__mro__:
        declared_on_class.update(_annotations_of(klass))
        init = vars(klass).get("__init__")
        if inspect.isfunction(init):
            init_sources.append(inspect.getsource(init))
    return sorted(
        name for name in names
        if not hasattr(cls, name)
        and name not in declared_on_class
        and not any(re.search(rf"\bself\.{name}\b\s*(:[^=\n]*)?=(?!=)", src) for src in init_sources)
    )
