"""Firmware-Update — nur Anzeige: installierter Stand (Cloud) gegen Release Notes.

Installieren kann Home Assistant nicht und soll es nicht: die Anlage holt
neue Firmware selbst, sobald sie online ist (Release Notes 2026.02.02).
Das Entity zeigt, ob der Stand der Anlage hinter der veröffentlichten
Ausgabe liegt, und liefert deren Text.
"""

from __future__ import annotations

import logging

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TripleSolarConfigEntry
from .coordinator import CloudCoordinator, ReleaseNotesCoordinator
from .entity import TripleSolarEntity
from .release_notes import ReleaseNotesClient, ReleaseNotesError, version_key

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TripleSolarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    if not isinstance(coordinator, CloudCoordinator):
        return
    releases = ReleaseNotesCoordinator(hass, entry, ReleaseNotesClient(async_get_clientsession(hass)))
    # Kein first_refresh: ist die Kennisbank nicht erreichbar, soll das nur
    # dieses Entity treffen, nicht die Einrichtung der Cloud-Verbindung.
    await releases.async_refresh()
    async_add_entities([FirmwareUpdate(coordinator, releases)])


class FirmwareUpdate(TripleSolarEntity[CloudCoordinator], UpdateEntity):
    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.RELEASE_NOTES

    def __init__(self, coordinator: CloudCoordinator, releases: ReleaseNotesCoordinator) -> None:
        super().__init__(coordinator, "firmware")
        self.releases = releases

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.releases.async_add_listener(self._handle_coordinator_update))

    @property
    def available(self) -> bool:
        return super().available and self.releases.last_update_success

    @property
    def installed_version(self) -> str | None:
        return self.coordinator.software_version

    @property
    def latest_version(self) -> str | None:
        return self.releases.data.version if self.releases.data else None

    @property
    def release_url(self) -> str | None:
        return self.releases.data.url if self.releases.data else None

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        # Datumsversionen mit und ohne Build-Ziffer (2026.06.19 = 2026.06.19.0).
        latest, installed = version_key(latest_version), version_key(installed_version)
        if latest is None or installed is None:
            # Unbekanntes Format: lieber kein Update melden als dauerhaft ein falsches.
            _LOGGER.debug("Versionen nicht vergleichbar: %s / %s", latest_version, installed_version)
            return False
        return latest > installed

    async def async_release_notes(self) -> str | None:
        if self.releases.data is None:
            return None
        try:
            return await self.releases.client.notes(self.releases.data)
        except ReleaseNotesError as exc:
            raise HomeAssistantError(f"Release Notes nicht abrufbar: {exc}") from exc
