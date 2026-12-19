"""Constants for the Radon BLE integration."""

from datetime import timedelta

DOMAIN = "radon_ble"

UNIT_BQ = "Bq/m³"
UNIT_PULSES = "Pulses"

# RadonEye: active read (connect + 3 read commands) every 30 minutes.
RADONEYE_INTERVAL = timedelta(minutes=30)
# With a weak signal single polls fail; keep the last value this long before going unavailable.
RADONEYE_KEEP_VALUE = timedelta(hours=2)

# EcoQube Flex: the current value comes passively from the advertisement name,
# so the device is connected to only once a day (measurement + hourly log).
FLEX_INTERVAL = timedelta(hours=24)
FLEX_RETRY_INTERVAL = timedelta(minutes=30)
FLEX_ADVERTISEMENT_MAX_AGE = timedelta(hours=2)

CONF_ADDRESS = "address"
