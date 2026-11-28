"""A cycle in flight at unload, and a tick that lands on a running cycle.

Unload must wait for the cycle that is running and stop any later one from
acting: a dispatch after shutdown would restart the inverter's keep-alive
against a plan the reloaded entry no longer holds.
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

from custom_components.sun_sale.contract.models import InverterModeReading
from custom_components.sun_sale.orchestration import coordinator as coordinator_module
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator


async def _let_tasks_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class _Cycle:
    """A coordinator whose cycle blocks in its engine step, and what crossed its seams."""

    def __init__(self, monkeypatch) -> None:
        entry = MagicMock()
        entry.data = {}
        self.coord = SunSaleCoordinator(MagicMock(), entry)
        self.events: list[str] = []
        self.release = asyncio.Event()
        self.translator_runs = 0
        self.engine_runs = 0

        async def translators(*_args, **_kwargs):
            self.translator_runs += 1
            return {InverterModeReading: MagicMock()}

        async def engine_run(*_args, **_kwargs):
            self.engine_runs += 1
            await self.release.wait()
            return {}

        async def tick(**kwargs):
            self.events.append("dispatch")
            return kwargs["history"]

        monkeypatch.setattr(coordinator_module, "run_translators", translators)
        coord = self.coord
        coord._sun_sale_config = MagicMock()
        coord._capacity_estimator = MagicMock()
        coord._price_feed_watchdog = MagicMock(async_tick=AsyncMock())
        coord._cycle_steps = ()
        coord._engine = MagicMock(run=engine_run)
        module = MagicMock()
        module.tick = tick
        module.shutdown = lambda: self.events.append("module shutdown")
        coord._control_module = module
        coord._mode_history_store = MagicMock(value=None)
        coord._mirror_control_module_state = lambda: None
        coord._watch_soc_floor = lambda *_args: None
        coord._persist_secondary_outputs = AsyncMock()
        coord._build_sensor_dict = lambda _primary, _secondary: {}


async def test_unload_during_a_cycle_leaves_no_dispatch_after_shutdown(monkeypatch):
    """A cycle that resumes after unload must not move the inverter."""
    cycle = _Cycle(monkeypatch)
    running = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()

    closing = asyncio.create_task(cycle.coord.async_shutdown())
    await _let_tasks_run()
    cycle.release.set()
    await asyncio.gather(running, closing)

    assert "dispatch" not in cycle.events


async def test_unload_waits_for_the_running_cycle_before_shutting_the_control_module(monkeypatch):
    """The control module is shut down once nothing can issue a write through it."""
    cycle = _Cycle(monkeypatch)
    running = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()

    closing = asyncio.create_task(cycle.coord.async_shutdown())
    await _let_tasks_run()

    assert cycle.events == [], "shutdown went ahead while a cycle was still running"
    cycle.release.set()
    await asyncio.gather(running, closing)
    assert cycle.events == ["module shutdown"]


async def test_a_refresh_requested_after_unload_does_not_run_a_cycle(monkeypatch):
    """A manual refresh queued behind the unload finds the entry closed."""
    cycle = _Cycle(monkeypatch)
    cycle.release.set()
    await cycle.coord.async_shutdown()

    await cycle.coord._async_update_data()

    assert cycle.translator_runs == 0


async def test_a_refresh_waiting_on_the_lock_at_unload_does_not_run_a_cycle(monkeypatch):
    """The refresh that queued behind the running cycle is dropped when it gets the lock."""
    cycle = _Cycle(monkeypatch)
    running = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()
    queued = asyncio.create_task(cycle.coord._async_update_data())
    closing = asyncio.create_task(cycle.coord.async_shutdown())
    await _let_tasks_run()

    cycle.release.set()
    await asyncio.gather(running, queued, closing)

    assert cycle.translator_runs == 1
    assert "dispatch" not in cycle.events


async def test_unload_gives_up_waiting_for_a_stuck_cycle_and_still_shuts_down(monkeypatch, caplog):
    """A cycle that never ends must not hold the unload; the wait is logged."""
    monkeypatch.setattr(coordinator_module, "_SHUTDOWN_CYCLE_WAIT_SECONDS", 0.01)
    cycle = _Cycle(monkeypatch)
    stuck = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()

    with caplog.at_level(logging.WARNING):
        await cycle.coord.async_shutdown()

    assert cycle.events == ["module shutdown"]
    assert any("still running" in record.getMessage() for record in caplog.records)
    cycle.release.set()
    await asyncio.gather(stuck, return_exceptions=True)
    assert "dispatch" not in cycle.events


async def test_a_tick_that_finds_a_cycle_running_runs_one_more_cycle_when_it_ends(monkeypatch):
    """The slot that starts while a manual refresh runs is dispatched at once, not 5 min late."""
    cycle = _Cycle(monkeypatch)
    manual = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()

    await cycle.coord._on_aligned_tick(MagicMock())
    cycle.release.set()
    await manual

    assert cycle.engine_runs == 2


async def test_ticks_that_land_on_one_running_cycle_queue_a_single_rerun(monkeypatch):
    """Skipped ticks never stack: however many land on one cycle, one rerun follows."""
    cycle = _Cycle(monkeypatch)
    manual = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()

    for _ in range(3):
        await cycle.coord._on_aligned_tick(MagicMock())
    cycle.release.set()
    await manual

    assert cycle.engine_runs == 2


async def test_a_cycle_with_no_tick_during_it_is_not_repeated(monkeypatch):
    """Without a skipped tick nothing reruns."""
    cycle = _Cycle(monkeypatch)
    cycle.release.set()

    await cycle.coord._async_update_data()

    assert cycle.engine_runs == 1


async def test_a_tick_skipped_during_unload_does_not_rerun_after_it(monkeypatch):
    """The rerun is not owed to a closed entry."""
    cycle = _Cycle(monkeypatch)
    running = asyncio.create_task(cycle.coord._async_update_data())
    await _let_tasks_run()
    await cycle.coord._on_aligned_tick(MagicMock())
    closing = asyncio.create_task(cycle.coord.async_shutdown())
    await _let_tasks_run()

    cycle.release.set()
    await asyncio.gather(running, closing)

    assert cycle.engine_runs == 1
