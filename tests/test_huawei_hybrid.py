"""Plan differences and evidence only. No simulated controller or command transport."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from custom_components.emhass_companion.executor import Decision
from custom_components.emhass_companion.huawei_hybrid import hybrid_diagnostics
from custom_components.emhass_companion.huawei_tou import compile_schedule, preview
from tests.test_huawei_tou import START, ZONE, _preview_site, config, plan


def case(power=-1200, grid=900, slots=1):
    cfg = config()
    p = plan(*([power] * slots))
    p.rows[:] = [replace(row, p_grid=grid) for row in p.rows]
    report = compile_schedule(p, cfg, ZONE)
    row = report["rows"][0]
    return dict(
        report=report,
        config=cfg,
        now=START,
        decision=Decision(action=row["action"], power_w=row["decision_w"], at=START),
    )


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("emma", [False, True])
def test_diagnostics_no_services(monkeypatch, enabled, emma):
    c, states, mode = _preview_site(monkeypatch, [], emma)
    c.control_enabled = enabled
    auto = "maximum_self_consumption" if emma else "maximise_self_consumption"
    states[mode].state = auto
    states[mode].attributes["options"].append(auto)
    args = {"emma_device_id": "target"} if emma else {}
    output = preview(c, **args)["hybrid"]
    assert output["execution_authorized"] is False and "Dry run only" in output["blockers"]
    assert not {"commands", "restore", "estimates", "strategy", "expected_calls"} & output.keys()
    assert set(output["hypothetical"]) == {"periods"}
    states[mode].last_reported = START - timedelta(days=1)
    assert preview(c, **args)["hardware"]["reports"][mode] == "stale"
    states.clear()
    assert preview(c, **args)["hardware"]["actual"] is None
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()


@pytest.mark.parametrize(
    "grid,intent", [(500, "household"), (-500, "site_export"), (None, "unknown_destination")]
)
def test_discharge_destination(grid, intent):
    result = hybrid_diagnostics(**case(1200, grid))
    assert result["intent"] == intent
    assert "not measured" in result["destination_basis"]
    assert not result["execution_authorized"]


def test_midnight_and_stale_decision():
    args = case(slots=4)
    assert args["report"]["periods"] == ["00:00-00:30/1/+", "23:30-24:00/7/+"]
    assert args["report"]["requires_external_expiry"]
    args["now"] = START + timedelta(minutes=15)
    for error in (None, "lost communication"):
        if error:
            args["decision"].at = args["now"]
            args["decision"].error = error
        r = hybrid_diagnostics(**args)
        assert "Companion refused or changed action" in r["blockers"]
        assert not r["execution_authorized"]


@pytest.mark.parametrize("field", ["import_limit_entity", "export_limit_entity"])
def test_phase_cut_and_dynamic_limits(field):
    args = case(slots=4)
    args["decision"].phase_cut_w = 600
    args["decision"].power_w = 600
    result = hybrid_diagnostics(**args)
    assert result["requested_w"] == -1200
    assert result["companion"]["power_w"] == 600
    assert "Companion power constraint" in result["blockers"]
    assert result["hypothetical"]["periods"][0]["slots"] == 1
    args["config"] = replace(
        args["config"], grid=replace(args["config"].grid, **{field: "sensor.test"})
    )
    assert len(hybrid_diagnostics(**args)["hypothetical"]["periods"]) == 4


def test_unsupported_export_and_curtailment():
    args = case(1200, -500, 3)
    args["report"]["battery_export_forbidden"] = True
    assert "battery export prohibited" in hybrid_diagnostics(**args)["blockers"]
    args = case(slots=3)
    args["decision"].curtail = True
    assert "Companion refused or changed action" in hybrid_diagnostics(**args)["blockers"]


def test_grid_permission_and_derating():
    args = case(-3000)
    args["report"].update(grid_charging_forbidden=True, derating=((0.45, 0.25),))
    result = hybrid_diagnostics(**args)
    assert {"PV only", "SOC derating requires verification"} <= set(result["blockers"])
    assert not result["execution_authorized"]


def test_hybrid_dst_blocked_before_planning(monkeypatch):
    c, _, _ = _preview_site(monkeypatch, [])
    c.data.plan = plan(-500, start=datetime(2026, 10, 25, 1, 45, tzinfo=ZONE))
    assert "DST" in preview(c)["blocked"]
    c.hass.services.async_call.assert_not_called()
    c.hass.services.call.assert_not_called()
