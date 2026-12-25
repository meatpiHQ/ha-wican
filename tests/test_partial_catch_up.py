"""The catch-up fills in what partial pushes left out.

A partial push (``"partial": true``: a slow mesh relay, a short list sent
over a metered uplink) carries only some values. Home Assistant is never
silent through such a time, so it has no gap; the values the pushes left
out got their statistics from the device's log but no states. A partial
period (the first partial push to the first push that is not partial)
works like a gap for the keys that did not arrive in it. The keys that
did arrive were live: their logged states are left out, so live and
logged states never interleave.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.recorder import Recorder, history as recorder_history
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.wican.api import LogExportPage, MeatPiApiClient
from custom_components.wican.const import (
    DOMAIN,
    HISTORY_GAPS_MAX,
    HISTORY_OUTCOME_IMPORTED,
    HISTORY_PARTIAL_KEYS_MAX,
    HISTORY_STORAGE_VERSION,
    HISTORY_TRIGGER_PARTIAL,
    HISTORY_TRIGGER_PUSH,
)
from custom_components.wican.diagnostics import async_get_config_entry_diagnostics
from custom_components.wican.history import HistorySync, async_sync_history
from custom_components.wican.history_states import (
    StateFillResult,
    StateSeries,
    gaps_of,
    select_states,
)
from tests.test_history_e2e import (
    OFFLINE_DRIVE_ROWS,
    _online_device,
    mock_recorder_calls,  # noqa: F401
)

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.device_sim import MeatPiDeviceSimulator

T0 = datetime(2026, 11, 22, 10, 20, 0, tzinfo=UTC)
PARTIAL = {"partial": True}


@pytest.fixture
def mock_capability_probe() -> None:
    """Run the real API client (as the end-to-end tests do)."""
    return


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_db_url: str,
    enable_custom_integrations: None,
) -> None:
    """The recorder's database fixture before the first hass."""
    return


def _identity(device_id: Any) -> dict[str, Any]:
    return {"status": {"device_id": device_id}} if device_id else {"status": {}}


def _pids(device_id: Any, **values: float) -> dict[str, Any]:
    return {**_identity(device_id), "autopid_data": dict(values)}


async def _entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    names: tuple[str, ...] = ("SOC", "FUEL"),
) -> MockConfigEntry:
    """The integration with PID sensors of these names (all in %)."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, "config": {name: {"unit": "%"} for name in names}},
    )
    with patch(
        "custom_components.wican._async_register_webhook_on_device", return_value=True,
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    registry = er.async_get(hass)
    for name in names:
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mock_config_entry.entry_id}_pid_{name}",
            unit_of_measurement="%",
        )
    mock_config_entry.runtime_data.api = AsyncMock(spec=MeatPiApiClient)
    return mock_config_entry


def _entity(hass: HomeAssistant, entry: MockConfigEntry, name: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_pid_{name}",
    )
    assert entity_id is not None
    return entity_id


def _device_answers(entry: MockConfigEntry, rows: list[dict[str, Any]]) -> None:
    api = AsyncMock(spec=MeatPiApiClient)
    api.async_get_logger_status = AsyncMock(return_value=None)
    api.async_get_clock_journal = AsyncMock(return_value=[])
    api.async_export_log_rows = AsyncMock(
        side_effect=[LogExportPage(rows=list(rows), cursor="1793900000:9")],
    )
    entry.runtime_data.api = api


async def _states_of(hass: HomeAssistant, entity_id: str, start: float) -> list[Any]:
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        partial(
            recorder_history.state_changes_during_period,
            hass,
            dt_util.utc_from_timestamp(start),
            None,
            entity_id,
            include_start_time_state=False,
        ),
    )
    return found.get(entity_id, [])


def _between(found: list[Any], start: float, end: float) -> list[tuple[int, str]]:
    return [
        (round(state.last_updated.timestamp() - start), state.state)
        for state in found
        if start < state.last_updated.timestamp() < end
    ]


def _rows(name: str, points: list[tuple[float, float]]) -> list[dict[str, Any]]:
    return [
        {"ts": ts * 1000, "param": f"autopid.{name}", "value": value}
        for ts, value in points
    ]


# ---------------------------------------------------------------------------
# The coordinator: the period, its keys, its end
# ---------------------------------------------------------------------------


async def test_a_partial_period_that_ends_starts_the_catch_up(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The push before the first partial push to the first push that is not partial."""
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")

    # the period starts at the push before it: the last values of the
    # keys it leaves out are from then
    start = dt_util.utcnow().timestamp()
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=80, FUEL=13)) is False
    freezer.tick(timedelta(seconds=20))
    assert coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL}) is False
    freezer.tick(timedelta(seconds=20))
    # a key that arrives as null was written live too (unavailable)
    assert coordinator.handle_webhook_data(
        {**_pids(device_id, SOC=78, RPM=None), **PARTIAL},
    ) is False
    freezer.tick(timedelta(seconds=20))
    end = dt_util.utcnow().timestamp()
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77, FUEL=12)) is True
    assert coordinator.catch_up_trigger == HISTORY_TRIGGER_PARTIAL

    assert coordinator.take_data_gaps() == [(start, end, frozenset({"SOC", "RPM"}))]
    assert coordinator.take_data_gaps() == []
    # the next push that is not partial ends nothing
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=76)) is False


