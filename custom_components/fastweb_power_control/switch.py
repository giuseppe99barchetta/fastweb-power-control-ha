"""Portal switches for Fastweb Power Control."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import FastwebConfigEntry
from .entity import FastwebSettingEntity

PARALLEL_UPDATES = 1

SWITCHES = (
    ("led", "led_all"),
    ("led", "led_meter"),
    ("led", "led_internet"),
    ("led", "buzzer"),
    ("notifications", "power_limit"),
    ("notifications", "provider_disconnection"),
    ("notifications", "monthly_budget"),
    ("notifications", "holiday_mode"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FastwebConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [FastwebSettingSwitch(coordinator, entry, group, key) for group, key in SWITCHES]
    )


class FastwebSettingSwitch(FastwebSettingEntity, SwitchEntity):
    """A writable boolean setting from the Fastweb portal."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        return bool(self.setting_value)

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_setting(self._settings_group, self.key, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_setting(self._settings_group, self.key, False)
