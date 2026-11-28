"""Tests for inbound/observer/engine.py — pure Python, no HA required."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.sun_sale.contract.models import SlotKwh
from custom_components.sun_sale.inbound.observer.engine import (
    BAKE_IN_FACTOR_MAX,
    BAKE_IN_FACTOR_MIN,
    BAKE_STATUS_OK,
    BAKE_STATUS_SKIPPED_NO_SOURCE,
    BAKE_STATUS_SKIPPED_OUT_OF_RANGE,
    BAKE_STATUS_SKIPPED_ZERO_SUM,
    HeldMean,
    ObservedSeriesEngine,
    Side,
    held_mean_over_window,
)
from tests.conftest import BASE_DT

NOW = BASE_DT  # 2024-01-15 00:00 UTC


# ---------------------------------------------------------------------------
# Minimal stand-in dataclasses for samples + price slots used in engine tests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PowerSample:
    """One synthetic power sample with a single magnitude attribute.

    Attributes:
        timestamp: UTC timestamp of the sample.
        kw: Signed power in kW. Generation tests use positive only; grid tests
            use signed values (positive = import, negative = export).
    """
    timestamp: datetime
    kw: float


@dataclass(frozen=True)
class _Slot:
    """Minimal price-grid slot for engine input."""
    start: datetime
    end: datetime


def _hourly_slots(start: datetime, hours: int) -> list[_Slot]:
    """Return ``hours`` consecutive 1-hour slots starting at ``start``."""
    return [
        _Slot(start + timedelta(hours=h), start + timedelta(hours=h + 1))
        for h in range(hours)
    ]


def _gen_side() -> Side:
    """Single-track side returning sample kW as-is (generation convention)."""
    return Side(id="generation", extract=lambda s: max(0.0, s.kw))


def _grid_sides() -> list[Side]:
    """Two-track sides each reading their own non-negative sample stream."""
    return [
        Side(id="grid_import", extract=lambda s: max(0.0, s.kw)),
        Side(id="grid_export", extract=lambda s: max(0.0, s.kw)),
    ]


# ---------------------------------------------------------------------------
# build_slots_for_window
# ---------------------------------------------------------------------------


def test_build_window_empty_samples_zero_slots() -> None:
    """No samples → every slot in window emits 0.0 kWh for every side."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = _hourly_slots(NOW, 3)
    out = engine.build_slots_for_window(
        samples_by_side={"generation": []},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=3),
    )
    assert list(out.keys()) == ["generation"]
    assert [s.kwh for s in out["generation"]] == [0.0, 0.0, 0.0]


def test_build_window_single_sample_in_slot() -> None:
    """One sample at 2 kW for 1h → 2.0 kWh for that slot."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = _hourly_slots(NOW, 2)
    sample = _PowerSample(timestamp=NOW + timedelta(minutes=30), kw=2.0)
    out = engine.build_slots_for_window(
        samples_by_side={"generation": [sample]},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=2),
    )
    assert out["generation"][0].kwh == 2.0
    assert out["generation"][1].kwh == 0.0


def test_build_window_evenly_spaced_samples_average_to_their_mean_kw() -> None:
    """Samples 1, 2, 3 kW each held 10 min, then 10 min to slot end -> 2 kW x 1 h."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = _hourly_slots(NOW, 1)
    samples = [
        _PowerSample(NOW + timedelta(minutes=0), kw=1.0),
        _PowerSample(NOW + timedelta(minutes=20), kw=2.0),
        _PowerSample(NOW + timedelta(minutes=40), kw=3.0),
    ]
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=1),
    )
    assert out["generation"][0].kwh == 2.0


