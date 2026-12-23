"""Counterfactual Huawei operating periods. There is deliberately no command transport."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from .const import MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE, MODE_SELF_CONSUME
from .huawei_passive import CHARGE, CUTOFF, DISCHARGE, GRID, POWER, representable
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


def _number(value):
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if isfinite(value) and value >= 0 else None


def _periods(report, config, now, decision, selected):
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
                power = min(power, selected.power_w)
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
                    desired_grid_permission="on" if action == MODE_FORCE_CHARGE else "off",
                    hold_discharge_at_zero=action == MODE_IDLE,
                    watts=power,
                    issues=issues,
                )
            )
        prior = key
    return groups


def hypothetical(report, config, now, decision, selected, *, automatic, covered_until):
    """Model an uninterrupted session, never infer ownership or replay this output."""
    groups = _periods(report, config, now, decision, selected)
    hw = report.get("hardware", {})
    settings = hw.get("settings", {})
    grid = settings.get(GRID)
    original = {
        GRID: grid if grid in ("on", "off") else None,
        DISCHARGE: _number(settings.get(DISCHARGE)),
    }
    shadow = original.copy()
    commands = []
    missing = set()
    if report["grid_charging_forbidden"] and grid == "on":
        missing.add("cannot restore prohibited grid permission")
    if groups and datetime.fromisoformat(groups[0]["start"]) > now:
        missing.add("plan has not started")
    if not groups:
        missing.add("no remaining plan")
    if not automatic:
        missing.add("demand-following base mode unconfirmed")
    if hw.get("actual") is None:
        missing.add("unknown TOU table")
    if hw.get("observation", {}).get("changed"):
        missing.add("settings changed since previous observation")
    forced = hw.get("forced", {}).get("status")
    if not covered_until and forced in ("charging", "discharging"):
        missing.add("active override with unknown remaining time")

    def change(at, key, value, restore=False):
        if value is None or shadow[key] is None:
            missing.add(f"unknown {key}")
            return
        if value == shadow[key]:
            return
        commands.append(
            dict(
                at=at,
                setting=key,
                if_current=shadow[key],
                value=value,
                restore_if_owned=restore,
                calls=1,
            )
        )
        shadow[key] = value

    for group in groups:
        if missing:
            break
        at, mode = group["start"], group["intent"]
        missing.update(group["issues"])
        if group["issues"]:
            break
        charging = mode == "charge"
        if mode == "hold":
            original_cap = original[DISCHARGE]
            bounds = hw.get("number_ranges", {}).get(DISCHARGE, {})
            if original_cap is None or any(
                representable(x, bounds) is False for x in (0, original_cap)
            ):
                missing.add("unknown or unrepresentable discharge setting or restoration")
                break
        if original[GRID] is None:
            missing.add("unknown grid permission")
            break
        if mode in ("hold", "self_consume"):
            if mode == "self_consume" and not original[DISCHARGE]:
                missing.add("no verified discharge capacity")
                break
            change(at, GRID, "off")
            if mode == "hold":
                change(at, DISCHARGE, 0)
                change(group["end"], DISCHARGE, original[DISCHARGE], True)
            continue
        limit = _number(settings.get(CHARGE if charging else DISCHARGE))
        rated = _number(
            settings.get(
                "storage_maximum_charge_power" if charging else "storage_maximum_discharge_power"
            )
        )
        if (
            limit is None
            or group["watts"] > limit
            or (rated is not None and group["watts"] > rated)
        ):
            missing.add("unknown or insufficient configured power")
            break
        if not float(group["watts"]).is_integer():
            missing.add("timed power requires whole watts")
            break
        if charging and settings.get(CUTOFF) is not None:
            soc = settings.get("storage_state_of_capacity")
            if soc is not None and soc >= settings[CUTOFF] and at == now.isoformat():
                missing.add("observed grid charge cutoff reached")
                break
        service = "forcible_charge" if charging else "forcible_discharge"
        if hw.get("registered", {}).get(service) is False:
            missing.add(f"unregistered {service}")
            break
        calls = group["slots"]
        if at == now.isoformat():
            slot_end = datetime.fromisoformat(group["end"]) - timedelta(
                minutes=(calls - 1) * report["step_minutes"]
            )
            if covered_until or forced in ("charging", "discharging"):
                if not covered_until or datetime.fromisoformat(covered_until) != slot_end:
                    missing.add("wait for verified expiry and re-evaluate")
                    break
                calls -= 1
                at = covered_until
                if not calls:
                    continue
            elif slot_end - now < timedelta(minutes=1):
                missing.add("less than one whole minute left")
                break
        change(at, GRID, group["desired_grid_permission"])
        # A period is not a duration grant. Never emit a cross-slot timer.
        commands.append(
            dict(
                at=at,
                operation=MODE_FORCE_CHARGE if charging else MODE_FORCE_DISCHARGE,
                watts=group["watts"],
                calls=calls,
                renewal="per verified slot only",
            )
        )
    if groups and not missing and shadow[GRID] != original[GRID]:
        change(groups[-1]["end"], GRID, original[GRID], True)
    return dict(
        periods=groups,
        original_settings=original,
        commands=commands,
        unresolved=sorted(missing),
        estimated_calls=None if missing else sum(c["calls"] for c in commands),
        assumptions=[
            "Exclusive ownership, safe local expiry and rollback are hypothetical",
            "Assume continuous hold protection, supported settings and verified device resolution",
            "Household discharge requires local export prevention. Hold allows PV charging",
            "No active override assumed for estimates only; verify live limits and permissions each slot",
            "No permanent TOU or working mode changes. Restore confirmed changes only",
        ],
    )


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


@dataclass(frozen=True)
class HoldSession:
    """Offline receipt of explicitly confirmed hypothetical changes. Never persisted."""

    owner: str
    controller: str
    end: datetime
    changes: tuple[tuple[str, object, object], ...]

    @classmethod
    def capture(cls, owner, controller, end, confirmed):
        """Only after explicit confirmation in an offline simulation, never from intent alone."""
        changes = []
        for item in confirmed:
            key = item["setting"]
            before, after = item["if_current"], item["value"]
            if key == DISCHARGE:
                before, after = _number(before), _number(after)
            if (key == GRID and before == "on" and after == "off") or (
                key == DISCHARGE and before and after == 0
            ):
                changes.append((key, before, after))
            else:
                raise ValueError("Invalid hold receipt")
        if not changes or len({c[0] for c in changes}) != len(changes):
            raise ValueError("Missing or duplicate hold receipt")
        return cls(owner, controller, end, tuple(changes))


def reconciliation(session, hw, now, *, owner, controller, exclusive, overlap=False):
    """Return conditional inverse operations only for this exact uninterrupted session."""
    if (
        not session
        or exclusive is not True
        or hw.get("observation", {}).get("changed")
        or hw.get("forced", {}).get("status") != "stopped"
        or not owner
        or not controller
        or overlap
        or (session.owner, session.controller) != (owner, controller)
    ):
        return dict(blocked="Reconcile ownership and session", restore=[])
    settings = hw.get("settings", {})
    inverse = []
    for key, before, after in reversed(session.changes):
        if hw.get("reports", {}).get(key) != "recent":
            return dict(blocked="Missing fresh readback", restore=[])
        current = settings.get(key)
        if key == DISCHARGE:
            current = _number(current)
            if representable(before, hw.get("number_ranges", {}).get(key, {})) is False:
                return dict(blocked="Original value no longer representable", restore=[])
        if before is None or current is None or current != after:
            return dict(blocked="External change or lost readback", restore=[])
        if now >= session.end and before != after:
            inverse.append(dict(setting=key, value=before, if_current=after))
    return dict(restore=inverse)
