"""A damaged store file never stops the integration from loading.

A payload written by another release with a different shape must load as
"nothing stored" (or lose only its bad rows) with a warning in the log, and the
rejected payload is kept in a sibling store so the next save cannot destroy it.
A file the storage layer cannot read at all is not "nothing stored": the error
propagates so setup retries, and nothing is written over the file.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.contract.const import (
    STORAGE_KEY_CAPACITY,
    STORAGE_KEY_MODE_HISTORY,
    STORAGE_KEY_MONTHLY_BILL,
    STORAGE_KEY_YESTERDAY,
)
from custom_components.sun_sale.orchestration import persistent_store
from custom_components.sun_sale.orchestration.history_stores import (
    ALL_HISTORY_SPECS,
    PV_POWER_SPEC,
)
from custom_components.sun_sale.orchestration.persistent_store import (
    PersistentStore,
    StoreReadError,
)
from custom_components.sun_sale.orchestration.store_codecs import SINGLETON_STORE_SPECS
from custom_components.sun_sale.pipeline.battery import CapacityEstimator

_TS = datetime(2026, 7, 10, 8, 0, tzinfo=UTC).isoformat()
_TS_END = datetime(2026, 7, 10, 9, 0, tzinfo=UTC).isoformat()


class _DiskStore:
    """HA Store stand-in whose file holds ``payload`` (or fails to read)."""

    payload: object = None
    read_error: Exception | None = None
    saved: dict[str, object] = {}

    def __init__(self, hass, version, key):
        """Remember the key; every store reads the same scripted payload."""
        self._key = key

    async def async_save(self, data):
        """Record what was written under which key."""
        _DiskStore.saved[self._key] = data

    async def async_load(self):
        """Return the scripted payload, or raise the scripted read error."""
        if _DiskStore.read_error is not None:
            raise _DiskStore.read_error
        return _DiskStore.payload


@pytest.fixture(autouse=True)
def _disk(monkeypatch):
    """Route PersistentStore to the scripted disk and reset it per test."""
    _DiskStore.payload = None
    _DiskStore.read_error = None
    _DiskStore.saved = {}
    monkeypatch.setattr(persistent_store, "Store", _DiskStore)


def _store(serialize, deserialize) -> PersistentStore:
    return PersistentStore(MagicMock(), 1, "sun_sale_test", serialize, deserialize)


_ALL_CODECS = [
    pytest.param(spec.serialize, spec.deserialize, id=spec.storage_key)
    for spec in ALL_HISTORY_SPECS
] + [
    pytest.param(spec.serialize, spec.deserialize, id=spec.storage_key)
    for spec in SINGLETON_STORE_SPECS
] + [
    pytest.param(
        lambda e: e.to_dict(),
        lambda d: CapacityEstimator.from_dict(d, 0.9, 10.0),
        id=STORAGE_KEY_CAPACITY,
    ),
]

_MALFORMED_PAYLOADS = [
    pytest.param([], id="list-instead-of-dict"),
    pytest.param(["row"], id="list-of-strings"),
    pytest.param("junk", id="string"),
    pytest.param({"samples": None, "records": None, "peaks": None}, id="null-containers"),
    pytest.param({"samples": [None, 3], "records": [None, 3], "peaks": [None, 3]}, id="non-dict-rows"),
    pytest.param({"samples": {"a": 1}, "records": {"a": 1}, "yesterday": [1], "today": "x"}, id="wrong-containers"),
]


@pytest.mark.parametrize("serialize, deserialize", _ALL_CODECS)
@pytest.mark.parametrize("payload", _MALFORMED_PAYLOADS)
async def test_load_of_a_malformed_payload_returns_nothing_instead_of_raising(
    serialize, deserialize, payload,
):
    """Whatever the file holds, load() never raises into setup."""
    _DiskStore.payload = payload
    store = _store(serialize, deserialize)

    result = await store.load()  # must not raise

    assert result is store.value


async def test_load_of_a_payload_the_codec_rejects_starts_from_nothing_and_warns(caplog):
    """A payload that cannot be decoded is dropped whole, and the log says why."""
    _DiskStore.payload = {"nominal_capacity_kwh": "not a number", "observations": 7}
    store = _store(
        lambda e: e.to_dict(), lambda d: CapacityEstimator.from_dict(d, 0.9, 10.0),
    )

    with caplog.at_level(logging.WARNING):
        result = await store.load()

    assert result is None
    assert store.value is None
    assert "sun_sale_test" in caplog.text


async def test_load_of_a_payload_the_codec_rejects_keeps_a_copy_before_anything_overwrites_it():
    """The rejected payload is written once to the sibling ``_rejected`` store."""
    payload = {"nominal_capacity_kwh": "not a number", "observations": 7}
    _DiskStore.payload = payload
    store = _store(
        lambda e: e.to_dict(), lambda d: CapacityEstimator.from_dict(d, 0.9, 10.0),
    )

    await store.load()

    assert _DiskStore.saved == {"sun_sale_test_rejected": payload}


async def test_load_of_a_good_payload_writes_nothing():
    """Only a rejection leaves a copy behind."""
    _DiskStore.payload = {"samples": [{"ts": _TS, "w": 100.0}]}
    store = _store(PV_POWER_SPEC.serialize, PV_POWER_SPEC.deserialize)

    await store.load()

    assert _DiskStore.saved == {}


async def test_load_when_the_storage_layer_cannot_read_the_file_raises_instead_of_starting_empty():
    """A read error (EIO, a version HA cannot migrate) must not look like an empty store."""
    _DiskStore.read_error = RuntimeError("unsupported storage version")
    store = _store(PV_POWER_SPEC.serialize, PV_POWER_SPEC.deserialize)

    with pytest.raises(StoreReadError):
        await store.load()

    assert _DiskStore.saved == {}


async def test_a_store_read_error_names_the_cause_in_its_message():
    """The entry sits in "retrying" until fixed; the message is all the user sees."""
    _DiskStore.read_error = PermissionError("Permission denied: sun_sale_capacity")
    store = _store(PV_POWER_SPEC.serialize, PV_POWER_SPEC.deserialize)

    with pytest.raises(StoreReadError) as raised:
        await store.load()

    assert "Permission denied" in str(raised.value)


async def test_setup_retry_message_names_the_unreadable_store_and_its_cause():
    """ConfigEntryNotReady carries the store key and why it could not be read."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.exceptions import ConfigEntryNotReady

    from custom_components.sun_sale import async_setup_entry

    _DiskStore.read_error = PermissionError("Permission denied")
    store = _store(PV_POWER_SPEC.serialize, PV_POWER_SPEC.deserialize)
    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "e1"
    coord = MagicMock()

    async def setup_that_loads_the_store() -> None:
        await store.load()

    coord.async_setup = AsyncMock(side_effect=setup_that_loads_the_store)
    coord.async_shutdown = AsyncMock()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord):
        with pytest.raises(ConfigEntryNotReady) as raised:
            await async_setup_entry(hass, entry)

    assert "Permission denied" in str(raised.value)