def test_build_window_clamps_slot_end_to_window_end() -> None:
    """A slot whose end exceeds window_end uses the clamped duration for kWh."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = [_Slot(NOW, NOW + timedelta(hours=1))]
    # Two samples in the first 30 min, window ends at 30 min — duration 0.5h.
    samples = [
        _PowerSample(NOW + timedelta(minutes=5), kw=4.0),
        _PowerSample(NOW + timedelta(minutes=15), kw=4.0),
    ]
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(minutes=30),
    )
    # 4 kW mean × 0.5 h = 2.0 kWh
    assert out["generation"][0].kwh == 2.0


# --- Time weighting: each sample holds until the next one -------------------

QUARTER = timedelta(minutes=15)


def _one_slot_engine() -> ObservedSeriesEngine:
    """Engine with the single generation side, UTC."""
    return ObservedSeriesEngine([_gen_side()], local_tz=UTC)


def _quarter_kwh(engine: ObservedSeriesEngine, samples: list[_PowerSample]) -> float:
    """Return the energy of the first quarter-hour slot at NOW for ``samples``."""
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=[_Slot(NOW, NOW + QUARTER)],
        window_start=NOW,
        window_end=NOW + timedelta(hours=1),
    )
    return out["generation"][0].kwh


def test_build_window_value_held_long_outweighs_a_burst_of_changes() -> None:
    """10 kW held 14 min, then ten 0.1 kW changes in the last minute -> time-weighted 2.335 kWh."""
    engine = _one_slot_engine()
    samples = [_PowerSample(NOW, kw=10.0)] + [
        _PowerSample(NOW + timedelta(minutes=14, seconds=6 * k), kw=0.1) for k in range(10)
    ]
    # (10 kW x 14 min + 0.1 kW x 1 min) / 15 min x 0.25 h
    assert _quarter_kwh(engine, samples) == pytest.approx(2.335, abs=1e-4)


def test_build_window_sample_before_slot_start_is_carried_in() -> None:
    """The value in force at slot start counts until the slot's first sample."""
    engine = _one_slot_engine()
    samples = [
        _PowerSample(NOW - timedelta(minutes=7), kw=4.0),
        _PowerSample(NOW + timedelta(minutes=5), kw=8.0),
    ]
    # 4 kW for 5 min, 8 kW for 10 min -> (20 + 80) / 15 = 6.667 kW x 0.25 h
    assert _quarter_kwh(engine, samples) == pytest.approx(100 / 15 * 0.25, abs=1e-5)


def test_build_window_sample_older_than_a_slot_is_not_carried_in() -> None:
    """A value last reported more than a slot before the slot start is not known to still hold."""
    engine = _one_slot_engine()
    samples = [
        _PowerSample(NOW - timedelta(minutes=16), kw=9.0),
        _PowerSample(NOW + timedelta(minutes=5), kw=2.0),
    ]
    # Only the 2 kW sample counts: it holds 10 min of the 10 covered -> 2 kW x 0.25 h
    assert _quarter_kwh(engine, samples) == pytest.approx(0.5, abs=1e-5)


def test_build_window_without_carry_in_averages_over_the_sampled_span() -> None:
    """With nothing before the slot, only the time from the first sample on is weighed."""
    engine = _one_slot_engine()
    samples = [
        _PowerSample(NOW + timedelta(minutes=5), kw=2.0),
        _PowerSample(NOW + timedelta(minutes=13), kw=6.0),
    ]
    # 2 kW for 8 min, 6 kW for 2 min -> 2.8 kW over the 10 min covered x 0.25 h
    assert _quarter_kwh(engine, samples) == pytest.approx(0.7, abs=1e-5)


def test_build_window_slot_without_samples_is_zero_even_with_an_earlier_sample() -> None:
    """A carried-in value alone does not make energy: no sample inside the slot -> 0.0."""
    engine = _one_slot_engine()
    samples = [_PowerSample(NOW - timedelta(minutes=30), kw=9.0)]
    assert _quarter_kwh(engine, samples) == 0.0


def test_build_window_last_sample_holds_to_the_clamped_window_end() -> None:
    """In the in-progress slot the newest sample holds up to window_end, not to the slot end."""
    engine = _one_slot_engine()
    samples = [
        _PowerSample(NOW + timedelta(minutes=5), kw=4.0),
        _PowerSample(NOW + timedelta(minutes=10), kw=2.0),
    ]
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=[_Slot(NOW, NOW + timedelta(hours=1))],
        window_start=NOW,
        window_end=NOW + timedelta(minutes=30),
    )
    # 4 kW for 5 min, 2 kW for 20 min -> (20 + 40) / 25 = 2.4 kW x 0.5 h
    assert out["generation"][0].kwh == pytest.approx(1.2, abs=1e-5)


