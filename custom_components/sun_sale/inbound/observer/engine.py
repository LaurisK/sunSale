"""Shared engine for observed solar / grid series.

A `Side` is one non-negative kWh track with its own per-sample power extractor.
Generation registers a single side; grid registers two (import + export). The
engine handles slot iteration, per-side power averaging, and the once-per-day
proportional bake-in. Translators (HA-edge readers) and concrete output
dataclass packing stay per-module — this engine is HA-agnostic and stateless
w.r.t. samples.

Bake-in math: each slot scaled by ``counter_total / slot_sum``. Mathematically
equivalent to ``slot × (1 + error_pct)`` so zero-valued slots stay zero and
the per-slot shape is preserved. Skipped when the factor lands outside
``[BAKE_IN_FACTOR_MIN, BAKE_IN_FACTOR_MAX]`` (sensor-fault guard), when no
source counter total is available, or when the slot sum is zero.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import tzinfo as TzInfo
from typing import Any, NamedTuple

from ...contract.models import SlotKwh

# Bake-in factor guard. A correction factor outside this range indicates a
# sensor fault (counter ≫ slot_sum or counter ≪ slot_sum); bake-in is skipped
# and the raw slots are returned unchanged with the skip reason surfaced.
BAKE_IN_FACTOR_MIN = 0.5
BAKE_IN_FACTOR_MAX = 2.0


# Bake-in per-side status discriminator returned alongside baked slots.
BAKE_STATUS_OK = "ok"
BAKE_STATUS_SKIPPED_NO_SOURCE = "skipped_no_source"
BAKE_STATUS_SKIPPED_ZERO_SUM = "skipped_zero_sum"
BAKE_STATUS_SKIPPED_OUT_OF_RANGE = "skipped_out_of_range"


@dataclass(frozen=True)
class Side:
    """One non-negative kWh track in the observed-series engine.

    Attributes:
        id: Unique side identifier (e.g. "generation", "grid_import",
            "grid_export"). Used as the key in engine output dicts and as
            the `side_id` on persisted records.
        extract: Function converting one sample to a non-negative *power*
            value. The engine multiplies the per-slot mean of this value
            by the slot duration in hours to obtain kWh — so the function
            must return power in **kW**.
    """
    id: str
    extract: Callable[[Any], float]


def day_start_utc(t: datetime, local_tz: TzInfo) -> datetime:
    """Return local midnight for t's local day, expressed as a UTC-aware datetime.

    Args:
        t: Any tz-aware datetime.
        local_tz: Timezone defining "local midnight".

    Returns:
        UTC-aware datetime of local midnight on t's local date.
    """
    local_midnight = t.astimezone(local_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(UTC)


def _timestamp_of(sample: Any) -> datetime:
    """Return a sample's timestamp (the sort and bisect key)."""
    return sample.timestamp  # type: ignore[no-any-return]


class HeldMean(NamedTuple):
    """Time-weighted mean power of one window, and how much of the window it covers."""

    mean_kw: float
    covered_s: float


def _held_mean_kw(
    in_slot: Sequence[Any],
    extract: Callable[[Any], float | None],
    *,
    carried_in: Any | None,
    slot_start: datetime,
    slot_end: datetime,
) -> HeldMean | None:
    """Return the time-weighted mean power of one slot, each sample held to the next.

    Args:
        in_slot: The slot's samples, time-sorted and non-empty.
        extract: Sample → power in kW, or None for a sample that carries no
            value: the span it would hold is uncovered, not held over from the
            sample before it.
        carried_in: The newest sample before the slot, or None. It holds from
            ``slot_start`` to the first sample in the slot.
        slot_start: Slot start (UTC).
        slot_end: Slot end, clamped by the caller to the window end (UTC).

    Returns:
        Mean power in kW over the covered span and the covered seconds: the
        whole slot with a carried-in sample, otherwise from the first sample in
        the slot on, less the spans of samples with no value. None when no span
        is covered.
    """
    points = [(slot_start, extract(carried_in))] if carried_in is not None else []
    points.extend((sample.timestamp, extract(sample)) for sample in in_slot)
    ends = [t for t, _ in points[1:]]
    ends.append(slot_end)
    weighted_kw_s = 0.0
    covered_s = 0.0
    for (start, kw), end in zip(points, ends, strict=True):
        if kw is None:
            continue
        span_s = (end - start).total_seconds()
        weighted_kw_s += kw * span_s
        covered_s += span_s
    if covered_s <= 0.0:
        return None
    return HeldMean(weighted_kw_s / covered_s, covered_s)