async def test_setup_of_an_entry_whose_store_cannot_be_read_is_retried_not_failed():
    """A StoreReadError out of the coordinator's setup becomes ConfigEntryNotReady."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.exceptions import ConfigEntryNotReady

    from custom_components.sun_sale import async_setup_entry

    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "e1"
    coord = MagicMock()
    coord.async_setup = AsyncMock(side_effect=StoreReadError("Store x cannot be read"))
    coord.async_shutdown = AsyncMock()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord):
        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)

    coord.async_shutdown.assert_awaited_once()


async def test_history_rows_that_cannot_be_decoded_are_dropped_and_the_rest_kept(caplog):
    """One bad sample does not take the whole rolling history down with it."""
    _DiskStore.payload = {"samples": [
        {"ts": _TS, "w": 100.0},
        {"w": 5.0},                       # no timestamp
        {"ts": "not a time", "w": 5.0},   # unreadable timestamp
        {"ts": _TS},                      # no value
    ]}
    store = _store(PV_POWER_SPEC.serialize, PV_POWER_SPEC.deserialize)

    with caplog.at_level(logging.WARNING):
        samples = await store.load()

    assert [s.power_w for s in samples] == [100.0]
    assert "3" in caplog.text and "malformed" in caplog.text


def _spec(key):
    return next(s for s in SINGLETON_STORE_SPECS if s.storage_key == key)


async def test_yesterday_buckets_drop_bad_entries_and_keep_good_ones():
    """A bad price or solar row loses only itself."""
    _DiskStore.payload = {
        "yesterday": {
            "date": "2026-07-09",
            "nordpool": [
                {"start": _TS, "end": _TS_END, "price": 0.1},
                {"start": _TS, "price": 0.2},
            ],
            "solar": [
                {"start": _TS, "end": _TS_END, "kwh": 0.5, "source": "x"},
                {"start": "bad", "end": _TS_END, "kwh": 0.5, "source": "x"},
            ],
        },
        "today": {"date": "2026-07-10", "nordpool": None, "solar": None},
    }
    spec = _spec(STORAGE_KEY_YESTERDAY)

    buckets = await _store(spec.serialize, spec.deserialize).load()

    assert len(buckets.yesterday_nordpool) == 1
    assert len(buckets.yesterday_solar) == 1
    assert buckets.yesterday_date == "2026-07-09"
    assert buckets.today_nordpool == []


async def test_mode_history_drops_rows_without_a_state_and_keeps_the_rest():
    """A sample with no raw state is dropped; a legacy ``reg`` row still loads."""
    _DiskStore.payload = {"samples": [
        {"ts": _TS, "mode": "self_use", "raw_state": 33},
        {"ts": _TS, "mode": "self_use"},
        {"ts": _TS, "mode": "self_use", "reg": 35},
        {"ts": "bad", "mode": "self_use", "raw_state": 33},
    ]}
    spec = _spec(STORAGE_KEY_MODE_HISTORY)

    history = await _store(spec.serialize, spec.deserialize).load()

    assert [s.raw_state for s in history.samples] == [33, 35]


async def test_monthly_bill_drops_unreadable_days_and_keeps_the_rest():
    """A day whose cost is not a number is dropped from the ledger."""
    _DiskStore.payload = {"finalized_days": {
        "2026-07-08": 1.5, "2026-07-09": "n/a", "2026-07-10": None,
    }}
    spec = _spec(STORAGE_KEY_MONTHLY_BILL)

    state = await _store(spec.serialize, spec.deserialize).load()

    assert state.finalized_days == (("2026-07-08", 1.5),)
