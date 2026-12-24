"""A reading missing from a push is retired only when the push says so.

The firmware marks a complete snapshot (``"snapshot": true``): a value
missing from it has no current value. A reduced push (a slow or metered link,
a relay) marks itself (``"partial": true``): a key missing from it is retired
after the staleness threshold. Any other push (changed-values mode, older
firmware) omits unchanged values for hours and never retires anything.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
import pytest

from custom_components.wican.const import CONF_KEEP_LAST_VALUES, CONF_POST_INTERVAL

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory

    from tests.device_sim import MeatPiDeviceSimulator

FUEL = "sensor.wican_sim_fuel"
SOC = "sensor.wican_sim_soc"
UPTIME = "sensor.wican_sim_uptime"
BATTERY = "sensor.wican_sim_battery_voltage"
CONFIG = {
    "SOC": {"unit": "%", "class": "battery"},
    "FUEL": {"unit": "%", "class": "none"},
}
SNAPSHOT = {"snapshot": True}
PARTIAL = {"partial": True}
KEEP = {CONF_POST_INTERVAL: 15, CONF_KEEP_LAST_VALUES: True}


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


def _full(device: MeatPiDeviceSimulator, fuel: int = 13) -> dict[str, Any]:
    return {
        **device.status(batt_voltage="12.4V"),
        **device.pids({"SOC": 80, "FUEL": fuel}, CONFIG),
    }


def _soc_only(device: MeatPiDeviceSimulator, **marker: Any) -> dict[str, Any]:
    """A push with one PID and no status section."""
    return {**device.pids({"SOC": 79}, CONFIG), **marker}


def _past(device: MeatPiDeviceSimulator, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(timedelta(seconds=device.coordinator.staleness_threshold() + 1))


# -- unmarked pushes: never retire ---------------------------------------


async def test_unmarked_push_never_retires_on_absence(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Changed-values mode: an unchanged value is absent for hours (regression)."""
    await device.async_setup()
    await device.push_and_settle(_full(device))
    freezer.tick(timedelta(hours=3))

    await device.push_and_settle(_soc_only(device))

    assert _state(hass, FUEL) == "13"
    assert _state(hass, UPTIME) == "5025"
    assert _state(hass, SOC) == "79"


# -- snapshot pushes: retire at once -------------------------------------


async def test_snapshot_without_a_pid_retires_it_at_once(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))

    await device.push_and_settle(_soc_only(device, **SNAPSHOT))

    assert _state(hass, FUEL) == "unavailable"
    assert _state(hass, SOC) == "79"
    # Nothing but the key arriving brings it back: later unmarked pushes,
    # a health-check and the option do not re-show the old value.
    await device.push_and_settle(_soc_only(device))
    await device.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert device.entry is not None
    hass.config_entries.async_update_entry(
        device.entry, options={**device.entry.options, CONF_KEEP_LAST_VALUES: True},
    )
    await hass.async_block_till_done()
    assert _state(hass, FUEL) == "unavailable"


async def test_pid_arriving_again_restores_availability(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    await device.push_and_settle(_soc_only(device, **SNAPSHOT))
    assert _state(hass, FUEL) == "unavailable"

    await device.push_and_settle(device.pids({"FUEL": 95}, CONFIG))

    assert _state(hass, FUEL) == "95"


async def test_snapshot_without_the_autopid_section_keeps_pids(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    """Autopid off: the section is absent altogether, nothing is said."""
    await device.async_setup()
    await device.push_and_settle(_full(device))

    await device.push_and_settle({**device.status(batt_voltage="12.5V"), **SNAPSHOT})

    assert _state(hass, FUEL) == "13"
    assert _state(hass, SOC) == "80"
    assert _state(hass, BATTERY) == "12.5"


async def test_snapshot_status_without_a_key_retires_it(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))

    await device.push_and_settle(
        {"status": {"device_id": device.device_id, "batt_voltage": "12.7V"}, **SNAPSHOT},
    )

    assert _state(hass, BATTERY) == "12.7"
    assert _state(hass, UPTIME) == "unavailable"
    # The PIDs' section is absent from this snapshot: kept.
    assert _state(hass, FUEL) == "13"

    await device.push_and_settle(device.status(uptime="00:00:09"))
    assert _state(hass, UPTIME) == "9"


async def test_snapshot_without_the_status_section_keeps_status(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))

    await device.push_and_settle(_soc_only(device, **SNAPSHOT))

    assert _state(hass, UPTIME) == "5025"
    assert _state(hass, BATTERY) == "12.4"


# -- partial pushes: retire past the threshold ------------------------------


