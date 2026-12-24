"""Group plan rows for display only. Periods do not confer permission or extend timers."""

from datetime import datetime, timedelta

from .const import MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE, MODE_SELF_CONSUME
from .huawei_passive import POWER
from .models import BatteryConfig


def intent(row):
    if row["action"] == MODE_FORCE_DISCHARGE:
        grid = row["grid_w"]
        if grid is None:
            return "unknown_destination"
        return "site_export" if grid < 0 else "household"
    return {MODE_IDLE: "hold", MODE_SELF_CONSUME: "self_consume", MODE_FORCE_CHARGE: "charge"}[
        row["action"]
    ]


def operating_periods(report, config, now, decision, selected):
    """Group identical requirements only. Each slot still needs its own live safety check."""
    step = timedelta(minutes=report["step_minutes"])
    groups = []
    prior = None
    battery = BatteryConfig(
        charge_power_max_w=report["charge_limit_w"], charge_power_derating=report["derating"]
    )
    for row in report["rows"]:
        start = datetime.fromisoformat(row["start"])
        end = start + step
        if end <= now:
            continue
        action = row["action"]
        power = row["decision_w"]
        issues = []
        soc = row["soc"]
        lo, hi = report["soc_limits"]
        if soc is None or not lo <= soc <= hi:
            issues.append("unknown or invalid SOC")
        if (
            row["grid_w"] is None
            or not report["static_grid_limits_w"][0]
            <= row["grid_w"]
            <= report["static_grid_limits_w"][1]
        ):
            issues.append("unknown or invalid grid balance")
        if (
            action == MODE_FORCE_CHARGE
            and soc is not None
            and power > battery.charge_power_at_soc(soc)
        ):
            issues.append("SOC derating requires verification")
        if (
            action == MODE_FORCE_DISCHARGE
            and report["battery_export_forbidden"]
            and row["grid_w"] is not None
            and row["grid_w"] < 0
        ):
            issues.append("battery export prohibited")
        if soc is not None and (
            (action == MODE_FORCE_CHARGE and soc >= hi)
            or (action == MODE_FORCE_DISCHARGE and soc <= lo)
        ):
            issues.append("planned SOC at directional limit")
        if action == MODE_IDLE and soc is not None and soc >= hi:
            issues.append("PV charge headroom unavailable")
        if row["curtail_w"]:
            issues.append("curtailment")
        if action == MODE_FORCE_CHARGE and report["grid_charging_forbidden"]:
            issues.append("PV only")
        if action in (MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE) and abs(row["requested_w"]) != power:
            issues.append("power clipped")
        if start <= now and decision:
            if (
                not decision.at
                or decision.at.utcoffset() is None
                or not start <= decision.at <= now
                or decision.error
                or decision.curtail
                or not selected
                or selected.action != action
                or selected.error
                or getattr(selected, "safety_refusal", False)
            ):
                issues.append("Companion refused or changed action")
            elif selected.phase_cut_w or selected.power_w != power:
                issues.append("Companion power constraint")
        key = (
            action,
            power,
            row["requested_w"],
            soc,
            row["grid_w"],
            row["hybrid_ac_w"],
            row["load_w"],
            row["pv_w"],
        )
        # Dynamic constraints may change without any change in a plan row.
        if (
            issues
            or report["ramp_limits"]
            or config.grid.phase_entities
            or config.grid.import_limit_entity
            or config.grid.export_limit_entity
        ):
            key = None
        if key is not None and prior == key and groups[-1]["end"] == start.isoformat():
            groups[-1]["end"] = end.isoformat()
            groups[-1]["slots"] += 1
        else:
            groups.append(
                dict(
                    start=max(start, now).isoformat(),
                    end=end.isoformat(),
                    slots=1,
                    intent=intent(row),
                    watts=power,
                    issues=issues,
                )
            )
        prior = key
    return groups


def behavior(row, hw):
    # Huawei storage power is positive charging. No polarity inference for EMMA.
    watts = hw.get("settings", {}).get(POWER)
    if watts is None:
        return None
    mismatch = (
        (row["action"] == MODE_IDLE and watts < 0)
        or (row["action"] == MODE_FORCE_CHARGE and watts < 0)
        or (row["action"] == MODE_FORCE_DISCHARGE and watts > 0)
    )
    return dict(
        observed_emhass_w=-watts,
        direction_conflict=mismatch,
        explanation="Single sample relative to the plan. Neither ownership nor cause is known.",
    )
