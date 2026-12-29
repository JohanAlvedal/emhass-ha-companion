"""SEM native Huawei profile: rendered service sequences; no hardware."""
import pytest
from homeassistant.util.yaml import load_yaml

from custom_components.emhass_companion.profiles import BUILTIN_ROOT
from custom_components.emhass_companion.profiles.engine import render_action, without_skipped_steps
from custom_components.emhass_companion.profiles.schema import Profile, ProfileError, validate_document


@pytest.fixture
def sem_profile():
    path = BUILTIN_ROOT / "inverter" / "huawei_sem_native.yaml"
    document = validate_document(load_yaml(str(path)))
    return Profile(key="inverter/huawei_sem_native", path=str(path), kind="inverter",
                   name=document["name"], document=document)


@pytest.fixture
def sem_options(hass):
    for entity in ("number.grid_charge", "number.discharge"):
        hass.states.async_set(entity, "5000", {"min": 0, "max": 5000, "unit_of_measurement": "W"})
    hass.states.async_set("select.mode", "maximise_self_consumption", {"options": [
        "maximise_self_consumption", "time_of_use_luna2000", "fully_fed_to_grid"
    ]})
    return {"battery_device": "battery", "grid_charge_limit": "number.grid_charge",
            "discharge_limit": "number.discharge", "working_mode": "select.mode",
            "normal_discharge_w": 3000}


def steps(hass, sem_profile, sem_options, action, **kwargs):
    return without_skipped_steps(render_action(hass, sem_profile, sem_options, action, **kwargs))


def test_charge_native_tou(hass, sem_profile, sem_options):
    result = steps(hass, sem_profile, sem_options, "force_charge", power_w=-2000)
    assert [s["service"] for s in result] == [
        "number.set_value", "number.set_value", "huawei_solar.set_tou_periods", "select.select_option"
    ]
    assert result[0]["data"]["value"] == 0
    assert result[1]["data"]["value"] == 2000
    assert result[2]["data"]["periods"] == "00:00-23:59/1234567/+"
    assert result[2]["delay_after_s"] == 60
    assert result[3]["data"]["option"] == "time_of_use_luna2000"


def test_hold_keeps_pv_charging_available(hass, sem_profile, sem_options):
    result = steps(hass, sem_profile, sem_options, "idle")
    assert [s["target"]["entity_id"] for s in result] == [
        "number.discharge", "number.grid_charge", "select.mode"
    ]
    assert [s["data"]["value"] for s in result[:2]] == [0, 0]
    assert result[-1]["data"]["option"] == "maximise_self_consumption"


def test_export_and_no_export(hass, sem_profile, sem_options):
    for no_export, mode in ((False, "fully_fed_to_grid"), (True, "maximise_self_consumption")):
        result = steps(hass, sem_profile, sem_options, "force_discharge", power_w=4000,
                       no_discharge_to_grid=no_export)
        assert result[0]["data"]["value"] == 0
        assert result[1]["data"]["option"] == mode
        assert result[2]["data"]["value"] == 3000


def test_replan_while_in_tou_updates_power_without_rewriting_tou(hass, sem_profile, sem_options):
    hass.states.async_set("select.mode", "time_of_use_luna2000", {"options": [
        "maximise_self_consumption", "time_of_use_luna2000", "fully_fed_to_grid"
    ]})
    result = steps(hass, sem_profile, sem_options, "force_charge", power_w=-1800)
    assert [s["service"] for s in result] == ["number.set_value", "number.set_value"]
    assert result[1]["data"]["value"] == 1800


@pytest.mark.parametrize("action", ["force_charge", "force_discharge", "idle", "restore"])
def test_missing_controls_fail_before_writes(hass, sem_profile, sem_options, action):
    sem_options.pop("working_mode")
    with pytest.raises(ProfileError):
        steps(hass, sem_profile, sem_options, action, power_w=1000)
