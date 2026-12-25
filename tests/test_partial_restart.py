"""A partial period is kept across a restart of Home Assistant.

The period running (since when, the keys that arrived live) is stored, so
a push that is not partial after a restart still ends it from its real
start, and the catch-up fills the keys it left out from then. A stored
period of another shape, from the future or older than the log is read
back is dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.wican.const import (
    HISTORY_MAX_AGE_DAYS,
    HISTORY_TRIGGER_PARTIAL,
    PARTIAL_SAVE_DELAY,
    PARTIAL_STORAGE_VERSION,
)
from custom_components.wican.coordinator import partial_store_key

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

T0 = datetime(2026, 11, 22, 10, 20, 0, tzinfo=UTC)
PARTIAL = {"partial": True}


def _pids(device_id: Any, **values: float) -> dict[str, Any]:
    status = {"device_id": device_id} if device_id else {}
    return {"status": status, "autopid_data": dict(values)}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with patch(
        "custom_components.wican._async_register_webhook_on_device", return_value=True,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _flush(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let the delayed write of the stored period happen."""
    freezer.tick(timedelta(seconds=PARTIAL_SAVE_DELAY + 1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def _stored(hass_storage: dict[str, Any], entry: MockConfigEntry) -> Any:
    return hass_storage[partial_store_key(entry.entry_id)]["data"]


def _put(hass_storage: dict[str, Any], entry: MockConfigEntry, data: Any) -> None:
    hass_storage[partial_store_key(entry.entry_id)] = {
        "version": PARTIAL_STORAGE_VERSION,
        "minor_version": 1,
        "key": partial_store_key(entry.entry_id),
        "data": data,
    }


def _periods(gaps: list[Any]) -> list[Any]:
    return [gap for gap in gaps if len(gap) == 3]


async def test_a_period_running_is_stored_and_its_end_clears_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """Its start (the push before it) and its live keys; none once it ended."""
    freezer.move_to(T0)
    mock_config_entry.add_to_hass(hass)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    device_id = mock_config_entry.data.get("device_id")

    coordinator.handle_webhook_data(_pids(device_id, SOC=80, FUEL=13))
    freezer.tick(timedelta(seconds=20))
    coordinator.handle_webhook_data({**_pids(device_id, SOC=79), **PARTIAL})
    await _flush(hass, freezer)
    assert _stored(hass_storage, mock_config_entry) == {
        "since": T0.timestamp(),
        "keys": ["SOC"],
        "too_many": False,
    }

    coordinator.handle_webhook_data(_pids(device_id, SOC=77, FUEL=12))
    await _flush(hass, freezer)
    assert _stored(hass_storage, mock_config_entry)["since"] is None


async def test_a_restart_in_a_period_still_fills_it_from_its_start(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """The first push that is not partial after the restart ends the stored period."""
    since = T0.timestamp()
    _put(
        hass_storage,
        mock_config_entry,
        {"since": since, "keys": ["SOC", "device.battery_voltage"], "too_many": False},
    )
    freezer.move_to(T0 + timedelta(minutes=30))
    mock_config_entry.add_to_hass(hass)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    device_id = mock_config_entry.data.get("device_id")

    coordinator.handle_webhook_data({**_pids(device_id, SOC=70, RPM=900), **PARTIAL})
    freezer.tick(timedelta(seconds=60))
    end = dt_util.utcnow().timestamp()
    assert coordinator.handle_webhook_data(_pids(device_id, SOC=69, FUEL=12)) is True
    assert coordinator.catch_up_trigger == HISTORY_TRIGGER_PARTIAL
    assert _periods(coordinator.take_data_gaps()) == [
        (since, end, frozenset({"SOC", "RPM", "device.battery_voltage"})),
    ]


async def test_a_stored_period_too_many_keys_stays_unfilled(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """Which keys were live is not known: its end starts a catch-up, fills nothing."""
    _put(
        hass_storage,
        mock_config_entry,
        {"since": T0.timestamp(), "keys": [], "too_many": True},
    )
    freezer.move_to(T0 + timedelta(minutes=30))
    mock_config_entry.add_to_hass(hass)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    device_id = mock_config_entry.data.get("device_id")

    assert coordinator.handle_webhook_data(_pids(device_id, SOC=69)) is True
    assert _periods(coordinator.take_data_gaps()) == []


@pytest.mark.parametrize(
    "stored",
    [
        {"since": "yesterday", "keys": ["SOC"]},
        {"since": True, "keys": ["SOC"]},
        {"since": T0.timestamp(), "keys": "SOC"},
        {"since": (T0 + timedelta(hours=2)).timestamp(), "keys": ["SOC"]},
        {
            "since": (T0 - timedelta(days=HISTORY_MAX_AGE_DAYS + 1)).timestamp(),
            "keys": ["SOC"],
        },
        ["not", "a", "period"],
    ],
)
async def test_a_stored_period_that_makes_no_sense_is_dropped(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    stored: Any,
) -> None:
    """Another shape, from the future, older than the log is read back: no period."""
    _put(hass_storage, mock_config_entry, stored)
    freezer.move_to(T0 + timedelta(minutes=30))
    mock_config_entry.add_to_hass(hass)
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    device_id = mock_config_entry.data.get("device_id")

    assert coordinator.handle_webhook_data(_pids(device_id, SOC=69)) is False
    assert _periods(coordinator.take_data_gaps()) == []


async def test_removing_the_entry_deletes_the_stored_period(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Nothing of a removed device is left behind."""
    _put(hass_storage, mock_config_entry, {"since": None, "keys": [], "too_many": False})
    mock_config_entry.add_to_hass(hass)
    await _setup(hass, mock_config_entry)
    with patch("custom_components.wican._async_release_device"):
        await hass.config_entries.async_remove(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert partial_store_key(mock_config_entry.entry_id) not in hass_storage
