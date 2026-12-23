"""Opt-in Huawei TOU preview. No service calls, listeners or control hooks."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from itertools import groupby
from math import isfinite
import re
from zoneinfo import ZoneInfo

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import huawei_passive as passive
from .configuration import EmhassConfig
from .const import MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE, MODE_SELF_CONSUME
from .fleet import Topology, build_topology_from_entry, request_snapshot, shared_actuator_errors
from .huawei_hybrid import plan_hybrid
from .models import Plan
from .strategy import decide_battery, decide_fleet_battery

# Allow two configuration polls (Huawei Solar 29dc9c8, CONFIGURATION_UPDATE_INTERVAL).
_REPORT_AGE = timedelta(minutes=30)
_MAX = 14
_MINUTE = timedelta(minutes=1)
_TOU = "storage_huawei_luna2000_time_of_use_charging_and_discharging_periods"
_EMMA = "emma_tou_periods"


def _periods(minutes):
    """Combine adjacent minutes, then combine equal windows across ISO weekdays."""
    windows = defaultdict(list)
    for (day, sign), keys in groupby(sorted(minutes), lambda k: (k[0], minutes[k])):
        for _, run in groupby(enumerate(keys), lambda item: item[1][1] - item[0]):
            times = [key[1] for _, key in run]
            windows[times[0], times[-1] + 1, sign].append(str(day))

    def clock(m):
        return f"{m // 60:02}:{m % 60:02}"

    return [
        f"{clock(a)}-{clock(b)}/{''.join(days)}/{sign}"
        for (a, b, sign), days in sorted(windows.items())
    ]


def _actual(state):
    """Reject incomplete, overlapping or malformed sensor snapshots."""
    value = getattr(state, "state", None)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2}", value) or int(value) > _MAX:
        return None
    count = int(state.state)
    attrs = getattr(state, "attributes", None)
    if not isinstance(attrs, Mapping) or not all(isinstance(k, str) for k in attrs):
        return None
    if sum(k.startswith("Period ") for k in attrs) != count:
        return None
    minutes = {}
    for i in range(1, count + 1):
        match = re.fullmatch(
            r"(\d\d):([0-5]\d)-(\d\d):([0-5]\d)/([1-7]{1,7})/([+-])", str(attrs.get(f"Period {i}"))
        )
        if not match:
            return None
        h, m, end_h, end_m, days, sign = match.groups()
        start, end = int(h) * 60 + int(m), int(end_h) * 60 + int(end_m)
        if not start < end <= 1440:
            return None
        for day in days:
            for minute in range(start, end):
                key = (int(day), minute)
                if key in minutes:
                    return None
                minutes[key] = sign
    return _periods(minutes)


def _report_status(state, now, max_age=_REPORT_AGE):
    value = getattr(state, "state", None)
    if not isinstance(value, str) or value.strip().lower() in (
        "",
        "unknown",
        "unavailable",
        "none",
    ):
        return "unavailable"
    reported = getattr(state, "last_reported", None)
    if not isinstance(reported, datetime) or reported.utcoffset() is None or reported > now:
        return "unknown"
    return "stale" if now - reported > max_age else "recent"


def discover(hass, device_id, inverter_id=None):
    """Inspect only the specified Huawei Solar registry device and cached HA states."""
    registry = er.async_get(hass)
    found = {}
    keys = {
        _TOU,
        _EMMA,
        "storage_working_mode_settings",
        "emma_ess_control_mode",
        *passive.UNITS,
        passive.FORCED,
        passive.GRID,
    }
    for device in {device_id, inverter_id if isinstance(inverter_id, str) else None} - {None, ""}:
        for entry in er.async_entries_for_device(registry, device):
            key = entry.translation_key
            if device != device_id and key not in passive.RATINGS:
                continue
            if entry.platform == "huawei_solar" and key in keys:
                found[key] = hass.states.get(entry.entity_id) if key not in found else None
    now = dt_util.utcnow()
    reports = {
        k: _report_status(s, now, passive.LIVE_AGE if k in passive.LIVE else _REPORT_AGE)
        for k, s in found.items()
    }
    found = {k: s for k, s in found.items() if reports[k] == "recent"}
    settings, ranges = passive.normalize(found, reports)
    targets = reports.keys() & {_TOU, _EMMA}
    target = next(iter(targets)) if len(targets) == 1 else None
    emma = target == _EMMA
    mode = found.get("emma_ess_control_mode" if emma else "storage_working_mode_settings")
    option = "time_of_use" if emma else "time_of_use_luna2000"
    attrs = getattr(mode, "attributes", None)
    options = attrs.get("options") if isinstance(attrs, Mapping) else None
    known = (
        isinstance(options, (list, tuple))
        and all(isinstance(x, str) for x in options)
        and mode.state in options
    )
    return dict(
        target=target,
        reports=reports,
        mode_matches=mode.state == option if known else None,
        actual=_actual(found.get(target)),
        tou_option=option in options if known else None,
        service_registered=hass.services.has_service("huawei_solar", "set_tou_periods"),
        settings=settings,
        number_ranges=ranges,
        units={k: u for k, u in passive.UNITS.items() if k in settings},
        mode_options=list(options) if known else None,
        forced=passive.forced_summary(found.get(passive.FORCED)),
        missing=sorted(keys - reports.keys()),
        registered={
            name: hass.services.has_service("huawei_solar", name)
            for name in ("forcible_charge", "forcible_discharge", "stop_forcible_charge")
        },
    )


def _check_controllers(topology):
    errors = shared_actuator_errors(topology)
    if errors:
        raise ValueError("Shared actuator or multiple batteries on one command channel")
    # Companion checks shared entities. Huawei actions also use opaque device IDs.
    seen = set()
    for inverter in topology.inverters:
        if not topology.batteries_for_inverter(inverter.id):
            continue
        options = inverter.control_profile_options
        devices = {
            options.get(k)
            for k in ("battery_device", "inverter_device", "emma_device")
            if isinstance(options.get(k), str) and options[k]
        }
        if seen & devices:
            raise ValueError("Shared Huawei controller")
        seen.update(devices)


def _uncertain_clock(local):
    return local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()


def compile_schedule(
    plan: Plan,
    config: EmhassConfig,
    zone: ZoneInfo,
    *,
    topology: Topology | None = None,
    battery_id: str | None = None,
    in_self_consume: bool = False,
):
    """Project a complete horizon. Invalid inputs raise instead of returning a partial schedule."""
    step = config.time_step_minutes
    if not plan.rows or not isinstance(step, int) or step <= 0 or len(plan.rows) * step > 7 * 1440:
        raise ValueError("Empty, invalid or longer than a weekly schedule")
    fleet = topology is not None and len(topology.inverters) > 1
    if topology:
        _check_controllers(topology)
    if plan.snapshot != (request_snapshot(topology) if fleet else None):
        raise ValueError("Plan/topology mismatch")
    battery = config.battery
    if fleet:
        battery = next((b for b in topology.batteries if b.id == battery_id), None)
        if battery is None:
            raise ValueError("Unknown fleet battery")
    elif not battery.enabled or battery_id is not None:
        raise ValueError("No matching single battery")
    if (
        not all(
            isfinite(x) and x > 0
            for x in (
                battery.capacity_wh,
                battery.charge_power_max_w,
                battery.discharge_power_max_w,
            )
        )
        or not 0 <= battery.soc_min < battery.soc_max <= 1
    ):
        raise ValueError("Invalid battery limits")

    minutes, rows = {}, []
    expected = first_window = None
    for row in plan.rows:
        if row.timestamp.utcoffset() is None or row.timestamp.second or row.timestamp.microsecond:
            raise ValueError("Expected aware minute-aligned timestamps")
        start = row.timestamp.astimezone(UTC)
        if start.astimezone(row.timestamp.tzinfo).replace(tzinfo=None) != row.timestamp.replace(
            tzinfo=None
        ):
            raise ValueError("Nonexistent DST timestamp")
        if expected is not None and start != expected:
            raise ValueError("Plan gap or overlap")
        expected = start + step * _MINUTE
        if _uncertain_clock(expected.astimezone(zone)):
            raise ValueError("Ambiguous DST end boundary")
        if fleet != (row.fleet is not None):
            raise ValueError("Missing or unexpected fleet data")
        power, soc = row.p_batt, row.soc
        if fleet:
            if row.fleet.opposing_flow:
                raise ValueError("Opposing fleet flows")
            power = row.fleet.battery_power_w.get(battery_id)
            soc = row.fleet.battery_soc.get(battery_id)
        ac = row.fleet.inverter_power_w.get(battery.inverter_id) if fleet else row.p_hybrid_inverter
        if power is None or not all(
            isfinite(x)
            for x in (power, soc, row.p_grid, row.p_pv_curtailment, ac, row.p_load, row.p_pv)
            if x is not None
        ):
            raise ValueError("Missing power or non-finite plan value")
        if fleet:
            action, watts = decide_fleet_battery(power, battery)
        else:
            action, watts, _ = decide_battery(row, config, in_self_consume=in_self_consume)
            in_self_consume = action == MODE_SELF_CONSUME
        differences = ["TOU cannot enforce slot watts, grid exchange or SOC targets"]
        sign = {
            MODE_FORCE_CHARGE: "+",
            MODE_SELF_CONSUME: "-",
            MODE_IDLE: None,
            MODE_FORCE_DISCHARGE: None,
        }[action]
        if sign and first_window is None:
            first_window = start.astimezone(zone)
        if soc is None:
            differences.append("Missing planned SOC")
        if action == MODE_FORCE_DISCHARGE:
            differences.append("Forced discharge/export requires separate control")
        elif action == MODE_IDLE:
            differences.append("Unscheduled idle and PV charging are firmware dependent")
        elif action == MODE_SELF_CONSUME:
            differences.append("Discharge follows demand, surplus PV charging depends on settings")
        else:
            differences.append("Grid permission and phase headroom unverified")
        if sign == "+" and config.battery.no_charge_from_grid:
            differences.append("TOU alone cannot guarantee PV-only charging")
        if battery.charge_power_derating and power < 0:
            differences.append("TOU cannot enforce SOC-dependent derating")
        if not -battery.charge_power_max_w <= power <= battery.discharge_power_max_w:
            differences.append("Requested power exceeds configured limit")
        if soc is not None and not battery.soc_min <= soc <= battery.soc_max:
            differences.append("SOC outside configured limits")
        if row.p_grid is None:
            differences.append("Missing grid exchange; power-only decision")
        if row.p_pv_curtailment:
            differences.append("Curtailment requires separate control")
        if power and action == MODE_IDLE:
            differences.append("Requested power suppressed by strategy deadband")
        if action in (MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE) and watts != abs(power):
            differences.append("Strategy clips requested power")
        rows.append(
            dict(
                start=start.isoformat(),
                action=action,
                requested_w=power,
                decision_w=watts,
                soc=soc,
                grid_w=row.p_grid,
                hybrid_ac_w=ac,
                load_w=row.p_load,
                pv_w=row.p_pv,
                curtail_w=row.p_pv_curtailment,
                direction=sign,
                differences=differences,
            )
        )
        for offset in range(step):
            local = (start + offset * _MINUTE).astimezone(zone)
            if (
                _uncertain_clock(local)
                or (start + (offset + 1) * _MINUTE).astimezone(zone).utcoffset()
                != local.utcoffset()
            ):
                raise ValueError("Ambiguous or skipped DST interval")
            key = local.isoweekday(), local.hour * 60 + local.minute
            if key in minutes:
                raise ValueError("Repeated weekly minute")
            minutes[key] = sign
    periods = _periods({k: v for k, v in minutes.items() if v})
    # A weekly schedule repeats in local clock time, not after 168 elapsed hours.
    repeat = first_window + timedelta(weeks=1) if first_window else None
    uncertain = bool(repeat and _uncertain_clock(repeat))
    return dict(
        periods=periods,
        valid_from=rows[0]["start"],
        valid_until_exclusive=expected.isoformat(),
        first_recurrence=repeat.isoformat() if repeat and not uncertain else None,
        recurrence_dst_uncertain=uncertain,
        requires_external_expiry=bool(periods),
        recurring_charge_possible="+" in minutes.values(),
        soc_target=battery.soc_target,
        grid_charging_forbidden=config.battery.no_charge_from_grid,
        battery_export_forbidden=config.battery.no_discharge_to_grid,
        ramp_limits=(config.battery.dynamic_min, config.battery.dynamic_max)
        if config.battery.dynamic_enabled
        else None,
        unverified_constraints=[
            "Per-phase headroom and dynamic import/export limits",
            "Ramp limits, terminal SOC and hybrid AC limits",
            "PV versus grid charging source and actual battery power",
        ],
        plan_warning_count=len(plan.warnings),
        rows=rows,
        step_minutes=step,
        timezone=str(zone),
        capacity_wh=battery.capacity_wh,
        static_grid_limits_w=(-config.grid.export_max_w, config.grid.import_max_w),
        charge_limit_w=battery.charge_power_max_w,
        discharge_limit_w=battery.discharge_power_max_w,
        derating=battery.charge_power_derating,
        soc_limits=(battery.soc_min, battery.soc_max),
        exact=False,
        warning="Weekly recurrence extends beyond the plan. Grid and phase limits are not enforced by this projection.",
        blocked="More than 14 periods"
        if len(periods) > _MAX
        else "Empty schedule cannot be sent"
        if not periods
        else None,
    )


def preview(coordinator, *, battery_id=None, emma_device_id=None, in_self_consume=None):
    """Manual read-only diagnostics. Pass the EMMA device explicitly for managed sites."""
    result = dict(
        execution_authorized=False,
        hardware_writes=0,
        expected_tou_sets=None,
        schedule_matches=None,
        power_matches=None,
        control_ready=False,
    )
    plan = coordinator.data.plan if coordinator.data else None
    if (
        not plan
        or coordinator.plan_is_stale
        or coordinator.plan_is_degraded
        or coordinator.blind_sources
    ):
        return {**result, "blocked": "Missing, stale, degraded or blind plan"}
    hass, config = coordinator.hass, coordinator.config
    try:
        topology = build_topology_from_entry(coordinator.config_entry)
        if emma_device_id and len(topology.batteries) > 1:
            raise ValueError("Shared or unresolved EMMA controller ownership")
        runtime = getattr(coordinator.config_entry, "runtime_data", None)
        last = getattr(getattr(runtime, "executor", None), "last_decision", None)
        if in_self_consume is None:
            in_self_consume = bool(last and last.action == MODE_SELF_CONSUME)
        profile_key = config.inverter.key
        options = config.inverter.options
        if len(topology.inverters) > 1:
            if battery_id is None:
                _check_controllers(topology)
                result["fleet"] = {
                    f"battery_{index}": preview(
                        coordinator, battery_id=b.id, emma_device_id=emma_device_id
                    )
                    for index, b in enumerate(topology.batteries, 1)
                    if (inv := topology.inverter_by_id(b.inverter_id))
                    and inv.control_profile == "inverter/huawei_sun2000"
                }
                return result
            battery = next((b for b in topology.batteries if b.id == battery_id), None)
            if battery is None:
                raise ValueError("Select a fleet battery")
            inverter = topology.inverter_by_id(battery.inverter_id)
            if inverter is None:
                raise ValueError("Missing fleet inverter")
            if inverter.control_profile != "inverter/huawei_sun2000":
                raise ValueError("Not a Huawei battery target")
            profile_key = inverter.control_profile
            options = inverter.options_dict()
        result.update(
            compile_schedule(
                plan,
                config,
                ZoneInfo(hass.config.time_zone),
                topology=topology,
                battery_id=battery_id,
                in_self_consume=in_self_consume,
            )
        )
    except KeyError:
        return {**result, "blocked": "Missing configuration or timezone"}
    except ValueError as exc:
        return {**result, "blocked": str(exc)}
    now = dt_util.utcnow()
    if (
        not datetime.fromisoformat(result["valid_from"])
        <= now
        < datetime.fromisoformat(result["valid_until_exclusive"])
    ):
        result["blocked"] = "Outside the plan validity window"

    def finish():
        profile = (
            getattr(coordinator, "profiles", {}).get(profile_key)
            if profile_key == "inverter/huawei_sun2000"
            else None
        )
        result["hybrid"] = plan_hybrid(
            result,
            config,
            now,
            battery_id=battery_id,
            decision=last,
            topology=topology,
            profile=profile,
            options=options,
        )
        return result

    device = emma_device_id or options.get("battery_device")
    if not isinstance(device, str) or not device.strip():
        result["comparison"] = "No device selected"
        return finish()
    hw = result["hardware"] = discover(hass, device, options.get("inverter_device"))
    hw["observation"] = passive.observe(coordinator, (battery_id, device), hw)
    if hw["target"] != (_EMMA if emma_device_id else _TOU):
        result["comparison"] = "Unresolved TOU controller"
        return finish()
    # A configured maximum is only a ceiling. It can disprove a match, never prove one.
    for key, direction in (
        ("storage_maximum_charging_power", -1),
        ("storage_maximum_discharging_power", 1),
    ):
        try:
            limit = float(hw["settings"][key])
        except (KeyError, ValueError):
            continue
        if (
            isfinite(limit)
            and limit >= 0
            and any(r["requested_w"] * direction > limit for r in result["rows"])
        ):
            result["power_matches"] = False
    if hw["actual"] is None:
        result["comparison"] = "Unknown or ambiguous TOU state"
    else:
        changed = hw["actual"] != result["periods"]
        result["schedule_changed"] = changed
        result["schedule_matches"] = not changed
        if not result["blocked"] and hw["tou_option"] and hw["service_registered"]:
            result["expected_tou_sets"] = int(changed)
    return finish()
