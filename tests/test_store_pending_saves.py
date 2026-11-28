"""Saves still pending at unload are written, never resurrected after entry removal.

HA's ``Store.async_delay_save`` writes after a delay, and ``async_remove`` on one
``Store`` instance cancels only that instance's own pending write. A save made
shortly before the user deletes the entry would therefore recreate the file after
it was unlinked. The fake below models exactly that.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale import async_remove_entry
from custom_components.sun_sale.contract.const import (
    STORAGE_KEY_CAPACITY,
    STORAGE_KEY_SELL_AVERAGE,
    STORAGE_VERSION,
)
from custom_components.sun_sale.orchestration import persistent_store
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.orchestration.history_stores import PV_POWER_SPEC
from custom_components.sun_sale.orchestration.persistent_store import (
    PersistentStore,
    entry_storage_key,
)

ENTRY_ID = "abc123"


class _Disk:
    """The ``.storage`` folder, and every Store instance that has a write pending."""

    files: dict[str, object] = {}
    instances: list[_FakeStore] = []

    @classmethod
    def reset(cls) -> None:
        cls.files = {}
        cls.instances = []

    @classmethod
    def delay_elapses(cls) -> None:
        """Run every write whose debounce delay has run out."""
        for store in cls.instances:
            if store.pending is not None:
                _Disk.files[store.key] = store.pending()
                store.pending = None


class _FakeStore:
    """HA Store as far as it matters here: per-instance delayed writes."""

    def __init__(self, hass, version, key):
        self.key = key
        self.pending = None
        _Disk.instances.append(self)

    async def async_load(self):
        return _Disk.files.get(self.key)

    async def async_save(self, data):
        """Write now and drop this instance's pending write, like HA's."""
        self.pending = None
        _Disk.files[self.key] = data

    def async_delay_save(self, data_func, delay=0):
        self.pending = data_func

    async def async_remove(self):
        """Unlink the file and drop *this instance's* pending write only."""
        self.pending = None
        _Disk.files.pop(self.key, None)


@pytest.fixture(autouse=True)
def _disk(monkeypatch):
    _Disk.reset()
    monkeypatch.setattr(persistent_store, "Store", _FakeStore)


def _coordinator_with_saved_stores() -> SunSaleCoordinator:
    """Return a coordinator whose three kinds of store each hold a pending save."""
    entry = MagicMock()
    entry.entry_id = ENTRY_ID
    entry.data = {}
    coord = SunSaleCoordinator(MagicMock(), entry)
    coord._capacity_store = PersistentStore(
        MagicMock(), STORAGE_VERSION, entry_storage_key(ENTRY_ID, STORAGE_KEY_CAPACITY),
        serialize=lambda v: {"v": v}, deserialize=lambda d: d["v"],
    )
    coord._stores[STORAGE_KEY_SELL_AVERAGE] = PersistentStore(
        MagicMock(), STORAGE_VERSION, entry_storage_key(ENTRY_ID, STORAGE_KEY_SELL_AVERAGE),
        serialize=lambda v: {"v": v}, deserialize=lambda d: d["v"],
    )
    coord._history_stores[PV_POWER_SPEC.storage_key] = PersistentStore(
        MagicMock(), STORAGE_VERSION, entry_storage_key(ENTRY_ID, PV_POWER_SPEC.storage_key),
        serialize=lambda v: {"v": v}, deserialize=lambda d: d["v"],
    )
    return coord


async def _save_everything(coord: SunSaleCoordinator) -> None:
    await coord._capacity_store.save(1)
    await coord._stores[STORAGE_KEY_SELL_AVERAGE].save(2)
    await coord._history_stores[PV_POWER_SPEC.storage_key].save(3)


async def test_entry_removal_after_unload_leaves_no_store_file_behind():
    """Deleting the entry within the debounce window must not bring the files back."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)
    entry = MagicMock()
    entry.entry_id = ENTRY_ID

    await coord.async_shutdown()          # HA unloads the entry ...
    await async_remove_entry(MagicMock(), entry)   # ... then removes it
    _Disk.delay_elapses()

    assert _Disk.files == {}


async def test_unload_writes_the_saves_still_inside_the_debounce_window():
    """A reload within the debounce window must not lose the last state."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)

    await coord.async_shutdown()

    assert sorted(_Disk.files.values(), key=lambda d: d["v"]) == [{"v": 1}, {"v": 2}, {"v": 3}]


async def test_unload_of_a_coordinator_with_no_stores_does_not_raise():
    """A setup that failed before the stores existed still shuts down cleanly."""
    entry = MagicMock()
    entry.data = {}
    coord = SunSaleCoordinator(MagicMock(), entry)

    await coord.async_shutdown()

    assert _Disk.files == {}


async def test_unload_survives_a_store_that_cannot_write():
    """One failing write is logged; the other stores are still written."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)

    async def _fail(data):
        raise OSError("disk full")

    coord._capacity_store._store.async_save = _fail

    await coord.async_shutdown()

    assert len(_Disk.files) == 2


async def test_removal_also_deletes_a_kept_rejected_payload():
    """The ``_rejected`` copy of a payload belongs to the entry and goes with it."""
    entry = MagicMock()
    entry.entry_id = ENTRY_ID
    _Disk.files[entry_storage_key(ENTRY_ID, STORAGE_KEY_CAPACITY + "_rejected")] = {"old": 1}

    await async_remove_entry(MagicMock(), entry)

    assert _Disk.files == {}


class _CountingStore(_FakeStore):
    """The fake store, counting every write that reaches the disk."""

    writes: list[str] = []

    async def async_save(self, data):
        _CountingStore.writes.append(self.key)
        await super().async_save(data)


@pytest.fixture()
def _counting(monkeypatch):
    _CountingStore.writes = []
    monkeypatch.setattr(persistent_store, "Store", _CountingStore)


async def test_unload_writes_nothing_for_a_store_that_was_only_loaded(_counting):
    """A store that holds what the disk holds has nothing to flush."""
    _Disk.files["k"] = {"v": 1}
    store = PersistentStore(
        MagicMock(), STORAGE_VERSION, "k", serialize=lambda v: {"v": v}, deserialize=lambda d: d["v"],
    )
    await store.load()

    await store.flush()

    assert _CountingStore.writes == []


async def test_a_second_unload_writes_nothing_more(_counting):
    """HA's own shutdown hook runs after the entry's: the saves are flushed once."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)
    await coord.async_shutdown()
    written = len(_CountingStore.writes)

    await coord.async_shutdown()

    assert (written, len(_CountingStore.writes)) == (3, 3)


async def test_unload_writes_nothing_for_a_save_whose_delay_already_elapsed(_counting):
    """The debounced write ran by itself; a later flush does not repeat it."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)
    _Disk.delay_elapses()

    await coord.async_shutdown()

    assert _CountingStore.writes == []


async def test_unload_writes_a_save_made_after_the_previous_one_was_flushed(_counting):
    """The pending mark follows the save, not the store's history."""
    coord = _coordinator_with_saved_stores()
    await _save_everything(coord)
    await coord.async_shutdown()
    await coord._capacity_store.save(9)

    await coord.async_shutdown()

    assert _Disk.files[entry_storage_key(ENTRY_ID, STORAGE_KEY_CAPACITY)] == {"v": 9}
