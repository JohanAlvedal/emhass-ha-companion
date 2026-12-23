"""Read-only Huawei projections. Explicit simulated permissions, never a service client."""

from dataclasses import replace
from datetime import timedelta

from homeassistant.util.yaml import load_yaml
import pytest

from custom_components.emhass_companion.executor import Decision
from custom_components.emhass_companion.huawei_hybrid import VerifiedSlot, plan_hybrid
from custom_components.emhass_companion.huawei_tou import compile_schedule, preview
from custom_components.emhass_companion.profiles import BUILTIN_ROOT, Profile
from custom_components.emhass_companion.profiles.schema import validate_document
from tests.test_huawei_tou import START, ZONE, _preview_site, config, plan

KEY = "inverter/huawei_sun2000"
GRID = "storage_charge_from_grid_function"
DIS = "storage_maximum_discharging_power"
CH = "storage_maximum_charging_power"
MODE = "storage_working_mode_settings"
END = START + timedelta(minutes=15)


@pytest.fixture
def profile():
    path = BUILTIN_ROOT / f"{KEY}.yaml"
    doc = validate_document(load_yaml(str(path)))
    return Profile(key=KEY, path=str(path), kind="inverter", name=doc["name"], document=doc)


def case(power=-1200, grid=900, slots=1):
    cfg = config()
    p = plan(*([power] * slots))
    p.rows[:] = [replace(row, p_grid=grid) for row in p.rows]
    report = compile_schedule(p, cfg, ZONE)
    report.update(
        expected_tou_sets=1,
        schedule_matches=False,
        hardware={
            "actual": [],
            "target": "storage_huawei_luna2000_time_of_use_charging_and_discharging_periods",
            "mode_matches": False,
            "service_registered": True,
            "tou_option": True,
            "settings": {
                MODE: "maximise_self_consumption",
                GRID: "on" if power < 0 else "off",
                DIS: "3000",
                CH: "2500",
            },
        },
    )
    row = report["rows"][0]
    proof = VerifiedSlot(
        start=START,
        valid_until=END,
        exclusive=True,
        override="none",
        soc=0.5,
        phase_w=2500,
        grid_w=2000,
        inverter_w=1800,
        capabilities=frozenset(
            {
                "local_guard",
                "safe_reversion",
                "local_expiry",
                "hold",
                "local_rollback",
                "restore_grid",
                "charge",
                "household",
                "site_export",
                "no_export",
                "force_charge",
                "force_discharge",
                "self_consume",
                "native_demand",
            }
        ),
    )
    return dict(
        report=report,
        config=cfg,
        now=START,
        proof=proof,
        decision=Decision(action=row["action"], power_w=row["decision_w"], at=START),
    )


def test_comparison(profile):
    args = case(slots=4)
    result = plan_hybrid(
        **args,
        profile=profile,
        options={"battery_device": "dev", "grid_charge_switch": "switch.test"},
    )
    counts = result["estimates"]
    assert (
        counts["existing"],
        counts["native_tou_setup"],
        counts["sem_fixed_window_and_mode"],
        counts["hybrid_if_verified"],
    ) == (8, 2, 3, 4)
    assert counts["modbus_writes"] is None
    assert result["commands"] == [{"operation": "force_charge", "watts": 1200, "duration_min": 15}]
    args["report"]["hardware"]["actual"] = ["00:00-23:59/1234567/+"]
    assert plan_hybrid(**args)["estimates"]["sem_fixed_window_and_mode"] == 2


@pytest.mark.parametrize(
    "key,value",
    [
        ("exclusive", False),
        ("soc", None),
        ("soc", 1),
        ("override", None),
        ("phase_w", None),
        ("phase_w", 0),
        ("grid_w", None),
        ("inverter_w", None),
        ("valid_until", START),
        ("capabilities", frozenset()),
        ("battery_id", "other"),
    ],
)
def test_fail_closed(key, value):
    args = case()
    args["proof"] = replace(args["proof"], **{key: value})
    result = plan_hybrid(**args)
    assert result["blocked"] and result["commands"] == [] and result["expected_calls"] is None


