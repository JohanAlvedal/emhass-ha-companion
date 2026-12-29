# Huawei SEM native test profile

## Install

1. Download/install branch `feature/huawei-sem-native` of the Companion fork in HACS,
   and restart Home Assistant. The upstream Companion version is unchanged.
2. Select **Huawei SUN2000 + LUNA2000 (SEM native TOU)** in Companion inverter
   control. Select the battery device, grid-charge-only power number, discharge
   limit, working mode and normal discharge limit (kW). Select the inverter
   device if using export limiting. The charge-power field uses Huawei's
   `storage_power_of_charge_from_grid`, not maximum battery charging power.
3. Stop any previous controller, cancel any outstanding timed override, and
   ensure that grid charging is permitted in Huawei Solar. Enable Companion
   control when ready.

No additional Home Assistant scripts or automations are needed. All actions
are defined in the inverter profile. If you installed the earlier optional
HA script, this revision does not call it.

## Behaviour

EMHASS makes the decisions using the original Companion strategy/executor.

- Grid charge: block discharge, set grid charge power, program SEM's all-day
  TOU, select TOU after the write service finishes. Subsequent power changes
  in TOU do not rewrite the period or switch the mode.
- Hold: zero discharge and grid charging, return to self-consumption.
  Solar charging is not disabled.
- Export: block grid charging, set the discharge cap, select feed-in priority.
  With the existing Companion export-block setting, use self-consumption instead.
- Normal use/handover: block grid charging, select self-consumption, restore
  the configured normal discharge cap.
- The upstream strategy is unchanged: no-grid-exchange plan rows can select
  self-consumption even with zero planned battery power; absent/stale plans
  fall back to self-consumption, as before. No new decision rules.
- Each inverter receives its own configured targets. Existing multi-inverter
  restrictions and phase protection are unchanged.

**Difference from SEM:** the existing profile engine waits for each service
to return before calling the next, but has no explicit delay step. This
profile does not add SEM's 60-second wait after writing TOU. This timing
difference needs testing on physical hardware; a successful service call
does not by itself prove the inverter is ready for its next mode.

Native TOU persists without Home Assistant. Unlike a timed forced command,
an abrupt controller outage can leave TOU active; verify working mode during
the first test and restore self-consumption manually if necessary. The charge
limit is a grid-charge cap, not an exact battery-power guarantee in sunlight.
This profile is not hardware-verified; never enable a second controller simultaneously.

Source: [SEM automations](https://github.com/Henrik1986/sem-energy-manager/blob/18ebe0e565175559e7a4b3a16aa8eb89127f66fb/custom_components/sem/resources/packages/sem/automation.yaml)
and [Huawei adapter](https://github.com/Henrik1986/sem-energy-manager/blob/18ebe0e565175559e7a4b3a16aa8eb89127f66fb/custom_components/sem/systems/huawei.py).
The actuator sequences are adapted from those sources, while retaining the
Companion's decision and dispatch interfaces. SEM-specific price/EV planning
is not copied because Companion already plans and applies its own limits.

## SEM upstream MIT license

MIT License

Copyright (c) 2026 Henrik1986

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