def held_mean_over_window(
    ordered: Sequence[Any],
    stamps: Sequence[datetime],
    extract: Callable[[Any], float | None],
    *,
    window_start: datetime,
    window_end: datetime,
    carry_limit: timedelta,
) -> HeldMean | None:
    """Return the time-weighted mean power of one window of a sample stream.

    Each sample holds its value until the next one; the newest sample before the
    window is carried in when it is no older than ``carry_limit`` at the window
    start. A window with no sample inside it has no mean (a carried-in sample
    alone is not evidence of energy).

    Args:
        ordered: All the stream's samples, sorted by timestamp.
        stamps: ``ordered``'s timestamps, in the same order (the bisect key).
        extract: Sample → power in kW, or None for a sample that carries no
            value; the span it would hold counts as uncovered.
        window_start: Inclusive window start (UTC).
        window_end: Exclusive window end (UTC). It is not clamped to where the
            data stops: the last sample in the window holds to this end.
        carry_limit: Oldest a sample may be at ``window_start`` and still hold into
            the window.

    Returns:
        The mean power over the covered span and the covered seconds, or None
        when no sample lies inside the window or none of the covered span has
        a value.
    """
    first = bisect_left(stamps, window_start)
    stop = bisect_left(stamps, window_end)
    if first == stop:
        return None
    carried_in = ordered[first - 1] if first > 0 else None
    if carried_in is not None and carried_in.timestamp < window_start - carry_limit:
        carried_in = None
    return _held_mean_kw(
        ordered[first:stop], extract,
        carried_in=carried_in, slot_start=window_start, slot_end=window_end,
    )


