"""Tests for the base-load integration check (``tools/checks/consumption.py``).

The payload is built from the integration's own profile builder and its own
debug-view serialiser for the daily buckets, so a clean run also proves the check
and the builder agree on what the profile is (the per-hour mean); the next test
then moves one hour and asserts the check notices.
"""
from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.sun_sale.contract.models import (
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
)
from custom_components.sun_sale.orchestration.debug_view import _serialize_consumption_daily_buckets
from custom_components.sun_sale.pipeline.base_load import build_base_load_profile
from tools.checks import check_base_load
from tools.checks.snapshot import Snapshot

_TZ = ZoneInfo("Europe/Vilnius")
_NOW = datetime(2026, 5, 16, 12, tzinfo=UTC)
_DAYS = 10


def _payload() -> dict:
    """Return a debug payload: ten days of hourly drain and house load varying by day, and the profile built from it."""
    records = tuple(
        ConsumptionDayRecord(
            local_date=date(2026, 5, 6) + timedelta(days=d),
            hour_kwh=tuple(0.2 + 0.05 * h + (3.0 if d == 4 and h == 18 else 0.0) for h in range(24)),
            hour_load_kwh=tuple(0.1 + 0.03 * h + (2.0 if d == 4 and h == 18 else 0.0) for h in range(24)),
            hour_completeness=tuple(1.0 for _ in range(24)),
            finalised_at=_NOW,
        )
        for d in range(_DAYS)
    )
    buckets = ConsumptionDailyBuckets(records=records)
    profile = build_base_load_profile(buckets, _TZ, now=_NOW)
    return {
        "pipeline": {
            "base_load_profile": {
                "fallback_kw": round(profile.fallback_kw, 4),
                "overall_p10_kw": round(profile.overall_p10_kw, 4),
                "overall_median_kw": round(profile.overall_median_kw, 4),
                "confidence": profile.confidence,
                "sample_count": profile.sample_count,
                "distinct_days": profile.distinct_days,
                "computed_at": profile.computed_at.isoformat(),
                "slots": [
                    {
                        "hour": s.hour,
                        "baseload_kw": round(s.baseload_kw, 4),
                        "house_load_kw": round(s.house_load_kw, 4),
                        "sample_count": s.sample_count,
                        "is_fallback": s.is_fallback,
                    }
                    for s in profile.slots
                ],
            },
        },
        "inputs": {"consumption_daily_buckets": _serialize_consumption_daily_buckets(buckets)},
    }


def _check(payload: dict):
    """Run the check on a payload."""
    return check_base_load(Snapshot(entry_id="e", debug=payload))


def test_profile_built_by_the_builder_passes_the_check():
    result = _check(_payload())

    assert result.overall_ok, result.mismatches


def test_an_hour_off_by_more_than_the_tolerance_fails_the_check():
    payload = copy.deepcopy(_payload())
    payload["pipeline"]["base_load_profile"]["slots"][18]["baseload_kw"] += 0.01

    result = _check(payload)

    assert not result.overall_ok
    assert any("h18" in m for m in result.mismatches), result.mismatches



def test_a_house_load_hour_off_by_more_than_the_tolerance_fails_the_check():
    payload = copy.deepcopy(_payload())
    payload["pipeline"]["base_load_profile"]["slots"][7]["house_load_kw"] += 0.01

    result = _check(payload)

    assert not result.overall_ok
    assert any("load" in m and "h7" in m for m in result.mismatches), result.mismatches


def test_a_profile_hour_without_a_house_load_fails_the_check():
    payload = copy.deepcopy(_payload())
    payload["pipeline"]["base_load_profile"]["slots"][7]["house_load_kw"] = None

    result = _check(payload)

    assert not result.overall_ok
    assert any("h7" in m for m in result.mismatches), result.mismatches
