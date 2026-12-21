# Arctic Spas (Local) — Home Assistant integration

Control an Arctic Spas hot tub **locally** from Home Assistant — no cloud
account, no internet dependency. It talks to the spa's on-board "Customer
Portal" server on your LAN (WebSocket, or the local MQTT broker on YOC 3.2.14+).
Unofficial; not affiliated with Arctic Spas.

## Requirements

- Spa with **YOC 3.x firmware**. Up to 3.2.13 the spa serves a local WebSocket
  on **port 8765**; from **3.2.14** that WebSocket only serves the spa's own
  touchscreen ("local screen only") and the integration uses the spa's local
  MQTT broker on **port 1883** instead. The transport is picked automatically.
  Verified against YOC 3.1.66 (WebSocket) and YOC 3.2.14 (MQTT), LPC 1.2.66,
  SpaBoy 1.0.35/1.0.36.
- Home Assistant 2024.8+.
- Spa reachable from Home Assistant on the network (same subnet, or routed).

Not sure if your spa qualifies? Run `tools/spa_probe.py <spa-ip>` — if it prints
a `live` section, you're good.

## Installation (HACS)

1. HACS → ⋮ → **Custom repositories** → add
   `https://github.com/dagmoen/ha-arctic-spas`, category **Integration**.
2. Install **Arctic Spas (Local)**, restart Home Assistant.
3. Settings → Devices & Services → **Add Integration** → *Arctic Spas (Local)* →
   confirm the discovered spa, or enter its IP.

## Entities

- **Climate** — water temperature (current + setpoint, heat-only, °F), with
  heating/idle action from the heater state.
- **Pump 1 (select)** — off / low / high. Pump 1 is a 2-speed cycle pump
  (`P1next` just advances off→low→high→off), so the select presses the cycle the
  right number of times to reach your choice, and always shows the **active
  speed** — including when the spa drops to low on its own for circulation.
- **Chlorine Range (select)** — SpaBoy chlorine (ORP) target: low / mid / high,
  the presets of the app's CL Range screen (545–555, 645–655, 745–755 mV).
- **Switches** — pumps 2–5, blowers, lights, fogger, SDS, YESS, Onzen, ozone,
  SpaBoy boost, All On. Only installed equipment is created (from `cfg*` flags).
  The spa's commands toggle, so turning on something that is already on (or
  off something already off) sends nothing. **Filter Suspension** (config)
  sets the spa's `FS` setting.
- **Numbers** (config) — Filtration Frequency (cycles/day) and Filtration
  Duration (hours), with the limits the spa reports.
- **Button** — Filter Boost (one-shot timed cycle).
- **Sensors** — water temp, **power (W)**, **energy (kWh**, for the Energy
  dashboard), SpaBoy pH & chlorine (ORP), filter status, heater status, an
  **error** summary (decoded fault names), plus diagnostics (electrode wear,
  cell temp, input voltage, heater-outlet temp, Wi-Fi status).
- **Binary sensors** — heating, filtering, error (with `active_errors` list),
  SpaBoy producing/connected, economy, cloud connected (MQTT firmware only).

## How it works

Reverse-engineered from the official app `com.crazedcoders.globalspa` and
verified live; cross-checked against the community project
[jkol/ha-arctic-spas](https://github.com/jkol/ha-arctic-spas).

- **Transport:** `ws://<spa-ip>:8765` (the spa's Customer Portal server) on
  YOC ≤ 3.2.13. On YOC 3.2.14+ the WebSocket accepts the upgrade and then closes
  with code 1008 "local screen only"; the integration then switches to the
  spa's anonymous MQTT broker on port 1883: it subscribes to `/local/lpc` (same
  envelopes as below) and publishes queries and commands to `/local/websocket`.
  The local MQTT path was found by
  [andredigenova](https://github.com/andredigenova/ha-arctic-spas) (see
  [jkol/ha-arctic-spas#7](https://github.com/jkol/ha-arctic-spas/issues/7)).
  An existing entry recovers by itself after the firmware update; no re-add.
  The transport that worked is remembered, so restarts go straight to it.
- **Read:** on connect the integration sends `{"query": 0}`; the spa replies
  with a full snapshot as envelopes
  `{"action":"publish","topic":"live"|"sett"|"const"|"error"|"status","data":{…}}`.
  It re-queries every 15 s for `sett`/`status`/`error`, which only come as
  query replies. `live` changes (a button pressed in the app or on the spa) are
  pushed by the spa within a second and shown in Home Assistant right away.
  On MQTT the integration also reads the spa's retained
  `/local/network/<if>/status` messages for the Wi-Fi and cloud sensors.
- **Control:** commands are plain JSON on the same socket, e.g. `{"setTSP":100}`,
  `{"P1next":1}`, `{"Linext":0}`. Only known fields are accepted. After a command
  the integration re-queries immediately so HA reflects the change within ~0.5 s.
- **Scaling (verified):** temperatures are whole °F; `sbpH` ÷100 (847 → 8.47);
  `sbORP` in mV; power = `Current × 1.87` W (meter-calibrated), plus 1500 W
  while a heater is in warmup/heating, because the current sensor under-reads
  the heater element (measured against a utility meter by jkol); energy is
  integrated from that estimate. Pump `15`=low, `100`/`2`=high.

## Known hardware limitations

- **Pump 1 "off" during heating/filtration.** When the spa is heating or
  filtering it forces pump 1 to low and won't let it be turned off. The select
  will show `low` and, if you ask for `off` in that state, it stops cleanly
  rather than cycling the pump (it simply can't be turned off until the spa
  finishes). This matches the official app.
- **Light color isn't readable.** Lights expose on/off only. The bulb cycles
  color on each "on" (same as the app), but the active color is not reported in
  the local telemetry, so there's no color state/picker in Home Assistant.

## Security

The spa's local server has **no authentication** — anyone on the network can
read and control it. Keep the spa on a trusted LAN/VLAN.

## Credits

Field semantics, the power calibration and the heater power correction come
from [jkol/ha-arctic-spas](https://github.com/jkol/ha-arctic-spas); the local
MQTT transport, the filter setting commands, the CL Range presets and the
energy sensor idea from
[andredigenova/ha-arctic-spas](https://github.com/andredigenova/ha-arctic-spas).
Cloud-based
alternatives include [rgerrans/arctic_spa](https://github.com/rgerrans/arctic_spa)
and [pashdown/arctic_spa](https://github.com/pashdown/arctic_spa).

## Status

v0.7 — WebSocket (YOC ≤ 3.2.13) and local MQTT (YOC 3.2.14+) transports, picked
automatically; live push updates; filter schedule, chlorine range, energy and
network status. Read + control verified end-to-end against a real spa.