def test_build_window_unsorted_samples_give_the_same_energy_as_sorted() -> None:
    """The result does not depend on the order the samples arrive in."""
    engine = _one_slot_engine()
    samples = [
        _PowerSample(NOW - timedelta(minutes=7), kw=4.0),
        _PowerSample(NOW + timedelta(minutes=5), kw=8.0),
        _PowerSample(NOW + timedelta(minutes=12), kw=1.0),
    ]
    assert _quarter_kwh(engine, list(reversed(samples))) == _quarter_kwh(engine, samples)


def test_build_window_per_tick_samples_stay_close_to_the_plain_mean() -> None:
    """Near-uniform 5-minute samples (the coarse per-tick path) barely change under weighting."""
    engine = _one_slot_engine()
    # A day of 5-minute samples on a smooth solar-like bell, 0..6 kW.
    samples = [
        _PowerSample(NOW + timedelta(minutes=5 * i), kw=6.0 * math.sin(math.pi * i / 288) ** 2)
        for i in range(288)
    ]
    slots = [_Slot(NOW + QUARTER * i, NOW + QUARTER * (i + 1)) for i in range(96)]
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(days=1),
    )["generation"]
    plain_means_kwh = [
        sum(s.kw for s in samples[3 * i:3 * i + 3]) / 3 * 0.25 for i in range(96)
    ]
    assert sum(s.kwh for s in out) == pytest.approx(sum(plain_means_kwh), rel=0.01)
    for weighted, plain in zip(out, plain_means_kwh, strict=True):
        assert weighted.kwh == pytest.approx(plain, abs=0.06)


def test_build_window_drops_slots_outside_window() -> None:
    """Slots whose start lies outside the window are not emitted."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = _hourly_slots(NOW - timedelta(hours=2), 6)  # spans -2h … +4h
    out = engine.build_slots_for_window(
        samples_by_side={"generation": []},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=3),
    )
    # Only slots starting at NOW, NOW+1h, NOW+2h fall in [NOW, NOW+3h).
    assert len(out["generation"]) == 3


def test_build_window_grid_two_sides_independent_streams() -> None:
    """Each side averages its OWN sample stream — no sign-split needed."""
    engine = ObservedSeriesEngine(_grid_sides(), local_tz=UTC)
    slots = _hourly_slots(NOW, 1)
    # Import side has two readings of 2 kW; export side has two readings of
    # 3 kW. Each side averages over ITS samples (no cross-contamination).
    import_samples = [
        _PowerSample(NOW + timedelta(minutes=10), kw=2.0),
        _PowerSample(NOW + timedelta(minutes=20), kw=2.0),
    ]
    export_samples = [
        _PowerSample(NOW + timedelta(minutes=40), kw=3.0),
        _PowerSample(NOW + timedelta(minutes=50), kw=3.0),
    ]
    out = engine.build_slots_for_window(
        samples_by_side={
            "grid_import": import_samples,
            "grid_export": export_samples,
        },
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=1),
    )
    # Import side mean = 2.0 kW × 1 h = 2.0 kWh.
    assert out["grid_import"][0].kwh == 2.0
    # Export side mean = 3.0 kW × 1 h = 3.0 kWh.
    assert out["grid_export"][0].kwh == 3.0


def test_build_window_side_with_empty_stream_emits_zero() -> None:
    """A side whose stream is empty (or missing) gets all-zero slots."""
    engine = ObservedSeriesEngine(_grid_sides(), local_tz=UTC)
    slots = _hourly_slots(NOW, 1)
    out = engine.build_slots_for_window(
        samples_by_side={
            "grid_import": [_PowerSample(NOW + timedelta(minutes=30), kw=2.0)],
            # export omitted entirely
        },
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=1),
    )
    assert out["grid_import"][0].kwh == 2.0
    assert out["grid_export"][0].kwh == 0.0


def test_build_window_negative_extract_clamped_to_zero() -> None:
    """An extractor returning a negative value contributes 0 to the mean.

    A side's extractor is contracted to return ≥ 0; using ``max(0, ...)`` is the
    standard idiom. Negative inputs round-trip via the extractor as 0.
    """
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    slots = _hourly_slots(NOW, 1)
    samples = [
        _PowerSample(NOW, kw=-5.0),  # negative → 0, held 30 min
        _PowerSample(NOW + timedelta(minutes=30), kw=4.0),  # held 30 min
    ]
    out = engine.build_slots_for_window(
        samples_by_side={"generation": samples},
        price_slots=slots,
        window_start=NOW,
        window_end=NOW + timedelta(hours=1),
    )
    # (0 kW x 30 min + 4 kW x 30 min) / 60 min = 2 kW → 2.0 kWh
    assert out["generation"][0].kwh == 2.0


# ---------------------------------------------------------------------------
# apply_proportional_bake_in
# ---------------------------------------------------------------------------


def _slot(idx: int, kwh: float) -> SlotKwh:
    """Helper: construct a SlotKwh at hour ``idx`` of NOW with the given kWh."""
    return SlotKwh(
        start=NOW + timedelta(hours=idx),
        end=NOW + timedelta(hours=idx + 1),
        kwh=kwh,
    )


def test_bake_in_ok_proportional_scales_all_slots() -> None:
    """Counter = 10, slot_sum = 8 → factor = 1.25 applied to every slot."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 2.0), _slot(1, 4.0), _slot(2, 2.0)]}
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": 10.0},
    )
    slots, status, factor = out["generation"]
    assert status == BAKE_STATUS_OK
    assert factor == 1.25
    assert [s.kwh for s in slots] == [2.5, 5.0, 2.5]


