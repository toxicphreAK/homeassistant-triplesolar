"""Gemeinsame Basis der Entitäten."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_CONNECTION,
    CONF_HEAT_PUMP_ID,
    CONF_HOSTNAME,
    CONNECTION_CLOUD,
    DOMAIN,
    MANUFACTURER,
    MODEL,
)
from .coordinator import CloudCoordinator, ModbusCoordinator


def device_identifier(coordinator: ModbusCoordinator | CloudCoordinator) -> str:
    """Stabile Kennung der Anlage je Verbindung.

    Modbus TLS: der gekoppelte Hostname (``hpcb-xxxxxx.local``) — er bleibt,
    wenn die IP wechselt. Modbus TCP: Host. Cloud: die Wärmepumpen-ID.
    Lokal und Cloud werden bewusst NICHT zu einem Gerät verschmolzen: es
    gibt keine dokumentierte Zuordnung zwischen Cloud-ID und Hostname.
    """
    data = coordinator.config_entry.data
    if data[CONF_CONNECTION] == CONNECTION_CLOUD:
        return f"cloud-{data[CONF_HEAT_PUMP_ID]}"
    return data.get(CONF_HOSTNAME) or data[CONF_HOST]


@callback
def async_track_sw_version(hass: HomeAssistant, coordinator: CloudCoordinator) -> CALLBACK_TYPE:
    """Firmware-Stand aus der Cloud am Gerät führen und nachziehen.

    Die Anlage aktualisiert sich selbst (OTA), ohne dass Home Assistant neu
    lädt — deshalb nach jedem Abruf vergleichen, nicht nur beim Einrichten.
    Erst aufrufen, wenn die Plattformen das Gerät angelegt haben.
    """
    registry = dr.async_get(hass)
    entry_id = coordinator.config_entry.entry_id
    identifiers = {(DOMAIN, device_identifier(coordinator))}
    synced: list[str | None] = [None]

    @callback
    def _sync() -> None:
        # async_get_or_create statt Suche über die Kennung: die ist ab HA 2026.x
        # veraltet, ihr Nachfolger fehlt im unterstützten Minimum 2025.3.
        version = coordinator.software_version
        if version and version != synced[0]:
            registry.async_get_or_create(
                config_entry_id=entry_id, identifiers=identifiers, sw_version=version
            )
            synced[0] = version

    _sync()
    return coordinator.async_add_listener(_sync)


class TripleSolarEntity[T: (ModbusCoordinator, CloudCoordinator)](CoordinatorEntity[T]):
    """Basis aller Entitäten.

    ``register_keys`` sind die Modbus-Register, aus denen die Entität ihren
    Wert bildet. Der Coordinator liest nur Register, die eine gerade
    hinzugefügte Entität angemeldet hat.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: T, key: str, *, register_keys: Iterable[str] = ()) -> None:
        super().__init__(coordinator)
        self._register_keys = tuple(register_keys)
        ident = device_identifier(coordinator)
        self._attr_unique_id = f"{ident}-{key}"
        is_cloud = isinstance(coordinator, CloudCoordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, ident)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=f"{MODEL} (Cloud)" if is_cloud else MODEL,
            configuration_url="https://my.triplesolar.eu",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._register_keys and isinstance(self.coordinator, ModbusCoordinator):
            # Abgemeldet wird beim Entfernen, also auch beim Deaktivieren.
            self.async_on_remove(self.coordinator.async_register_keys(self._register_keys))

    @property
    def available(self) -> bool:
        """Erst mit Daten verfügbar.

        Ein Modbus-Eintrag ruft erst nach dem Hinzufügen der Entitäten ab
        (gelesen wird nur, was sie anmelden), ``last_update_success`` ist bis
        dahin aber schon ``True``. Ohne diese Prüfung stünde bis zum ersten
        Abruf ``unknown`` oder eine erfundene 0 (aktive Meldungen) im Verlauf.
        """
        return super().available and self.coordinator.data is not None

    @property
    def coordinator_data(self) -> dict[str, Any]:
        """Daten des letzten Abrufs; leer, solange noch keiner gelang.

        Ein Modbus-Eintrag lädt auch, wenn der erste Abruf scheitert — dann
        ist ``coordinator.data`` ``None``.
        """
        return self.coordinator.data or {}


class ModbusRegisterEntity(TripleSolarEntity[ModbusCoordinator]):
    """Entität, deren Wert genau ein Modbus-Register ist.

    Der ``key`` der Description ist der Registerkey. Kennt die Firmware das
    Register nicht (``coordinator.unsupported``) oder meldet sie dafür
    gerade einen Gerätefehler (``coordinator.device_failures``), ist die
    Entität nicht verfügbar statt ``unknown``.
    """

    def __init__(self, coordinator: ModbusCoordinator, description: EntityDescription) -> None:
        super().__init__(coordinator, description.key, register_keys=(description.key,))
        self.entity_description = description

    @property
    def available(self) -> bool:
        key = self.entity_description.key
        return (
            super().available
            and key not in self.coordinator.unsupported
            and key not in self.coordinator.device_failures
        )
