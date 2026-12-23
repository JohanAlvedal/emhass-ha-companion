"""Huawei Solar 2.3.4 cached evidence. No refresh, polling, writes or ownership inference."""

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal, DecimalException
from math import isfinite
import re
from weakref import WeakKeyDictionary

CHARGE = "storage_maximum_charging_power"
DISCHARGE = "storage_maximum_discharging_power"
GRID = "storage_charge_from_grid_function"
CUTOFF = "storage_grid_charge_cutoff_state_of_charge"
FORCED = "forcible_charge_summary"
POWER = "storage_charge_discharge_power"
EMMA_POWER = "battery_charge_discharge_power"
LIVE = {POWER, EMMA_POWER, "storage_state_of_capacity", "state_of_capacity"}
# Twice Huawei Solar's nominal 30 s storage update interval, for display only.
LIVE_AGE = timedelta(seconds=60)
RATINGS = {"rated_power", "p_max", "inverter_rated_power"}
UNITS = {
    CHARGE: "W",
    DISCHARGE: "W",
    POWER: "W",
    EMMA_POWER: "W",
    "storage_maximum_charge_power": "W",
    "storage_maximum_discharge_power": "W",
    "storage_rated_capacity": "Wh",
    "rated_ess_capacity": "Wh",
    "storage_state_of_capacity": "%",
    "state_of_capacity": "%",
    CUTOFF: "%",
    "storage_power_of_charge_from_grid": "W",
    "emma_tou_maximum_power_for_charging_batteries_from_grid": "W",
    **dict.fromkeys(RATINGS, "W"),
}
_KEYS = (
    CHARGE,
    DISCHARGE,
    GRID,
    CUTOFF,
    "storage_working_mode_settings",
    "emma_ess_control_mode",
    FORCED,
)
# Only compare diagnostics for the same coordinator lifetime and physical target.
_previous = WeakKeyDictionary()


def _number(value, scale):
    try:
        value = float(Decimal(str(value)) * scale)
    except (DecimalException, ValueError, OverflowError):
        return None
    return value if isfinite(value) else None


def normalize(found, reports):
    """Use exact units and reported number metadata, never a guessed deadband."""
    settings, ranges = {}, {}
    for key, state in found.items():
        attrs = getattr(state, "attributes", None)
        attrs = attrs if isinstance(attrs, Mapping) else {}
        value = state.state
        if key in UNITS:
            unit = UNITS[key]
            source = attrs.get(
                "unit_of_measurement", "kWh" if key == "rated_ess_capacity" else unit
            )
            scale = (
                1000
                if unit in ("W", "Wh") and source == "k" + unit
                else 1
                if source == unit
                else None
            )
            value = _number(value, scale) if scale else None
            if value is not None and (
                (key not in (POWER, EMMA_POWER) and value < 0) or (unit == "%" and value > 100)
            ):
                value = None
            if scale and key in (CHARGE, DISCHARGE):
                ranges[key] = {k: _number(attrs.get(k), scale) for k in ("min", "max", "step")}
        elif key == GRID and value not in ("on", "off"):
            value = None
        if value is None:
            reports[key] = "unknown"
        else:
            settings[key] = value
    return settings, ranges


def representable(value, bounds):
    """Check a number setting, without rounding away a user's actual target."""
    lo, hi, step = (bounds.get(k) for k in ("min", "max", "step"))
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        return False
    if step is None or lo is None:
        return None
    try:
        return step > 0 and (Decimal(str(value)) - Decimal(str(lo))) % Decimal(str(step)) == 0
    except DecimalException:
        return False


def forced_summary(state):
    """The reported period is a configured value. It is not a countdown."""
    text = getattr(state, "state", None)
    result = dict(status=None, remaining_minutes=None)
    if text == "Stopped":
        result["status"] = "stopped"
    elif isinstance(text, str) and (
        match := re.fullmatch(
            r"(Charging|Discharging) at (\d+)W (?:for (\d+) minutes|until (\d+(?:\.\d+)?)%)", text
        )
    ):
        direction, power, minutes, soc = match.groups()
        result.update(
            status=direction.lower(),
            power_w=int(power),
            configured_minutes=int(minutes) if minutes else None,
            target_soc=float(soc) if soc else None,
        )
    return result


def observe(coordinator, scope, hw):
    """Compare successive reads only. An absent baseline never implies stability."""
    settings = hw["settings"]
    snapshot = {key: settings.get(key) for key in _KEYS}
    snapshot["periods"] = tuple(hw["actual"]) if hw["actual"] is not None else None
    try:
        history = _previous.setdefault(coordinator, {})
    except TypeError:  # no stable weak-reference identity
        history = {}
    before = history.get(scope)
    history[scope] = snapshot
    changed = []
    if before is not None:
        changed = [
            k
            for k, v in snapshot.items()
            if v is not None and before.get(k) is not None and v != before[k]
        ]
    return dict(
        baseline_available=before is not None,
        changed=changed,
        unobserved=[k for k, v in snapshot.items() if v is None],
        ownership="unknown",
        attribution="Changes may be external. No controller identity can be inferred.",
    )
