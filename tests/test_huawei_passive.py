"""Observations and logical-call scenarios, no Home Assistant transport."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from custom_components.emhass_companion import huawei_tou as tou
from custom_components.emhass_companion.fleet import Battery, Inverter, Topology, request_snapshot
from custom_components.emhass_companion.huawei_hybrid import plan_hybrid
from custom_components.emhass_companion.huawei_passive import CUTOFF, FORCED, POWER
from custom_components.emhass_companion.huawei_periods import HoldSession, reconciliation
from custom_components.emhass_companion.models import FleetRow
from tests import test_huawei_hybrid as hybrid_tests
from tests.test_huawei_hybrid import CH, DIS, GRID, KEY, MODE, case
from tests.test_huawei_tou import START, ZONE, config, plan

profile = hybrid_tests.profile


def project(power, grid, slots, profile):
    args = case(power, grid, slots)
    if not args["report"]["periods"]:
        args["report"]["expected_tou_sets"] = None
    return plan_hybrid(
        **args,
        profile=profile,
        options={"battery_device": "dev", "grid_charge_switch": "switch.test"},
    )


@pytest.mark.parametrize(
    "power,grid,slots,counts",
    [
        (0, 900, 20, (40, None, None, 40, 2)),
        (500, 0, 16, (32, None, 2, 0, 0)),
        (-1200, 900, 8, (16, 3, 2, 8, 8)),
        (1200, 500, 8, (16, None, None, 8, 8)),
        (1200, -500, 8, (16, None, None, 8, 8)),
    ],
)
def test_constant_periods(profile, power, grid, slots, counts):
    result = project(power, grid, slots, profile)
    assert len(result["hypothetical"]["periods"]) == 1
    e = result["estimates"]
    assert (
        tuple(
            e[k]
            for k in (
                "existing",
                "sem_fixed_window_and_mode",
                "native_tou_setup",
                "hybrid_if_verified",
                "optimized_if_verified",
            )
        )
        == counts
    )
    assert e["saved_vs_slot_hybrid"] == counts[3] - counts[4]
    assert not result["execution_authorized"]
    if power == 0:
        assert result["restore_by"] == (START + timedelta(minutes=15)).isoformat()
        assert (
            result["hypothetical"]["commands"][-1]["at"] == (START + timedelta(hours=5)).isoformat()
        )


def test_hold_window_requires_continuous_protection():
    args = case(0, slots=20)
    proof = args["proof"]
    args["proof"] = replace(
        proof,
        valid_until=START + timedelta(hours=6),
        capabilities=proof.capabilities | {"continuous_hold"},
    )
    assert plan_hybrid(**args)["restore_by"] == (START + timedelta(hours=5)).isoformat()
    args["report"]["rows"][2]["soc"] = 0.6
    assert plan_hybrid(**args)["restore_by"] == (START + timedelta(minutes=30)).isoformat()


def test_no_timer_extension_even_with_long_evidence():
    args = case(slots=8)
    args["proof"] = replace(args["proof"], valid_until=START + timedelta(hours=2))
    r = plan_hybrid(**args)
    assert r["commands"][0]["duration_min"] == 15
    assert r["hypothetical"]["commands"][0]["calls"] == 8


def test_variable_charging_is_not_merged(profile):
    args = case(slots=8)
    args["report"].update(
        tou.compile_schedule(plan(*range(-400, -1200, -100)), args["config"], ZONE)
    )
    args["decision"].power_w = 400
    result = plan_hybrid(
        **args,
        profile=profile,
        options={"battery_device": "dev", "grid_charge_switch": "switch.test"},
    )
    assert [g["watts"] for g in result["hypothetical"]["periods"]] == list(range(400, 1200, 100))
    assert result["estimates"]["optimized_if_verified"] == 8
    assert args["report"]["periods"] == ["00:00-01:30/1/+", "23:30-24:00/7/+"]


def test_whole_day(profile):
    args = case(0)
    pairs = (
        [(0, 900)] * 20 + [(-1200, 900)] * 8 + [(500, 0)] * 16 + [(1200, 500)] * 8 + [(500, 0)] * 44
    )
    p = plan(*(power for power, _ in pairs))
    p.rows[:] = [replace(row, p_grid=g) for row, (_, g) in zip(p.rows, pairs, strict=True)]
    args["report"].update(tou.compile_schedule(p, args["config"], ZONE))
    result = plan_hybrid(
        **args,
        profile=profile,
        options={"battery_device": "dev", "grid_charge_switch": "switch.test"},
    )
    assert [x["slots"] for x in result["hypothetical"]["periods"]] == [20, 8, 16, 8, 44]
    e = result["estimates"]
    assert (
        e["existing"],
        e["sem_fixed_window_and_mode"],
        e["native_tou_setup"],
        e["hybrid_if_verified"],
        e["optimized_if_verified"],
    ) == (192, 3, 2, None, 20)


@pytest.mark.parametrize("change", ["grid_w", "soc", "curtail_w", "requested_w", "hybrid_ac_w"])
def test_split_on_changed_constraints(change):
    args = case(slots=2)
    args["report"]["rows"][1][change] = 0.8
    assert len(plan_hybrid(**args)["hypothetical"]["periods"]) == 2


def test_phase_refusal_and_dynamic_limits():
    args = case(slots=4)
    args["decision"].phase_cut_w = 600
    args["decision"].power_w = 600
    r = plan_hybrid(**args)
    assert r["hypothetical"]["periods"][0]["slots"] == 1
    assert r["commands"][0]["watts"] == 600
    args["config"] = replace(
        args["config"], grid=replace(args["config"].grid, import_limit_entity="sensor.test")
    )
    result = plan_hybrid(**args)
    assert len(result["hypothetical"]["periods"]) == 4
    assert not result["commands"]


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
    assert r["commands"] == [] and not r["authorization"]["authorized"]
    assert r["behavior"]["observed_emhass_w"] == 500 and r["behavior"]["direction_conflict"]
    assert [x["value"] for x in r["hypothetical"]["commands"]] == [0, 3000]
    assert r["estimates"]["optimized_if_verified"] == 2
    assert r["estimates"]["saved_vs_slot_hybrid"] == 38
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
    assert result["hybrid"]["estimates"]["optimized_if_verified"] is None
    assert result["hybrid"]["restore"] == []


def test_normalized_units_and_stale_observation(site):
    tou.preview(site)
    site.add(DIS, "3000.0", unit_of_measurement="W")
    site.states["target", POWER].last_reported = START - timedelta(minutes=2)
    r = tou.preview(site)
    assert r["hardware"]["observation"]["changed"] == []
    assert r["hybrid"]["behavior"] is None
    site.states["target", DIS].last_reported = START - timedelta(hours=1)
    r = tou.preview(site)
    assert r["hybrid"]["estimates"]["optimized_if_verified"] is None
    assert r["hybrid"]["hypothetical"]["commands"] == []


def test_no_guessed_resolution(site):
    site.add(DIS, "3.05", unit_of_measurement="kW", min=0, max=5, step=0.1)
    r = tou.preview(site)
    assert r["hardware"]["number_ranges"][DIS]["step"] == 100
    assert r["hybrid"]["estimates"]["optimized_if_verified"] is None


def test_timer_is_not_a_countdown(site):
    site.add(FORCED, "Charging at 1200W for 20 minutes")
    r = tou.preview(site)
    forced = r["hardware"]["forced"]
    assert forced["configured_minutes"] == 20 and forced["remaining_minutes"] is None
    assert r["hybrid"]["hypothetical"]["estimated_calls"] is None


def test_restart_or_conflict_does_not_restore():
    args = case(0)
    args["report"]["hardware"]["settings"][GRID] = "on"
    commands = plan_hybrid(**args)["commands"]
    end = START + timedelta(minutes=15)
    session = HoldSession.capture("owner", "device", end, commands)
    hw = {
        "settings": {GRID: "off", DIS: "0.0"},
        "forced": {"status": "stopped"},
        "reports": {GRID: "recent", DIS: "recent"},
    }

    def check(receipt=session, **kw):
        return reconciliation(
            receipt, hw, end, owner="owner", controller="device", exclusive=True, **kw
        )

    assert [s["value"] for s in check()["restore"]] == [3000, "on"]
    assert check(None)["restore"] == []
    assert check(overlap=True)["restore"] == []
    hw["settings"][DIS] = 1800
    assert check()["restore"] == []
    hw["settings"].clear()
    assert check()["restore"] == []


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
    fleet = tou.preview(site)["fleet"]
    assert [x["hybrid"]["requested_w"] for x in fleet.values()] == [-800, -1000]
    assert "EMMA" in tou.preview(site, emma_device_id="same")["blocked"]


def test_expired_and_dst(site):
    site.data.plan = plan(0, start=START - timedelta(minutes=15))
    assert not tou.preview(site)["hybrid"]["hypothetical"]["commands"]
    site.data.plan = plan(0, start=datetime(2026, 3, 29, 2, 15, tzinfo=ZONE))
    assert "DST" in tou.preview(site)["blocked"]


def test_repeated_unchanged_hold_already_satisfied(site):
    site.add(DIS, "0", min=0, max=3000, step=1)
    for _ in range(2):
        hybrid = tou.preview(site)["hybrid"]
        assert hybrid["hypothetical"]["commands"] == []
        assert hybrid["estimates"]["optimized_if_verified"] == 0
        assert hybrid["restore"] == []


def test_repeated_timed_projection():
    args = case(slots=3)
    end = START + timedelta(minutes=15)
    args["proof"] = replace(args["proof"], override="force_charge", override_w=1200, expires=end)
    result = plan_hybrid(**args)
    assert result["expected_calls"] == 0
    assert result["hypothetical"]["commands"][0]["at"] == end.isoformat()
    assert result["estimates"]["optimized_if_verified"] == 2
    args["proof"] = replace(args["proof"], expires=end - timedelta(seconds=30))
    assert plan_hybrid(**args)["hypothetical"]["estimated_calls"] is None
    args["proof"] = None
    args["report"]["hardware"]["forced"] = {"status": "charging", "power_w": 1200}
    assert not plan_hybrid(**args)["hypothetical"]["commands"]


def test_unsupported_export_and_curtailment():
    args = case(1200, -500, 3)
    args["report"]["battery_export_forbidden"] = True
    result = plan_hybrid(**args)
    assert not result["commands"] and not result["hypothetical"]["commands"]
    assert result["hypothetical"]["estimated_calls"] is None
    args = case(slots=3)
    args["decision"].curtail = True
    assert not plan_hybrid(**args)["hypothetical"]["commands"]


def test_mixed_grid_permission_and_hold():
    args = case(0, slots=20)
    args["report"]["hardware"]["settings"][GRID] = "on"
    result = plan_hybrid(**args)
    assert result["estimates"]["hybrid_if_verified"] == 80
    assert result["estimates"]["optimized_if_verified"] == 4
    assert [c["value"] for c in result["hypothetical"]["commands"]] == ["off", 0, 3000, "on"]
    assert result["estimates"]["sem_window_mode_and_hold"] == 2


def test_observed_charge_cutoff(site):
    site.data.plan = plan(-1000, -1000)
    site.add("storage_state_of_capacity", "92", unit_of_measurement="%")
    result = tou.preview(site)["hybrid"]
    assert result["hypothetical"]["estimated_calls"] is None
    assert "observed grid charge cutoff reached" in result["authorization"]["blockers"]


def test_conditional_recovery():
    end = START + timedelta(minutes=15)
    changes = [dict(setting=DIS, if_current=2500, value=0)]
    with pytest.raises(ValueError):
        HoldSession.capture("a", "b", end, changes * 2)
    receipt = HoldSession.capture("a", "b", end, changes)
    hw = {"reports": {DIS: "recent"}, "settings": {DIS: 0}, "forced": {"status": "stopped"}}

    def check(now=end, owner="a", exclusive=True):
        return reconciliation(receipt, hw, now, owner=owner, controller="b", exclusive=exclusive)[
            "restore"
        ]

    assert not check(START) and not check(owner="c") and not check(exclusive=False)
    assert check() == [dict(setting=DIS, value=2500, if_current=0)]
    hw["observation"] = {"changed": [GRID]}
    assert not check()
    hw.pop("observation")
    hw["reports"][DIS] = "stale"
    assert not check()


def test_known_rated_power_is_a_ceiling():
    args = case()
    args["report"]["hardware"]["settings"]["storage_maximum_charge_power"] = 500
    r = plan_hybrid(**args)
    assert r["commands"][0]["watts"] == 500
    assert r["hypothetical"]["estimated_calls"] is None
    assert r["hypothetical"]["commands"] == []


@pytest.mark.parametrize("power,grid,soc", [(-1000, 900, 1), (1000, 500, 0)])
def test_no_merge_at_soc_boundary(power, grid, soc):
    args = case(power, grid, slots=2)
    for row in args["report"]["rows"]:
        row["soc"] = soc
    r = plan_hybrid(**args)["hypothetical"]
    assert len(r["periods"]) == 2 and not r["commands"]


def test_missing_service_does_not_propose_grid_toggle(site):
    site.data.plan = plan(-500)
    site.hass.services.has_service = lambda domain, name: name != "forcible_charge"
    r = tou.preview(site)["hybrid"]
    assert not r["hypothetical"]["commands"]
    assert "unregistered forcible_charge" in r["authorization"]["blockers"]


def test_external_change_blocks_even_hypothetical_restoration(site):
    tou.preview(site)
    site.add(DIS, "1500")
    result = tou.preview(site)["hybrid"]
    assert result["hypothetical"]["periods"]
    assert not result["hypothetical"]["commands"]
    assert result["execution_authorized"] is False


def test_future_plan_and_invalid_telemetry(site):
    site.data.plan = plan(0, start=START + timedelta(minutes=15))
    result = tou.preview(site)
    assert not result["hybrid"]["hypothetical"]["commands"]
    site.data.plan = plan(0)
    site.data.plan.rows[0] = replace(site.data.plan.rows[0], p_load=float("nan"))
    result = tou.preview(site)
    assert result["blocked"] and not result["execution_authorized"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("enabled", [False, True])
def test_passive_runtime_privacy_and_authority(site, enabled):
    from custom_components.emhass_companion.diagnostics import _runtime_section

    site.config = replace(site.config, inverter=replace(site.config.inverter, key=KEY))
    site.control_enabled = enabled
    site.config_entry = NS(runtime_data=NS(executor=NS(last_decision=None)))
    site.data.plan = replace(site.data.plan, warnings=("private site details",))
    r = _runtime_section(site, site.config_entry)["huawei_tou"]
    assert "private site details" not in json.dumps(r, allow_nan=False)
    assert r["plan_warning_count"] == 1
    assert r["execution_authorized"] is r["hybrid"]["execution_authorized"] is False
    assert not r["hybrid"]["commands"] and r["hybrid"]["hypothetical"]["commands"]