async def test_the_device_battery_counts_as_a_live_key(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Its log rows are named device.batt_voltage, and so is its live key."""
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")
    status = {"device_id": device_id} if device_id else {}

    coordinator.handle_webhook_data(
        {"status": {**status, "batt_voltage": "12.6V", "uptime": "5"}, **PARTIAL},
    )
    freezer.tick(timedelta(seconds=20))
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77)) is True
    [(_, _, keys)] = coordinator.take_data_gaps()
    assert keys == frozenset({"device.batt_voltage"})


async def test_a_short_wake_defers_the_catch_up_of_a_partial_period(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The push that ends it in a short wake waits for the next normal one."""
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")

    coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL})
    freezer.tick(timedelta(seconds=20))
    with patch("custom_components.wican.coordinator.says_short_wake", return_value=True):
        assert coordinator.handle_webhook_data(_identity(device_id)) is False
    freezer.tick(timedelta(seconds=20))
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77)) is True
    assert coordinator.catch_up_trigger == HISTORY_TRIGGER_PARTIAL


async def test_a_silence_that_ends_a_partial_period_is_named_a_silence(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Both end at one push: the silence is the trigger, both are handed over."""
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")

    coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL})
    start = dt_util.utcnow().timestamp()
    freezer.tick(timedelta(seconds=coordinator.staleness_threshold() + 600))
    end = dt_util.utcnow().timestamp()
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77)) is True
    assert coordinator.catch_up_trigger == HISTORY_TRIGGER_PUSH
    assert sorted(coordinator.take_data_gaps(), key=len) == [
        (start, end),
        (start, end, frozenset({"SOC"})),
    ]


async def test_a_catch_up_inside_a_period_takes_its_part_so_far(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The rows it reads are not read again: it fills the part up to its start.

    The keys seen so far stay left out of the rest of the period.
    """
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")

    coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL})
    start = dt_util.utcnow().timestamp()
    freezer.tick(timedelta(seconds=60))
    middle = dt_util.utcnow().timestamp()
    assert coordinator.take_data_gaps(middle) == [(start, middle, frozenset({"SOC"}))]
    freezer.tick(timedelta(seconds=20))
    coordinator.handle_webhook_data({**_pids(device_id, FUEL=12), **PARTIAL})
    freezer.tick(timedelta(seconds=20))
    end = dt_util.utcnow().timestamp()
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77)) is True
    assert coordinator.take_data_gaps() == [
        (middle, end, frozenset({"SOC", "FUEL"})),
    ]


