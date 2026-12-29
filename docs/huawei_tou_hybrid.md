# Huawei SUN2000 + LUNA2000 (TOU hybrid)

Experimental third inverter profile for one Huawei LUNA2000 battery, on a
15-minute EMHASS plan. No Home Assistant automation, helper, Python change or
replacement of the other Huawei profiles is necessary.

## Setup

Install the `feature/huawei-sem-native` branch and restart Home Assistant. In
Companion's inverter profile picker select **Huawei SUN2000 + LUNA2000 (TOU
hybrid)**. In installations with a primary-inverter row the picker is in that
row's Configure menu. The following Huawei entities are examples from the
test installation; select the actual entities associated with the same battery.

| Setting | Example |
| --- | --- |
| Battery device | Batteries |
| Inverter device | Inverter (optional, for export limiting) |
| Maximum grid charging power | `number.inverter_grid_charge_maximum_power` |
| Maximum discharging power | `number.inverter_maximum_discharging_power` |
| Battery working mode | `select.batteries_working_mode` |
| Excess PV energy use in TOU | `select.batteries_excess_pv_energy_use_in_tou` |
| Existing Huawei TOU periods | `sensor.batteries_tou_charging_and_discharging_periods` |
| Normal grid charging ceiling | 5000 W (within the actual register's maximum) |
| Normal discharge ceiling | 5000 W (within the actual register's maximum) |

Select Companion's **Planned battery power**, **Planned grid power**, **Plan
out of date**, **Source readings unavailable**, **Optimisation status**, and
**Mode** from the same Companion installation. Optionally select **Battery action**
for a best-effort two-minute grace after a reported successful TOU write. The existing forecast attribute
is the input, with timestamps and planned values in watts. The profile does
not require another sensor. Keep grid charging permitted on the Huawei Solar
integration, start in TOU mode, and stop SEM, Tibber and other controllers.
First inspect the Companion dry-run action and the existing inverter settings
with control disabled. This profile is not hardware verified.

## How the profile works

* Converts consecutive 15-minute battery-plan rows to charge (`+`) or
  discharge (`-`) periods, using the planned grid power to distinguish
  network charging from PV-only charging. Zero-power and PV-only gaps do
  not become grid-charge periods. Adjacent periods of the same direction
  are merged even when power changes. At local midnight the period splits
  and each line receives the correct weekday. The profile selects at most
  seven current/future windows in a rolling horizon up to 24 hours ahead.
* Reads the sensor's actual `Period 1`, `Period 2`, etc. attributes. A
  matching schedule is not rewritten. If the readback sensor is unavailable
  or the desired schedule is empty, the service is not called (the Huawei
  service's parser does not accept an empty schedule reliably).
* Current grid charge: cap to the Companion-commanded power and the
  configured grid ceiling, only in a usable planned charge period. While
  idle or discharging and with a confirmed future schedule, pre-arm the
  first upcoming charge period's planned power, up to 5000 W by default.
  When a schedule is newly written, the pre-arm waits for later readback;
  the next active charge action can still write its requested power. With
  no confirmed future period or when Companion cuts the current charge to
  zero, the grid-charge cap remains zero. Persistent self-consumption
  actions do not pre-arm grid charging because their unchanged action
  is not periodically reissued by the existing executor.
* Normal discharge to support the house: use the native TOU discharge
  period and the requested cap in `Maximum discharging power`. A phase
  guard discharge may replace the current `+` period with a `-` period.
* Battery export: if the Companion action is `force_discharge`, the plan
  requests positive battery power and negative grid power, and battery
  export is allowed, send `huawei_solar.forcible_discharge` with the
  requested capped watts and remaining minutes in the current quarter
  (rounded up, at most 15 minutes). Stop the timed override when moving to
  any other action. No change of working mode during TOU sessions.
* Select PV `charge` for planned battery charging and `fed_to_grid` for
  idle/discharge. When planning is unavailable or Companion returns to
  manual/self-consumption, stop the override, cap grid charge to zero and
  hand back to native self-consumption where the action is dispatched.
  The explicit restore action does the same on normal disable/unload.
  Manual idle holds both power directions at zero and directs excess PV
  to the grid. A stale stored TOU schedule can remain in the inverter;
  it is not cleared by sending an empty string.

## Existing engine limitations and first hardware test

This is deliberately YAML-only. Smefa's coordinator, strategy, executor,
profile loader, profile engine and schema are unchanged. The coordinator
runs at plan boundaries, on new plans and other existing control events;
it does not provide a one-minute-ahead scheduling hook. Pre-arm therefore
occurs on a preceding eligible action, not at a guaranteed one-minute lead.
A changed future plan with identical current action/power may wait until
an existing action is issued. The normal 100 W deadband and 5 s minimum
write interval remain. Timed actions use the existing expiry refresh mechanism with a one-minute refresh hint (eligible
for reuse after 30 seconds), because a forced override can begin late in a
quarter and expire at its end. The Huawei service still receives the remaining
minutes of that quarter, not the refresh hint. If the immediately preceding
command was sent in the final 30 seconds of a quarter, the next unchanged
command may still be suppressed by the engine; it can temporarily lapse until
another evaluation. Persistent `self_consume` is not refreshed. Readback is
compared on later dispatched actions, not polled after a write. The optional
last-action entity gives an identical reported successful TOU write a two-minute
grace. A changed schedule is never suppressed by that grace. This is best-effort:
if another decision overwrites that entity before the delayed Huawei readback,
a rapid control transition can still issue the same schedule again. There is no
separate persisted acknowledgement or polling timer in the profile.

Pre-armed charging allows the inverter to begin at schedule time before a
new instantaneous phase guard assessment. Verify this against the site's
fuse limit. A hard HA outage can leave TOU and pre-armed power limits active
and the weekday schedule repeats. A normal stop uses the restore actions;
if Companion cannot restore, disable grid charging/force override and
return the Huawei battery to a known safe working mode manually. There is
no autonomous failover watchdog in the YAML API. DST transition slots are
not programmed because repeated/skipped local hours cannot be represented
unambiguously; a plan containing those future slots will not arm grid
charging using this compiler.

Hardware observations for the first test: confirm readback latency, TOU
charging starts/stops, partial house discharge, force export stops at the
quarter change, the correct PV priority is applied, and phase guard cuts
network charging to zero when necessary. Do not run two battery controllers
concurrently. The profile does not independently control charge/discharge
SOC targets; EMHASS/Huawei's existing constraints remain authoritative.
