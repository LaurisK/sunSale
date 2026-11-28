"""Tests for removal of per-entry store files (retired keys at setup, all on entry removal)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.contract.const import RETIRED_STORAGE_KEYS
from custom_components.sun_sale.orchestration import persistent_store
from custom_components.sun_sale.orchestration.persistent_store import (
    entry_storage_key,
    rejected_storage_key,
    remove_stores,
)

ENTRY_ID = "abc123"


class _FakeStore:
    """Records which store keys were asked to remove themselves."""

    removed: list[str] = []
    fail: bool = False

    def __init__(self, hass, version, key):
        """Remember the key this store was built for."""
        self._key = key

    async def async_remove(self):
        """Record the removal, or raise when the test asked for a failure."""
        if _FakeStore.fail:
            raise OSError("disk error")
        _FakeStore.removed.append(self._key)


@pytest.fixture(autouse=True)
def _fake_store(monkeypatch):
    """Replace HA's Store and reset the recorder between tests."""
    _FakeStore.removed = []
    _FakeStore.fail = False
    monkeypatch.setattr(persistent_store, "Store", _FakeStore)


async def test_remove_stores_removes_every_retired_key_of_the_entry():
    """Each retired key is removed under the entry's own namespace."""
    await remove_stores(MagicMock(), ENTRY_ID, RETIRED_STORAGE_KEYS)
    assert sorted(_FakeStore.removed) == sorted(
        entry_storage_key(ENTRY_ID, key) for key in RETIRED_STORAGE_KEYS
    )


async def test_remove_stores_swallows_a_failing_removal():
    """A removal error is logged, not raised, so setup is never blocked."""
    _FakeStore.fail = True
    await remove_stores(MagicMock(), ENTRY_ID, RETIRED_STORAGE_KEYS)  # must not raise


def test_retired_keys_name_the_files_earlier_releases_wrote():
    """The histories nothing read and the pre-rename averages are retired."""
    assert {
        "sun_sale_generation",
        "sun_sale_grid_import_total",
        "sun_sale_grid_export_total",
        "sun_sale_sell_average",
        "sun_sale_buy_average",
    } <= set(RETIRED_STORAGE_KEYS)


async def test_async_remove_entry_deletes_every_store_file_of_the_entry():
    """Deleting an entry removes each live, rejected-copy and retired store file under its id."""
    from custom_components.sun_sale import async_remove_entry
    from custom_components.sun_sale.contract.const import STORAGE_KEY_CAPACITY
    from custom_components.sun_sale.orchestration.history_stores import ALL_HISTORY_SPECS
    from custom_components.sun_sale.orchestration.store_codecs import SINGLETON_STORE_SPECS

    entry = MagicMock()
    entry.entry_id = ENTRY_ID

    await async_remove_entry(MagicMock(), entry)

    live_keys = (
        STORAGE_KEY_CAPACITY,
        *(spec.storage_key for spec in ALL_HISTORY_SPECS),
        *(spec.storage_key for spec in SINGLETON_STORE_SPECS),
    )
    expected = {
        entry_storage_key(ENTRY_ID, key)
        for key in (
            *live_keys,
            *(rejected_storage_key(key) for key in live_keys),  # kept payloads the codec rejected
            *RETIRED_STORAGE_KEYS,
        )
    }
    assert set(_FakeStore.removed) == expected
    assert all(ENTRY_ID in key for key in _FakeStore.removed)


async def test_async_remove_entry_survives_a_failing_removal():
    """A file that cannot be deleted never blocks the entry's removal."""
    from custom_components.sun_sale import async_remove_entry

    _FakeStore.fail = True
    entry = MagicMock()
    entry.entry_id = ENTRY_ID
    await async_remove_entry(MagicMock(), entry)  # must not raise


def test_no_retired_key_is_a_key_a_store_still_uses():
    """Retired keys are deleted at every setup, so one that is live would wipe real data."""
    from custom_components.sun_sale.contract.const import STORAGE_KEY_CAPACITY
    from custom_components.sun_sale.orchestration.history_stores import ALL_HISTORY_SPECS
    from custom_components.sun_sale.orchestration.persistent_store import rejected_storage_key
    from custom_components.sun_sale.orchestration.store_codecs import SINGLETON_STORE_SPECS

    live = {
        STORAGE_KEY_CAPACITY,
        *(spec.storage_key for spec in ALL_HISTORY_SPECS),
        *(spec.storage_key for spec in SINGLETON_STORE_SPECS),
    }
    live |= {rejected_storage_key(key) for key in live}

    assert set(RETIRED_STORAGE_KEYS) & live == set()
