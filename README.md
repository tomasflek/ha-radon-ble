# Radon BLE for Home Assistant (RadonEye, EcoQube Flex)

Custom integration for Bluetooth radon monitors:

| Device | Bluetooth name | What is read |
|---|---|---|
| FTLAB **RadonEye** RD200 (V1, V2), **RadonEye HG**, **RadonEye Plus2** | `FR:R…`, `FR:H…`, `FR:G…`, `FR:I…`, `FR:J…`, `FR:K…`, `FR:PE…` | radon now, 1-day and 1-month average, peak, uptime, pulse counts |
| Ecosense **EcoQube Flex** | `FR:????EF…` | radon now, 1-day and 1-month average, peak, uptime, **hourly history** |

## Read-only by design

The integration never changes anything on the device. Every command goes through a
fixed allow-list and anything else is refused in code:

- **RadonEye:** `0x50` (measurement), `0x51` (uptime), `0x40` (peak, versions).
- **EcoQube Flex:** `0x40` (measurement), `0x43` (whole hourly log), `0x44` (last N log entries).
  It never sets the clock, clears the log, writes configuration or starts a firmware update,
  even though the official app can.

Adding a device does not connect to it; the first connection happens on the first poll.

## How it polls

- **RadonEye:** connects every 30 minutes. With a weak signal a single failed poll keeps the
  last value (up to 2 hours) instead of leaving a gap.
- **EcoQube Flex:** the current value is taken **passively from the Bluetooth advertisement**
  (the device puts it in its name), so it updates without connecting. Once a day the integration
  connects, reads the measurement and downloads the hourly log entries it has not seen yet.
  Those are imported into the **long-term statistics** of the radon sensor, so history graphs
  have no holes even after Home Assistant was offline (the device keeps 30 days). The advertised
  value is only used after it has been checked once against a real measurement.

## Installation

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/tomasflek/ha-radon-ble`,
   category **Integration**, then install **Radon BLE**.
2. Restart Home Assistant.
3. Devices in range are offered under **Settings → Devices & services → Discovered**, or add
   them with **Add integration → Radon BLE**.

Requires Home Assistant 2025.3 or newer and a Bluetooth adapter or proxy within range.
With Home Assistant 2026.8 or newer the radon sensors use the native radon device class,
so you can switch the unit between Bq/m³ and pCi/L in the entity settings.

## Switching from rd200_ble

Sensor names are the same as in [jdeath/rd200v2](https://github.com/jdeath/rd200v2), so entity
IDs (for example `sensor.fr_hg04re000000_radon`) and their history stay the same if you
**delete the device from rd200_ble before adding it here**. Then remove the rd200_ble
integration, otherwise both will offer the same devices.

## Credits

RadonEye protocol handling is based on [jdeath/rd200v2](https://github.com/jdeath/rd200v2) (MIT).
EcoQube Flex support is new in this integration.

## License

MIT