def test_clamps_and_expiry():
    args = case(-3000)
    args["decision"].power_w = 1500
    args["decision"].phase_cut_w = 1500
    args["now"] = START + timedelta(minutes=4, seconds=15)
    assert plan_hybrid(**args)["commands"][0] == dict(
        operation="force_charge", watts=1500, duration_min=10
    )
    for field in ("phase_w", "grid_w", "inverter_w"):
        args["proof"] = replace(args["proof"], **{field: 600})
        assert plan_hybrid(**args)["commands"][0]["watts"] == 600
        args["proof"] = replace(args["proof"], **{field: 2500})
    args["report"]["derating"] = ((0.45, 0.25),)
    assert plan_hybrid(**args)["commands"][0]["watts"] == 1000
    args["report"]["hardware"]["settings"][CH] = "750"
    assert plan_hybrid(**args)["commands"][0]["watts"] == 750
    args["now"] = END - timedelta(seconds=30)
    assert not plan_hybrid(**args)["commands"]


def test_no_replay_or_redundant_refresh():
    args = case()
    args["proof"] = replace(args["proof"], override="force_charge", override_w=1200, expires=END)
    assert plan_hybrid(**args)["expected_calls"] == 0
    args["report"]["hardware"]["settings"][CH] = "400"
    assert "Conflicting" in plan_hybrid(**args)["blocked"]
    args["proof"] = None
    assert plan_hybrid(**args)["commands"] == []


@pytest.mark.parametrize("grid,intent", [(500, "household"), (-500, "site_export")])
def test_discharge_destination(grid, intent):
    args = case(1200, grid)
    report = plan_hybrid(**args)
    assert report["intent"] == intent and report["commands"][0]["operation"] == "force_discharge"
    args["proof"] = replace(args["proof"], capabilities=args["proof"].capabilities - {intent})
    assert plan_hybrid(**args)["blocked"]


@pytest.mark.parametrize("power,grid,field", [(-900, 500, "import"), (900, -500, "export")])
def test_dynamic_grid(power, grid, field):
    args = case(power, grid)
    args["config"] = replace(
        args["config"],
        grid=replace(args["config"].grid, **{field + "_limit_entity": "sensor.test"}),
    )
    assert "unavailable" in plan_hybrid(**args)["blocked"]
    args["proof"] = replace(args["proof"], **{field + "_limit_w": 400})
    assert "outside" in plan_hybrid(**args)["blocked"]


def test_hold_restore_and_recheck():
    args = case(0)
    settings = args["report"]["hardware"]["settings"]
    settings[GRID] = "on"
    result = plan_hybrid(**args)
    assert [s["setting"] for s in result["commands"]] == [GRID, DIS]
    assert [s["value"] for s in result["restore"]] == [3000, "on"]
    assert result["intent"] == "hold"
    settings[GRID] = "off"
    assert plan_hybrid(**args)["expected_calls"] == 1
    settings[DIS] = "0.0"
    assert plan_hybrid(**args)["commands"] == plan_hybrid(**args)["restore"] == []
    del settings[DIS]
    assert plan_hybrid(**args)["blocked"]


def test_self_consumption_and_native_reuse():
    args = case(500, 0)
    assert plan_hybrid(**args)["expected_calls"] == 0
    report = args["report"]
    hw = report["hardware"]
    hw.update(mode_matches=True, actual=report["periods"])
    hw["settings"][MODE] = "time_of_use_luna2000"
    assert plan_hybrid(**args)["blocked"]
    report.update(schedule_matches=True, expected_tou_sets=0)
    result = plan_hybrid(**args)
    assert result["strategy"] == "reuse_native" and result["commands"] == []
    assert result["estimates"]["native_tou_setup"] == 0


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("emma", [False, True])
def test_diagnostics_no_services(monkeypatch, enabled, emma, profile):
    c, states, mode = _preview_site(monkeypatch, [], emma)
    c.config = replace(c.config, inverter=replace(c.config.inverter, key=KEY))
    c.control_enabled = enabled
    c.profiles = {KEY: profile}
    auto = "maximum_self_consumption" if emma else "maximise_self_consumption"
    states[mode].state = auto
    states[mode].attributes["options"].append(auto)
    args = {"emma_device_id": "target"} if emma else {}
    output = preview(c, **args)["hybrid"]
    assert "ownership" in output["blocked"] and output["commands"] == []
    assert output["estimates"]["existing"] == 2
    states[mode].last_reported = START - timedelta(days=1)
    assert preview(c, **args)["hybrid"]["estimates"]["native_tou_setup"] is None
    states.clear()
    assert preview(c, **args)["hybrid"]["commands"] == []
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()


