"""Generic typed persistent store wrapping HA's Store helper.

Also owns per-config-entry key namespacing (:func:`entry_storage_key`) so
multiple config entries keep independent persisted state instead of clobbering
one shared file.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Generic, TypeVar

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..contract.const import (
    DOMAIN,
    STORAGE_VERSION,
    STORE_SAVE_DELAY_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")
JSONDict = dict[str, Any]


REJECTED_KEY_SUFFIX = "_rejected"


class StoreReadError(Exception):
    """The storage layer could not read a store file (I/O error, unmigratable version).

    Raised instead of treating the file as empty: an empty start would be saved
    over the good file on the next cycle. Setup turns it into a retry.
    """


def rejected_storage_key(base_key: str) -> str:
    """Return the base key under which a payload the codec rejected is kept.

    Args:
        base_key: The domain-global base key of the store (``f"{DOMAIN}_..."``).

    Returns:
        The domain-global base key of the sibling store holding the rejected copy.
    """
    return f"{base_key}{REJECTED_KEY_SUFFIX}"


def entry_storage_key(entry_id: str, base_key: str) -> str:
    """Namespace a domain-global storage key to a config entry.

    ``sun_sale_capacity`` → ``sun_sale_<entry_id>_capacity``. Idempotent only in
    the sense that it always inserts the entry id once after the domain prefix;
    callers must pass the *base* (global) key, never an already-namespaced one.

    Args:
        entry_id: Config entry id to scope the store to.
        base_key: The domain-global base key (``f"{DOMAIN}_..."``).

    Returns:
        The per-entry storage key.
    """
    return base_key.replace(f"{DOMAIN}_", f"{DOMAIN}_{entry_id}_", 1)


async def remove_stores(
    hass: HomeAssistant, entry_id: str, base_keys: Iterable[str],
) -> None:
    """Delete the entry's store file for every base key.

    Idempotent: a file that is already gone is a no-op. A failure is logged and
    never raised, so a stale file can never block setup or entry removal.

    Args:
        hass: Home Assistant instance.
        entry_id: Config entry whose per-entry store files are removed.
        base_keys: Domain-global base keys (``f"{DOMAIN}_..."``) to remove.
    """
    for base_key in base_keys:
        key = entry_storage_key(entry_id, base_key)
        try:
            await Store(hass, STORAGE_VERSION, key).async_remove()
        except Exception:
            _LOGGER.warning("Could not remove store %s", key, exc_info=True)


def decode_rows(rows: Any, decode: Callable[[Any], T], what: str) -> list[T]:
    """Decode a stored list row by row, dropping the rows that cannot be decoded.

    A container that is not a list (missing, null, a dict) is an empty list. The
    dropped rows are counted in one warning, so a systematic schema break is
    visible instead of silently losing history.

    Args:
        rows: The stored container, as read from the payload.
        decode: Builds one value from one stored row; raises ``KeyError``,
            ``ValueError``, ``TypeError`` or ``AttributeError`` for a bad row.
        what: Name of the rows, for the warning.

    Returns:
        The decoded rows, in stored order.
    """
    if not isinstance(rows, list):
        return []
    decoded: list[T] = []
    dropped = 0
    for row in rows:
        try:
            decoded.append(decode(row))
        except (KeyError, ValueError, TypeError, AttributeError):
            dropped += 1
    if dropped:
        _LOGGER.warning("Dropped %d malformed %s row(s) from stored data", dropped, what)
    return decoded


class PersistentStore(Generic[T]):
    """Typed wrapper around HA's Store with optional list append-and-trim semantics.

    Folds the raw HA Store, in-memory cache, and serialisation logic into one
    object so callers need only declare a single field per persisted value.

    Args:
        hass: Home Assistant instance.
        version: Storage version integer passed to HA's Store.
        key: Storage key string passed to HA's Store.
        serialize: Convert T to a JSON-serialisable dict.
        deserialize: Reconstruct T from the stored dict; may return None to
            signal that the stored data should be treated as missing.
        save_delay: Debounce window (seconds) applied to :meth:`save`. When
            positive (the default), writes go through HA's
            ``Store.async_delay_save`` so the per-tick fan-out and off-cycle
            bursts coalesce into one background write per store. Pass ``0`` to
            force an immediate, awaited write for any store that needs
            synchronous durability.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        version: int,
        key: str,
        serialize: Callable[[T], JSONDict],
        deserialize: Callable[[JSONDict], T | None],
        save_delay: float = STORE_SAVE_DELAY_SECONDS,
    ) -> None:
        """Initialise store with serialisation callbacks; does not perform I/O."""
        self._hass = hass
        self._version = version
        self._key = key
        self._store: Store = Store(hass, version, key)
        self._serialize = serialize
        self._deserialize = deserialize
        self._save_delay = save_delay
        self._value: T | None = None
        # True from a delayed save until its write runs or flush writes it:
        # the one state in which the cache holds something the disk does not.
        self._write_pending = False

    @property
    def value(self) -> T | None:
        """Return cached in-memory value (None until first load or save)."""
        return self._value

    async def load(self) -> T | None:
        """Load from disk, deserialise, cache, and return.

        A payload the codec rejects (written by another release in another
        shape) starts the store from nothing, like a first install, after one
        copy of the raw payload is written to the sibling ``<key>_rejected``
        store: the next save replaces the file, and the copy is what a downgrade
        can restore. A file the storage layer cannot read at all is a different
        case: the data may be fine, so the error propagates and nothing
        overwrites it.

        Returns:
            Deserialised value, or None if the store is empty or its payload
            was rejected.

        Raises:
            StoreReadError: When the storage layer cannot read the file.
        """
        try:
            raw = await self._store.async_load()
        except Exception as exc:
            raise StoreReadError(f"Store {self._key} cannot be read: {exc!r}") from exc
        if raw is None:
            return None
        try:
            self._value = self._deserialize(raw)
        except Exception:
            _LOGGER.warning(
                "Store %s holds a payload this release cannot decode; starting from "
                "its default and keeping the payload in %s%s",
                self._key, self._key, REJECTED_KEY_SUFFIX, exc_info=True,
            )
            self._value = None
            await self._keep_rejected(raw)
        return self._value

    async def _keep_rejected(self, raw: Any) -> None:
        """Write the raw payload to the ``_rejected`` sibling store; never raises."""
        key = f"{self._key}{REJECTED_KEY_SUFFIX}"
        try:
            await Store(self._hass, self._version, key).async_save(raw)
        except Exception:
            _LOGGER.warning("Could not keep the rejected payload of %s", self._key, exc_info=True)

    async def flush(self) -> None:
        """Write the cached value now if a delayed save is still pending.

        Called at unload so a save made within the debounce window is not lost on
        a reload, and cannot recreate a file that entry removal deletes next. A
        store with no pending save writes nothing: the disk already holds its
        value, and rewriting it on every unload and every failed setup retry
        would be pure flash wear. Never raises.
        """
        if self._value is None or not self._write_pending:
            return
        try:
            await self._store.async_save(self._serialize(self._value))
            self._write_pending = False
        except Exception:
            _LOGGER.warning("Could not flush store %s", self._key, exc_info=True)

    async def save(self, value: T) -> None:
        """Update the in-memory cache and persist the value.

        The cache is updated synchronously so callers (and the DAG, which reads
        :attr:`value`) always see the latest value immediately. The disk write
        is debounced via ``Store.async_delay_save`` when ``save_delay`` is
        positive — coalescing the many saves a single coordinator tick and its
        off-cycle refresh bursts trigger into one background write — or issued
        immediately when ``save_delay`` is ``0``. Serialisation is deferred to
        write time so a value superseded within the debounce window is never
        serialised.

        Args:
            value: Value to persist.
        """
        self._value = value
        if self._save_delay > 0:
            def _data_at_write_time() -> JSONDict:
                self._write_pending = False
                return self._serialize(value)

            self._write_pending = True
            self._store.async_delay_save(_data_at_write_time, self._save_delay)
        else:
            await self._store.async_save(self._serialize(value))
            self._write_pending = False

    async def append_and_trim(
        self,
        new_item: Any,
        cutoff: datetime,
        timestamp_fn: Callable[[Any], datetime],
    ) -> None:
        """Append an item, discard entries older than cutoff, then save.

        Only valid when T is list[Item].

        Args:
            new_item: Item to append to the list.
            cutoff: Entries with a timestamp strictly before this are removed.
            timestamp_fn: Extracts the datetime key from each list element.
        """
        items: list = list(self._value or [])  # type: ignore[arg-type]  # T is list[Item] here (see docstring)
        items = [x for x in items if timestamp_fn(x) >= cutoff]
        items.append(new_item)
        await self.save(items)  # type: ignore[arg-type]
