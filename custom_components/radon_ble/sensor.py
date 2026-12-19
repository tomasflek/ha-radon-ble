"""Sensors of Radon BLE devices."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import RadonCoordinator
from .const import UNIT_BQ, UNIT_PULSES
from .protocol import model_name

# Native radon device class (with Bq/m³ <-> pCi/L conversion) exists since HA 2026.8.
RADON = getattr(SensorDeviceClass, "RADON", None)


def _radon(key: str, name: str) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key,
        name=name,
        device_class=RADON,
        native_unit_of_measurement=UNIT_BQ,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:radioactive",
    )


# Names match the rd200_ble integration, so entity IDs stay the same after switching.
COMMON = [
    _radon("radon", "Radon"),
    _radon("radon_1day_level", "Radon 1-day Level"),
    _radon("radon_1month_level", "Radon 1-month Level"),
    _radon("radon_peak", "Radon Peak"),
    SensorEntityDescription(
        key="radon_uptime",
        name="Radon Uptime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="radon_uptime_string",
        name="Radon Uptime String",
        icon="mdi:timer-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
]
RADONEYE_ONLY = [
    SensorEntityDescription(
        key="radon_C_now",
        name="Radon C pulse now",
        native_unit_of_measurement=UNIT_PULSES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:radioactive-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="radon_C_last",
        name="Radon C pulse last",
        native_unit_of_measurement=UNIT_PULSES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:radioactive-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: RadonCoordinator = entry.runtime_data
    descriptions = COMMON if coordinator.flex else COMMON + RADONEYE_ONLY
    async_add_entities(RadonSensor(coordinator, d) for d in descriptions)


class RadonSensor(CoordinatorEntity[RadonCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: RadonCoordinator, description: SensorEntityDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.address}_{description.key}"
        data = coordinator.data
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            name=coordinator.name_ble,
            manufacturer="Ecosense" if coordinator.flex else "FTLAB",
            model=model_name(coordinator.name_ble),
            serial_number=data.serial or None,
            hw_version=data.hardware or None,
            sw_version=data.firmware or None,
        )

    @property
    def native_value(self) -> StateType:
        return self.coordinator.data.sensors.get(self.entity_description.key)