async def test_partial_gap_inside_the_threshold_keeps_the_value(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    freezer.tick(timedelta(seconds=device.coordinator.staleness_threshold() - 5))

    await device.push_and_settle(_soc_only(device, **PARTIAL))

    assert _state(hass, FUEL) == "13"
    assert _state(hass, UPTIME) == "5025"


async def test_partial_absence_past_the_threshold_retires_pid_and_status(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    _past(device, freezer)

    await device.push_and_settle(_soc_only(device, **PARTIAL))

    assert _state(hass, FUEL) == "unavailable"
    assert _state(hass, SOC) == "79"
    # The partial push has no status section at all: nothing is said about
    # the status keys yet.
    assert _state(hass, UPTIME) == "5025"

    await device.push_and_settle(
        {
            "status": {"device_id": device.device_id, "batt_voltage": "12.7V"},
            **PARTIAL,
        },
    )
    assert _state(hass, BATTERY) == "12.7"
    assert _state(hass, UPTIME) == "unavailable"

    await device.push_and_settle({**device.status(uptime="00:00:09"), **PARTIAL})
    assert _state(hass, UPTIME) == "9"


# -- keep_last_values keeps in every case --------------------------------


@pytest.mark.parametrize("marker", [SNAPSHOT, PARTIAL, {}])
async def test_keep_last_values_keeps_in_every_case(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory, marker: dict[str, Any],
) -> None:
    await device.async_setup(options=KEEP)
    await device.push_and_settle(_full(device))
    _past(device, freezer)

    await device.push_and_settle(
        {
            "status": {"device_id": device.device_id, "batt_voltage": "12.5V"},
            **device.pids({"SOC": 79}, CONFIG),
            **marker,
        },
    )

    assert _state(hass, FUEL) == "13"
    assert _state(hass, UPTIME) == "5025"
    # A marked push marks the kept value old; an unmarked one says nothing.
    for entity_id in (FUEL, UPTIME):
        attrs = hass.states.get(entity_id).attributes
        assert attrs.get("stale") is (True if marker else None)
        assert ("last_read" in attrs) is bool(marker)


async def test_old_value_marks_clear_when_a_reading_arrives(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup(options=KEEP)
    await device.push_and_settle(_full(device))
    first_read = device.coordinator.last_push

    await device.push_and_settle({**_soc_only(device), **SNAPSHOT})
    old = hass.states.get(FUEL)
    assert old.state == "13"
    assert old.attributes["stale"] is True
    assert old.attributes["last_read"] == first_read.isoformat()
    # Another snapshot without it changes nothing: no write per push.
    await device.push_and_settle({**_soc_only(device), **SNAPSHOT})
    assert hass.states.get(FUEL).last_updated == old.last_updated

    await device.push_and_settle(device.pids({"FUEL": 13}, CONFIG))
    fresh = hass.states.get(FUEL)
    assert fresh.state == "13"
    assert "stale" not in fresh.attributes
    assert "last_read" not in fresh.attributes


async def test_turning_keep_off_retires_an_old_value(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup(options=KEEP)
    await device.push_and_settle(_full(device))
    await device.push_and_settle({**_soc_only(device), **SNAPSHOT})
    assert hass.states.get(FUEL).attributes["stale"] is True

    device.coordinator._keep_last_values = False  # noqa: SLF001
    await device.push_and_settle({**_soc_only(device), **SNAPSHOT})
    assert _state(hass, FUEL) == "unavailable"


async def test_an_empty_value_is_never_marked_old(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup(options=KEEP)
    await device.push_and_settle(device.pids({"SOC": 80}, CONFIG))
    await device.push_and_settle(
        {**device.pids({"SOC": 79, "FUEL": None}, CONFIG), **SNAPSHOT},
    )
    await device.push_and_settle({**_soc_only(device), **SNAPSHOT})

    assert "stale" not in hass.states.get(FUEL).attributes


# -- the markers are not data --------------------------------------------


async def test_markers_are_not_stored_as_data(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup()
    await device.push_and_settle({**_full(device), **SNAPSHOT, **PARTIAL})

    coordinator = device.coordinator
    assert "snapshot" not in coordinator.data
    assert "partial" not in coordinator.data
    assert coordinator.last_push_mode == "snapshot"
    assert "snapshot" not in coordinator.last_push_keys
    await device.push_and_settle(_soc_only(device, **PARTIAL))
    assert coordinator.last_push_mode == "partial"
    await device.push_and_settle(_soc_only(device))
    assert coordinator.last_push_mode is None
    # A mode never lingers into the next push, and a non-boolean snapshot
    # or partial is no marker.
    await device.push_and_settle(_soc_only(device, snapshot="yes", partial="yes"))
    assert coordinator.last_push_mode is None


# -- explicit null: the value went away ----------------------------------


async def test_null_value_retires_in_an_unmarked_push(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    """Changed mode sends a vanished value as null: no current value."""
    await device.async_setup()
    await device.push_and_settle(_full(device))

    await device.push_and_settle(
        {
            **device.status(uptime=None),
            **device.pids({"FUEL": None}, CONFIG),
            "snapshot": False,
        },
    )

    assert _state(hass, FUEL) == "unavailable"
    assert _state(hass, UPTIME) == "unavailable"
    # Untouched keys stay, however long they have been absent.
    assert _state(hass, SOC) == "80"
    assert _state(hass, BATTERY) == "12.6"

    await device.push_and_settle(device.pids({"FUEL": 40}, CONFIG))
    assert _state(hass, FUEL) == "40"


async def test_null_value_is_kept_with_keep_last_values(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    await device.async_setup(options=KEEP)
    await device.push_and_settle(_full(device))

    await device.push_and_settle(
        {**device.status(uptime=None), **device.pids({"FUEL": None}, CONFIG)},
    )

    assert _state(hass, FUEL) == "13"
    assert _state(hass, UPTIME) == "5025"
    assert hass.states.get(FUEL).attributes["stale"] is True


async def test_snapshot_false_is_unmarked(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    await device.async_setup()
    await device.push_and_settle(_full(device))
    freezer.tick(timedelta(hours=3))

    await device.push_and_settle(_soc_only(device, snapshot=False))

    assert device.coordinator.last_push_mode is None
    assert _state(hass, FUEL) == "13"


async def test_snapshot_without_gps_keeps_the_location(
    device: MeatPiDeviceSimulator, hass: HomeAssistant,
) -> None:
    """A snapshot leaves gps out when there is no fix: not a retirement."""
    await device.async_setup()
    await device.push_and_settle({**_full(device), **device.gps(52.52, 13.405)})

    await device.push_and_settle({**_full(device), **SNAPSHOT})

    location = hass.states.get("device_tracker.wican_sim_location")
    assert location is not None
    assert location.state != "unavailable"
    assert location.attributes["latitude"] == 52.52
