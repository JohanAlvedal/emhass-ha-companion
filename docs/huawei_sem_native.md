# Huawei SEM native test profile

Select **Huawei SUN2000 + LUNA2000 (SEM native TOU)** in inverter control.
Leave the original profile untouched. Stop any previous controller and cancel
an outstanding timed override before selecting this profile. Set the normal
discharge limit, Huawei grid-charge-only power number, discharge limit and
working mode for your battery. Allow grid charging in the Huawei integration
if you intend to use grid charging.

EMHASS plans; this profile implements Huawei native actions:

- Grid charge: block discharge, set grid charge power, program SEM's all-day
  TOU, wait 60 seconds, select TOU. Subsequent power changes in TOU only
  update the grid charge power.
- Hold: zero discharge and grid charging, return to self-consumption.
  Solar charging is not disabled.
- Export: block grid charging, select feed-in priority and set discharge cap.
- Normal use: block grid charging, select self-consumption, restore normal
  discharge cap.
- A single inverter without a usable plan goes to hold while control is enabled.
  Explicitly disabling control returns to normal use.
- The existing phase protection and multi-inverter dispatch remain in place.
  Multi-inverter fallback, device behavior, and TOU persistence are not yet
  validated on physical hardware.

Native TOU persists without Home Assistant. Unlike a timed forced command,
an abrupt controller outage can leave TOU active; verify working mode during
the first test and restore self-consumption manually if necessary. The charge
limit is a grid-charge cap, not an exact battery-power guarantee in sunlight.
This profile is experimental; never enable a second controller simultaneously.

Source: [SEM automations](https://github.com/Henrik1986/sem-energy-manager/blob/18ebe0e565175559e7a4b3a16aa8eb89127f66fb/custom_components/sem/resources/packages/sem/automation.yaml)
and [Huawei adapter](https://github.com/Henrik1986/sem-energy-manager/blob/18ebe0e565175559e7a4b3a16aa8eb89127f66fb/custom_components/sem/systems/huawei.py).
The actuator sequences are adapted from those sources, while retaining the
Companion's decision and dispatch interfaces.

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
