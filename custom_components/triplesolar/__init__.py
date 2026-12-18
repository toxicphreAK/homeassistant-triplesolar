"""Triple Solar PVT-Wärmepumpe 5.0 — lokal per Modbus TLS/TCP oder über myTripleSolar."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud import CloudClient, cloud_entry_title, mask_id
from .const import CONF_CONNECTION, CONF_HEAT_PUMP_ID, CONNECTION_CLOUD
from .coordinator import CloudCoordinator, ModbusCoordinator, async_create_modbus_client
from .entity import async_track_sw_version

MODBUS_PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
# Vorerst nur lesen: die Schreib-Entitäten sind noch nicht an einer echten Anlage
# geprüft (Unit-ID, Flash — „Offene Punkte" in docs/modbus-api.md). Ein Fehler träfe
# sonst die Wärmepumpe statt das Log. Freischalten, sobald jede einzeln verifiziert ist.
MODBUS_WRITE_PLATFORMS = [Platform.NUMBER, Platform.SELECT, Platform.SWITCH]
# Die Cloud wird nur gelesen: Schreibzugriffe über eine undokumentierte
# Schnittstelle sind ein Risiko, das der lokale Weg nicht hat. Das Update-Entity
# zeigt neue Firmware nur an — installieren tut die Anlage selbst.
CLOUD_PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.UPDATE]

type TripleSolarConfigEntry = ConfigEntry[ModbusCoordinator | CloudCoordinator]


def platforms_for(entry: ConfigEntry) -> list[Platform]:
    return CLOUD_PLATFORMS if entry.data[CONF_CONNECTION] == CONNECTION_CLOUD else MODBUS_PLATFORMS


async def async_setup_entry(hass: HomeAssistant, entry: TripleSolarConfigEntry) -> bool:
    coordinator: ModbusCoordinator | CloudCoordinator
    if entry.data[CONF_CONNECTION] == CONNECTION_CLOUD:
        _async_mask_cloud_title(hass, entry)
        client = CloudClient(async_get_clientsession(hass), entry.data["email"], entry.data["password"])
        coordinator = CloudCoordinator(hass, entry, client)
        await coordinator.async_config_entry_first_refresh()
    else:
        # Optionen (Unit-ID) haben Vorrang vor den Daten der Ersteinrichtung.
        modbus = await async_create_modbus_client(hass, {**entry.data, **entry.options})
        coordinator = ModbusCoordinator(hass, entry, modbus)
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_reload_on_options))
    await hass.config_entries.async_forward_entry_setups(entry, platforms_for(entry))
    if isinstance(coordinator, CloudCoordinator):
        entry.async_on_unload(async_track_sw_version(hass, coordinator))
    else:
        # Erst nach den Plattformen: gelesen wird nur, was eine Entität
        # angemeldet hat. Lädt auch, wenn die Anlage nicht antwortet:
        # Diagnosedaten gibt es nur für geladene Einträge, und ohne sie lässt
        # sich ein Lesefehler an einer fremden Anlage nicht klären. Die
        # Entitäten sind dann nicht verfügbar, der Coordinator versucht es im
        # Abfrageintervall weiter.
        await coordinator.async_refresh()
    return True


def _async_mask_cloud_title(hass: HomeAssistant, entry: TripleSolarConfigEntry) -> None:
    """Vorgabetitel ``"<ID> (Cloud)"`` früherer Versionen maskieren.

    Hatte die Wärmepumpe in myTripleSolar keinen Namen, stand die volle ID im
    Titel und damit im Coordinator-Namen und jeder Logzeile. Ein vom Nutzer
    vergebener Titel bleibt, wie er ist. Vor dem Coordinator aufrufen.
    """
    heat_pump_id = entry.data[CONF_HEAT_PUMP_ID]
    if entry.title == cloud_entry_title(heat_pump_id):
        hass.config_entries.async_update_entry(entry, title=cloud_entry_title(mask_id(heat_pump_id)))


async def async_unload_entry(hass: HomeAssistant, entry: TripleSolarConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, platforms_for(entry))
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded


async def _async_reload_on_options(hass: HomeAssistant, entry: TripleSolarConfigEntry) -> None:
    # Nur bei geänderten Optionen neu laden — die Adress-Aktualisierung
    # nach einem DHCP-Umzug ändert die Daten und ist bereits wirksam.
    if dict(entry.options) != entry.runtime_data.options_snapshot:
        await hass.config_entries.async_reload(entry.entry_id)
