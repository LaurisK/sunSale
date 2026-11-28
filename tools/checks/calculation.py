"""Calculation (solar attribution) deep check and its TUI widgets."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Collapsible, DataTable, Static

from .snapshot import Snapshot


@dataclass
class CalculationCheckResult:
    """Result of the calculation deep-check: per-slot solar attribution vs pricing and forecast."""

    skipped: bool = False
    skip_reason: str = ""
    module_slot_count: int = 0
    computed_at: str = ""
    slot_rows: list[dict] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    overall_ok: bool = True


# The debug view rounds the solar energy to four decimals.
_SOLAR_TOLERANCE_KWH = 1e-3


def check_calculation(snap: Snapshot) -> CalculationCheckResult:
    """Verify the calculation stage against the pricing and forecast stages it consumes.

    The stage emits exactly one decision per plannable price slot (priced or
    forecast-filled; a bare placeholder gets none), and each decision carries
    the forecast's expected solar energy for that slot. So: the slot starts must
    equal the plannable price slot starts, the declared slot count must equal
    the list length, and each slot's ``expected_solar_kwh`` must equal the
    forecast slot at the same start.

    Args:
        snap: Coordinator snapshot containing pipeline.calculation, pipeline.pricing
            and, when present, pipeline.forecast.

    Returns:
        CalculationCheckResult with per-slot rows and overall pass/fail.
    """
    result = CalculationCheckResult()

    calc = snap.pipeline.get("calculation")
    if not calc:
        result.skipped = True
        result.skip_reason = "pipeline.calculation is null"
        return result

    pricing = snap.pipeline.get("pricing")
    if not pricing:
        result.skipped = True
        result.skip_reason = "pipeline.pricing is null (needed for the plannable slot set)"
        return result

    calc_slots = calc.get("slots") or []
    result.module_slot_count = calc.get("slot_count", 0)
    result.computed_at = calc.get("computed_at", "")
    if result.module_slot_count != len(calc_slots):
        result.mismatches.append("slot_count_mismatch")

    plannable_starts = {
        s["start"] for s in (pricing.get("slots") or [])
        if s.get("priced", True) or s.get("forecast", False)
    }
    forecast_kwh_by_start: dict[str, float] | None = None
    forecast = snap.pipeline.get("forecast")
    if forecast:
        forecast_kwh_by_start = {
            s["start"]: s.get("expected_kwh", 0.0) for s in (forecast.get("slots") or [])
        }

    calc_starts = {s.get("start", "") for s in calc_slots}
    for missing in sorted(plannable_starts - calc_starts):
        result.mismatches.append(f"no decision for plannable slot {missing}")
    for extra in sorted(calc_starts - plannable_starts):
        result.mismatches.append(f"decision for a slot with no market price {extra}")

    for s in calc_slots:
        start = s.get("start", "")
        solar_kwh = s.get("expected_solar_kwh", 0.0)
        expected_kwh = (
            forecast_kwh_by_start.get(start, 0.0) if forecast_kwh_by_start is not None else None
        )
        ok = start in plannable_starts and (
            expected_kwh is None or abs(solar_kwh - expected_kwh) <= _SOLAR_TOLERANCE_KWH
        )
        if start in plannable_starts and not ok:
            result.mismatches.append(f"solar mismatch at {start}")
        result.slot_rows.append({
            "start": start,
            "solar_kwh": solar_kwh,
            "forecast_kwh": expected_kwh,
            "ok": ok,
        })

    result.overall_ok = not result.mismatches
    return result


class CalculationSlotsTable(Static):
    """DataTable: Time | Solar (kWh) | Forecast (kWh) | ✓/✗."""

    DEFAULT_CSS = """
    CalculationSlotsTable { height: auto; }
    CalculationSlotsTable DataTable { height: 22; }
    """

    def __init__(self, cc: CalculationCheckResult) -> None:
        """Initialise with the calculation check result.

        Args:
            cc: Result of check_calculation() containing per-slot solar attribution.
        """
        super().__init__()
        self._cc = cc

    def compose(self) -> ComposeResult:
        """Yield the DataTable placeholder; rows are added in on_mount."""
        yield DataTable(show_cursor=False, zebra_stripes=True)

    def on_mount(self) -> None:
        """Populate the DataTable with one row per calculation slot, date-separated."""
        table = self.query_one(DataTable)
        table.add_columns("Time", "Solar (kWh)", "Forecast (kWh)", "")
        dim = "dim"
        prev_date = None

        for row in self._cc.slot_rows:
            try:
                dt = datetime.fromisoformat(row["start"]).astimezone(UTC)
                time_str = dt.strftime("%H:%M")
                cur_date = dt.date()
            except (ValueError, AttributeError):
                time_str = row["start"]
                cur_date = None

            if cur_date is not None and cur_date != prev_date:
                if prev_date is not None:
                    table.add_row(*[Text("─", style=dim)] * 4)
                table.add_row(Text(str(cur_date), style="bold"), *[""] * 3)
                prev_date = cur_date

            ok = row["ok"]
            solar = row["solar_kwh"]
            forecast_kwh = row["forecast_kwh"]
            forecast_str = f"{forecast_kwh:.4f}" if forecast_kwh is not None else "—"

            table.add_row(
                Text(time_str, style="cyan"),
                Text(f"{solar:.4f}", style="" if ok else "red" if solar else dim),
                Text(forecast_str, style=dim),
                Text("✓" if ok else "✗", style="green" if ok else "red"),
            )


class CalculationCheckWidget(Static):
    """Collapsible calculation deep-check: per-slot solar attribution."""

    DEFAULT_CSS = "CalculationCheckWidget { height: auto; }"

    def __init__(self, cc: CalculationCheckResult) -> None:
        """Initialise with the pre-computed calculation check result.

        Args:
            cc: Result of check_calculation() for one coordinator.
        """
        super().__init__()
        self._cc = cc

    def compose(self) -> ComposeResult:
        """Render the Slots sub-Collapsible and list any mismatch."""
        cc = self._cc

        if cc.skipped:
            yield Static(f"  ⚠  calculation_check   SKIP   {cc.skip_reason}")
            return

        color = "green" if cc.overall_ok else "red"
        mark = "✓" if cc.overall_ok else "✗"
        status = "PASS" if cc.overall_ok else "FAIL"
        title = (
            f"[{color}]{mark}[/{color}]  calculation_check   [{color}]{status}[/{color}]"
            f"   {cc.module_slot_count} slots"
        )

        with Collapsible(title=title, collapsed=True):
            if cc.mismatches:
                yield Static("  Mismatches:\n" + "\n".join(f"    {m}" for m in cc.mismatches[:20]))
            with Collapsible(title="Slots", collapsed=False):
                yield CalculationSlotsTable(cc)
