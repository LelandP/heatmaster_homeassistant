"""Platform for sensor integration."""
from __future__ import annotations

import logging

from cachetools import TTLCache, cached
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .heatmasterajax import HeatmasterAjax

_LOGGER = logging.getLogger(__name__)

DOMAIN="heatmaster_hassio"
# Define the entities that expose controller readings and state in Home Assistant.
SENSOR_LIST = [["Water Temperature", "Temperature", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.FAHRENHEIT],
               ["O2", "o2", "oxygen", "%"],
               # This can be the text "MaxAir" during Cold Start, not only a percentage.
               ["Top Damper", "Top Damper", None, None],
               ["Bottom Damper", "Bot Damper", "damper_pos", "%"],
               ["Furnace Status", "Status", "status", None],
               ["Boiler Alarm", "Alarm", None, None],
               ["Boiler Alarm Message", "Alarm Message", None, None],
               ["Boiler Bypass", "Bypass", None, None],
               ["Boiler Timer Cycle", "Timer Cycle", None, None],
               ["Boiler Timer Remaining", "Timer Remaining", SensorDeviceClass.DURATION, UnitOfTime.SECONDS]]

def setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the sensor platform."""
    # A single shared data source keeps all sensors on the same controller poll.
    hm_data = HeatmasterData(HeatmasterAjax(config["ip"]))
    sensors = [HeatMasterSensor(hm_data, data[0], data[1], data[2], data[3]) for data in SENSOR_LIST]
    add_entities(sensors)

class HeatMasterSensor(SensorEntity):
    """Representation of a Sensor configured via legacy YAML."""

    def __init__(self, heatmaster_data, name, value_key, device_class, unit_of_mesurement):
        super().__init__()
        self._name = f"{DOMAIN} {name}"
        self._value_key = value_key
        self._unique_id = f"{self._name.lower()}-{self._value_key.replace(' ', '_').lower()}"
        self._value = None
        self._available = True
        self.hm = heatmaster_data
        self.data = None
        
        # self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_device_class = device_class
        if unit_of_mesurement is not None:
            self._attr_native_unit_of_measurement = unit_of_mesurement

    @property
    def name(self) -> str:
        """Return the name of the entity."""
        return self._name

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor."""
        return self._unique_id

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self._available

    @property
    def native_value(self):
        return self._value

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Show percent for numeric damper readings, but not for MaxAir text."""
        if self._value_key == "Top Damper":
            # Preserve the controller's Cold Start state without labeling it a percent.
            return "%" if isinstance(self._value, (int, float)) else None
        return getattr(self, "_attr_native_unit_of_measurement", None)

    def update(self) -> None:
        """Fetch the shared poll result and mark unavailable values appropriately."""
        # Distinguish loss of the controller from an individual reading that is
        # absent in an otherwise valid poll, so entity availability stays meaningful.
        self.hm.update()
        data = self.hm.data
        if not data:
            # Keep the entity available with its last good value through brief
            # transport failures; otherwise one reset makes HA show unknown.
            _LOGGER.debug(
                "Heatmaster entity update: key=%s keeping_last_value=%r reason=no_poll_data",
                self._value_key,
                self._value,
            )
            return

        # An omitted field in a partial response also preserves the last good
        # value, while a present field (including numeric zero) refreshes it.
        if self._value_key in data:
            self._value = data[self._value_key]
            self._available = True
        _LOGGER.debug(
            "Heatmaster entity update: key=%s available=%s present=%s value=%r",
            self._value_key,
            self._available,
            self._value_key in data,
            self._value,
        )

class HeatmasterData:
    def __init__(self, heatmaster_ajax):
        self.heatmaster_ajax = heatmaster_ajax
        self.data = None

    # Coordinate Home Assistant's per-entity updates around one brief shared
    # polling window, avoiding unnecessary requests to the controller.
    @cached(cache=TTLCache(maxsize=10, ttl=5))
    def update(self):
        self.data = self.heatmaster_ajax.get_data()
        _LOGGER.debug(f"Raw Data from HeatMasterClass: {self.data}")