async def test_the_keys_of_a_period_are_capped(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Past the cap the live keys are not known: the period fills nothing.

    The catch-up still runs (the statistics need it); the period is not
    handed over, so no logged state can land among live ones.
    """
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")
    many = {f"P{index}": index for index in range(HISTORY_PARTIAL_KEYS_MAX + 1)}

    coordinator.handle_webhook_data({**_pids(device_id, **many), **PARTIAL})
    freezer.tick(timedelta(seconds=20))
    assert coordinator.take_data_gaps() == []  # not even its part so far
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=77)) is True
    assert coordinator.take_data_gaps() == []

    # at the cap it is kept
    exactly = {f"P{index}": index for index in range(HISTORY_PARTIAL_KEYS_MAX)}
    coordinator.handle_webhook_data({**_pids(device_id, **exactly), **PARTIAL})
    freezer.tick(timedelta(seconds=20))
    coordinator.handle_webhook_data(_pids(device_id, SOC=77))
    [(_, _, keys)] = coordinator.take_data_gaps()
    assert len(keys) == HISTORY_PARTIAL_KEYS_MAX


async def test_the_periods_are_capped_with_the_gaps(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Many periods before a catch-up asks: the newest HISTORY_GAPS_MAX stay."""
    freezer.move_to(T0)
    entry = await _entry(hass, mock_config_entry)
    coordinator = entry.runtime_data.coordinator
    device_id = entry.data.get("device_id")
    for _ in range(HISTORY_GAPS_MAX + 3):
        coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL})
        freezer.tick(timedelta(seconds=20))
        coordinator.handle_webhook_data(_pids(device_id, SOC=77))
        freezer.tick(timedelta(seconds=20))
    gaps = coordinator.take_data_gaps()
    assert len(gaps) == HISTORY_GAPS_MAX
    assert gaps[-1][1] == dt_util.utcnow().timestamp() - 20


# ---------------------------------------------------------------------------
# What is written
# ---------------------------------------------------------------------------


def test_the_gaps_of_a_key() -> None:
    """A period leaves its live keys out; a silence leaves no key out."""
    gaps = [(100.0, 200.0), (50.0, 300.0, frozenset({"SOC"})), (400.0, 500.0, frozenset())]
    assert gaps_of("SOC", gaps) == [(100.0, 200.0), (400.0, 500.0)]
    # overlapping spans are one: no point is written twice
    assert gaps_of("FUEL", gaps) == [(50.0, 300.0), (400.0, 500.0)]
    # a series of no known key is filled by the silences only
    assert gaps_of(None, gaps) == [(100.0, 200.0)]
    # spans that only touch stay two, as two silences always were
    assert gaps_of("X", [(1.0, 2.0), (2.0, 3.0)]) == [(1.0, 2.0), (2.0, 3.0)]


def test_select_states_leaves_the_live_keys_out() -> None:
    period = (1000.0, 2000.0, frozenset({"SOC"}))
    series = [
        StateSeries("sensor.soc", [(1100.0, 80.0), (1500.0, 70.0)], float, 0, key="SOC"),
        StateSeries("sensor.fuel", [(1100.0, 13.0), (1500.0, 12.0)], float, 0, key="FUEL"),
    ]
    result = StateFillResult()
    chosen = select_states(series, [period], 0.0, result, 0)
    assert chosen == {"sensor.fuel": [(1100.0, "13"), (1500.0, "12")]}
    assert result.rows_in_gaps == 2