def test_bake_in_ok_preserves_zero_slots() -> None:
    """Zero stays zero — proportional, not additive."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 0.0), _slot(1, 5.0), _slot(2, 0.0)]}
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": 6.0},
    )
    slots, status, _ = out["generation"]
    assert status == BAKE_STATUS_OK
    assert slots[0].kwh == 0.0
    assert slots[2].kwh == 0.0
    assert slots[1].kwh == 6.0


def test_bake_in_skipped_no_source() -> None:
    """None counter total → status is no_source, slots unchanged."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 2.0), _slot(1, 3.0)]}
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": None},
    )
    slots, status, factor = out["generation"]
    assert status == BAKE_STATUS_SKIPPED_NO_SOURCE
    assert factor is None
    assert [s.kwh for s in slots] == [2.0, 3.0]


def test_bake_in_skipped_zero_sum() -> None:
    """slot_sum == 0 cannot be scaled up; status reports zero_sum."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 0.0), _slot(1, 0.0)]}
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": 5.0},
    )
    slots, status, factor = out["generation"]
    assert status == BAKE_STATUS_SKIPPED_ZERO_SUM
    assert factor is None
    assert [s.kwh for s in slots] == [0.0, 0.0]


def test_bake_in_skipped_factor_too_high() -> None:
    """Factor > BAKE_IN_FACTOR_MAX → skipped with factor surfaced for logging."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 1.0)]}
    # counter = 10, slot_sum = 1 → factor = 10 (way above MAX)
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": 10.0},
    )
    slots, status, factor = out["generation"]
    assert status == BAKE_STATUS_SKIPPED_OUT_OF_RANGE
    assert factor == 10.0
    assert slots[0].kwh == 1.0


def test_bake_in_skipped_factor_too_low() -> None:
    """Factor < BAKE_IN_FACTOR_MIN → skipped with factor surfaced."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    raw = {"generation": [_slot(0, 10.0)]}
    # counter = 1, slot_sum = 10 → factor = 0.1 (below MIN)
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"generation": 1.0},
    )
    slots, status, factor = out["generation"]
    assert status == BAKE_STATUS_SKIPPED_OUT_OF_RANGE
    assert factor == 0.1
    assert slots[0].kwh == 10.0


def test_bake_in_factor_exactly_at_boundaries_accepted() -> None:
    """factor == MIN and factor == MAX are inside the inclusive guard."""
    engine = ObservedSeriesEngine([_gen_side()], local_tz=UTC)
    # factor = MAX
    raw_max = {"generation": [_slot(0, 1.0)]}
    out_max = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw_max,
        counter_totals_per_side={"generation": BAKE_IN_FACTOR_MAX},
    )
    assert out_max["generation"][1] == BAKE_STATUS_OK

    # factor = MIN
    raw_min = {"generation": [_slot(0, 1.0)]}
    out_min = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw_min,
        counter_totals_per_side={"generation": BAKE_IN_FACTOR_MIN},
    )
    assert out_min["generation"][1] == BAKE_STATUS_OK


def test_bake_in_multi_side_independent_statuses() -> None:
    """Each side's bake-in is independent: one can ok while the other skips."""
    engine = ObservedSeriesEngine(_grid_sides(), local_tz=UTC)
    raw = {
        "grid_import": [_slot(0, 2.0), _slot(1, 2.0)],
        "grid_export": [_slot(0, 0.0), _slot(1, 0.0)],   # zero_sum
    }
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={
            "grid_import": 5.0,      # factor = 1.25 → ok
            "grid_export": 3.0,      # zero_sum
        },
    )
    imp_slots, imp_status, imp_factor = out["grid_import"]
    exp_slots, exp_status, exp_factor = out["grid_export"]
    assert imp_status == BAKE_STATUS_OK
    assert imp_factor == 1.25
    assert [s.kwh for s in imp_slots] == [2.5, 2.5]
    assert exp_status == BAKE_STATUS_SKIPPED_ZERO_SUM
    assert exp_factor is None


