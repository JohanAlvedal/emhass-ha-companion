"""SEM Huawei actions through the unmodified Companion profile engine."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed_exact

from custom_components.emhass_companion.profiles import BUILTIN_ROOT
from custom_components.emhass_companion.profiles.engine import async_execute_steps, render_action
from custom_components.emhass_companion.profiles.schema import (
    Profile,
    ProfileError,
    validate_document,
)

SCRIPT_ID = "emhass_huawei_sem_control"
GRID = "number.grid_charge"
DISCHARGE = "number.discharge"
MODE = "select.mode"
SELF = "maximise_self_consumption"
TOU = "time_of_use_luna2000"
EXPORT = "fully_fed_to_grid"
MODES = {"options": [SELF, TOU, EXPORT]}
NUMBER_ATTRS = {"min": 0, "max": 5000, "unit_of_measurement": "W"}


@pytest.fixture
def sem_profile():
    path = BUILTIN_ROOT / "inverter" / "huawei_sem_native.yaml"
    document = validate_document(load_yaml(str(path)))
    return Profile(
        key="inverter/huawei_sem_native",
        path=str(path),
        kind="inverter",
        name=document["name"],
        document=document,
    )


@pytest.fixture
def sem_options(hass):
    for entity in (GRID, DISCHARGE):
        hass.states.async_set(entity, "5000", NUMBER_ATTRS)
    hass.states.async_set(MODE, SELF, MODES)
    return {
        "battery_device": "battery",
        "charge_power_number": GRID,
        "discharge_limit_number": DISCHARGE,
        "work_mode_select": MODE,
        "max_discharge_kw": 3,
        "inverter_device": "inverter",
    }


@pytest.fixture
async def hardware(hass: HomeAssistant, sem_options):
    """Load the actual HA script and record its Huawei/number/select calls."""
    path = Path(__file__).parents[2] / "docs" / "huawei_sem_control_script.yaml"
    config = load_yaml(str(path))
    assert await async_setup_component(hass, "script", {"script": {SCRIPT_ID: config}})
    await hass.async_block_till_done()
    assert hass.services.has_service("script", SCRIPT_ID)
    calls = []

    async def record(call: ServiceCall):
        data = dict(call.data)
        if isinstance(data.get("entity_id"), list):
            assert len(data["entity_id"]) == 1
            data["entity_id"] = data["entity_id"][0]
        calls.append((call.domain, call.service, data))
        if call.domain == "number":
            hass.states.async_set(data["entity_id"], str(data["value"]), NUMBER_ATTRS)
        elif call.domain == "select":
            hass.states.async_set(data["entity_id"], data["option"], MODES)

    for domain, service in (
        ("number", "set_value"),
        ("select", "select_option"),
        ("huawei_solar", "set_tou_periods"),
    ):
        hass.services.async_register(domain, service, record)
    return calls


def steps(hass, sem_profile, sem_options, action, **kwargs):
    return render_action(hass, sem_profile, sem_options, action, **kwargs)


def sequence(calls):
    result = []
    for domain, service, data in calls:
        if domain == "number":
            result.append((data["entity_id"], data["value"]))
        elif domain == "select":
            result.append((data["entity_id"], data["option"]))
        else:
            assert service == "set_tou_periods"
            result.append((data["device_id"], data["periods"]))
    return result


@pytest.mark.parametrize(
    "action", ["force_charge", "force_discharge", "idle", "self_consume", "restore"]
)
def test_profile_uses_existing_blocking_script_service(hass, sem_profile, sem_options, action):
    result = steps(hass, sem_profile, sem_options, action, power_w=2000)
    assert len(result) == 1
    assert result[0]["service"] == f"script.{SCRIPT_ID}"
    assert result[0]["data"]["command"] == action
    assert result[0]["data"]["power_w"] == 2000
    assert result[0]["data"]["battery_device"] == "battery"
    assert result[0]["data"]["grid_charge_limit"] == GRID


async def test_charge_native_tou(hass, sem_profile, sem_options, hardware):
    result = steps(hass, sem_profile, sem_options, "force_charge", power_w=-2000)
    task = hass.async_create_background_task(async_execute_steps(hass, result), "test charge")
    # The script writes the TOU period, then really waits for the full minute.
    for _ in range(100):
        await asyncio.sleep(0)
        if len(hardware) == 3:
            break
    for _ in range(10):
        await asyncio.sleep(0)
    assert sequence(hardware) == [
        (DISCHARGE, 0),
        (GRID, 2000),
        ("battery", "00:00-23:59/1234567/+"),
    ]
    assert not task.done()
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=30))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    assert hass.states.is_state(MODE, SELF)
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=65))
    await asyncio.wait_for(task, timeout=5)
    assert sequence(hardware)[-1] == (MODE, TOU)


@pytest.mark.parametrize(
    ("action", "power", "no_export", "expected"),
    [
        ("idle", 0, False, [(DISCHARGE, 0), (GRID, 0), (MODE, SELF)]),
        ("force_discharge", 4000, False, [(GRID, 0), (DISCHARGE, 3000), (MODE, EXPORT)]),
        ("force_discharge", 2000, True, [(GRID, 0), (MODE, SELF), (DISCHARGE, 2000)]),
        ("self_consume", 0, False, [(GRID, 0), (MODE, SELF), (DISCHARGE, 3000)]),
        ("restore", 0, False, [(GRID, 0), (MODE, SELF), (DISCHARGE, 3000)]),
    ],
)
async def test_native_actions(
    hass, sem_profile, sem_options, hardware, action, power, no_export, expected
):
    hass.states.async_set(MODE, TOU, MODES)
    await async_execute_steps(
        hass,
        steps(
            hass, sem_profile, sem_options, action, power_w=power, no_discharge_to_grid=no_export
        ),
    )
    assert sequence(hardware) == expected
    assert all(call[1] != "forcible_charge" for call in hardware)


async def test_replan_while_in_tou_updates_power_without_rewriting_tou(
    hass, sem_profile, sem_options, hardware
):
    hass.states.async_set(MODE, TOU, MODES)
    await async_execute_steps(
        hass, steps(hass, sem_profile, sem_options, "force_charge", power_w=-1800)
    )
    assert sequence(hardware) == [(DISCHARGE, 0), (GRID, 1800)]


@pytest.mark.parametrize(
    "bad", ["duplicate", "unavailable", "wrong_unit", "bad_max", "unsupported"]
)
async def test_invalid_controls_fail_before_writes(hass, sem_profile, sem_options, hardware, bad):
    if bad == "duplicate":
        sem_options["charge_power_number"] = DISCHARGE
    elif bad == "unavailable":
        hass.states.async_set(GRID, "unavailable", NUMBER_ATTRS)
    elif bad == "wrong_unit":
        hass.states.async_set(GRID, "5", {**NUMBER_ATTRS, "unit_of_measurement": "kW"})
    elif bad == "bad_max":
        sem_options["max_discharge_kw"] = 6
    else:
        hass.states.async_set(MODE, TOU, {"options": [TOU]})
    with pytest.raises(ProfileError, match="requires target"):
        await async_execute_steps(hass, steps(hass, sem_profile, sem_options, "idle"))
    assert not hardware


async def test_missing_script_cannot_write_hardware(hass, sem_profile, sem_options):
    with pytest.raises(HomeAssistantError):
        await async_execute_steps(hass, steps(hass, sem_profile, sem_options, "idle"))


def test_curtailment_keeps_existing_native_services(hass, sem_profile, sem_options):
    assert steps(hass, sem_profile, sem_options, "curtail", curtail_w=1000) == [
        {
            "service": "huawei_solar.set_maximum_feed_grid_power",
            "target": {"device_id": "inverter"},
            "data": {"power": 1000},
        }
    ]
    assert steps(hass, sem_profile, sem_options, "uncurtail") == [
        {
            "service": "huawei_solar.reset_maximum_feed_grid_power",
            "target": {"device_id": "inverter"},
        }
    ]