async def test_a_partial_period_fills_the_keys_it_left_out(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """FUEL was left out of the partial pushes: its logged states are written.

    SOC arrived in them: its logged states are not, the live ones stand.
    """
    entry = await _entry(hass, mock_config_entry)
    soc, fuel = _entity(hass, entry, "SOC"), _entity(hass, entry, "FUEL")
    now = dt_util.utcnow().timestamp()
    start, end = now - 3000, now - 20
    hass.states.async_set(soc, "90", {"unit_of_measurement": "%"})
    hass.states.async_set(fuel, "40", {"unit_of_measurement": "%"})
    await async_wait_recording_done(hass)
    entry.runtime_data.coordinator._data_gaps.append(  # noqa: SLF001
        (start, end, frozenset({"SOC"})),
    )
    _device_answers(
        entry,
        _rows("SOC", [(start + 60, 88), (start + 600, 80)])
        + _rows("FUEL", [(start + 60, 39), (start + 600, 35), (start + 2400, 30)]),
    )

    with patch("custom_components.wican.history.async_import_statistics"):
        result = await async_sync_history(hass, entry)

    assert result.states["errors"] == []
    assert result.states["partial_periods"] == 1
    assert result.states["states_written"] == 3
    assert _between(await _states_of(hass, fuel, start - 60), start, end) == [
        (60, "39"), (600, "35"), (2400, "30"),
    ]
    assert _between(await _states_of(hass, soc, start - 60), start, end) == []
    stored = await HistorySync(hass, entry)._async_load()  # noqa: SLF001
    assert "gaps" not in stored  # the log was read over it


async def test_a_silence_still_fills_every_key(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A silence fills every key, alone or inside a partial period.

    Inside a period the live key gets the states of the silence only; the
    others get the whole period, each state once.
    """
    entry = await _entry(hass, mock_config_entry)
    soc, fuel = _entity(hass, entry, "SOC"), _entity(hass, entry, "FUEL")
    now = dt_util.utcnow().timestamp()
    start, end = now - 3000, now - 20
    quiet, back = start + 1000, start + 2000
    hass.states.async_set(soc, "90", {"unit_of_measurement": "%"})
    hass.states.async_set(fuel, "40", {"unit_of_measurement": "%"})
    await async_wait_recording_done(hass)
    gaps = entry.runtime_data.coordinator._data_gaps  # noqa: SLF001
    gaps.append((quiet, back))
    gaps.append((start, end, frozenset({"SOC"})))
    points = [(start + 500, 1), (quiet + 500, 2), (back + 500, 3)]
    _device_answers(entry, _rows("SOC", points) + _rows("FUEL", points))

    with patch("custom_components.wican.history.async_import_statistics"):
        result = await async_sync_history(hass, entry)

    assert result.states["errors"] == []
    assert _between(await _states_of(hass, soc, start - 60), start, end) == [
        (1500, "2"),
    ]
    assert _between(await _states_of(hass, fuel, start - 60), start, end) == [
        (500, "1"), (1500, "2"), (2500, "3"),
    ]


async def test_an_ordinary_silence_fills_as_before(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """No partial push: both keys are filled, and the store keeps the old form."""
    entry = await _entry(hass, mock_config_entry)
    soc, fuel = _entity(hass, entry, "SOC"), _entity(hass, entry, "FUEL")
    now = dt_util.utcnow().timestamp()
    left, back = now - 3000, now - 20
    hass.states.async_set(soc, "90", {"unit_of_measurement": "%"})
    hass.states.async_set(fuel, "40", {"unit_of_measurement": "%"})
    await async_wait_recording_done(hass)
    entry.runtime_data.coordinator._data_gaps.append((left, back))  # noqa: SLF001
    points = [(left + 60, 5), (left + 600, 6)]
    _device_answers(entry, _rows("SOC", points) + _rows("FUEL", points))
    sync = HistorySync(hass, entry)
    await sync._async_note_gaps(entry.runtime_data, now)  # noqa: SLF001
    stored = await sync._async_load()  # noqa: SLF001
    assert stored["gaps"] == [[left, back]]

    with patch("custom_components.wican.history.async_import_statistics"):
        result = await async_sync_history(hass, entry)

    assert result.states["partial_periods"] == 0
    assert result.states["states_written"] == 4
    for entity_id in (soc, fuel):
        assert _between(await _states_of(hass, entity_id, left - 60), left, back) == [
            (60, "5"), (600, "6"),
        ]


# ---------------------------------------------------------------------------
# The stored form
# ---------------------------------------------------------------------------


async def test_stored_gaps_from_before_still_load(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """[start, end] loads as a silence; a period gains its keys as a third item."""
    entry = await _entry(hass, mock_config_entry)
    store: Store[dict[str, Any]] = Store(
        hass, HISTORY_STORAGE_VERSION, f"{DOMAIN}.history_{entry.entry_id}",
    )
    await store.async_save(
        {"watermark": 0.0, "cursor": None, "gaps": [[100.0, 200.0], [300, 400]]},
    )
    sync = HistorySync(hass, entry)
    data = await sync._async_load()  # noqa: SLF001
    assert sync._stored_gaps(data) == [(100.0, 200.0), (300.0, 400.0)]  # noqa: SLF001

    # a period is added beside them and written with its keys
    now = dt_util.utcnow().timestamp()
    entry.runtime_data.coordinator._data_gaps.append(  # noqa: SLF001
        (now - 100, now - 50, frozenset({"SOC", "FUEL"})),
    )
    with patch(
        "custom_components.wican.history.HISTORY_MAX_AGE_DAYS", 365 * 100,
    ):
        await sync._async_note_gaps(entry.runtime_data, now)  # noqa: SLF001
    stored = (await sync._async_load())["gaps"]  # noqa: SLF001
    assert stored == [
        [100.0, 200.0],
        [300.0, 400.0],
        [now - 100, now - 50, ["FUEL", "SOC"]],
    ]
    assert sync._stored_gaps({"gaps": stored})[-1] == (  # noqa: SLF001
        now - 100, now - 50, frozenset({"SOC", "FUEL"}),
    )


def test_stored_gaps_of_another_shape_are_left_out() -> None:
    """A malformed period, or one past the key cap, is dropped: never filled wide."""
    too_many = [f"P{index}" for index in range(HISTORY_PARTIAL_KEYS_MAX + 1)]
    gaps = HistorySync._stored_gaps(  # noqa: SLF001
        {
            "gaps": [
                [1, 2],
                [3, 4, ["SOC", 7]],  # a key that is not a name cannot be live
                [5, 6, "SOC"],
                [7, 8, too_many],
                [9, 10, [], "more"],
                [12, 11],
                "nonsense",
            ],
        },
    )
    assert gaps == [(1.0, 2.0), (3.0, 4.0, frozenset({"SOC"}))]


# ---------------------------------------------------------------------------
# The simulated device, end to end
# ---------------------------------------------------------------------------


async def test_the_end_of_a_partial_period_runs_a_catch_up_on_record(
    hass: HomeAssistant,
    hass_client: Any,
    aioclient_mock: Any,
    mock_recorder_calls: MagicMock,  # noqa: F811
) -> None:
    """The car home from a drive on LTE: the pull runs, named in the diagnostics."""
    sim: MeatPiDeviceSimulator = await _online_device(hass, hass_client, aioclient_mock)
    sim.seed_log_rows(OFFLINE_DRIVE_ROWS, via="export")
    await sim.push_and_settle({**sim.status(), **sim.pids({"SOC": 70}), **PARTIAL})
    await sim.push_and_settle({**sim.status(), **sim.pids({"SOC": 69}), **PARTIAL})
    sim.entry.runtime_data.last_history_sync = 0.0  # bypass the rate limit
    before = sim.api.count("GET", "/api/logger/export")

    await sim.push_and_settle({**sim.status(), **sim.pids({"SOC": 65, "RPM": 800})})

    assert sim.api.count("GET", "/api/logger/export") > before
    diagnostics = await async_get_config_entry_diagnostics(hass, sim.entry)
    runs = diagnostics["history_sync"]["runs"]
    assert runs[-1]["trigger"] == HISTORY_TRIGGER_PARTIAL
    assert runs[-1]["outcome"] == HISTORY_OUTCOME_IMPORTED
