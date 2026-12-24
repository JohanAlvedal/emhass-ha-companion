"""Read-only comparison of Huawei observations with the plan and last Companion decision."""

from datetime import datetime, timedelta

from .const import MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE
from .huawei_passive import CHARGE, CUTOFF, DISCHARGE, GRID, representable
from .huawei_periods import behavior, intent, operating_periods


def hybrid_diagnostics(report, config, now, *, battery_id=None, decision=None):
    """Report differences only. Neither cached settings nor a plan establish ownership."""
    selected = (
        decision.batteries.get(battery_id) if decision and battery_id is not None else decision
    )
    periods = operating_periods(report, config, now, decision, selected)
    hw = report.get("hardware", {})
    settings = hw.get("settings", {})
    blockers = [
        "Dry run only",
        "Ownership cannot be established from sensor observations",
        "Local expiry, safe rollback and live protection require independent verification",
    ]
    if not selected:
        blockers.append("Missing current Companion decision")
    if not hw:
        blockers.append("No controller snapshot")
    if hw.get("actual") is None:
        blockers.append("unknown TOU table")
    if hw.get("mode_matches") is None:
        blockers.append("Unknown working mode")
    elif hw["mode_matches"] or (
        settings.get("emma_ess_control_mode")
        if hw.get("target") == "emma_tou_periods"
        else settings.get("storage_working_mode_settings")
    ) not in ("maximum_self_consumption", "maximise_self_consumption"):
        blockers.append("demand-following base mode unconfirmed")
    if hw.get("forced", {}).get("status") != "stopped":
        blockers.append("Unknown or active forced command")
    if hw.get("observation", {}).get("changed"):
        blockers.append("Possible external controller interference")
    if GRID not in settings:
        blockers.append("unknown grid permission")
    result = dict(
        dry_run=True,
        hypothetical=dict(periods=periods),
        execution_authorized=False,
        blockers=blockers,
    )
    step = timedelta(minutes=report["step_minutes"])
    for row in report["rows"]:
        start = datetime.fromisoformat(row["start"])
        if start <= now < start + step:
            break
    else:
        blockers.append("Outside plan")
        return result

    action = row["action"]
    result.update(
        action=action,
        intent=intent(row),
        requested_w=row["requested_w"],
        scheduled_grid_w=row["grid_w"],
        destination_basis="Site grid balance only. PV may contribute to export. The battery destination is not measured.",
        slot_end=(start + step).isoformat(),
        behavior=behavior(row, hw),
    )
    blockers.extend(periods[0]["issues"])
    if selected:
        result["companion"] = dict(
            action=selected.action,
            power_w=selected.power_w,
            phase_cut_w=selected.phase_cut_w,
            refused=bool(selected.error or getattr(selected, "safety_refusal", False)),
        )
    if settings.get(GRID) == "on" and report["grid_charging_forbidden"]:
        blockers.append("Grid permission conflicts with PV-only charging")
    if action == MODE_IDLE:
        cap = settings.get(DISCHARGE)
        result["hold_comparison"] = dict(
            grid_off=settings[GRID] == "off" if GRID in settings else None,
            discharge_zero=cap == 0 if cap is not None else None,
            strict_idle=False,
        )
        bounds = hw.get("number_ranges", {}).get(DISCHARGE, {})
        if cap is None or any(representable(x, bounds) is False for x in (0, cap)):
            blockers.append("unknown or unrepresentable discharge setting")
    elif action in (MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE):
        charging = action == MODE_FORCE_CHARGE
        limit = settings.get(CHARGE if charging else DISCHARGE)
        rated = settings.get(
            "storage_maximum_charge_power" if charging else "storage_maximum_discharge_power"
        )
        if (
            limit is None
            or row["decision_w"] > limit
            or (rated is not None and row["decision_w"] > rated)
        ):
            blockers.append("unknown or insufficient configured power")
        soc = settings.get("storage_state_of_capacity")
        if charging and soc is not None and CUTOFF in settings and soc >= settings[CUTOFF]:
            blockers.append("observed grid charge cutoff reached")
        service = "forcible_charge" if charging else "forcible_discharge"
        if hw.get("registered", {}).get(service) is False:
            blockers.append(f"unregistered {service}")
    return result
