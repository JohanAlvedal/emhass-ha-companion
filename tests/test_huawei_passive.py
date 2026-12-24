"""Passive hardware and operating-period observations, no Home Assistant transport."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from custom_components.emhass_companion import huawei_tou as tou
from custom_components.emhass_companion.executor import BatteryCommand, Decision
from custom_components.emhass_companion.fleet import Battery, Inverter, Topology, request_snapshot
from custom_components.emhass_companion.huawei_hybrid import hybrid_diagnostics
from custom_components.emhass_companion.huawei_passive import CHARGE as CH
from custom_components.emhass_companion.huawei_passive import CUTOFF, FORCED, GRID, POWER
from custom_components.emhass_companion.huawei_passive import DISCHARGE as DIS
from custom_components.emhass_companion.models import FleetRow
from tests.test_huawei_hybrid import case
from tests.test_huawei_tou import START, ZONE, config, plan

KEY = "inverter/huawei_sun2000"
MODE = "storage_working_mode_settings"


@pytest.mark.parametrize(
    "power,grid,slots",
    [(0, 900, 20), (500, 0, 16), (-1200, 900, 8), (1200, 500, 8), (1200, -500, 8)],
)
def test_constant_periods(power, grid, slots):
    result = hybrid_diagnostics(**case(power, grid, slots))
    periods = result["hypothetical"]["periods"]
    assert len(periods) == 1 and periods[0]["slots"] == slots
    assert periods[0]["end"] == (START + timedelta(minutes=15 * slots)).isoformat()
    assert not result["execution_authorized"]


def test_variable_charging_is_not_merged():
    args = case(slots=8)
    args["report"].update(
        tou.compile_schedule(plan(*range(-400, -1200, -100)), args["config"], ZONE)
    )
    args["decision"].power_w = 400
    result = hybrid_diagnostics(**args)
    assert [g["watts"] for g in result["hypothetical"]["periods"]] == list(range(400, 1200, 100))
    assert args["report"]["periods"] == ["00:00-01:30/1/+", "23:30-24:00/7/+"]


def test_whole_day():
    args = case(0)
    pairs = (
        [(0, 900)] * 20 + [(-1200, 900)] * 8 + [(500, 0)] * 16 + [(1200, 500)] * 8 + [(500, 0)] * 44
    )
    p = plan(*(power for power, _ in pairs))
    p.rows[:] = [replace(row, p_grid=g) for row, (_, g) in zip(p.rows, pairs, strict=True)]
    args["report"].update(tou.compile_schedule(p, args["config"], ZONE))
    result = hybrid_diagnostics(**args)
    assert [x["slots"] for x in result["hypothetical"]["periods"]] == [20, 8, 16, 8, 44]


@pytest.mark.parametrize("change", ["grid_w", "soc", "curtail_w", "requested_w", "hybrid_ac_w"])
def test_split_on_changed_constraints(change):
    args = case(slots=2)
    args["report"]["rows"][1][change] = 0.8
    assert len(hybrid_diagnostics(**args)["hypothetical"]["periods"]) == 2


class Site:
    pass


@pytest.fixture
def site(monkeypatch):
    site = Site()
    site.config = config()
    site.config_entry = None
    site.plan_is_stale = site.plan_is_degraded = False
    site.blind_sources = []
    site.data = NS(plan=plan(*([0] * 20)))
    site.states = {}

    def add(key, value, device="target", **attrs):
        site.states[device, key] = NS(state=value, last_reported=START, attributes=attrs)

    site.add = add
    add(
        MODE,
        "maximise_self_consumption",
        options=["time_of_use_luna2000", "maximise_self_consumption"],
    )
    add(tou._TOU, "0")
    add(GRID, "off")
    add(DIS, "3", unit_of_measurement="kW", min=0, max=5, step=0.1)
    add(CH, "3000", unit_of_measurement="W")
    add(POWER, "-500", unit_of_measurement="W")
    add(FORCED, "Stopped")
    add(CUTOFF, "90", unit_of_measurement="%")

    def entries(registry, device):
        return [
            NS(platform="huawei_solar", translation_key=k, entity_id=(dev, k))
            for dev, k in site.states
            if dev == device
        ]

    monkeypatch.setattr(tou.er, "async_entries_for_device", entries)
    monkeypatch.setattr(tou.er, "async_get", lambda hass: None)
    monkeypatch.setattr(tou.dt_util, "utcnow", lambda: START)
    monkeypatch.setattr(tou, "build_topology_from_entry", lambda entry: Topology())
    site.hass = NS(
        config=NS(time_zone=str(ZONE)),
        states=NS(get=site.states.get),
        services=NS(
            has_service=lambda *_: True,
            call=Mock(side_effect=AssertionError),
            async_call=Mock(side_effect=AssertionError),
        ),
    )
    yield site
    site.hass.services.call.assert_not_called()
    site.hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False])
def test_tibber_diagnostics(site, enabled):
    site.control_enabled = enabled
    site.add("storage_rated_capacity", "12.5", unit_of_measurement="kWh")
    result = tou.preview(site)
    json.dumps(result, allow_nan=False)
    assert result["hardware"]["settings"]["storage_rated_capacity"] == 12500
    r = result["hybrid"]
    assert "commands" not in r and not r["execution_authorized"]
    assert r["behavior"]["observed_emhass_w"] == 500 and r["behavior"]["direction_conflict"]
    assert r["hold_comparison"] == dict(grid_off=True, discharge_zero=False, strict_idle=False)
    assert tou.preview(site)["hybrid"]["hypothetical"] == r["hypothetical"]


@pytest.mark.parametrize(
    "key,new",
    [(CH, "2000"), (DIS, "1500"), (GRID, "on"), (MODE, "time_of_use_luna2000"), (tou._TOU, "1")],
)
def test_possible_external_change(site, key, new):
    first = tou.preview(site)
    assert not first["hardware"]["observation"]["baseline_available"]
    if key == tou._TOU:
        site.add(key, new, **{"Period 1": "00:00-24:00/1234567/+"})
    else:
        site.add(key, new)
    result = tou.preview(site)
    assert result["hardware"]["observation"]["changed"] == ["periods" if key == tou._TOU else key]
    assert "Possible external controller interference" in result["hybrid"]["blockers"]
    assert "restore" not in result["hybrid"]


def test_normalized_units_and_stale_observation(site):
    tou.preview(site)
    site.add(DIS, "3000.0", unit_of_measurement="W")
    site.states["target", POWER].last_reported = START - timedelta(minutes=2)
    r = tou.preview(site)
    assert r["hardware"]["observation"]["changed"] == []
    assert r["hybrid"]["behavior"] is None
    site.states["target", DIS].last_reported = START - timedelta(hours=1)
    r = tou.preview(site)
    assert r["hybrid"]["hold_comparison"]["discharge_zero"] is None
    assert r["hardware"]["reports"][DIS] == "stale"


def test_no_guessed_resolution(site):
    site.add(DIS, "3.05", unit_of_measurement="kW", min=0, max=5, step=0.1)
    r = tou.preview(site)
    assert r["hardware"]["number_ranges"][DIS]["step"] == 100
    assert "unknown or unrepresentable discharge setting" in r["hybrid"]["blockers"]


def test_timer_is_not_a_countdown(site):
    site.add(FORCED, "Charging at 1200W for 20 minutes")
    r = tou.preview(site)
    forced = r["hardware"]["forced"]
    assert forced["configured_minutes"] == 20 and forced["remaining_minutes"] is None
    assert "Unknown or active forced command" in r["hybrid"]["blockers"]


def test_fleet_is_per_controller(site, monkeypatch):
    t = Topology(
        inverters=tuple(
            Inverter.new_ac_coupled(
                id=i,
                name=i,
                ac_output_max_w=4000,
                control_profile=KEY,
                control_profile_options={"battery_device": i},
            )
            for i in ("a", "b")
        ),
        batteries=tuple(
            Battery(
                id=i,
                inverter_id=i,
                capacity_wh=8000,
                charge_power_max_w=3000,
                discharge_power_max_w=3000,
            )
            for i in ("a", "b")
        ),
    )
    monkeypatch.setattr(tou, "build_topology_from_entry", lambda entry: t)
    p = plan(-1800)
    p.rows[0] = replace(
        p.rows[0], fleet=FleetRow({"a": -800, "b": -1000}, {"a": 0.4, "b": 0.5}, {}, {}, {}, {})
    )
    site.data.plan = replace(p, snapshot=request_snapshot(t))
    for device in ("a", "b"):
        site.add(tou._TOU, "0", device)
    decision = Decision(
        action="force_charge",
        at=START,
        batteries={
            "a": BatteryCommand(action="force_charge", power_w=800),
            "b": BatteryCommand(action="force_charge", safety_refusal=True),
        },
    )
    site.config_entry = NS(runtime_data=NS(executor=NS(last_decision=decision)))
    fleet = tou.preview(site)["fleet"]
    assert [x["hybrid"]["companion"]["refused"] for x in fleet.values()] == [False, True]
    assert all(not x["execution_authorized"] for x in fleet.values())
    assert [x["hybrid"]["requested_w"] for x in fleet.values()] == [-800, -1000]
    assert "EMMA" in tou.preview(site, emma_device_id="same")["blocked"]


def test_expired_and_dst(site):
    site.data.plan = plan(0, start=START - timedelta(minutes=15))
    assert tou.preview(site)["hybrid"]["hypothetical"]["periods"] == []
    site.data.plan = plan(0, start=datetime(2026, 3, 29, 2, 15, tzinfo=ZONE))
    assert "DST" in tou.preview(site)["blocked"]


def test_repeated_unchanged_hold_already_satisfied(site):
    site.add(DIS, "0", min=0, max=3000, step=1)
    for _ in range(2):
        hybrid = tou.preview(site)["hybrid"]
        assert hybrid["hold_comparison"] == dict(
            grid_off=True, discharge_zero=True, strict_idle=False
        )
        assert "restore" not in hybrid


def test_observed_charge_cutoff(site):
    site.data.plan = plan(-1000, -1000)
    site.add("storage_state_of_capacity", "92", unit_of_measurement="%")
    result = tou.preview(site)["hybrid"]
    assert "observed grid charge cutoff reached" in result["blockers"]


def test_known_rated_power_is_a_ceiling(site):
    site.data.plan = plan(-1200)
    site.add("storage_maximum_charge_power", "500")
    r = tou.preview(site)["hybrid"]
    assert "unknown or insufficient configured power" in r["blockers"]
    assert r["requested_w"] == -1200


@pytest.mark.parametrize("power,grid,soc", [(-1000, 900, 1), (1000, 500, 0)])
def test_no_merge_at_soc_boundary(power, grid, soc):
    args = case(power, grid, slots=2)
    for row in args["report"]["rows"]:
        row["soc"] = soc
    r = hybrid_diagnostics(**args)["hypothetical"]
    assert len(r["periods"]) == 2 and all(period["issues"] for period in r["periods"])


def test_missing_service_does_not_propose_grid_toggle(site):
    site.data.plan = plan(-500)
    site.hass.services.has_service = lambda domain, name: name != "forcible_charge"
    r = tou.preview(site)["hybrid"]
    assert "commands" not in r["hypothetical"]
    assert "unregistered forcible_charge" in r["blockers"]


def test_external_change_blocks_even_hypothetical_restoration(site):
    tou.preview(site)
    site.add(DIS, "1500")
    result = tou.preview(site)["hybrid"]
    assert result["hypothetical"]["periods"]
    assert "commands" not in result["hypothetical"]
    assert result["execution_authorized"] is False


def test_future_plan_and_invalid_telemetry(site):
    site.data.plan = plan(0, start=START + timedelta(minutes=15))
    result = tou.preview(site)
    assert "Outside plan" in result["hybrid"]["blockers"]
    site.data.plan = plan(0)
    site.data.plan.rows[0] = replace(site.data.plan.rows[0], p_load=float("nan"))
    result = tou.preview(site)
    assert result["blocked"] and not result["execution_authorized"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "power,grid", [(0, 900), (-1200, 900), (1200, 500), (1200, -500), (500, 0)]
)
def test_passive_runtime_privacy_and_authority(site, enabled, power, grid):
    from custom_components.emhass_companion.diagnostics import _runtime_section

    site.config = replace(site.config, inverter=replace(site.config.inverter, key=KEY))
    site.control_enabled = enabled
    site.config_entry = NS(runtime_data=NS(executor=NS(last_decision=None)))
    site.data.plan = plan(power)
    site.data.plan.rows[0] = replace(site.data.plan.rows[0], p_grid=grid)
    site.data.plan = replace(site.data.plan, warnings=("private site details",))
    r = _runtime_section(site, site.config_entry)["huawei_tou"]
    assert "private site details" not in json.dumps(r, allow_nan=False)
    assert r["plan_warning_count"] == 1
    assert r["hardware_writes"] == 0 and not r["control_ready"]
    assert "Dry run only" in r["hybrid"]["blockers"]
    assert not {"estimates", "restore", "commands"} & r["hybrid"].keys()
    assert r["execution_authorized"] is r["hybrid"]["execution_authorized"] is False
    assert "commands" not in r["hybrid"] and set(r["hybrid"]["hypothetical"]) == {"periods"}
