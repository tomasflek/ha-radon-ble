"""Radon BLE: RadonEye (FTLAB) and EcoQube Flex (Ecosense) radon monitors, read-only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from bleak_retry_connector import close_stale_connections_by_address

from homeassistant.components import bluetooth
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADDRESS,
    DOMAIN,
    FLEX_ADVERTISEMENT_MAX_AGE,
    FLEX_INTERVAL,
    FLEX_RETRY_INTERVAL,
    RADONEYE_INTERVAL,
    RADONEYE_KEEP_VALUE,
    UNIT_BQ,
)
from .protocol import (
    RadonData,
    RadonError,
    flex_from_advertisement,
    is_flex,
    read_flex,
    read_radoneye,
)

try:  # HA >= 2025.3
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover
    StatisticMeanType = None  # type: ignore[assignment]

try:  # HA >= 2026.8: Bq/m³ <-> pCi/L conversion
    from homeassistant.util.unit_conversion import RadiationConcentrationConverter

    RADON_UNIT_CLASS: str | None = RadiationConcentrationConverter.UNIT_CLASS
except ImportError:  # pragma: no cover
    RADON_UNIT_CLASS = None

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

# Hourly statistics for hours the recorder has not compiled yet are not imported,
# otherwise the recorder adds its own row for the same hour (duplicate statistic rows).
IMPORT_MIN_AGE = timedelta(minutes=75)


class RadonCoordinator(DataUpdateCoordinator[RadonData]):
    """Polls one device."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.address: str = entry.data[CONF_ADDRESS]
        self.name_ble: str = entry.title
        self.flex = is_flex(entry.title)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=FLEX_INTERVAL if self.flex else RADONEYE_INTERVAL,
        )
        # EcoQube Flex state kept between restarts: last imported log key, advertisement check
        self._store = Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self._state: dict[str, Any] = {}
        self._pending_entries: list[dict[str, Any]] = []
        self._pending_key: int | None = None
        self.adv_radon: int | None = None
        self.adv_time: datetime | None = None
        self._last_ok: datetime | None = None

    async def async_load(self) -> None:
        self._state = await self._store.async_load() or {}

    async def _async_update_data(self) -> RadonData:
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        try:
            if ble_device is None:
                raise RadonError("device is not in Bluetooth range")
            if not self.flex:
                data = await read_radoneye(ble_device)
                self._last_ok = dt_util.utcnow()
                return data
            data, log = await read_flex(ble_device, self._state.get("last_key"))
        except RadonError as err:
            if not self.flex and self.data is not None and self._last_ok is not None \
                    and dt_util.utcnow() - self._last_ok <= RADONEYE_KEEP_VALUE:
                # weak signal: one failed poll should not leave a gap in the history
                _LOGGER.info("%s read failed (%s), keeping the last value", self.name_ble, err)
                return self.data
            if self.flex:
                self.update_interval = FLEX_RETRY_INTERVAL
                if self._advertisement_usable() and self.data is not None:
                    _LOGGER.warning("EcoQube Flex read failed (%s), keeping the advertised value", err)
                    return self.data
            raise UpdateFailed(f"{self.name_ble}: {err}") from err

        # Flex: check once that the advertised value matches the measurement, then trust it
        now = data.sensors.get("radon")
        if self.adv_radon is not None and now is not None:
            ok = abs(self.adv_radon - now) <= max(5.0, 0.2 * now)
            if ok != self._state.get("adv_ok"):
                _LOGGER.info("EcoQube Flex: advertised %s vs measured %s -> passive value %s",
                             self.adv_radon, now, "used" if ok else "not used")
                self._state["adv_ok"] = ok
                await self._store.async_save(self._state)
        if log.entries:  # an empty or failed download keeps the old key, so nothing is skipped
            self._pending_entries = log.entries
            self._pending_key = log.device_last_key
        self.update_interval = FLEX_INTERVAL
        self.hass.async_create_task(self.async_import_history())
        return data

    # ---------------------------------------------------------------- EcoQube Flex extras

    def _advertisement_usable(self) -> bool:
        return bool(self._state.get("adv_ok")) and self.adv_time is not None \
            and dt_util.utcnow() - self.adv_time <= FLEX_ADVERTISEMENT_MAX_AGE

    @callback
    def async_advertisement(self, info: bluetooth.BluetoothServiceInfoBleak, _: bluetooth.BluetoothChange) -> None:
        """Passive: current radon from the advertisement name, without connecting."""
        radon, _key = flex_from_advertisement(info.name or "")
        if radon is None:
            return
        self.adv_radon, self.adv_time = radon, dt_util.utcnow()
        if self._state.get("adv_ok") and self.data is not None:
            self.data.sensors["radon"] = float(radon)
            self.async_update_listeners()

    async def async_import_history(self) -> None:
        """Hourly log entries -> long-term statistics of the radon sensor (device values win)."""
        if self._pending_key is None or self.config_entry is None:
            return
        entity_id = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{self.address}_radon")
        if entity_id is None:
            return  # entities not created yet; called again after platform setup
        limit = dt_util.utcnow() - IMPORT_MIN_AGE
        hours: dict[datetime, float] = {}
        last_written: int | None = None
        held_back = False
        for entry in self._pending_entries:  # ordered by key = chronological
            if entry["ts"] is None:
                continue
            start = datetime.fromtimestamp(entry["ts"] - entry["ts"] % 3600, tz=timezone.utc)
            if start > limit:
                held_back = True  # newer hours are fetched again by the next daily read
                break
            hours[start] = float(entry["bq"])
            last_written = entry["key"]
        key = last_written if held_back else self._pending_key
        self._pending_entries, self._pending_key = [], None
        if hours:
            meta: dict[str, Any] = {
                "has_sum": False,
                "name": None,
                "source": "recorder",
                "statistic_id": entity_id,
                "unit_of_measurement": UNIT_BQ,
            }
            if StatisticMeanType is not None:
                meta["mean_type"] = StatisticMeanType.ARITHMETIC
            else:
                meta["has_mean"] = True
            if RADON_UNIT_CLASS:
                meta["unit_class"] = RADON_UNIT_CLASS
            stats = [StatisticData(start=s, mean=v, min=v, max=v) for s, v in sorted(hours.items())]
            async_import_statistics(self.hass, StatisticMetaData(**meta), stats)
            _LOGGER.info("EcoQube Flex: imported %d hours into %s", len(stats), entity_id)
        if key is not None:
            self._state["last_key"] = key
            await self._store.async_save(self._state)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    address = entry.data[CONF_ADDRESS]
    await close_stale_connections_by_address(address)
    if not bluetooth.async_ble_device_from_address(hass, address, connectable=True):
        raise ConfigEntryNotReady(f"{entry.title} ({address}) is not in Bluetooth range")

    coordinator = RadonCoordinator(hass, entry)
    await coordinator.async_load()
    if coordinator.flex:
        info = bluetooth.async_last_service_info(hass, address, connectable=False)
        if info and info.name:
            coordinator.adv_radon, _ = flex_from_advertisement(info.name)
            coordinator.adv_time = dt_util.utcnow()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if coordinator.flex:
        await coordinator.async_import_history()  # first read happened before the entities existed
        entry.async_on_unload(
            bluetooth.async_register_callback(
                hass,
                coordinator.async_advertisement,
                bluetooth.BluetoothCallbackMatcher(address=address),
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
