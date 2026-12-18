"""Datenabruf: ein Coordinator je Verbindung (Modbus lokal oder Cloud)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import zeroconf
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .cloud import CloudAuthError, CloudClient, CloudError
from .const import (
    CONF_CLIENT_CERT,
    CONF_CLIENT_KEY,
    CONF_CONNECTION,
    CONF_HEAT_PUMP_ID,
    CONF_HOSTNAME,
    CONF_MODULES,
    CONF_ROOT_CA,
    CONF_UNIT_ID,
    CONNECTION_MODBUS_TLS,
    CONTROL_KEEP_ALIVE_S,
    DEFAULT_CLOUD_SCAN_S,
    DEFAULT_MODBUS_SCAN_S,
    DEFAULT_MODULES,
    DEFAULT_UNIT_ID,
    DOMAIN,
    MODBUS_DISCOVERY_TIMEOUT_S,
    RELEASE_NOTES_SCAN_S,
)
from .modbus import ModbusClient, ModbusError, ModbusExceptionResponse, TlsCredentials, build_ssl_context
from .pairing import MODBUS_TLS_SERVICE_TYPE, PairingError, discover_service
from .registers import OperatingMode, ReadBlock, Register, RegisterType, plan_reads, registers_by_key
from .release_notes import Release, ReleaseNotesClient, ReleaseNotesError

_LOGGER = logging.getLogger(__name__)

# Modbus-Exception 2: Adresse unbekannt. Eine Firmware vor 2026.09.01.0
# oder eine Anlage ohne optionales Zubehör kann einzelne Register nicht
# kennen; die werden einmal einzeln geprüft und danach ausgelassen. Ab
# Firmware 2026.09.30.0 kommt ein fehlendes Register im Block stattdessen
# als 0xFFFF — siehe ``Register.ffff_unsupported``.
ILLEGAL_DATA_ADDRESS = 2

# Modbus-Exception 4: Gerätefehler. Ob die Anlage damit ein fehlendes
# Register oder einen vorübergehenden Fehler meint, ist undokumentiert;
# das Register wird deshalb nicht ausgelassen, sondern alle
# ``DEVICE_FAILURE_RETRY_S`` erneut einzeln gelesen, bis es wieder antwortet.
SERVER_DEVICE_FAILURE = 4

# Pause eines Registers mit Exception 4 bis zum nächsten Einzelzugriff. Bei
# dauerhaft fehlendem Zubehör änderte ein Zugriff in jedem Abruf nichts am
# Ergebnis; dazwischen wird der Rest seines Blocks in Teilblöcken gelesen.
DEVICE_FAILURE_RETRY_S = 600

# Zusatz zur Meldung bei Exception 4 auf einem ``Register.optional``.
OPTIONAL_REGISTER_HINT = (
    ". Das Register ist optional: vermutlich fehlt der zugehörige Fühler bzw. das Zubehör, "
    "oder die Funktion (etwa Kühlen) ist nicht aktiv"
)

# Ergebnis des letzten Lesezugriffs je Block (Diagnosedaten, Blockbericht).
# Antwortet die Anlage mit einer Exception, steht dort „Exception <Code>".
BLOCK_OK = "ok"
# Ein Register des Blocks fehlt oder scheitert gerade: der Rest wird in
# lückenlosen Teilblöcken gelesen, die Ergebnisse je Register stehen in
# ``unsupported`` und ``device_failures``.
BLOCK_SUB_BLOCKS = "in Teilblöcken"
# Wie eben, aber ein Teilblock wurde mit Exception 2 oder 4 abgelehnt und
# einzeln nachgelesen — oder es gab nur fällige Wiederholungen einzeln zu lesen.
BLOCK_PER_REGISTER = "registerweise"
BLOCK_PAUSED = "pausiert"  # jedes noch unterstützte Register wartet auf seine Wiederholung
BLOCK_SKIPPED = "ausgelassen"  # kein Register des Blocks wird unterstützt
BLOCK_NOT_READ = "nicht gelesen"  # der Abruf brach vorher ab
BLOCK_CONNECTION_ERROR = "Verbindungsfehler"

# Frühestens so oft wird nach einem Verbindungsfehler per mDNS nach der
# (per DHCP vielleicht umgezogenen) Adresse der gekoppelten Anlage gesucht.
REDISCOVERY_INTERVAL_S = 300

# Das einzige zyklisch geschriebene Register: der Hersteller verlangt es für
# das Leistungsbudget. Alles andere wird nur bei Änderung geschrieben, weil
# offen ist, ob die Anlage Schreibzugriffe im Flash ablegt.
POWER_BUDGET_KEY = "control_power_budget"
OPERATING_MODE_KEY = "control_operating_mode"
# Gelesen, wenn ohne Budget nur die Modbus-Steuerung Verkehr braucht.
KEEP_ALIVE_READ_KEY = "heat_pump_state"
# In jedem Abruf gelesen, auch ohne Entität dazu: sonst prüfte ein Abruf ohne
# angemeldete Register die Verbindung gar nicht.
CONNECTION_CHECK_KEY = "heat_pump_state"


def block_failure(exc: ModbusError) -> str:
    """Ergebnis eines gescheiterten Lesezugriffs für den Blockbericht."""
    if isinstance(exc, ModbusExceptionResponse):
        return f"Exception {exc.code}"
    return BLOCK_CONNECTION_ERROR


def credentials_from_entry(data: dict[str, Any]) -> TlsCredentials:
    return TlsCredentials(
        root_ca_pem=data[CONF_ROOT_CA],
        client_cert_pem=data[CONF_CLIENT_CERT],
        client_key_pem=data[CONF_CLIENT_KEY],
        device_hostname=data[CONF_HOSTNAME],
    )


async def async_create_modbus_client(hass: HomeAssistant, data: dict[str, Any]) -> ModbusClient:
    """Client aus Entry-Daten; der TLS-Kontext wird im Executor gebaut."""
    ssl_context = None
    expected = None
    if data[CONF_CONNECTION] == CONNECTION_MODBUS_TLS:
        creds = credentials_from_entry(data)
        ssl_context = await hass.async_add_executor_job(build_ssl_context, creds)
        expected = creds.device_hostname
    return ModbusClient(
        data[CONF_HOST],
        data[CONF_PORT],
        unit_id=data.get(CONF_UNIT_ID, DEFAULT_UNIT_ID),
        ssl_context=ssl_context,
        expected_hostname=expected,
    )


class ModbusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Liest die Register der angemeldeten Entitäten, schreibt Holding-Register.

    Entitäten melden beim Hinzufügen die Register an, die sie anzeigen
    (``async_register_keys``); standardmäßig deaktivierte Entitäten legt
    Home Assistant gar nicht an, ihre Register kosten also keine Anfrage.
    Nach Schreibzugriffen auf die Modbus-Steuerung hält ein eigener Timer
    (``CONTROL_KEEP_ALIVE_S``) Budget und Steuerung bei der Anlage wach.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: ModbusClient) -> None:
        scan = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_S)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} modbus {entry.data[CONF_HOST]}",
            update_interval=timedelta(seconds=scan),
        )
        self.client = client
        self.options_snapshot = dict(entry.options)
        self.modules: int = entry.options.get(CONF_MODULES, entry.data.get(CONF_MODULES, DEFAULT_MODULES))
        self.registers: dict[str, Register] = registers_by_key(self.modules)
        self.unsupported: set[str] = set()
        # Register, die zuletzt mit Exception 4 geantwortet haben, mit der
        # Antwort; ihr Block wird in Teilblöcken gelesen, bis alle antworten.
        self.device_failures: dict[str, ModbusExceptionResponse] = {}
        # Je Register aus ``device_failures``: ab wann (``time.monotonic()``)
        # es erneut gelesen wird.
        self._retry_at: dict[str, float] = {}
        # Angemeldete Register mit der Zahl der Entitäten, die sie brauchen
        # (COP und Energiezähler teilen sich die Leistung eines Moduls).
        self._registered: Counter[str] = Counter()
        # Leseplan des letzten Abrufs; neu geplant wird erst vor dem nächsten,
        # nicht bei jeder Anmeldung während des Plattform-Setups.
        self._blocks: list[ReadBlock] = []
        self._plan_stale = True
        # Diagnose: Ergebnis je Block im letzten Abruf, letzter gelungener Abruf.
        self.block_results: dict[ReadBlock, str] = {}
        self.last_success: datetime | None = None
        # Den Blockbericht gibt es nur, wenn schon der erste Abruf scheitert —
        # einmal, nicht in jedem Neuversuch; die Entwarnung danach ebenso.
        self._first_fetch = True
        self._failure_reported = False
        # ``None`` bis zur ersten Suche: ``time.monotonic()`` zählt ab Systemstart,
        # ein Startwert 0.0 unterdrückte sie in den ersten 5 min nach dem Booten.
        self._last_rediscovery: float | None = None
        # Keep-Alive: zuletzt geschriebenes Budget (Rohwert, ``None`` = keine
        # Grenze) und ob eine Betriebsart ≠ aus per Modbus vorgegeben ist.
        self._power_budget: int | None = None
        self._modbus_control = False
        self._keep_alive_failing = False
        self._cancel_keep_alive: CALLBACK_TYPE | None = None
        self._keep_alive_task: asyncio.Task[None] | None = None
        # Schreiben und Keep-Alive schließen sich aus: ein Takt, der mitten
        # in einen Schreibzugriff fällt, sähe sonst noch das alte Budget und
        # schriebe es nach dem neuen auf die Anlage.
        self._write_lock = asyncio.Lock()

    async def _async_update_data(self) -> dict[str, Any]:
        self.block_results = {}
        try:
            data = await self._async_read_registers()
        except UpdateFailed as exc:
            if self._first_fetch:
                self._log_block_report(exc)
                self._failure_reported = True
            raise
        finally:
            self._first_fetch = False
        if self._failure_reported:
            _LOGGER.info("Die Wärmepumpe antwortet wieder, die Entitäten sind verfügbar")
            self._failure_reported = False
        self.last_success = dt_util.utcnow()
        return data

    @callback
    def async_register_keys(self, keys: Iterable[str]) -> CALLBACK_TYPE:
        """Register einer Entität anmelden; der Rückgabewert meldet sie wieder ab."""
        needed = Counter(keys)
        if unknown := needed.keys() - self.registers.keys():
            raise ValueError(f"Unbekannte Register: {sorted(unknown)}")
        self._registered += needed
        self._plan_stale = True

        @callback
        def unregister() -> None:
            self._registered -= needed
            self._plan_stale = True

        return unregister

    def _replan_reads(self) -> None:
        """Leseplan aus den angemeldeten Registern, falls sich die geändert haben.

        Ein abgemeldetes Register wird nicht mehr gelesen; ein Gerätefehler
        dazu wäre veraltet und verschwindet aus ``device_failures``.
        """
        if not self._plan_stale:
            return
        self._plan_stale = False
        keys = self._registered.keys() | {CONNECTION_CHECK_KEY}
        for key in self.device_failures.keys() - keys:
            self._forget_device_failure(key)
        self._blocks = plan_reads([self.registers[key] for key in keys])

    async def _async_read_registers(self) -> dict[str, Any]:
        self._replan_reads()
        failing_before = set(self.device_failures)
        now = time.monotonic()
        paused = {key for key, retry_at in self._retry_at.items() if now < retry_at}
        data: dict[str, Any] = {}
        try:
            for block in self._blocks:
                data.update(await self._read_block(block, paused))
        except ModbusError as exc:
            self._warn_new_device_failures(failing_before)
            if not isinstance(exc, ModbusExceptionResponse):
                # Eine Modbus-Exception ist eine Antwort: die Verbindung steht,
                # die Anlage ist nicht umgezogen — die Suche verzögerte nur.
                await self._async_rediscover()
            raise UpdateFailed(str(exc)) from exc
        # Exception 2 zählt nicht als Antwort: ein nicht unterstütztes Register
        # liefert auch bei funktionierender Anlage keinen Wert. Ein pausiertes
        # wurde gar nicht gelesen.
        answered = data.keys() - self.unsupported - paused
        if answered and answered <= self.device_failures.keys():
            # Kein einziges Register lesbar: ein Ausfall, kein Teilausfall.
            # Die Meldung von UpdateFailed (und der Blockbericht) genügt;
            # Warnungen je Register wären hier nur Rauschen. Gemerkt bleiben
            # nur Register, die schon vor dem Ausfall scheiterten und gewarnt
            # sind; erst während des Ausfalls gescheiterte warnen, falls sie
            # danach weiter scheitern.
            exc = next(failure for key, failure in self.device_failures.items() if key in answered)
            for key in self.device_failures.keys() - failing_before:
                self._forget_device_failure(key)
            raise UpdateFailed(f"Alle Register melden einen Gerätefehler, z. B. {exc}") from exc
        self._warn_new_device_failures(failing_before)
        return data

    async def _async_rediscover(self) -> None:
        """Neue IP der gekoppelten Anlage per mDNS suchen (nur Modbus TLS).

        Die Kopplung bindet an den Hostnamen, nicht an die IP. Ändert der
        Router die Adresse, findet die Anlage sich unter ``_mbap-s._tcp``
        mit demselben Hostnamen wieder; die neue Adresse wird im Entry
        gespeichert, damit sie den nächsten Neustart überlebt.
        """
        entry = self.config_entry
        if entry.data[CONF_CONNECTION] != CONNECTION_MODBUS_TLS:
            return
        now = time.monotonic()
        if self._last_rediscovery is not None and now - self._last_rediscovery < REDISCOVERY_INTERVAL_S:
            return
        self._last_rediscovery = now
        try:
            aiozc = await zeroconf.async_get_async_instance(self.hass)
            found = await discover_service(
                aiozc,
                MODBUS_TLS_SERVICE_TYPE,
                timeout=MODBUS_DISCOVERY_TIMEOUT_S,
                expected_hostname=entry.data[CONF_HOSTNAME],
            )
        except PairingError as exc:
            _LOGGER.debug("Wärmepumpe per mDNS nicht gefunden: %s", exc)
            return
        if (found.address, found.port) == (self.client.host, self.client.port):
            return
        _LOGGER.info(
            "Wärmepumpe %s ist umgezogen: %s:%s → %s:%s",
            found.hostname,
            self.client.host,
            self.client.port,
            found.address,
            found.port,
        )
        await self.client.close()
        self.client.host, self.client.port = found.address, found.port
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: found.address, CONF_PORT: found.port}
        )

    async def _read_block(self, block: ReadBlock, paused: set[str]) -> dict[str, Any]:
        """Block lesen und das Ergebnis in ``block_results`` festhalten."""
        try:
            return await self._read_block_values(block, paused)
        except ModbusError as exc:
            self.block_results[block] = block_failure(exc)
            raise

    async def _read_block_values(self, block: ReadBlock, paused: set[str]) -> dict[str, Any]:
        keys = [k for k in block.keys if k not in self.unsupported]
        if not keys:
            self.block_results[block] = BLOCK_SKIPPED
            return {}
        if len(keys) == len(block.keys) and self.device_failures.keys().isdisjoint(keys):
            values, rejected = await self._read_run(block)
            self.block_results[block] = BLOCK_OK if rejected is None else block_failure(rejected)
            return values
        # Ein Register des Blocks ist bekannt unbekannt oder scheitert gerade:
        # der Blockzugriff schlüge sicher fehl, also nur um diese herum lesen.
        return await self._read_around_failures(block, keys, paused)

    async def _read_around_failures(
        self, block: ReadBlock, keys: list[str], paused: set[str]
    ) -> dict[str, Any]:
        """Gesunde Register in lückenlosen Teilblöcken, fällige Wiederholungen einzeln lesen."""
        healthy = [self.registers[k] for k in keys if k not in self.device_failures]
        due = [k for k in keys if k in self.device_failures and k not in paused]
        if healthy:
            self.block_results[block] = BLOCK_SUB_BLOCKS
        else:
            self.block_results[block] = BLOCK_PER_REGISTER if due else BLOCK_PAUSED
        result: dict[str, Any] = dict.fromkeys((k for k in keys if k in paused), None)
        for run in plan_reads(healthy):
            values, rejected = await self._read_run(run)
            if rejected is not None:
                self.block_results[block] = BLOCK_PER_REGISTER
            result.update(values)
        result.update(await self._read_each(due))
        return result

    async def _read_run(self, run: ReadBlock) -> tuple[dict[str, Any], ModbusExceptionResponse | None]:
        """Lückenlosen Lauf in einem Zugriff lesen.

        Lehnt die Anlage ihn mit Exception 2 oder 4 ab, wird er registerweise
        nachgelesen; die Ablehnung kommt dann mit zurück.
        """
        try:
            raw = await self._read(run.type, run.address, run.count)
        except ModbusExceptionResponse as exc:
            if exc.code not in (ILLEGAL_DATA_ADDRESS, SERVER_DEVICE_FAILURE):
                raise
            _LOGGER.debug("%s, wird registerweise nachgelesen", exc)
            return await self._read_each(list(run.keys)), exc
        values = {
            key: self._decode(self.registers[key], value) for key, value in zip(run.keys, raw, strict=True)
        }
        return values, None

    async def _read_each(self, keys: list[str]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in keys:
            result.update(await self._read_single(self.registers[key]))
        return result

    async def _read_single(self, reg: Register) -> dict[str, Any]:
        try:
            raw = await self._read(reg.type, reg.address, 1)
        except ModbusExceptionResponse as exc:
            if exc.code == ILLEGAL_DATA_ADDRESS:
                self._mark_unsupported(reg)
            elif exc.code == SERVER_DEVICE_FAILURE:
                self.device_failures[reg.key] = exc
                self._retry_at[reg.key] = time.monotonic() + DEVICE_FAILURE_RETRY_S
            else:
                raise
            return {reg.key: None}
        self._clear_device_failure(reg)
        return {reg.key: self._decode(reg, raw[0])}

    def _decode(self, reg: Register, raw: int) -> Any:
        """Rohwert dekodieren; 0xFFFF als „nicht unterstützt" nur, wo das Register es so meldet."""
        if reg.reports_unsupported(raw):
            self._mark_unsupported(reg)
            return None
        return reg.decode(raw)

    def _mark_unsupported(self, reg: Register) -> None:
        _LOGGER.info("Register %s (0x%04X) wird von der Anlage nicht unterstützt", reg.key, reg.address)
        self.unsupported.add(reg.key)
        self._forget_device_failure(reg.key)

    def _forget_device_failure(self, key: str) -> bool:
        """Gerätefehler samt Wiederholungszeit vergessen; ``True``, wenn einer bestand."""
        self._retry_at.pop(key, None)
        return self.device_failures.pop(key, None) is not None

    def _warn_new_device_failures(self, failing_before: set[str]) -> None:
        """Nur beim Übergang melden, nicht in jedem Abruf, solange es scheitert.

        Ein optionales Register scheitert meist an fehlendem Fühler/Zubehör oder
        inaktiver Funktion: dafür nur eine Info mit diesem Hinweis statt einer Warnung.
        """
        for key in self.device_failures:
            if key in failing_before:
                continue
            reg = self.registers[key]
            level, hint = (logging.INFO, OPTIONAL_REGISTER_HINT) if reg.optional else (logging.WARNING, "")
            _LOGGER.log(
                level,
                "Register %s (0x%04X) meldet einen Gerätefehler (Modbus-Exception 4), "
                "es wird alle %d min erneut gelesen%s",
                reg.key,
                reg.address,
                DEVICE_FAILURE_RETRY_S // 60,
                hint,
            )

    def block_report(self) -> list[dict[str, Any]]:
        """Je Leseblock Typ, Startadresse, Anzahl und Ergebnis im letzten Abruf."""
        return [
            {
                "type": block.type.value,
                "address": f"0x{block.address:04X}",
                "count": block.count,
                "result": self.block_results.get(block, BLOCK_NOT_READ),
            }
            for block in self._blocks
        ]

    def _log_block_report(self, exc: UpdateFailed) -> None:
        """Ohne Debug-Logging sichtbar: welcher Bereich wie scheiterte."""
        lines = [
            f"  {block['type']} {block['address']} (Anzahl {block['count']}): {block['result']}"
            for block in self.block_report()
        ]
        _LOGGER.warning(
            "Erster Abruf der Wärmepumpe fehlgeschlagen: %s. Die Entitäten bleiben nicht verfügbar, "
            "der Abruf wird im Abfrageintervall wiederholt. Ergebnis je Leseblock:\n%s",
            exc,
            "\n".join(lines),
        )

    def _clear_device_failure(self, reg: Register) -> None:
        if self._forget_device_failure(reg.key):
            _LOGGER.info("Register %s (0x%04X) antwortet wieder", reg.key, reg.address)

    async def _read(self, reg_type: RegisterType, address: int, count: int) -> list[int]:
        if reg_type is RegisterType.INPUT:
            return await self.client.read_input_registers(address, count)
        return await self.client.read_holding_registers(address, count)

    async def async_write(self, key: str, value: float | int) -> None:
        """Wert schreiben, sofort zurücklesen, Entitäten aktualisieren."""
        reg = self.registers[key]
        try:
            raw = reg.encode(value)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
        async with self._write_lock:
            try:
                await self.client.write_register(reg.address, raw)
                readback = await self.client.read_holding_registers(reg.address, 1)
            except ModbusError as exc:
                raise HomeAssistantError(f"Schreiben von {key} fehlgeschlagen: {exc}") from exc
            if self.data is not None:
                self.async_set_updated_data({**self.data, key: reg.decode(readback[0])})
            self._track_control_write(key, raw)

    def _track_control_write(self, key: str, raw: int) -> None:
        """Budget und Betriebsart merken, Keep-Alive danach starten oder stoppen."""
        if key == POWER_BUDGET_KEY:
            self._power_budget = raw or None  # 0 = keine Grenze, nichts zu halten
        elif key == OPERATING_MODE_KEY:
            self._modbus_control = raw != OperatingMode.OFF
        else:
            return
        if self._power_budget is None and not self._modbus_control:
            self._stop_keep_alive()
        elif self._cancel_keep_alive is None:
            self._cancel_keep_alive = async_track_time_interval(
                self.hass,
                self._start_keep_alive,
                timedelta(seconds=CONTROL_KEEP_ALIVE_S),
                name=f"{self.name} keep-alive",
                cancel_on_shutdown=True,
            )

    def _stop_keep_alive(self) -> None:
        if self._cancel_keep_alive is not None:
            self._cancel_keep_alive()
            self._cancel_keep_alive = None

    @callback
    def _start_keep_alive(self, _now: datetime) -> None:
        """Einen Takt starten, außer der vorige läuft noch.

        Antwortet die Anlage nicht, hängt jede Anfrage bis zum Timeout (so
        lang wie der Takt). Weitere Takte stauten sich sonst hinter dem
        Client, hielten Abruf und Neusuche auf und gingen als Schwall von
        Schreibzugriffen raus, sobald die Anlage wieder antwortet.
        """
        if self._keep_alive_task is not None and not self._keep_alive_task.done():
            return
        self._keep_alive_task = self.hass.async_create_background_task(
            self._async_keep_alive(), name=f"{self.name} keep-alive"
        )

    async def _async_keep_alive(self) -> None:
        """Budget erneut schreiben oder, ohne Budget, den Zustand lesen.

        Ein Fehler hier ist kein Abruffehler: die Entitäten bleiben, wie
        sie sind, und der nächste Takt versucht es wieder.
        """
        async with self._write_lock:
            # Erst unter dem Lock lesen: ein Schreibzugriff davor gilt schon.
            power_budget = self._power_budget
            if power_budget is None and not self._modbus_control:
                return  # inzwischen beendet
            await self._async_send_keep_alive(power_budget)

    async def _async_send_keep_alive(self, power_budget: int | None) -> None:
        try:
            if power_budget is not None:
                budget = self.registers[POWER_BUDGET_KEY]
                await self.client.write_register(budget.address, power_budget)
            else:
                state = self.registers[KEEP_ALIVE_READ_KEY]
                await self._read(state.type, state.address, 1)
        except ModbusError as exc:
            if not self._keep_alive_failing:
                _LOGGER.warning("Keep-Alive der Modbus-Steuerung fehlgeschlagen: %s", exc)
            self._keep_alive_failing = True
            return
        if self._keep_alive_failing:
            _LOGGER.info("Keep-Alive der Modbus-Steuerung läuft wieder")
        self._keep_alive_failing = False

    async def async_shutdown(self) -> None:
        self._stop_keep_alive()
        # Ein hängender Takt schriebe sonst nach dem Schließen über eine
        # neue Verbindung weiter.
        if self._keep_alive_task is not None:
            self._keep_alive_task.cancel()
            await asyncio.wait([self._keep_alive_task])
            self._keep_alive_task = None
        await super().async_shutdown()
        await self.client.close()


class CloudCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Status und Energiezähler aus myTripleSolar."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: CloudClient) -> None:
        scan = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_CLOUD_SCAN_S)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            # Der Name steht in jeder Logzeile des Abrufs. Der Titel trägt die
            # ID („gewährt Zugriff auf die Wärmepumpe") nur maskiert — dafür
            # sorgen Config-Flow und async_setup_entry.
            name=f"{DOMAIN} cloud {entry.title}",
            update_interval=timedelta(seconds=scan),
        )
        self.client = client
        self.options_snapshot = dict(entry.options)
        self.heat_pump_id: str = entry.data[CONF_HEAT_PUMP_ID]
        self._energy_missing = False

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            status = await self.client.status(self.heat_pump_id)
            energy = await self.client.energy_totals(self.heat_pump_id)
        except CloudAuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except CloudError as exc:
            raise UpdateFailed(str(exc)) from exc
        self._log_energy_change(energy)
        return {"status": status, "energy": energy}

    def _log_energy_change(self, energy: dict[str, float]) -> None:
        """Fehlende kWh-Zähler einmal melden, nicht in jedem Abruf.

        Die Zusammenfassung enthält die Wärmepumpen-ID nicht und darf
        deshalb ins Log.
        """
        series = self.client.last_energy_series
        if series is None:
            return
        missing = not energy
        if missing and not self._energy_missing:
            _LOGGER.warning(
                "Cloud liefert keine Energiezähler, die kWh-Sensoren bleiben ohne Wert. Zeitreihe: %s",
                series,
            )
        elif not missing and self._energy_missing:
            _LOGGER.info("Cloud liefert wieder Energiezähler. Zeitreihe: %s", series)
        self._energy_missing = missing

    @property
    def software_version(self) -> str | None:
        """Firmware-Stand laut Cloud, z. B. ``2026.12.01.1``."""
        return ((self.data or {}).get("status") or {}).get("softwareVersion") or None


class ReleaseNotesCoordinator(DataUpdateCoordinator[Release]):
    """Neueste Firmware laut Release Notes der Kennisbank.

    Selten abgefragt: die Seite ändert sich etwa einmal im Monat, und die
    Anlage aktualisiert sich ohnehin selbst, sobald sie online ist.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: ReleaseNotesClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} release notes",
            update_interval=timedelta(seconds=RELEASE_NOTES_SCAN_S),
        )
        self.client = client

    async def _async_update_data(self) -> Release:
        try:
            return await self.client.latest()
        except ReleaseNotesError as exc:
            raise UpdateFailed(str(exc)) from exc
