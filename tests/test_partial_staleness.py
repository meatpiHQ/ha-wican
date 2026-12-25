"""A device on partial pushes is not stale between them.

Partial pushes (``"partial": true``) can come slower than the staleness
threshold: a WiCAN on a metered uplink sends them every reduced interval
(``next_s`` in the push), a mesh relay about every two minutes. While the
latest push was partial the threshold is at least PARTIAL_STALE_FACTOR
times the expected interval; a push that is not partial brings the normal
threshold back at once.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from custom_components.wican.const import (
    PARTIAL_INTERVAL_MAX,
    PARTIAL_STALE_FACTOR,
    PUSH_NEXT_KEY,
)

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

    from tests.device_sim import MeatPiDeviceSimulator

SOC = "sensor.wican_sim_soc"
FUEL = "sensor.wican_sim_fuel"
CONFIG = {
    "SOC": {"unit": "%", "class": "battery"},
    "FUEL": {"unit": "%", "class": "none"},
}


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


def _full(device: MeatPiDeviceSimulator) -> dict[str, Any]:
    return {**device.status(), **device.pids({"SOC": 80, "FUEL": 13}, CONFIG)}


def _partial(device: MeatPiDeviceSimulator, **marker: Any) -> dict[str, Any]:
    return {**device.pids({"SOC": 79}, CONFIG), "partial": True, **marker}


async def _at(
    device: MeatPiDeviceSimulator,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    seconds: float,
) -> None:
    """Move the clock on and run the health-check."""
    freezer.tick(timedelta(seconds=seconds))
    await device.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_next_s_keeps_the_device_available_between_partial_pushes(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """next_s 300: available at 400 s (under 750 s), stale at 800 s."""
    await device.async_setup()
    await device.push_and_settle(_full(device))
    normal = device.coordinator.staleness_threshold()
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: 300}))
    assert device.coordinator.staleness_threshold() == max(normal, PARTIAL_STALE_FACTOR * 300)

    await _at(device, hass, freezer, 400)
    assert device.coordinator.last_update_success is True
    assert _state(hass, SOC) == "79"
    # a key the partial pushes leave out is retired against the same threshold
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: 300}))
    assert _state(hass, FUEL) == "13"

    await _at(device, hass, freezer, 800)
    assert device.coordinator.last_update_success is False
    assert _state(hass, SOC) == "unavailable"


async def test_without_next_s_the_gaps_seen_set_the_interval(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A mesh relay says nothing: the lower median of the last gaps seen counts."""
    await device.async_setup()
    await device.push_and_settle(_full(device))
    normal = device.coordinator.staleness_threshold()
    await device.push_and_settle(_partial(device))
    # one partial push: no gap seen yet, the normal threshold
    assert device.coordinator.staleness_threshold() == normal
    freezer.tick(timedelta(seconds=100))
    await device.push_and_settle(_partial(device))
    freezer.tick(timedelta(seconds=200))
    await device.push_and_settle(_partial(device))
    # gaps 100 and 200: the lower median is 100
    assert device.coordinator.staleness_threshold() == PARTIAL_STALE_FACTOR * 100

    await _at(device, hass, freezer, 200)
    assert device.coordinator.last_update_success is True
    await _at(device, hass, freezer, 100)
    assert device.coordinator.last_update_success is False

    # one real silence among the gaps does not stretch the threshold
    freezer.tick(timedelta(seconds=PARTIAL_INTERVAL_MAX * 3))
    await device.push_and_settle(_partial(device))
    assert device.coordinator.staleness_threshold() == PARTIAL_STALE_FACTOR * 200

    # gaps are taken up to PARTIAL_INTERVAL_MAX
    for _ in range(3):
        freezer.tick(timedelta(seconds=PARTIAL_INTERVAL_MAX * 2))
        await device.push_and_settle(_partial(device))
    assert device.coordinator.staleness_threshold() == (
        PARTIAL_STALE_FACTOR * PARTIAL_INTERVAL_MAX
    )


async def test_a_push_that_is_not_partial_brings_the_normal_threshold_back(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    normal = device.coordinator.staleness_threshold()
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: 3600}))
    assert device.coordinator.staleness_threshold() > normal

    await device.push_and_settle(_full(device))
    assert device.coordinator.staleness_threshold() == normal
    await _at(device, hass, freezer, normal + 1)
    assert device.coordinator.last_update_success is False
    # the gaps seen before are forgotten too
    await device.push_and_settle(_partial(device))
    assert device.coordinator.staleness_threshold() == normal


async def test_next_s_is_not_stored_as_data(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: 300}))
    assert PUSH_NEXT_KEY not in device.coordinator.data
    assert PUSH_NEXT_KEY not in device.coordinator.last_push_keys


@pytest.mark.parametrize("bad", [0, -5, "300", True, None, float("inf")])
async def test_a_bad_next_s_is_ignored(
    device: MeatPiDeviceSimulator, hass: HomeAssistant, bad: Any,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    normal = device.coordinator.staleness_threshold()
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: bad}))
    assert device.coordinator.staleness_threshold() == normal


async def test_a_large_next_s_is_capped(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_partial(device, **{PUSH_NEXT_KEY: 10**9}))
    assert device.coordinator.staleness_threshold() == (
        PARTIAL_STALE_FACTOR * PARTIAL_INTERVAL_MAX
    )
