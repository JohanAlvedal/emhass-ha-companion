"""Read-only Huawei alternatives. No HA service client, state store or control registration.

SEM's Huawei adapter and scheduled charging automation (Henrik1986/sem-energy-manager
18ebe0e) inspired the fixed-window comparison. This model never installs that window.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import floor, isfinite

from .const import (
    COMMAND_REFRESH_FRACTION,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    MODE_IDLE,
    MODE_SELF_CONSUME,
)
from .fleet import shared_actuator_errors
from .huawei_passive import CHARGE as _CHARGE
from .huawei_passive import DISCHARGE as _DISCHARGE
from .huawei_passive import GRID as _GRID
from .huawei_passive import representable
from .huawei_periods import behavior, hypothetical
from .huawei_periods import intent as _intent
from .models import BatteryConfig
from .payload import resolve_grid_limit

_FIXED = ["00:00-23:59/1234567/+"]
_TIMED = {MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE}


@dataclass(frozen=True)
class VerifiedSlot:
    """Offline evidence for one physical controller and slot, never inferred from HA settings.

    Headroom values are independently verified safe battery-side watts after site loads,
    PV, conversion losses, phase protection and shared inverter constraints. The deadline
    bounds the evidence, not the configuration polling interval. None means unknown.
    """

    start: datetime
    valid_until: datetime
    exclusive: bool
    capabilities: frozenset[str]
    override: str | None  # "none" or the confirmed active command
    soc: float | None = None
    phase_w: float | None = None
    inverter_w: float | None = None
    grid_w: float | None = None
    import_limit_w: float | None = None
    export_limit_w: float | None = None
    battery_id: str | None = None
    override_w: float | None = None
    expires: datetime | None = None


def _watts(value):
    try:
        watts = float(value)
    except (TypeError, ValueError):
        return None
    return watts if isfinite(watts) and watts >= 0 else None


def _existing(rows, step, profile, options):
    """Cold ledger, one evaluation per row, battery axis only, no retries."""
    if not profile or not profile.is_builtin or not options.get("battery_device"):
        return None
    control = profile.control_for(options)
    refresh = control["duration_min"] * COMMAND_REFRESH_FRACTION
    last = last_action = None
    last_power = 0
    count = 0
    for i, row in enumerate(rows):
        action = row["action"] if profile.defines(row["action"]) else MODE_SELF_CONSUME
        power = row["decision_w"]
        if last is not None:
            age = (i - last) * step
            if age * 60 < control["min_write_interval_s"] or (
                action == last_action
                and abs(power - last_power) < control["deadband_w"]
                and age < refresh
            ):
                continue
        count += 1 + bool(options.get("grid_charge_switch"))
        last, last_action, last_power = i, action, power
    return count


def _hybrid_count(rows, settings):
    """Conditional scenario. Each hold is restored at slot expiry, never assumed to persist."""
    grid = settings.get(_GRID)
    cap = _watts(settings.get(_DISCHARGE))
    count = 0
    for row in rows:
        action = row["action"]
        if grid not in ("on", "off"):
            return None
        if action == MODE_IDLE:
            if cap is None:
                return None
            count += 2 * (int(grid == "on") + int(cap != 0))
        elif action in _TIMED:
            charging = action == MODE_FORCE_CHARGE
            if not _watts(settings.get(_CHARGE if charging else _DISCHARGE)):
                return None
            if (grid == "on") != charging:
                return None
            count += 1
        elif grid != "off" or not cap:
            return None
    return count


def _automatic(hw):
    if hw.get("target") == "emma_tou_periods":
        return hw["settings"].get("emma_ess_control_mode") == "maximum_self_consumption"
    return (
        hw.get("target") == "storage_huawei_luna2000_time_of_use_charging_and_discharging_periods"
        and hw["settings"].get("storage_working_mode_settings") == "maximise_self_consumption"
    )


def _comparison(report, profile, options):
    rows = report["rows"]
    hw = report.get("hardware", {})
    mode = hw.get("mode_matches")
    actual = hw.get("actual")
    fixed = native = hybrid = None
    settings = hw.get("settings", {})
    automatic = mode is False and _automatic(hw)
    if rows and automatic and actual is not None:
        hybrid = _hybrid_count(rows, settings)
        if report["grid_charging_forbidden"] and any(
            r["action"] == MODE_FORCE_CHARGE for r in rows
        ):
            hybrid = None
    if (
        mode is not None
        and actual is not None
        and hw.get("tou_option")
        and hw.get("service_registered")
    ):
        if report["expected_tou_sets"] is not None:
            native = report["expected_tou_sets"] + int(not mode)
        if automatic and any(r["action"] == MODE_FORCE_CHARGE for r in rows):
            fixed = int(actual != _FIXED)
            for row in rows:
                charging = row["action"] == MODE_FORCE_CHARGE
                fixed += int(mode != charging)
                mode = charging
            fixed += int(mode)  # return to self-consumption
    # SEM's cheap-period automation also sets and resets the discharge ceiling.
    # This is a lower bound excluding any site-specific permission or export changes.
    sem = None
    if automatic and actual is not None and rows:
        holds = sum(
            row["action"] == MODE_IDLE and (i == 0 or rows[i - 1]["action"] != MODE_IDLE)
            for i, row in enumerate(rows)
        )
        cap = _watts(settings.get(_DISCHARGE))
        if (
            not all(row["action"] == MODE_FORCE_DISCHARGE for row in rows)
            and (not holds or cap is not None)
            and (fixed is not None or all(row["action"] != MODE_FORCE_CHARGE for row in rows))
        ):
            sem = (fixed or 0) + (2 * holds if cap else 0)
    timed = sum(row["action"] in _TIMED for row in rows)
    return dict(
        existing=_existing(rows, report["step_minutes"], profile, options),
        native_tou_setup=native,
        sem_fixed_window_and_mode=fixed,
        sem_window_mode_and_hold=sem,
        sem_scope="Fixed charge window, mode transitions and discharge hold only. No forced discharge, export, permission changes or watt tracking.",
        timed_slots=timed,
        hybrid_if_verified=hybrid,
        basis="Logical calls over the remaining horizon. Existing uses a cold ledger and one evaluation per row. TOU counts table and mode only. Timed assumes one locally expiring command per forced slot. Phase 2B.1 assumes matching permissions and per-slot hold restoration. Optimized includes permission changes and conditional session restoration. Excludes retries, curtailment and fault recovery.",
        modbus_writes=None,
    )


def _grid_blocker(row, config, proof):
    grid = config.grid
    for entity, limit in (
        (grid.import_limit_entity, proof.import_limit_w),
        (grid.export_limit_entity, proof.export_limit_w),
    ):
        if (entity or limit is not None) and _watts(limit) is None:
            return "Dynamic grid limit unavailable"
    imp = resolve_grid_limit(proof.import_limit_w, grid.import_max_w)
    exp = resolve_grid_limit(proof.export_limit_w, grid.export_max_w)
    if row["action"] == MODE_FORCE_CHARGE and imp == 0:
        return "Grid import disabled"
    if row["grid_w"] is None or not -exp <= row["grid_w"] <= imp:
        return "Grid exchange unknown or outside site limits"
    return None


def _timed(row, report, config, decision, proof, settings, minutes, inverter):
    action = row["action"]
    charge = action == MODE_FORCE_CHARGE
    if not {action, "local_expiry", "safe_reversion", "local_guard"} <= proof.capabilities:
        return "Unverified timed command or local expiry"
    if _intent(row) not in proof.capabilities:
        return "Unverified power destination"
    if _intent(row) == "unknown_destination":
        return "Unknown discharge destination"
    if not charge and _intent(row) == "site_export" and report["battery_export_forbidden"]:
        return "Battery export prohibited"
    if not charge and _intent(row) == "household" and "no_export" not in proof.capabilities:
        return "Household discharge requires local export prevention"
    if not charge and settings.get(_GRID) != "off":
        return "Grid charging must be confirmed off"
    if charge and (report["grid_charging_forbidden"] or settings.get(_GRID) != "on"):
        return "Grid charging is forbidden or not confirmed enabled"
    low, high = report["soc_limits"]
    if (
        proof.soc is None
        or not low <= proof.soc <= high
        or (charge and proof.soc >= high)
        or (not charge and proof.soc <= low)
    ):
        return "Missing or limiting SOC"
    cutoff = settings.get("storage_grid_charge_cutoff_state_of_charge")
    if charge and cutoff is not None and proof.soc * 100 >= cutoff:
        return "Grid charge cutoff reached"
    if row["soc"] is None or not low <= row["soc"] <= high:
        return "Missing or invalid planned SOC"
    if report["ramp_limits"] and "ramp" not in proof.capabilities:
        return "Ramp constraint unverified"
    limits = [
        proof.phase_w,
        proof.inverter_w,
        proof.grid_w,
        decision.power_w,
        row["decision_w"],
        settings.get(_CHARGE if charge else _DISCHARGE),
    ]
    rated = settings.get(
        "storage_maximum_charge_power" if charge else "storage_maximum_discharge_power"
    )
    if rated is not None:
        limits.append(rated)
    ac = inverter.ac_input_max_w if charge else inverter.ac_output_max_w
    if _watts(ac) is None:
        return "Invalid inverter limit"
    if ac > 0:
        limits.append(ac)
    if any(_watts(x) is None for x in limits):
        return "Missing phase, inverter, grid or battery limit"
    battery = BatteryConfig(
        charge_power_max_w=report["charge_limit_w"], charge_power_derating=report["derating"]
    )
    limit = battery.charge_power_at_soc(proof.soc) if charge else report["discharge_limit_w"]
    watts = floor(min(limit, *(float(x) for x in limits)))
    if watts <= 0 or minutes < 1:
        return "Insufficient safe power or remaining whole minutes"
    return dict(operation=action, watts=watts, duration_min=min(1440, minutes))


def _transition(
    report,
    config,
    now,
    *,
    battery_id=None,
    topology=None,
    decision=None,
    proof: VerifiedSlot | None = None,
):
    """Compare alternatives and project only the current transition. Never queue future work."""
    result = dict(
        dry_run=True,
        commands=[],
        restore=[],
        expected_calls=None,
        # Each intent is conditional on a fresh re-evaluation at its own boundary.
        horizon=[
            dict(start=r["start"], intent=_intent(r), decision_w=r["decision_w"])
            for r in report["rows"]
        ],
        recovery="On restart, lost communication or changed ownership, discard proposals. Re-read state and replan. Never replay a failed step. Persistent changes require verified local rollback.",
        alternatives={
            "fixed": "SEM 00:00-23:59 charge window, mode changes and external stop. Last minute uncovered. Loss of HA may leave recurring charging.",
            "native": "Weekly direction only. No slot watt target or local end date. Preserve the existing table.",
            "timed": "Power request with local duration. Require verified expiry and return mode. A failed refresh can interrupt the plan.",
            "hold": "Grid charging off, discharge ceiling zero. PV may charge. Not strict idle. Requires verified firmware and local rollback.",
        },
    )

    def blocked(reason):
        return {**result, "blocked": reason}

    step = timedelta(minutes=report["step_minutes"])
    for row in report["rows"]:
        start = datetime.fromisoformat(row["start"])
        if start <= now < start + step:
            break
    else:
        return blocked("Outside plan")
    end = start + step
    action = row["action"]
    result.update(
        action=action,
        intent=_intent(row),
        requested_w=row["requested_w"],
        scheduled_grid_w=row["grid_w"],
        destination_basis="Site grid balance only. PV may contribute to export. The battery destination is not measured.",
        slot_end=end.isoformat(),
        strategy="timed" if action in _TIMED else _intent(row),
    )
    result["checks"] = {
        MODE_FORCE_CHARGE: [
            "Confirm permitted source and phase headroom",
            "Bound power and duration",
            "Verify local reversion",
        ],
        MODE_FORCE_DISCHARGE: [
            "Confirm destination and export limit",
            "Bound power and duration",
            "Verify local reversion",
        ],
        MODE_IDLE: [
            "Capture original settings",
            "Block grid charging",
            "Verify zero discharge ceiling",
            "Restore owned changes in reverse order",
        ],
        MODE_SELF_CONSUME: [
            "Confirm demand-following mode",
            "Verify no timed override or residual hold",
        ],
    }[action]
    if report["blocked"] and report["periods"]:
        return blocked(report["blocked"])
    hw = report.get("hardware", {})
    settings = hw.get("settings", {})
    # Desired states are comparisons only. No target IDs or service payloads are exported.
    if action == MODE_IDLE:
        result["hold_comparison"] = {
            "grid_off": settings[_GRID] == "off" if settings.get(_GRID) in ("on", "off") else None,
            "discharge_zero": _watts(settings.get(_DISCHARGE)) == 0
            if _watts(settings.get(_DISCHARGE)) is not None
            else None,
            "strict_idle": False,
        }
    if hw.get("target") is None or hw.get("actual") is None:
        return blocked("Missing or stale controller state")
    native = (
        hw.get("mode_matches") is True
        and report["schedule_matches"] is True
        and action == MODE_SELF_CONSUME
    )
    if not native and (hw.get("mode_matches") is not False or not _automatic(hw)):
        return blocked("Unknown or incompatible working mode. Do not overwrite another schedule")
    selected = (
        decision.batteries.get(battery_id) if decision and battery_id is not None else decision
    )
    if selected:
        result["companion"] = dict(
            action=selected.action,
            power_w=selected.power_w,
            phase_cut_w=selected.phase_cut_w,
            refused=bool(selected.error or getattr(selected, "safety_refusal", False)),
        )
    inverter = config.hybrid_inverter
    if battery_id is not None:
        if not topology or shared_actuator_errors(topology):
            return blocked("Shared or unknown fleet controller")
        battery = next((b for b in topology.batteries if b.id == battery_id), None)
        inverter = topology.inverter_by_id(battery.inverter_id) if battery else None
        if not inverter or inverter.control_profile != "inverter/huawei_sun2000":
            return blocked("Unresolved Huawei battery")
        if hw["target"] == "emma_tou_periods" and len(topology.batteries) > 1:
            return blocked("Unresolved EMMA ownership")
    if hw.get("observation", {}).get("changed"):
        return blocked("Settings changed externally; reconcile before projecting")
    if not proof or proof.exclusive is not True:
        return blocked("Exclusive ownership and live safety evidence unverified")
    if (
        proof.battery_id != battery_id
        or proof.start != start
        or proof.valid_until.utcoffset() is None
        or now >= proof.valid_until
    ):
        return blocked("Stale safety evidence")
    if (
        not decision
        or decision.error
        or not decision.at
        or decision.at.utcoffset() is None
        or not start <= decision.at <= now
        or decision.curtail
        or row["curtail_w"]
    ):
        return blocked("Companion decision missing, changed or constrained")
    decision = selected
    if (
        not decision
        or decision.error
        or getattr(decision, "safety_refusal", False)
        or decision.action != action
    ):
        return blocked("Companion decision missing, changed or constrained")
    if native:
        if "native_demand" not in proof.capabilities or report["recurring_charge_possible"]:
            return blocked("Unverified recurring schedule")
        result["strategy"] = "reuse_native"
    if proof.override is None:
        return blocked("Unknown override state")
    if decision.phase_cut_w and action != MODE_FORCE_CHARGE:
        return blocked("Phase intervention requires independent verification")
    if action != MODE_SELF_CONSUME and (reason := _grid_blocker(row, config, proof)):
        return blocked(reason)
    if action == MODE_IDLE and any(
        not _watts(x) for x in (proof.phase_w, proof.grid_w, proof.inverter_w)
    ):
        return blocked("Unknown hold safety limits")
    summary = hw.get("forced", {})
    if summary.get("status") in ("charging", "discharging") and (
        proof.override != ("force_charge" if summary["status"] == "charging" else "force_discharge")
        or proof.override_w != summary.get("power_w")
    ):
        return blocked("Conflicting forced-command readback")
    if action in _TIMED:
        service = "forcible_charge" if action == MODE_FORCE_CHARGE else "forcible_discharge"
        if hw.get("registered", {}).get(service) is False:
            return blocked("Timed service unavailable")
        command = _timed(
            row,
            report,
            config,
            decision,
            proof,
            settings,
            int((min(end, proof.valid_until) - now).total_seconds() // 60),
            inverter,
        )
        if isinstance(command, str):
            return blocked(command)
        if proof.override == "none":
            result["commands"] = [command]
        elif not (
            proof.override == action
            and proof.override_w == command["watts"]
            and proof.expires
            and proof.expires.utcoffset() is not None
            and now < proof.expires <= min(end, proof.valid_until)
        ):
            return blocked("Conflicting override. Wait for verified expiry and re-evaluate")
        else:
            result["recheck_at"] = proof.expires.isoformat()
    elif proof.override != "none":
        return blocked("Wait for verified override expiry")
    elif action == MODE_IDLE:
        cap = _watts(settings.get(_DISCHARGE))
        grid = settings.get(_GRID)
        if (
            cap is None
            or grid not in ("on", "off")
            or not {"hold", "local_rollback", "local_guard"} <= proof.capabilities
        ):
            return blocked("Hold settings or local rollback unverified")
        if proof.soc is None or not report["soc_limits"][0] <= proof.soc < report["soc_limits"][1]:
            return blocked("PV charging headroom unverified")
        if grid == "on" and "restore_grid" not in proof.capabilities:
            return blocked("Grid permission restoration unverified")
        if grid == "on" and report["grid_charging_forbidden"]:
            return blocked("Cannot safely restore grid permission")
        bounds = hw.get("number_ranges", {}).get(_DISCHARGE, {})
        if any(representable(value, bounds) is False for value in (0, cap)):
            return blocked("Unsupported hold or restoration resolution")
        for key, before, after in ((_GRID, grid, "off"), (_DISCHARGE, cap, 0)):
            if before != after:
                result["commands"].append(dict(setting=key, value=after, if_current=before))
                result["restore"].insert(0, dict(setting=key, value=before, if_current=after))
        result["transition"] = (
            "Verify each change before continuing. Restore only confirmed changes under the same ownership and current limits."
        )
        result["restore_by"] = min(end, proof.valid_until).isoformat()
    elif (
        "self_consume" not in proof.capabilities
        or settings.get(_GRID) != "off"
        or not _watts(settings.get(_DISCHARGE))
    ):
        return blocked("Self-consumption unavailable or hold still active")
    result["expected_calls"] = len(result["commands"])
    result["restore_calls_if_unchanged"] = len(result["restore"])
    return result


def plan_hybrid(
    report,
    config,
    now,
    *,
    battery_id=None,
    topology=None,
    decision=None,
    profile=None,
    options=None,
    proof: VerifiedSlot | None = None,
):
    """Keep economic what-if analysis independent of control authority."""
    result = _transition(
        report,
        config,
        now,
        battery_id=battery_id,
        topology=topology,
        decision=decision,
        proof=proof,
    )
    selected = (
        decision.batteries.get(battery_id) if decision and battery_id is not None else decision
    )
    hw = report.get("hardware", {})
    scenario = hypothetical(
        report,
        config,
        now,
        decision,
        selected,
        automatic=hw.get("mode_matches") is False and _automatic(hw),
        covered_until=result.get("recheck_at"),
    )
    blockers = [
        "Dry run only",
        "Ownership cannot be established from sensor observations",
        "Local expiry, safe rollback and live protection require independent verification",
    ]
    if decision is None:
        blockers.append("Missing current Companion decision")
    if result.get("blocked"):
        blockers.append(result["blocked"])
    if not hw:
        blockers.append("No controller snapshot")
    if hw.get("forced", {}).get("status") != "stopped":
        blockers.append("Unknown or active forced command")
    blockers.extend(scenario["unresolved"])
    if hw.get("observation", {}).get("changed"):
        blockers.append("Possible external controller interference")
    result.update(
        hypothetical=scenario,
        execution_authorized=False,
        authorization=dict(
            authorized=False,
            blockers=blockers,
            unavailable={k: v for k, v in hw.get("reports", {}).items() if v != "recent"},
            missing=hw.get("missing", []),
        ),
    )
    remaining = [
        row
        for row in report["rows"]
        if datetime.fromisoformat(row["start"]) + timedelta(minutes=report["step_minutes"]) > now
    ]
    estimates = result["estimates"] = _comparison(
        {**report, "rows": remaining}, profile, options or {}
    )
    estimates["optimized_if_verified"] = scenario["estimated_calls"]
    estimates["saved_vs_slot_hybrid"] = None
    if estimates["hybrid_if_verified"] is not None and scenario["estimated_calls"] is not None:
        estimates["saved_vs_slot_hybrid"] = (
            estimates["hybrid_if_verified"] - scenario["estimated_calls"]
        )
    if remaining and datetime.fromisoformat(remaining[0]["start"]) <= now:
        result["behavior"] = behavior(remaining[0], hw)
    if (
        result.get("restore_by")
        and proof
        and "continuous_hold" in proof.capabilities
        and not scenario["unresolved"]
    ):
        first = scenario["periods"][0]
        if first["intent"] == "hold" and not first["issues"]:
            result["restore_by"] = min(
                datetime.fromisoformat(first["end"]), proof.valid_until
            ).isoformat()
    return result
