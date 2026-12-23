"""Huawei read-only schedule projections and hardware comparisons."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from custom_components.emhass_companion import huawei_tou as tou
from custom_components.emhass_companion.configuration import EmhassConfig, ProfileSelection
from custom_components.emhass_companion.fleet import Battery, Inverter, Topology, request_snapshot
from custom_components.emhass_companion.models import BatteryConfig, FleetRow, Plan, PlanRow

START = datetime(2026, 1, 4, 22, 30, tzinfo=UTC)
ZONE = ZoneInfo("Europe/Stockholm")


def config(size=4000, step=15):
    return EmhassConfig(
        url="",
        time_step_minutes=step,
        inverter=ProfileSelection(options={"battery_device": "target"}),
        battery=BatteryConfig(
            enabled=True,
            capacity_wh=size * 2,
            charge_power_max_w=size,
            discharge_power_max_w=size,
            self_consume_threshold_w=100,
        ),
    )


def plan(*powers, start=START, step=15):
    return Plan(
        start,
        "1",
        [
            PlanRow(start + timedelta(minutes=i * step), p_batt=w, p_grid=900, soc=0.5)
            for i, w in enumerate(powers)
        ],
    )


@pytest.mark.parametrize("size,step", [(800, 5), (3200, 15), (12000, 30)])
def test_sizes_and_limits(size, step):
    report = tou.compile_schedule(
        plan(-size, -2 * size, step=step), config(size, step), ZoneInfo("UTC")
    )
    assert report["capacity_wh"] == size * 2
    assert len(report["periods"]) == 1
    row = report["rows"][1]
    assert row["requested_w"] == -2 * size and row["decision_w"] == size
    assert "exceeds" in str(row["differences"])
    assert not report["exact"]


def test_midnight_and_actions():
    p = plan(-500, -600, -500, 0, 700, 400)
    p.rows[-1] = replace(p.rows[-1], p_grid=0, p_pv_curtailment=100, soc=1.1)
    report = tou.compile_schedule(p, config(), ZONE)
    assert report["periods"] == ["00:00-00:15/1/+", "00:45-01:00/1/-", "23:30-24:00/7/+"]
    assert [r["direction"] for r in report["rows"]] == ["+", "+", "+", None, None, "-"]
    for row, text in zip(
        report["rows"][3:], ["idle", "Forced discharge", "Curtailment"], strict=True
    ):
        assert text in str(row["differences"])
    assert "SOC outside" in str(report["rows"][-1])


def test_group_weekdays():
    p = plan(*([-600] + [0] * 23 + [-700]), step=60, start=START.replace(minute=0))
    assert tou.compile_schedule(p, config(step=60), ZONE)["periods"] == ["23:00-24:00/17/+"]


@pytest.mark.parametrize("count", [14, 15])
def test_maximum_no_truncation(count):
    result = tou.compile_schedule(plan(*([-500, 0] * count)), config(), ZONE)
    assert len(result["periods"]) == count
    assert bool(result["blocked"]) == (count > 14)


@pytest.mark.parametrize(
    "start", ["2026-03-29T00:45+00:00", "2026-10-25T00:00+00:00", "2026-10-25T01:15+00:00"]
)
def test_dst_blocked(start):
    with pytest.raises(ValueError, match="DST"):
        tou.compile_schedule(plan(-500, start=datetime.fromisoformat(start)), config(), ZONE)


@pytest.mark.parametrize(
    "p",
    [
        plan(),
        plan(None),
        plan(float("nan")),
        plan(0, 0, step=30),
        plan(0, start=START.replace(tzinfo=None)),
        plan(0, start=START.replace(second=1)),
    ],
)
def test_invalid(p):
    with pytest.raises(ValueError):
        tou.compile_schedule(p, config(), ZONE)


def test_fleet_by_id():
    topology = Topology(
        inverters=tuple(
            Inverter.new_ac_coupled(id=i, name=i, ac_output_max_w=3000) for i in ("a", "b")
        ),
        batteries=tuple(
            Battery(
                id=i,
                inverter_id=i,
                capacity_wh=7000,
                charge_power_max_w=3000,
                discharge_power_max_w=3000,
            )
            for i in ("a", "b")
        ),
    )
    p = plan(-2200)
    p.rows[0] = replace(
        p.rows[0], fleet=FleetRow({"a": -700, "b": -1500}, {"a": 0.4, "b": 0.8}, {}, {}, {}, {})
    )
    with pytest.raises(ValueError, match="mismatch"):
        tou.compile_schedule(p, config(), ZONE, topology=topology, battery_id="b")
    p = replace(p, snapshot=request_snapshot(topology))
    row = tou.compile_schedule(p, config(), ZONE, topology=topology, battery_id="b")["rows"][0]
    assert (row["requested_w"], row["soc"]) == (-1500, 0.8)
    p.rows[0] = replace(p.rows[0], fleet=replace(p.rows[0].fleet, opposing_flow_w=700))
    with pytest.raises(ValueError, match="Opposing"):
        tou.compile_schedule(p, config(), ZONE, topology=topology, battery_id="b")


def _preview_site(monkeypatch, actual, emma=False):
    target = tou._EMMA if emma else tou._TOU
    mode = "emma_ess_control_mode" if emma else "storage_working_mode_settings"
    states = {
        target: NS(
            last_reported=START,
            state=str(len(actual)),
            attributes={f"Period {i}": v for i, v in enumerate(actual, 1)},
        ),
        mode: NS(
            last_reported=START,
            state="other",
            attributes={"options": ["other", "time_of_use" if emma else "time_of_use_luna2000"]},
        ),
    }
    states["storage_maximum_charging_power"] = NS(state="1000", last_reported=START)
    monkeypatch.setattr(tou.dt_util, "utcnow", lambda: START)
    entries = [NS(platform="huawei_solar", translation_key=k, entity_id=k) for k in states]
    monkeypatch.setattr(tou.er, "async_get", lambda hass: {"target": entries})
    monkeypatch.setattr(
        tou.er, "async_entries_for_device", lambda registry, device: registry[device]
    )
    monkeypatch.setattr(tou, "build_topology_from_entry", lambda entry: Topology())
    hass = NS(
        config=NS(time_zone=str(ZONE)),
        states=NS(get=states.get),
        services=NS(
            has_service=lambda domain, service: True,
            async_call=Mock(side_effect=AssertionError),
            call=Mock(side_effect=AssertionError),
        ),
    )
    c = NS(
        hass=hass,
        config=config(),
        config_entry=None,
        data=NS(plan=plan(-800, -900)),
        plan_is_stale=False,
        plan_is_degraded=False,
        blind_sources=[],
        control_enabled=False,
    )
    return c, states, mode


@pytest.mark.parametrize(
    "actual,expected",
    [
        (["23:45-24:00/7/+", "23:30-23:45/7/+"], 0),
        (["23:30-24:00/7/-"], 1),
        ([], 1),
        (["bad"], None),
        (["23:30-24:00/7/+"] * 2, None),
        (["23:30-24:30/7/+"], None),
    ],
)
@pytest.mark.parametrize("emma", [True, False])
def test_read_only(monkeypatch, actual, expected, emma):
    c, states, mode = _preview_site(monkeypatch, actual, emma)
    target = tou._EMMA if emma else tou._TOU
    report = tou.preview(c, emma_device_id="target" if emma else None)
    assert report["expected_tou_sets"] == expected
    assert report["hardware_writes"] == 0
    assert report["hardware"]["target"] == target
    assert report["hardware"]["mode_matches"] is False
    states[mode].state = "unavailable"
    assert tou.preview(c, emma_device_id="target" if emma else None)["expected_tou_sets"] is None

    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()


def test_stale_no_reads():
    assert tou.preview(NS(data=NS(plan=plan(-500)), plan_is_stale=True))["blocked"]


@pytest.mark.parametrize("power", [0, 900])
def test_no_native_window(power):
    result = tou.compile_schedule(plan(power), config(), ZONE)
    assert result["blocked"] and not result["periods"] and len(result["rows"]) == 1


def test_long_horizon():
    with pytest.raises(ValueError, match="weekly"):
        tou.compile_schedule(plan(*([-500] * 169), step=60), config(step=60), ZONE)


def test_midnight_within_slot():
    p = plan(-500, start=START.replace(minute=50), step=20)
    assert tou.compile_schedule(p, config(step=20), ZONE)["periods"] == [
        "00:00-00:10/1/+",
        "23:50-24:00/7/+",
    ]


def test_unavailable_sensor():
    assert tou._actual(NS(state="unavailable")) is None
    assert tou._actual(NS(state="2", attributes={"Period 1": "00:00-01:00/1/+"})) is None


@pytest.mark.parametrize(
    "start", [datetime(2026, 3, 29, 2, 15, tzinfo=ZONE), datetime(2026, 10, 25, 1, 45, tzinfo=ZONE)]
)
def test_invalid_local_start_or_ambiguous_end(start):
    with pytest.raises(ValueError, match="DST"):
        tou.compile_schedule(plan(-800, start=start), config(), ZONE)


def test_weekly_recurrence_across_clock_change():
    start = datetime(2026, 3, 22, 10, tzinfo=UTC)
    result = tou.compile_schedule(plan(0, -500, start=start), config(), ZONE)
    assert result["valid_from"] == start.isoformat()
    assert result["valid_until_exclusive"] == "2026-03-22T10:30:00+00:00"
    assert result["first_recurrence"] == "2026-03-29T11:15:00+02:00"
    assert result["requires_external_expiry"] and result["recurring_charge_possible"]


def test_nonexistent_weekly_recurrence():
    result = tou.compile_schedule(
        plan(-500, start=datetime(2026, 3, 22, 1, 15, tzinfo=UTC)), config(), ZONE
    )
    assert result["first_recurrence"] is None and result["recurrence_dst_uncertain"]


@pytest.mark.parametrize("age,status", [(31, "stale"), (-1, "unknown"), (None, "unknown")])
def test_untrusted_report(monkeypatch, age, status):
    c, states, _ = _preview_site(monkeypatch, ["23:30-24:00/7/+"])
    states[tou._TOU].last_reported = None if age is None else START - timedelta(minutes=age)
    result = tou.preview(c)
    assert result["hardware"]["reports"][tou._TOU] == status
    assert result["schedule_matches"] is None and result["expected_tou_sets"] is None


@pytest.mark.parametrize(
    "attrs", [None, {}, {"options": None}, {"options": "time_of_use_luna2000"}]
)
def test_unknown_mode(monkeypatch, attrs):
    c, states, mode = _preview_site(monkeypatch, [])
    states[mode].attributes = attrs
    result = tou.preview(c)
    assert result["hardware"]["mode_matches"] is None
    assert result["expected_tou_sets"] is None


def test_matching_schedule_does_not_confirm_power(monkeypatch):
    c, states, _ = _preview_site(monkeypatch, ["23:30-24:00/7/+"])
    c.control_enabled = True
    assert tou.preview(c)["power_matches"] is None
    c.data.plan = plan(-1500, -1200)
    result = tou.preview(c)
    assert result["schedule_matches"] and result["expected_tou_sets"] == 0
    assert result["power_matches"] is False and not result["control_ready"]
    states[tou._TOU].attributes = None
    assert tou.preview(c)["schedule_matches"] is None
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()


@pytest.mark.parametrize("device", ["battery_device", "inverter_device", "emma_device"])
def test_shared_controller(device):
    topology = Topology(
        inverters=tuple(
            Inverter(id=i, name=i, control_profile_options={device: "same"}) for i in "ab"
        ),
        batteries=tuple(Battery(id=i, inverter_id=i) for i in "ab"),
    )
    with pytest.raises(ValueError, match="Shared Huawei"):
        tou.compile_schedule(plan(-500), config(), ZONE, topology=topology, battery_id="a")


def test_shared_inverter_and_emma(monkeypatch):
    topology = Topology(
        inverters=tuple(Inverter(id=i, name=i) for i in "ab"),
        batteries=tuple(Battery(id=i, inverter_id="a") for i in "ab"),
    )
    with pytest.raises(ValueError, match="one command channel"):
        tou.compile_schedule(plan(-500), config(), ZONE, topology=topology, battery_id="a")
    c, _, _ = _preview_site(monkeypatch, [], True)
    monkeypatch.setattr(tou, "build_topology_from_entry", lambda entry: topology)
    assert "EMMA" in tou.preview(c, emma_device_id="target", battery_id="a")["blocked"]


def test_constraints_are_visible():
    cfg = config()
    cfg = replace(cfg, battery=replace(cfg.battery, no_charge_from_grid=True, dynamic_enabled=True))
    p = plan(-800)
    p.rows[0] = replace(p.rows[0], soc=None, p_grid=None)
    result = tou.compile_schedule(p, cfg, ZONE)
    assert result["grid_charging_forbidden"] and result["ramp_limits"]
    differences = str(result["rows"][0]["differences"])
    assert "Missing planned SOC" in differences and "PV-only" in differences
    assert "Missing grid" in differences


def test_expired_horizon_even_with_recent_coordinator_success(monkeypatch):
    c, _, _ = _preview_site(monkeypatch, [])
    c.data.plan = plan(-500, start=START - timedelta(minutes=15))
    result = tou.preview(c)
    assert "validity" in result["blocked"] and result["expected_tou_sets"] is None


def test_stale_power_report_does_not_override_schedule(monkeypatch):
    c, states, _ = _preview_site(monkeypatch, ["23:30-24:00/7/+"])
    c.data.plan = plan(-1500, -1200)
    states["storage_maximum_charging_power"].last_reported = START - timedelta(days=1)
    result = tou.preview(c)
    assert result["power_matches"] is None and result["schedule_matches"]


def test_runtime_preview_is_huawei_only(monkeypatch):
    from custom_components.emhass_companion.diagnostics import _runtime_section

    c, _, _ = _preview_site(monkeypatch, ["23:30-24:00/7/+"])
    entry = NS(runtime_data=NS(executor=NS(last_decision=None)))
    c.config_entry = entry

    def snapshot(key):
        c.config = replace(c.config, inverter=replace(c.config.inverter, key=key))
        return _runtime_section(c, entry)

    spy = Mock(wraps=tou.preview)
    monkeypatch.setattr(tou, "preview", spy)
    baseline = snapshot(None)
    assert "huawei_tou" not in baseline
    assert snapshot("inverter/fronius_gen24_native") == baseline
    spy.assert_not_called()
    report = snapshot("inverter/huawei_sun2000")
    spy.assert_called_once_with(c)
    assert report.pop("huawei_tou")["schedule_matches"] is True
    assert report == baseline
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()

    spy.side_effect = ValueError("preview failed")
    report = snapshot("inverter/huawei_sun2000")
    assert report.pop("huawei_tou") == {"error": "preview failed"}
    assert report == baseline