class ObservedSeriesEngine:
    """Builds per-side per-slot kWh and applies the once-per-day bake-in.

    Stateless: callers pass sample histories and price slots on each call.
    Multi-side support lets a single engine handle both the 1-side
    (generation) and 2-side (grid: import + export) cases without
    duplication.
    """

    def __init__(self, sides: Sequence[Side], local_tz: TzInfo) -> None:
        """Initialise with the registered side specs + local timezone.

        Args:
            sides: One Side per kWh track. Generation = 1; grid = 2 (import
                and export). Order is preserved in iteration but each side
                is keyed independently in output dicts.
            local_tz: Local timezone. Currently retained for future use
                (window-by-local-date convenience helpers); the public API
                below already takes explicit UTC windows.
        """
        self._sides = tuple(sides)
        self._local_tz = local_tz

    @property
    def sides(self) -> tuple[Side, ...]:
        """Return the registered side specs in registration order."""
        return self._sides

    @property
    def local_tz(self) -> TzInfo:
        """Return the local timezone supplied at construction time."""
        return self._local_tz

    def build_slots_for_window(
        self,
        samples_by_side: Mapping[str, Sequence[Any]],
        price_slots: Sequence[Any],
        window_start: datetime,
        window_end: datetime,
    ) -> dict[str, list[SlotKwh]]:
        """Time-weighted average of the extracted power within each slot.

        Each side averages **its own** sample stream, and each sample holds its
        value until the next sample (the recorder only stores rows on change, so
        a value held steady must count for as long as it was held, not once).
        For a slot in ``[window_start, window_end)``:

          * the slot is clamped to ``window_end`` if it extends past it,
          * the samples with ``slot.start <= s.timestamp < clamped_end`` are
            located by bisection on the time-sorted stream,
          * the sample just before the slot start is carried in when it is no
            older than one slot at the slot start: it holds from the slot start
            to the first sample in the slot. Without one (none, or too old to
            still be trusted, e.g. across a restart) the average covers the
            time from the first sample in the slot on,
          * the last sample in the slot holds to the clamped slot end,
          * the side's ``extract`` is applied to every sample; the
            time-weighted mean over the covered span is multiplied by the slot
            duration in hours to give kWh, clamped to ≥ 0 and rounded to 6
            decimal places.

        A slot with no sample inside it is emitted with ``kwh = 0`` for that
        side (a carried-in sample alone is not evidence of energy), so each
        side's list has the same length and slot positions.

        Args:
            samples_by_side: Mapping ``side_id → samples sequence``. Each
                sample must expose ``timestamp``; the order of the sequence
                does not matter. A side with no entry (or an empty sequence)
                yields all-zero slots.
            price_slots: Price-grid slots; each must expose ``start`` and
                ``end`` (UTC datetimes).
            window_start: Inclusive UTC window start.
            window_end: Exclusive UTC window end; slots are clamped here.

        Returns:
            Mapping ``side_id → list[SlotKwh]``. Order matches the iteration
            order of ``price_slots``.
        """
        result: dict[str, list[SlotKwh]] = {s.id: [] for s in self._sides}
        ordered_by_side = {
            side.id: sorted(samples_by_side.get(side.id, ()), key=_timestamp_of)
            for side in self._sides
        }
        stamps_by_side = {
            side_id: [_timestamp_of(s) for s in ordered]
            for side_id, ordered in ordered_by_side.items()
        }
        for ps in price_slots:
            if ps.start < window_start or ps.start >= window_end:
                continue
            end_t = ps.end if ps.end < window_end else window_end
            if end_t <= ps.start:
                continue
            duration_h = (end_t - ps.start).total_seconds() / 3600.0
            for side in self._sides:
                held = held_mean_over_window(
                    ordered_by_side[side.id], stamps_by_side[side.id], side.extract,
                    window_start=ps.start, window_end=end_t, carry_limit=ps.end - ps.start,
                )
                if held is None:
                    result[side.id].append(SlotKwh(ps.start, ps.end, 0.0))
                    continue
                kwh = max(0.0, round(held.mean_kw * duration_h, 6))
                result[side.id].append(SlotKwh(ps.start, ps.end, kwh))
        return result

    def apply_proportional_bake_in(
        self,
        raw_slots_per_side: dict[str, list[SlotKwh]],
        counter_totals_per_side: dict[str, float | None],
    ) -> dict[str, tuple[list[SlotKwh], str, float | None]]:
        """Scale per-side slots so each side's sum matches the counter total.

        Per side, the proportional factor is ``counter_total / slot_sum`` and
        every slot value is multiplied by it. Zero slots stay zero (shape is
        preserved; dawn/dusk slots never gain fabricated energy).

        A side is skipped (slots returned unchanged) when:

          * ``counter_total`` is ``None`` (no source available),
          * ``slot_sum`` is ≤ 0 (cannot scale up from zero),
          * the resulting factor lies outside
            ``[BAKE_IN_FACTOR_MIN, BAKE_IN_FACTOR_MAX]`` (sensor fault guard).

        Args:
            raw_slots_per_side: Per-side raw averaged slots — typically the
                output of ``build_slots_for_window`` over yesterday's window.
            counter_totals_per_side: Per-side authoritative daily total.
                ``None`` indicates the resolver could not produce a value for
                that side; bake-in is skipped for that side only.

        Returns:
            Mapping ``side_id → (baked_slots, status, factor)`` where status is
            one of ``BAKE_STATUS_*``. When ``status != BAKE_STATUS_OK``,
            ``baked_slots`` is the input list and ``factor`` is ``None`` (or
            the out-of-range factor for ``BAKE_STATUS_SKIPPED_OUT_OF_RANGE``
            so callers can log it).
        """
        out: dict[str, tuple[list[SlotKwh], str, float | None]] = {}
        for side in self._sides:
            raw = raw_slots_per_side.get(side.id, [])
            total = counter_totals_per_side.get(side.id)
            if total is None:
                out[side.id] = (raw, BAKE_STATUS_SKIPPED_NO_SOURCE, None)
                continue
            slot_sum = sum(s.kwh for s in raw)
            if slot_sum <= 0:
                out[side.id] = (raw, BAKE_STATUS_SKIPPED_ZERO_SUM, None)
                continue
            factor = total / slot_sum
            if not BAKE_IN_FACTOR_MIN <= factor <= BAKE_IN_FACTOR_MAX:
                out[side.id] = (raw, BAKE_STATUS_SKIPPED_OUT_OF_RANGE, factor)
                continue
            baked = [
                SlotKwh(s.start, s.end, round(s.kwh * factor, 6)) for s in raw
            ]
            out[side.id] = (baked, BAKE_STATUS_OK, factor)
        return out