def test_bake_in_missing_side_in_counter_dict_treated_as_no_source() -> None:
    """A registered side with no entry in counter_totals_per_side → no_source."""
    engine = ObservedSeriesEngine(_grid_sides(), local_tz=UTC)
    raw = {
        "grid_import": [_slot(0, 2.0)],
        "grid_export": [_slot(0, 1.0)],
    }
    out = engine.apply_proportional_bake_in(
        raw_slots_per_side=raw,
        counter_totals_per_side={"grid_import": 3.0},  # export omitted
    )
    assert out["grid_import"][1] == BAKE_STATUS_OK
    assert out["grid_export"][1] == BAKE_STATUS_SKIPPED_NO_SOURCE


# ---------------------------------------------------------------------------
# held_mean_over_window — samples that carry no value
# ---------------------------------------------------------------------------


def _held_hour(samples: list[_PowerSample], *, valueless_kw: float | None = None) -> HeldMean | None:
    """Return the held mean of the hour starting at NOW; ``valueless_kw`` marks no-value samples."""
    ordered = sorted(samples, key=lambda s: s.timestamp)
    return held_mean_over_window(
        ordered, [s.timestamp for s in ordered],
        lambda s: None if s.kw == valueless_kw else s.kw,
        window_start=NOW, window_end=NOW + timedelta(hours=1),
        carry_limit=timedelta(hours=1),
    )


def test_held_mean_valueless_sample_span_is_uncovered_not_held_over() -> None:
    """2 kW from :00, a no-value sample at :30: the mean is 2 kW over 30 min, not 60."""
    held = _held_hour(
        [_PowerSample(NOW, kw=2.0), _PowerSample(NOW + timedelta(minutes=30), kw=-1.0)],
        valueless_kw=-1.0,
    )

    assert held == pytest.approx(HeldMean(2.0, 1800.0))


def test_held_mean_valueless_sample_in_the_middle_is_skipped_over() -> None:
    """2 kW for 20 min, nothing for 20 min, 4 kW for 20 min: mean 3 kW over 40 min."""
    held = _held_hour(
        [
            _PowerSample(NOW, kw=2.0),
            _PowerSample(NOW + timedelta(minutes=20), kw=-1.0),
            _PowerSample(NOW + timedelta(minutes=40), kw=4.0),
        ],
        valueless_kw=-1.0,
    )

    assert held == pytest.approx(HeldMean(3.0, 2400.0))


def test_held_mean_valueless_carried_in_sample_leaves_the_head_uncovered() -> None:
    """A no-value sample carried into the window covers nothing before the first real one."""
    held = _held_hour(
        [_PowerSample(NOW - timedelta(minutes=10), kw=-1.0), _PowerSample(NOW + timedelta(minutes=30), kw=5.0)],
        valueless_kw=-1.0,
    )

    assert held == pytest.approx(HeldMean(5.0, 1800.0))


def test_held_mean_window_of_only_valueless_samples_has_no_mean() -> None:
    """No covered span at all is None, like a window without samples."""
    held = _held_hour([_PowerSample(NOW, kw=-1.0)], valueless_kw=-1.0)

    assert held is None