def test_midnight_and_restart_boundary():
    args = case(slots=4)
    assert args["report"]["periods"] == ["00:00-00:30/1/+", "23:30-24:00/7/+"]
    assert args["report"]["requires_external_expiry"]
    args["now"] = END
    assert "Stale" in plan_hybrid(**args)["blocked"]
    args["proof"] = replace(args["proof"], start=END, valid_until=END + timedelta(minutes=15))
    assert "decision" in plan_hybrid(**args)["blocked"]
    args["decision"].at = END
    args["decision"].error = "lost communication"
    assert plan_hybrid(**args)["commands"] == []


def test_permissions_and_mode_change():
    args = case()
    args["report"]["grid_charging_forbidden"] = True
    assert not plan_hybrid(**args)["commands"]
    args["report"]["grid_charging_forbidden"] = False
    args["report"]["hardware"]["settings"][MODE] = "fully_fed_to_grid"
    assert "mode" in plan_hybrid(**args)["blocked"]
    args = case(1200)
    args["proof"] = replace(args["proof"], capabilities=args["proof"].capabilities - {"no_export"})
    assert not plan_hybrid(**args)["commands"]


def test_fleet_inverter_and_phase_refusal():
    from custom_components.emhass_companion.executor import BatteryCommand
    from custom_components.emhass_companion.fleet import Battery, Inverter, Topology

    args = case()
    args["topology"] = Topology(
        inverters=tuple(
            Inverter(id=i, name=i, ac_input_max_w=w, control_profile=KEY)
            for i, w in (("a", 400), ("b", 900))
        ),
        batteries=tuple(Battery(id=i, inverter_id=i) for i in "ab"),
    )
    args["battery_id"] = "b"
    args["proof"] = replace(args["proof"], battery_id="b")
    command = BatteryCommand(action="force_charge", power_w=1200)
    args["decision"].batteries = {"b": command}
    assert plan_hybrid(**args)["commands"][0]["watts"] == 900
    command.safety_refusal = True
    assert plan_hybrid(**args)["blocked"]


def test_emma_hold_never_assumes_firmware_support():
    args = case(0)
    hw = args["report"]["hardware"]
    hw["target"] = "emma_tou_periods"
    hw["settings"]["emma_ess_control_mode"] = "maximum_self_consumption"
    args["proof"] = replace(args["proof"], capabilities=frozenset())
    result = plan_hybrid(**args)
    assert not result["commands"] and result["hold_comparison"]["strict_idle"] is False


def test_hybrid_dst_blocked_before_planning(monkeypatch):
    from datetime import datetime

    c, _, _ = _preview_site(monkeypatch, [])
    c.data.plan = plan(-500, start=datetime(2026, 10, 25, 1, 45, tzinfo=ZONE))
    assert "DST" in preview(c)["blocked"]
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()


def test_mixed_horizon_is_advisory_only():
    args = case()
    p = plan(-500, 0, 500, 700)
    p.rows[2] = replace(p.rows[2], p_grid=0)
    p.rows[3] = replace(p.rows[3], p_grid=-500)
    args["report"].update(compile_schedule(p, args["config"], ZONE))
    result = plan_hybrid(**args)
    assert [r["intent"] for r in result["horizon"]] == [
        "charge",
        "hold",
        "self_consume",
        "site_export",
    ]
    assert len(result["commands"]) == 1
    assert result["estimates"]["hybrid_if_verified"] is None


def test_partial_hold_blocks_on_lost_permission():
    args = case(0)
    settings = args["report"]["hardware"]["settings"]
    settings[GRID] = "on"
    assert len(plan_hybrid(**args)["restore"]) == 2
    settings[GRID] = "off"
    args["proof"] = replace(args["proof"], exclusive=False)
    result = plan_hybrid(**args)
    assert result["blocked"] and not result["commands"] and not result["restore"]
