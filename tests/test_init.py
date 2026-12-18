"""Einrichtung in Home Assistant gegen den Fake-Modbus-Server und eine Fake-Cloud."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.triplesolar import MODBUS_PLATFORMS, MODBUS_WRITE_PLATFORMS
from custom_components.triplesolar.binary_sensor import _modbus_descriptions as binary_sensor_descriptions
from custom_components.triplesolar.cloud import CloudError
from custom_components.triplesolar.const import (
    CONF_CLIENT_CERT,
    CONF_CLIENT_KEY,
    CONF_CONNECTION,
    CONF_HEAT_PUMP_ID,
    CONF_HOSTNAME,
    CONF_MODULES,
    CONF_ROOT_CA,
    CONF_UNIT_ID,
    CONNECTION_CLOUD,
    CONNECTION_MODBUS_TCP,
    CONNECTION_MODBUS_TLS,
    CONTROL_KEEP_ALIVE_S,
    DEFAULT_MODBUS_SCAN_S,
    DOMAIN,
)
from custom_components.triplesolar.coordinator import DEVICE_FAILURE_RETRY_S, ModbusCoordinator
from custom_components.triplesolar.diagnostics import async_get_config_entry_diagnostics
from custom_components.triplesolar.modbus import ModbusClient, ModbusExceptionResponse
from custom_components.triplesolar.pairing import DiscoveryTimeout
from custom_components.triplesolar.registers import HeatPumpState, RegisterType
from custom_components.triplesolar.release_notes import Release, ReleaseNotesError

from .fakes import HOSTNAME, FakeModbusServer, FakePki, sample_registers

pytestmark = pytest.mark.usefixtures("socket_enabled")

LATEST = Release("2026.12.01.1", "https://kennisbank.triplesolar.eu/release-notes/release-notes-202612011")
RN = "custom_components.triplesolar.update.ReleaseNotesClient"


@pytest.fixture(autouse=True)
def release_notes():
    """Kein Abruf der echten Kennisbank; Tests ändern ``latest`` nach Bedarf."""
    with (
        patch(f"{RN}.latest", AsyncMock(return_value=LATEST)) as latest,
        patch(f"{RN}.notes", AsyncMock(return_value="## Nieuwe features")),
    ):
        yield latest


@pytest.fixture
def write_platforms():
    """Schreib-Plattformen für den Test freischalten — ausgeliefert ist nur Lesen."""
    with patch(
        "custom_components.triplesolar.MODBUS_PLATFORMS",
        [*MODBUS_PLATFORMS, *MODBUS_WRITE_PLATFORMS],
    ):
        yield


@pytest.fixture
async def server():
    inp, hold = sample_registers()
    srv = await FakeModbusServer(inp, hold).start()
    yield srv
    await srv.stop()


async def setup_modbus(
    hass: HomeAssistant,
    server: FakeModbusServer,
    *,
    loads: bool = True,
    enabled: tuple[str, ...] = (),
    disabled: tuple[str, ...] = (),
    **extra,
) -> MockConfigEntry:
    """Modbus-TCP-Eintrag einrichten.

    ``enabled`` / ``disabled``: Sensoren, die schon vor dem ersten Abruf ein-
    bzw. ausgeschaltet sind — gelesen werden nur Register angelegter Entitäten.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"127.0.0.1:{server.port}",
        data={
            CONF_CONNECTION: CONNECTION_MODBUS_TCP,
            CONF_HOST: "127.0.0.1",
            CONF_PORT: server.port,
            CONF_UNIT_ID: 1,
            CONF_MODULES: 1,
            **extra,
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for keys, disabled_by in ((enabled, None), (disabled, er.RegistryEntryDisabler.USER)):
        for key in keys:
            registry.async_get_or_create(
                "sensor", DOMAIN, f"127.0.0.1-{key}", config_entry=entry, disabled_by=disabled_by
            )
    assert await hass.config_entries.async_setup(entry.entry_id) is loads
    await hass.async_block_till_done()
    return entry


def eid(hass: HomeAssistant, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"127.0.0.1-{key}")
    assert entity_id, key
    return entity_id


async def enable(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str:
    """Standardmäßig deaktivierte Entität einschalten und neu laden."""
    registry = er.async_get(hass)
    entity_id = eid(hass, platform, key)
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entity_id


async def test_modbus_is_read_only_by_default(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Bis zur Prüfung an einer echten Anlage entsteht keine Entität, die schreibt."""
    entry = await setup_modbus(hass, server)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == "45.2"
    # Auch keine standardmäßig deaktivierten — die stünden nur in der Registry.
    domains = {e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert domains == {"sensor", "binary_sensor"}
    assert not domains & set(MODBUS_WRITE_PLATFORMS)
    assert not server.writes


def read_addresses(server: FakeModbusServer, function: int) -> set[int]:
    """Alle Adressen, die Lesezugriffe mit ``function`` (3 Holding, 4 Input) abdecken."""
    return {
        address
        for f, start, count in server.reads
        if f == function
        for address in range(start, start + count)
    }


async def test_fetch_reads_only_registers_of_added_entities(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Weder Holding-Register noch Register standardmäßig deaktivierter Entitäten (#3)."""
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    registry_entries = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    off = {e.unique_id.removeprefix("127.0.0.1-") for e in registry_entries if e.disabled}
    assert {"sc_status", "room_setpoint", "relative_humidity", "power_l1", "m1_cooling_valve"} <= off

    # Schon der erste Abruf liest die Register der Entitäten — sie haben sofort Werte.
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == "45.2"
    assert not read_addresses(server, 3)
    read = read_addresses(server, 4)
    assert not read & {coordinator.registers[key].address for key in off}
    assert {0x0, *range(0x1, 0x15), 0x680, 0x681} <= read  # Zustand, Meldungen, Leistungen

    # Eingeschaltet (Neuladen des Eintrags) wird das Register wieder gelesen.
    server.reads.clear()
    room_setpoint = await enable(hass, entry, "sensor", "room_setpoint")
    assert 0x123 in read_addresses(server, 4)
    assert hass.states.get(room_setpoint).state == "21.0"


@pytest.mark.usefixtures("write_platforms")
async def test_entities_are_unavailable_until_the_first_fetch(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Der erste Abruf folgt erst nach dem Hinzufügen: bis dahin kein ``unknown``, keine erfundene 0."""
    before_first_fetch: list[dict[str, str]] = []
    read_registers = ModbusCoordinator._async_read_registers

    async def record_states_then_read(coordinator: ModbusCoordinator) -> dict:
        if not before_first_fetch:
            before_first_fetch.append(entry_states(hass, coordinator.config_entry))
        return await read_registers(coordinator)

    with patch.object(ModbusCoordinator, "_async_read_registers", record_states_then_read):
        entry = await setup_modbus(hass, server)
    [states] = before_first_fetch
    domains = {e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert domains == {"sensor", "binary_sensor", "number", "select", "switch"}
    derived = {"active_messages", "fault", "m1_cop", "m1_electric_energy"}
    assert {f"127.0.0.1-{key}" for key in derived} <= states.keys()
    assert set(states.values()) == {STATE_UNAVAILABLE}, states

    states = entry_states(hass, entry)
    assert STATE_UNAVAILABLE not in states.values(), states
    assert states["127.0.0.1-active_messages"] == "1"


@pytest.mark.usefixtures("write_platforms")
async def test_write_entities_read_their_holding_registers(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    await setup_modbus(hass, server)
    holding = read_addresses(server, 3)
    assert {0x1101, 0x1108, 0x3101, 0x310A, *range(0x3601, 0x3604), *range(0x3801, 0x3804)} <= holding
    # Kühlen und Modbus-Steuerung sind standardmäßig aus.
    assert not holding & {0x2101, 0x2107, 0xB101, 0xB102, 0xB103}


ENERGY_KEYS = ("m1_electric_energy", "m1_heat_energy_heating", "m1_heat_energy_cooling")


@pytest.mark.parametrize("disabled", [("m1_cop",), ENERGY_KEYS], ids=["energy_counters_only", "cop_only"])
async def test_derived_sensors_read_their_sources(
    hass: HomeAssistant, server: FakeModbusServer, disabled: tuple[str, ...]
) -> None:
    """COP und Energiezähler lesen die Leistungen eines Moduls auch ohne deren Sensoren."""
    off = ("m1_electric_power", "m1_sink_power", *disabled)
    await setup_modbus(hass, server, disabled=off)
    assert [key for key in off if hass.states.get(eid(hass, "sensor", key)) is not None] == []
    assert {0x680, 0x681} <= read_addresses(server, 4)
    if "m1_cop" not in disabled:
        assert hass.states.get(eid(hass, "sensor", "m1_cop")).state == "3.28"
    assert hass.states.get(eid(hass, "sensor", "active_messages")).state == "1"


def test_modbus_binary_sensors_register_what_they_read() -> None:
    """Der Wert jedes Binärsensors hängt nur an seinen angemeldeten Registern (Störung: 0x0)."""
    descriptions = {desc.key: desc for desc in binary_sensor_descriptions(2)}
    assert descriptions["fault"].register_keys == ("heat_pump_state",)
    for key, desc in descriptions.items():
        assert desc.value_fn({}) is None, key
        assert desc.value_fn(dict.fromkeys(desc.register_keys, 0)) is not None, key


async def test_removed_entities_no_longer_read_their_registers(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Ohne Entität bleibt nur 0x0, damit der Abruf die Verbindung prüft; Gerätefehler sind vergessen."""
    server.device_failures.add(0x121)  # ambient_temp
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    assert set(coordinator.device_failures) == {"ambient_temp"}

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        registry.async_remove(entity.entity_id)
    await hass.async_block_till_done()
    server.reads.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert server.reads == [(4, 0x0, 1)]
    assert coordinator.data == {"heat_pump_state": HeatPumpState.DHW_PRIO}
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["device_failure_registers"] == []
    assert diag["read_blocks"] == [{"type": "input", "address": "0x0000", "count": 1, "result": "ok"}]


@pytest.mark.usefixtures("write_platforms")
async def test_modbus_setup_and_states(hass: HomeAssistant, server: FakeModbusServer) -> None:
    entry = await setup_modbus(hass, server)
    assert entry.state is ConfigEntryState.LOADED

    assert hass.states.get(eid(hass, "sensor", "heat_pump_state")).state == "dhw_prio"
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == "45.2"
    assert hass.states.get(eid(hass, "sensor", "ambient_temp")).state == "-3.5"
    assert hass.states.get(eid(hass, "sensor", "m1_electric_power")).state == "1250"
    assert hass.states.get(eid(hass, "sensor", "m1_cop")).state == "3.28"
    assert hass.states.get(eid(hass, "sensor", "m1_compressor_frequency")).state == "48.5"
    messages = hass.states.get(eid(hass, "sensor", "active_messages"))
    assert messages.state == "1"
    assert messages.attributes["codes"] == [4711]
    assert hass.states.get(eid(hass, "binary_sensor", "fault")).state == "off"
    assert hass.states.get(eid(hass, "binary_sensor", "dhw_demand")).state == "on"
    assert hass.states.get(eid(hass, "select", "dhw_profile_set")).state == "normal"
    assert hass.states.get(eid(hass, "switch", "sh_enable")).state == "on"
    assert hass.states.get(eid(hass, "number", "dhw_normal_setpoint")).state == "50.0"

    # Kühlen und Modbus-Steuerung sind standardmäßig aus.
    registry = er.async_get(hass)
    assert registry.async_get(eid(hass, "select", "control_operating_mode")).disabled
    assert registry.async_get(eid(hass, "number", "control_power_budget")).disabled
    assert registry.async_get(eid(hass, "sensor", "sc_status")).disabled

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.usefixtures("write_platforms")
async def test_writes_reach_the_heat_pump(hass: HomeAssistant, server: FakeModbusServer) -> None:
    entry = await setup_modbus(hass, server)

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": eid(hass, "select", "dhw_profile_set"), "option": "comfort"},
        blocking=True,
    )
    assert server.holding[0x310A] == 2
    assert hass.states.get(eid(hass, "select", "dhw_profile_set")).state == "comfort"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": eid(hass, "select", "sh_profile_set"), "option": "blocked"},
        blocking=True,
    )
    assert server.holding[0x1108] == 0xFFFF  # -1 als int16

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": eid(hass, "number", "dhw_eco_setpoint"), "value": 47.5},
        blocking=True,
    )
    assert server.holding[0x3601] == 475

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": eid(hass, "switch", "dhw_enable")}, blocking=True
    )
    assert server.holding[0x3101] == 0

    budget = await enable(hass, entry, "number", "control_power_budget")
    await hass.services.async_call("number", "set_value", {"entity_id": budget, "value": 3500}, blocking=True)
    assert server.holding[0xB103] == 3500

    # 0xB102 in Zehntelprozent; die Entität zeigt und nimmt weiterhin 0–100 %.
    modulation = await enable(hass, entry, "number", "control_modulation")
    state = hass.states.get(modulation)
    assert (state.attributes["min"], state.attributes["max"], state.attributes["step"]) == (0, 100, 1)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": modulation, "value": 50}, blocking=True
    )
    assert server.holding[0xB102] == 500
    assert hass.states.get(modulation).state == "50.0"


@pytest.mark.usefixtures("write_platforms")
async def test_write_out_of_range_is_rejected(hass: HomeAssistant, server: FakeModbusServer) -> None:
    await setup_modbus(hass, server)
    with pytest.raises((HomeAssistantError, ValueError)):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": eid(hass, "number", "dhw_eco_setpoint"), "value": 80},
            blocking=True,
        )
    assert server.holding[0x3601] == 450
    assert not server.writes


async def test_unsupported_register_is_skipped(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Ältere Firmware ohne 0x124: der Rest des Blocks liest weiter."""
    del server.input[0x124]
    entry = await setup_modbus(hass, server, enabled=ROOM_INPUTS_OFF)
    coordinator = entry.runtime_data
    assert coordinator.unsupported == {"input_modulation"}
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"

    # Zweiter Abruf: das bekannte Loch wird nicht mehr angefragt, der Rest
    # des Blocks in einem Teilblock statt registerweise.
    server.requests.clear()
    server.reads.clear()
    await coordinator.async_refresh()
    assert (1, 4, 0x124) not in server.requests
    assert input_reads(server, 0x120, 0x124) == [(4, 0x120, 4)]


async def test_unsupported_register_mid_block_splits_it(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Ein Loch mitten im Block: davor und dahinter je ein Teilblock."""
    del server.input[0x122]
    entry = await setup_modbus(hass, server, enabled=ROOM_INPUTS_OFF)
    coordinator = entry.runtime_data
    assert coordinator.unsupported == {"relative_humidity"}

    server.reads.clear()
    await coordinator.async_refresh()
    assert input_reads(server, 0x120, 0x124) == [(4, 0x120, 2), (4, 0x123, 2)]
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"
    assert hass.states.get(eid(hass, "sensor", "ambient_temp")).state == "-3.5"
    block = next(b for b in coordinator.block_report() if b["address"] == "0x0120")
    assert block["result"] == "in Teilblöcken"


# Standardmäßig deaktiviert; erst mit ihnen ist 0x120–0x124 ein Block.
ROOM_INPUTS_OFF = ("relative_humidity", "room_setpoint", "input_modulation")


def input_reads(server: FakeModbusServer, first: int, last: int) -> list[tuple[int, int, int]]:
    """Input-Lesezugriffe (function, address, count), die in ``first``–``last`` beginnen."""
    return [read for read in server.reads if read[0] == 4 and first <= read[1] <= last]


@pytest.fixture
def clock():
    """Feste Zeit für den Coordinator: Tests stellen ``clock.monotonic.return_value`` weiter.

    Nur den Namen ``time`` im Coordinator ersetzen, nicht time.monotonic global (Event-Loop).
    """
    clock = Mock(monotonic=Mock(return_value=1000.0))
    with patch("custom_components.triplesolar.coordinator.time", clock):
        yield clock


DEVICE_FAILURE_WARNING = "Register ambient_temp (0x0121) meldet einen Gerätefehler"


async def test_device_failure_is_paused_and_retried_after_10_min(
    hass: HomeAssistant, server: FakeModbusServer, clock: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 4 auf 0x121: 10 min Pause, der Rest des Blocks und alle anderen Blöcke liefern Werte."""
    server.device_failures.add(0x121)  # ambient_temp, Block 0x120–0x124
    entry = await setup_modbus(hass, server, enabled=ROOM_INPUTS_OFF)
    coordinator = entry.runtime_data
    ambient = eid(hass, "sensor", "ambient_temp")
    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.data["ambient_temp"] is None
    assert coordinator.unsupported == set()  # nicht dauerhaft ausgelassen
    assert hass.states.get(ambient).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == "45.2"
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 1
    assert f"{DEVICE_FAILURE_WARNING} (Modbus-Exception 4), es wird alle 10 min erneut gelesen" in caplog.text

    # Nächster Abruf: 0x121 pausiert, der Rest des Blocks in Teilblöcken, ohne zweite Warnung.
    server.requests.clear()
    server.reads.clear()
    await coordinator.async_refresh()
    assert (1, 4, 0x121) not in server.requests
    assert input_reads(server, 0x120, 0x124) == [(4, 0x120, 1), (4, 0x122, 3)]
    assert coordinator.last_update_success
    assert coordinator.unsupported == set()
    assert hass.states.get(ambient).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 1

    # Antwortet es wieder, bleibt es bis zum Ende der Pause trotzdem ungelesen …
    server.device_failures.clear()
    clock.monotonic.return_value += DEVICE_FAILURE_RETRY_S - 1
    server.requests.clear()
    await coordinator.async_refresh()
    assert (1, 4, 0x121) not in server.requests
    assert hass.states.get(ambient).state == STATE_UNAVAILABLE

    # … danach wird es einzeln gelesen, und die Entität hat wieder einen Wert …
    clock.monotonic.return_value += 1
    await coordinator.async_refresh()
    assert (1, 4, 0x121) in server.requests
    assert hass.states.get(ambient).state == "-3.5"
    assert "Register ambient_temp (0x0121) antwortet wieder" in caplog.text

    # … und der Block wird wieder als Ganzes gelesen.
    server.reads.clear()
    await coordinator.async_refresh()
    assert input_reads(server, 0x120, 0x124) == [(4, 0x120, 5)]

    # Ein erneuter Übergang warnt erneut.
    server.device_failures.add(0x121)
    await coordinator.async_refresh()
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 2


async def test_device_failure_still_failing_after_pause_is_paused_again(
    hass: HomeAssistant, server: FakeModbusServer, clock: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 4 auf 0x120 und 0x122: Teilblöcke 0x121 und 0x123–0x124, nie dauerhaft ausgelassen."""
    server.device_failures.update({0x120, 0x122})
    entry = await setup_modbus(hass, server, enabled=ROOM_INPUTS_OFF)
    coordinator = entry.runtime_data
    room = eid(hass, "sensor", "room_temp")
    assert set(coordinator.device_failures) == {"room_temp", "relative_humidity"}

    server.reads.clear()
    await coordinator.async_refresh()
    assert input_reads(server, 0x120, 0x124) == [(4, 0x121, 1), (4, 0x123, 2)]
    assert hass.states.get(room).state == STATE_UNAVAILABLE
    assert coordinator.data["relative_humidity"] is None
    assert hass.states.get(eid(hass, "sensor", "ambient_temp")).state == "-3.5"

    # Nach der Pause einzeln erneut gelesen; scheitern sie weiter, beginnt die nächste Pause.
    clock.monotonic.return_value += DEVICE_FAILURE_RETRY_S
    server.reads.clear()
    await coordinator.async_refresh()
    assert sorted(input_reads(server, 0x120, 0x124)) == [
        (4, 0x120, 1),
        (4, 0x121, 1),
        (4, 0x122, 1),
        (4, 0x123, 2),
    ]
    block = next(b for b in coordinator.block_report() if b["address"] == "0x0120")
    assert block["result"] == "in Teilblöcken"  # Teilblöcke plus fällige Wiederholungen
    assert coordinator.last_update_success
    assert coordinator.unsupported == set()
    assert hass.states.get(room).state == STATE_UNAVAILABLE
    assert coordinator.data["relative_humidity"] is None

    server.reads.clear()
    await coordinator.async_refresh()
    assert input_reads(server, 0x120, 0x124) == [(4, 0x121, 1), (4, 0x123, 2)]
    assert caplog.text.count("Gerätefehler (Modbus-Exception 4)") == 2


async def test_device_failure_everywhere_fails_the_update(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Melden alle Register Exception 4, ist das ein Ausfall — mit Adresse in der Meldung."""
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    server.device_failures.update(server.input, server.holding)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert re.search(r"@0x[0-9A-F]{4} \(Anzahl 1\)", str(coordinator.last_exception))
    assert coordinator.unsupported == set()
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == STATE_UNAVAILABLE


async def test_block_result_at_retry_time_reflects_single_reads(
    hass: HomeAssistant, server: FakeModbusServer, clock: Mock
) -> None:
    """Scheitert der ganze Block (#3), liest die Wiederholung nur einzeln: „registerweise"."""
    server.device_failures.update({*range(0x120, 0x125), 0x16})
    entry = await setup_modbus(hass, server, enabled=ROOM_INPUTS_OFF)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success

    def results() -> dict[str, str]:
        return {b["address"]: b["result"] for b in coordinator.block_report() if b["type"] == "input"}

    assert results()["0x0120"] == results()["0x0016"] == "Exception 4"

    server.reads.clear()
    await coordinator.async_refresh()
    assert results()["0x0120"] == results()["0x0016"] == "pausiert"
    assert input_reads(server, 0x16, 0x16) == input_reads(server, 0x120, 0x124) == []

    clock.monotonic.return_value += DEVICE_FAILURE_RETRY_S
    await coordinator.async_refresh()
    assert input_reads(server, 0x120, 0x124) == [(4, address, 1) for address in range(0x120, 0x125)]
    assert input_reads(server, 0x16, 0x16) == [(4, 0x16, 1)]
    assert results()["0x0120"] == results()["0x0016"] == "registerweise"
    assert coordinator.last_update_success


async def test_device_failure_survives_total_failure_without_second_warning(
    hass: HomeAssistant, server: FakeModbusServer, clock: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Scheitert 0x121 vor, während und nach einem Totalausfall, bleibt es bei einer Warnung."""
    server.device_failures.add(0x121)
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 1

    # Das pausierte 0x121 wird nicht gelesen und zählt nicht als Antwort.
    server.device_failures.update(server.input, server.holding)
    server.requests.clear()
    await coordinator.async_refresh()
    assert (1, 4, 0x121) not in server.requests
    assert not coordinator.last_update_success

    server.device_failures = {0x121}
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert hass.states.get(eid(hass, "sensor", "ambient_temp")).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 1
    # Nur während des Ausfalls gescheiterte Register werden nicht nachträglich gemeldet.
    assert caplog.text.count("Gerätefehler (Modbus-Exception 4)") == 1


async def next_scan(hass: HomeAssistant) -> None:
    """Den nächsten regulären Abruf vorspulen (Abfrageintervall, kein Backoff)."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=DEFAULT_MODBUS_SCAN_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_device_failure_everywhere_loads_and_retries(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Der Eintrag lädt trotzdem, warnt nicht je Register und liest im Abfrageintervall weiter."""
    server.device_failures.update(server.input, server.holding)
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    assert entry.state is ConfigEntryState.LOADED
    assert not coordinator.last_update_success
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == STATE_UNAVAILABLE
    assert "Gerätefehler (Modbus-Exception 4)" not in caplog.text

    server.requests.clear()
    await next_scan(hass)
    assert server.requests  # der reguläre Abruf hat gelesen
    assert not coordinator.last_update_success
    assert "Gerätefehler (Modbus-Exception 4)" not in caplog.text

    # Antwortet der Rest wieder, warnt nur das weiter scheiternde Register.
    server.device_failures = {0x121}
    await next_scan(hass)
    assert coordinator.last_update_success
    assert hass.states.get(eid(hass, "sensor", "room_temp")).state == "21.1"
    assert caplog.text.count("Gerätefehler (Modbus-Exception 4)") == 1
    assert caplog.text.count(DEVICE_FAILURE_WARNING) == 1


DEVICE_FAILURE = "meldet einen Gerätefehler (Modbus-Exception 4), es wird alle 10 min erneut gelesen"
MISSING_ACCESSORY = "vermutlich fehlt der zugehörige Fühler bzw. das Zubehör"


def device_failure_records(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if DEVICE_FAILURE in r.getMessage()]


async def test_device_failure_on_optional_register_is_only_info(
    hass: HomeAssistant, server: FakeModbusServer, clock: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 4 auf 0x120 ohne Raumfühler (#3): eine Info mit Hinweis auf Zubehör, keine Warnung."""
    server.device_failures.add(0x120)
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    room = eid(hass, "sensor", "room_temp")
    assert coordinator.unsupported == set()  # vorübergehend, nicht ausgelassen
    assert hass.states.get(room).state == STATE_UNAVAILABLE
    assert device_failure_records(caplog) == [
        (
            logging.INFO,
            "Register room_temp (0x0120) meldet einen Gerätefehler (Modbus-Exception 4), "
            "es wird alle 10 min erneut gelesen. Das Register ist optional: vermutlich fehlt "
            "der zugehörige Fühler bzw. das Zubehör, oder die Funktion (etwa Kühlen) ist nicht aktiv",
        )
    ]
    assert not [
        r for r in caplog.records if r.name.startswith("custom_components") and r.levelno >= logging.WARNING
    ]

    # Nach der Pause erneut gelesen: antwortet es wieder, ist die Entität verfügbar.
    server.device_failures.clear()
    clock.monotonic.return_value += DEVICE_FAILURE_RETRY_S
    await coordinator.async_refresh()
    assert hass.states.get(room).state == "21.1"
    assert len(device_failure_records(caplog)) == 1


async def test_device_failure_on_required_register_still_warns(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 4 auf 0x45 (Heizen, nicht optional): Warnung ohne Hinweis auf Zubehör."""
    server.device_failures.add(0x45)
    entry = await setup_modbus(hass, server)
    assert hass.states.get(eid(hass, "sensor", "sh_supply_temp")).state == STATE_UNAVAILABLE
    assert entry.runtime_data.last_update_success
    assert device_failure_records(caplog) == [
        (
            logging.WARNING,
            "Register sh_supply_temp (0x0045) meldet einen Gerätefehler (Modbus-Exception 4), "
            "es wird alle 10 min erneut gelesen",
        )
    ]


async def test_device_failure_everywhere_reports_no_register_at_any_level(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Gesamtausfall: nur UpdateFailed, weder Warnung noch Info je (optionalem) Register."""
    server.device_failures.update(server.input, server.holding)
    entry = await setup_modbus(hass, server)
    assert isinstance(entry.runtime_data.last_exception, UpdateFailed)
    assert device_failure_records(caplog) == []
    assert MISSING_ACCESSORY not in caplog.text


FIRST_FETCH_FAILED = "Erster Abruf der Wärmepumpe fehlgeschlagen"
ANSWERS_AGAIN = "Die Wärmepumpe antwortet wieder"


def log_levels(caplog: pytest.LogCaptureFixture, text: str) -> list[int]:
    return [r.levelno for r in caplog.records if text in r.getMessage()]


@pytest.fixture
async def any_server(request):
    """Fake-Server per TCP oder, mit ``tls=True`` (indirekt parametrisiert), per TLS."""
    pki = FakePki() if request.param else None
    inp, hold = sample_registers()
    srv = await FakeModbusServer(inp, hold, ssl_context=pki.server_context() if pki else None).start()
    srv.pki = pki
    yield srv
    await srv.stop()


async def setup_modbus_any(hass: HomeAssistant, server: FakeModbusServer) -> MockConfigEntry:
    if server.pki is None:
        return await setup_modbus(hass, server)
    cert, key = server.pki.client_credentials()
    tls = {
        CONF_CONNECTION: CONNECTION_MODBUS_TLS,
        CONF_HOSTNAME: HOSTNAME,
        CONF_ROOT_CA: server.pki.ca_pem,
        CONF_CLIENT_CERT: cert,
        CONF_CLIENT_KEY: key,
    }
    return await setup_modbus(hass, server, **tls)


def entry_states(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str]:
    """Zustand jeder eingeschalteten Entität des Eintrags."""
    registry_entries = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {e.unique_id: hass.states.get(e.entity_id).state for e in registry_entries if not e.disabled}


@pytest.mark.usefixtures("write_platforms")
@pytest.mark.parametrize("any_server", [False, True], ids=["tcp", "tls"], indirect=True)
@pytest.mark.parametrize("failure", ["no_answer", "exception"])
async def test_modbus_loads_although_unit_does_not_answer(
    hass: HomeAssistant, any_server: FakeModbusServer, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Nur ein geladener Eintrag bietet Diagnosedaten an — also laden, nicht neu versuchen."""
    server = any_server
    port = server.port
    if failure == "no_answer":
        await server.stop()
        first_result = "Verbindungsfehler"
    else:
        server.device_failures.update(server.input, server.holding)
        first_result = "Exception 4"

    # Nach dem Verbindungsfehler sucht TLS die Anlage per mDNS — hier vergeblich.
    with patch(
        "custom_components.triplesolar.coordinator.discover_service",
        AsyncMock(side_effect=DiscoveryTimeout("nichts")),
    ):
        entry = await setup_modbus_any(hass, server)
        coordinator = entry.runtime_data
        assert entry.state is ConfigEntryState.LOADED
        assert coordinator.data is None
        states = entry_states(hass, entry)
        assert {"select", "number", "switch"} <= {
            e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        }
        assert set(states.values()) == {STATE_UNAVAILABLE}, states

        # Keine Entität wirft ohne Daten, auch wenn HA sie doch abfragt.
        for platform in async_get_platforms(hass, DOMAIN):
            for entity in platform.entities.values():
                _ = entity.state, entity.extra_state_attributes

        # Der Blockbericht kommt einmal, als Warnung, mit Adresse je Block.
        assert log_levels(caplog, FIRST_FETCH_FAILED) == [logging.WARNING]
        assert f"input 0x0000 (Anzahl 21): {first_result}" in caplog.text
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["last_success"] is None
        assert diag["last_error"]
        blocks = diag["read_blocks"]
        assert blocks[0] == {"type": "input", "address": "0x0000", "count": 21, "result": first_result}
        if failure == "no_answer":
            assert {b["result"] for b in blocks[1:]} == {"nicht gelesen"}
        else:
            assert {b["result"] for b in blocks} == {"Exception 4"}
        if server.pki is not None:
            secrets = (entry.data[CONF_CLIENT_KEY], entry.data[CONF_CLIENT_CERT], entry.data[CONF_ROOT_CA])
            assert not [s for s in secrets if s in repr(diag)]
            assert "PRIVATE KEY" not in repr(diag)

        # Weiter im Abfrageintervall, ohne den Bericht zu wiederholen.
        await next_scan(hass)
        assert not coordinator.last_update_success
        assert caplog.text.count(FIRST_FETCH_FAILED) == 1

        if failure == "no_answer":
            await server.start(port)
        else:
            server.device_failures.clear()
        await next_scan(hass)

    assert coordinator.last_update_success
    states = entry_states(hass, entry)
    assert STATE_UNAVAILABLE not in states.values(), states
    ident = HOSTNAME if server.pki is not None else "127.0.0.1"
    assert states[f"{ident}-dhw_tank_temp"] == "45.2"
    assert log_levels(caplog, ANSWERS_AGAIN) == [logging.INFO]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_success"] is not None
    assert {b["result"] for b in diag["read_blocks"]} == {"ok"}

    await next_scan(hass)
    assert caplog.text.count(ANSWERS_AGAIN) == 1


async def test_first_fetch_with_exception_2_and_otherwise_4_is_a_total_failure(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 2 auf einem Block zählt nicht als Antwort — sonst gälte der Abruf als gelungen."""
    for address in range(0x1A, 0x1E):  # Leistungsaufnahme: Exception 2
        del server.input[address]
    server.device_failures.update(server.input, server.holding)  # der Rest: Exception 4
    entry = await setup_modbus(hass, server, enabled=PHASE_POWER)
    coordinator = entry.runtime_data
    assert entry.state is ConfigEntryState.LOADED
    assert not coordinator.last_update_success
    assert coordinator.unsupported == set(POWER_KEYS)
    states = entry_states(hass, entry)
    assert set(states.values()) == {STATE_UNAVAILABLE}, states
    assert log_levels(caplog, FIRST_FETCH_FAILED) == [logging.WARNING]
    assert "input 0x001A (Anzahl 4): Exception 2" in caplog.text
    assert "Gerätefehler (Modbus-Exception 4)" not in caplog.text

    await next_scan(hass)
    assert not coordinator.last_update_success
    assert caplog.text.count(FIRST_FETCH_FAILED) == 1

    server.device_failures.clear()
    await next_scan(hass)
    assert coordinator.last_update_success
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == "45.2"
    assert hass.states.get(eid(hass, "sensor", "power_total")).state == STATE_UNAVAILABLE
    assert log_levels(caplog, ANSWERS_AGAIN) == [logging.INFO]
    assert "Gerätefehler (Modbus-Exception 4)" not in caplog.text


async def test_modbus_diagnostics_report_each_read_block(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Exception 2 und 4 je Block, danach registerweise bzw. ausgelassen."""
    for address in range(0x1A, 0x1E):  # Leistungsaufnahme, eigener Block
        del server.input[address]
    server.device_failures.add(0x121)  # ambient_temp, Block 0x120–0x124
    entry = await setup_modbus(hass, server, enabled=(*PHASE_POWER, *ROOM_INPUTS_OFF))
    assert entry.runtime_data.last_update_success
    assert FIRST_FETCH_FAILED not in caplog.text

    def results(diag: dict) -> dict[str, str]:
        return {b["address"]: b["result"] for b in diag["read_blocks"] if b["type"] == "input"}

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_error"] is None
    assert diag["last_success"] is not None
    assert diag["device_failure_registers"] == ["ambient_temp"]
    assert diag["unsupported_registers"] == sorted(POWER_KEYS)
    assert results(diag)["0x001A"] == "Exception 2"
    assert results(diag)["0x0120"] == "Exception 4"
    assert results(diag)["0x0000"] == "ok"

    await entry.runtime_data.async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert results(diag)["0x001A"] == "ausgelassen"
    assert results(diag)["0x0120"] == "in Teilblöcken"

    # Lehnt die Anlage einen Teilblock ab, wird er registerweise nachgelesen;
    # ein Block, dessen einziges Register pausiert, wird gar nicht gelesen.
    server.device_failures.update({0x123, 0x16})
    await entry.runtime_data.async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert results(diag)["0x0120"] == "registerweise"
    assert results(diag)["0x0016"] == "Exception 4"

    await entry.runtime_data.async_refresh()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert results(diag)["0x0120"] == "in Teilblöcken"
    assert results(diag)["0x0016"] == "pausiert"


async def test_rejected_block_is_read_per_register(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Lehnt die Anlage nur den Blockzugriff mit Exception 4 ab, ist kein Register gestört (#3)."""
    server.block_failures[0x0] = 2  # Block 0x0–0x14; Einzelzugriffe antworten
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success

    block_keys = [
        reg.key
        for reg in coordinator.registers.values()
        if reg.type is RegisterType.INPUT and 0x0 <= reg.address <= 0x14
    ]
    assert len(block_keys) == 21
    assert {key: coordinator.data[key] for key in block_keys if coordinator.data[key] is None} == {}
    assert (1, 4, 0x14) in server.requests  # einzeln nachgelesen
    assert coordinator.device_failures == {}
    assert coordinator.unsupported == set()
    assert "Gerätefehler (Modbus-Exception 4)" not in caplog.text
    block = next(b for b in coordinator.block_report() if b["type"] == "input" and b["address"] == "0x0000")
    assert block == {"type": "input", "address": "0x0000", "count": 21, "result": "Exception 4"}


@pytest.mark.parametrize("any_server", [True], ids=["tls"], indirect=True)
@pytest.mark.parametrize(("code", "searches"), [(3, False), (6, False), (None, True)])
async def test_rediscovery_only_after_connection_errors(
    hass: HomeAssistant, any_server: FakeModbusServer, code: int | None, searches: bool
) -> None:
    """Eine Modbus-Exception ist eine Antwort: keine mDNS-Suche, die den Abruf nur verzögerte.

    ``code`` ``None`` steht für einen Verbindungsfehler; nur er löst die Suche aus.
    """
    entry = await setup_modbus_any(hass, any_server)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success

    discover = AsyncMock(side_effect=DiscoveryTimeout("nichts"))
    # Frisch gebooteter Host (wie ein CI-Runner): die erste Suche darf nicht
    # an der 5-min-Drossel scheitern, nur weil time.monotonic() noch klein ist.
    # Nur den Namen ``time`` im Coordinator ersetzen, nicht time.monotonic global (Event-Loop).
    young_host = patch(
        "custom_components.triplesolar.coordinator.time", Mock(monotonic=Mock(return_value=60.0))
    )
    with patch("custom_components.triplesolar.coordinator.discover_service", discover), young_host:
        if code is None:
            await any_server.stop()
            await coordinator.async_refresh()
        else:
            answer = AsyncMock(side_effect=ModbusExceptionResponse(0x04, code, address=0x0, count=21))
            with patch.object(coordinator.client, "read_input_registers", answer):
                await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert discover.called is searches


async def test_cloud_setup_still_retries(hass: HomeAssistant) -> None:
    """Die Cloud lädt bei einem Abruffehler weiterhin nicht, sondern versucht es erneut."""
    entry = cloud_entry(hass)
    with patch("custom_components.triplesolar.CloudClient.status", AsyncMock(side_effect=CloudError("down"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


POWER_KEYS = ("power_total", "power_l1", "power_l2", "power_l3")
PHASE_POWER = POWER_KEYS[1:]  # standardmäßig deaktiviert


async def enable_phase_power(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Die standardmäßig deaktivierten Phasen-Sensoren einschalten (ein Reload)."""
    registry = er.async_get(hass)
    for key in PHASE_POWER:
        entity = registry.async_get(eid(hass, "sensor", key))
        assert entity.disabled, key
        registry.async_update_entity(entity.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_power_consumption(hass: HomeAssistant, server: FakeModbusServer) -> None:
    entry = await setup_modbus(hass, server)
    total = hass.states.get(eid(hass, "sensor", "power_total"))
    assert total.state == "1300"
    assert total.attributes["device_class"] == "power"
    assert total.attributes["state_class"] == "measurement"
    assert total.attributes["unit_of_measurement"] == "W"

    await enable_phase_power(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "power_l1")).state == "450"
    assert hass.states.get(eid(hass, "sensor", "power_l3")).state == "430"


async def test_ffff_marks_power_register_unsupported(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Firmware ab 2026.09.30.0 meldet ein fehlendes Register im Block als 0xFFFF."""
    server.input[0x1B] = 0xFFFF  # power_l1
    entry = await setup_modbus(hass, server)
    await enable_phase_power(hass, entry)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success
    assert coordinator.unsupported == {"power_l1"}
    assert hass.states.get(eid(hass, "sensor", "power_l1")).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "sensor", "power_total")).state == "1300"
    assert hass.states.get(eid(hass, "sensor", "power_l2")).state == "420"

    # Danach wird es nicht mehr gelesen, auch nicht als Teil des Blocks.
    server.requests.clear()
    await coordinator.async_refresh()
    assert (1, 4, 0x1B) not in server.requests
    assert (1, 4, 0x1A) in server.requests
    assert hass.states.get(eid(hass, "sensor", "power_l1")).state == STATE_UNAVAILABLE


async def test_power_block_missing_on_older_firmware(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Firmware vor 2026.11.12.0: Exception 2 auf 0x1A–0x1D, der Rest läuft weiter."""
    for address in range(0x1A, 0x1E):
        del server.input[address]
    entry = await setup_modbus(hass, server)
    await enable_phase_power(hass, entry)
    coordinator = entry.runtime_data
    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success
    assert coordinator.unsupported == set(POWER_KEYS)
    for key in POWER_KEYS:
        assert hass.states.get(eid(hass, "sensor", key)).state == STATE_UNAVAILABLE, key
    assert hass.states.get(eid(hass, "sensor", "rated_power")).state == "6000"


@pytest.mark.usefixtures("write_platforms")
async def test_unsupported_register_makes_entity_unavailable(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Fehlt ein Register, ist die Entität dazu nicht verfügbar — auf jeder Plattform."""
    del server.input[0x25]  # dhw_tank_temp
    del server.holding[0x310A]  # dhw_profile_set
    del server.holding[0x3601]  # dhw_eco_setpoint
    del server.holding[0x3101]  # dhw_enable
    entry = await setup_modbus(hass, server)
    assert entry.runtime_data.unsupported >= {
        "dhw_tank_temp",
        "dhw_profile_set",
        "dhw_eco_setpoint",
        "dhw_enable",
    }

    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "select", "dhw_profile_set")).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "number", "dhw_eco_setpoint")).state == STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "switch", "dhw_enable")).state == STATE_UNAVAILABLE
    # Nachbarn derselben Plattform bleiben verfügbar.
    assert hass.states.get(eid(hass, "sensor", "ambient_temp")).state == "-3.5"
    assert hass.states.get(eid(hass, "select", "sh_profile_set")).state != STATE_UNAVAILABLE
    assert hass.states.get(eid(hass, "number", "dhw_normal_setpoint")).state == "50.0"
    assert hass.states.get(eid(hass, "switch", "sh_enable")).state == "on"


async def test_connection_loss_makes_entities_unavailable(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    entry = await setup_modbus(hass, server)
    await server.stop()  # schließt auch die offene Verbindung
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "dhw_tank_temp")).state == STATE_UNAVAILABLE


def fire_keep_alive_tick(hass: HomeAssistant) -> None:
    """Einen Keep-Alive-Takt auslösen — kürzer als der Abfragetakt (30 s)."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CONTROL_KEEP_ALIVE_S))


async def keep_alive_tick(hass: HomeAssistant) -> None:
    """Einen Keep-Alive-Takt vorspulen und abwarten."""
    fire_keep_alive_tick(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def set_budget(hass: HomeAssistant, entity_id: str, watts: int) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": watts}, blocking=True
    )


BUDGET_WRITE = (0xB103, 3500)


@pytest.fixture
def patient_client():
    """Client-Timeout weit hinter dem Keep-Alive-Takt.

    ``async_fire_time_changed`` löst jeden fälligen Timer aus, auch den
    Antwort-Timeout einer laufenden Anfrage (10 s wie der Takt). Mit
    einem langen Timeout überlebt die Anfrage das Vorspulen.
    """
    with patch("custom_components.triplesolar.coordinator.ModbusClient", partial(ModbusClient, timeout=3600)):
        yield


@pytest.mark.usefixtures("write_platforms")
async def test_power_budget_is_rewritten_until_zero(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Die Anlage verwirft ein Budget, das nicht laufend neu geschrieben wird."""
    entry = await setup_modbus(hass, server)
    budget = await enable(hass, entry, "number", "control_power_budget")
    await set_budget(hass, budget, 3500)

    server.writes.clear()
    for _ in range(3):
        await keep_alive_tick(hass)
    assert server.writes == [BUDGET_WRITE] * 3

    await set_budget(hass, budget, 0)  # 0 = keine Grenze
    server.writes.clear()
    for _ in range(3):
        await keep_alive_tick(hass)
    assert not server.writes


@pytest.mark.usefixtures("write_platforms")
async def test_modbus_control_keeps_traffic_alive(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Im Steuerungstyp „Modbus" schaltet die Anlage nach 30 s ohne Verkehr ab."""
    entry = await setup_modbus(hass, server)
    mode = await enable(hass, entry, "select", "control_operating_mode")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": mode, "option": "heating"}, blocking=True
    )

    server.requests.clear()
    await keep_alive_tick(hass)
    assert server.requests == [(1, 4, 0x0)]  # ohne Budget nur lesen
    assert not [w for w in server.writes if w[0] == 0xB103]

    await hass.services.async_call(
        "select", "select_option", {"entity_id": mode, "option": "off"}, blocking=True
    )
    server.requests.clear()
    await keep_alive_tick(hass)
    assert not server.requests


@pytest.mark.usefixtures("write_platforms")
async def test_keep_alive_survives_connection_loss_and_ends_on_unload(
    hass: HomeAssistant, server: FakeModbusServer, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await setup_modbus(hass, server)
    budget = await enable(hass, entry, "number", "control_power_budget")
    await set_budget(hass, budget, 3500)

    port = server.port
    await server.stop()
    await keep_alive_tick(hass)
    await keep_alive_tick(hass)
    assert caplog.text.count("Keep-Alive der Modbus-Steuerung fehlgeschlagen") == 1
    assert entry.runtime_data.last_update_success  # kein UpdateFailed
    assert hass.states.get(budget).state == "3500"

    # Anlage wieder da: der nächste Takt schreibt das Budget erneut.
    server.writes.clear()
    await server.start(port)
    await keep_alive_tick(hass)
    assert server.writes == [BUDGET_WRITE]

    assert await hass.config_entries.async_unload(entry.entry_id)
    server.writes.clear()
    server.requests.clear()
    await keep_alive_tick(hass)
    assert not server.requests


@pytest.mark.usefixtures("write_platforms", "patient_client")
async def test_keep_alive_during_budget_write_keeps_the_new_value(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    """Ein Takt mitten im Schreiben von Budget 0 schreibt nicht das alte Budget zurück."""
    entry = await setup_modbus(hass, server)
    budget = await enable(hass, entry, "number", "control_power_budget")
    await set_budget(hass, budget, 3500)

    def tick_while_writing_zero(address: int, value: int) -> None:
        if (address, value) == (0xB103, 0):
            fire_keep_alive_tick(hass)

    server.on_write = tick_while_writing_zero
    server.writes.clear()
    await set_budget(hass, budget, 0)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert server.writes == [(0xB103, 0)]
    assert server.holding[0xB103] == 0
    assert hass.states.get(budget).state == "0"


@pytest.mark.usefixtures("write_platforms", "patient_client")
async def test_keep_alive_ticks_do_not_pile_up(hass: HomeAssistant, server: FakeModbusServer) -> None:
    """Hängt die Anlage, fallen Takte aus, statt sich hinter dem Client zu stauen."""
    entry = await setup_modbus(hass, server)
    budget = await enable(hass, entry, "number", "control_power_budget")
    await set_budget(hass, budget, 3500)

    server.writes.clear()
    server.responding.clear()
    for _ in range(3):
        fire_keep_alive_tick(hass)
        await hass.async_block_till_done()
    server.responding.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert server.writes == [BUDGET_WRITE]  # kein Schwall nach dem Hänger


@pytest.mark.usefixtures("write_platforms", "patient_client")
async def test_unload_with_hanging_keep_alive_writes_nothing_afterwards(
    hass: HomeAssistant, server: FakeModbusServer
) -> None:
    entry = await setup_modbus(hass, server)
    budget = await enable(hass, entry, "number", "control_power_budget")
    await set_budget(hass, budget, 3500)

    server.responding.clear()
    for _ in range(2):
        fire_keep_alive_tick(hass)
        await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    connections = server.connections
    server.responding.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert server.connections == connections  # keine neue Verbindung nach dem Entladen


async def test_integrated_energy(hass: HomeAssistant, server: FakeModbusServer) -> None:
    entry = await setup_modbus(hass, server)
    coordinator = entry.runtime_data
    energy = eid(hass, "sensor", "m1_electric_energy")
    assert float(hass.states.get(energy).state) == 0.0
    start = dt_util.utcnow()
    times = [start + timedelta(seconds=s) for s in (0, 300, 600)]
    for t in times:
        with patch("custom_components.triplesolar.sensor.dt_util.utcnow", return_value=t):
            await coordinator.async_refresh()
            await hass.async_block_till_done()
    # 1250 W × 600 s = 0,2083 kWh
    assert float(hass.states.get(energy).state) == pytest.approx(0.2083, abs=1e-4)


async def test_cloud_setup(hass: HomeAssistant) -> None:
    status = {
        "id": "HP1",
        "softwareVersion": "2026.09.08.1",
        "connectionType": "WIRELESS",
        "lastStatus": "2026-12-10T09:15:00.123+01:00",
        "alerts": [{"code": 12, "severity": "WARNING", "message": "Druck niedrig"}],
        "controller": {
            "spaceConditioning": {"heatingStatus": "ACTIVE", "isHeatingActive": True, "ambientTemp": 7.5},
            "domesticHotWater": {"tankTemp": 48.1, "isActive": False, "hasDemand": False},
        },
    }
    energy = {
        "spaceHeatingTotalElectricEnergyConsumedkWh": 100.0,
        "dhwTotalElectricEnergyConsumedkWh": 40.0,
        "spaceHeatingTotalThermalEnergyProducedkWh": 450.0,
        "dhwTotalThermalEnergyProducedkWh": 120.0,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="cloud-HP1",
        data={
            CONF_CONNECTION: CONNECTION_CLOUD,
            CONF_HEAT_PUMP_ID: "HP1",
            "email": "a@b.de",
            "password": "x",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.triplesolar.CloudClient.status", AsyncMock(return_value=status)),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value=energy)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)

    def cloud(platform: str, key: str) -> str:
        entity_id = registry.async_get_entity_id(platform, DOMAIN, f"cloud-HP1-{key}")
        assert entity_id, key
        return entity_id

    assert hass.states.get(cloud("sensor", "dhw_tank_temp")).state == "48.1"
    assert hass.states.get(cloud("sensor", "heating_status_cloud")).state == "active"
    assert hass.states.get(cloud("sensor", "total_electric_energy")).state == "140.0"  # Kühlen fehlt → 0
    assert hass.states.get(cloud("sensor", "total_thermal_energy")).state == "570.0"
    assert hass.states.get(cloud("sensor", "alerts")).state == "1"
    assert hass.states.get(cloud("sensor", "connection_type")).state == "wireless"
    assert hass.states.get(cloud("sensor", "last_status")).state == "2026-12-10T08:15:00+00:00"
    last_status = registry.async_get(cloud("sensor", "last_status"))
    assert last_status.entity_category is EntityCategory.DIAGNOSTIC
    assert last_status.disabled_by is None
    assert hass.states.get(cloud("sensor", "last_status")).attributes["device_class"] == "timestamp"
    assert hass.states.get(cloud("binary_sensor", "heating_active")).state == "on"
    # Die Cloud ist nur lesend eingebunden.
    assert not [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.domain in ("select", "number", "switch")
    ]


async def test_cloud_auth_failure_starts_reauth(hass: HomeAssistant) -> None:
    from custom_components.triplesolar.cloud import CloudAuthError

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="cloud-HP1",
        data={
            CONF_CONNECTION: CONNECTION_CLOUD,
            CONF_HEAT_PUMP_ID: "HP1",
            "email": "a@b.de",
            "password": "x",
        },
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.triplesolar.CloudClient.status", AsyncMock(side_effect=CloudAuthError("401"))
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_cloud_diagnostics_hide_heat_pump_id(hass: HomeAssistant) -> None:
    secret = "HP-SECRET-4711"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dach (Cloud)",
        unique_id=f"cloud-{secret}",
        data={
            CONF_CONNECTION: CONNECTION_CLOUD,
            CONF_HEAT_PUMP_ID: secret,
            "email": "a@b.de",
            "password": "x",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.triplesolar.CloudClient.status", AsyncMock(return_value={"id": secret})),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert secret not in repr(diag)
    assert secret not in entry.runtime_data.name


def titled_cloud_entry(hass: HomeAssistant, heat_pump_id: str, title: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=f"cloud-{heat_pump_id}",
        data={
            CONF_CONNECTION: CONNECTION_CLOUD,
            CONF_HEAT_PUMP_ID: heat_pump_id,
            "email": "a@b.de",
            "password": "x",
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_cloud_failure_never_shows_heat_pump_id(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Pumpe ohne Namen, Eintrag aus einer Version mit der ID im Titel, Abruf scheitert."""
    secret = "ciu7Hq2LmZx9p8u"
    caplog.set_level(logging.DEBUG)
    entry = titled_cloud_entry(hass, secret, f"{secret} (Cloud)")
    failing = False

    async def post_json(_client, path: str, body: dict, *, auth: bool) -> dict:
        # Ersetzt nur den HTTP-Teil — Fehlerbehandlung und Maskierung laufen echt.
        if path == "/auth/login":
            return {"accessToken": "token"}
        if failing:
            return {"errors": [{"message": f"heat pump {body['variables']['id']} unreachable"}]}
        return {"data": {"heatPump": {"id": secret}, "timeSeries": {"data": []}}}

    with patch("custom_components.triplesolar.cloud.CloudClient._post_json", post_json):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        failing = True
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert "heat pump ciu…p8u unreachable" in str(coordinator.last_exception)
    assert entry.title == "ciu…p8u (Cloud)"
    assert secret not in coordinator.name
    assert "Error fetching" in caplog.text
    assert secret not in caplog.text
    # Kennungen behalten die volle ID — keine Migration der Registry.
    assert entry.unique_id == f"cloud-{secret}"
    assert entry.data[CONF_HEAT_PUMP_ID] == secret
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers == {(DOMAIN, f"cloud-{secret}")}


@pytest.mark.parametrize(
    ("heat_pump_id", "title", "expected"),
    [
        ("HP-SECRET-4711", "HP-SECRET-4711 (Cloud)", "HP-…711 (Cloud)"),
        ("HP1", "HP1 (Cloud)", "… (Cloud)"),
        ("HP-SECRET-4711", "Wärmepumpe Keller", "Wärmepumpe Keller"),  # vom Nutzer umbenannt
        ("HP-SECRET-4711", "Dach (Cloud)", "Dach (Cloud)"),  # Name aus myTripleSolar
    ],
)
async def test_cloud_title_with_id_is_masked_on_setup(
    hass: HomeAssistant, heat_pump_id: str, title: str, expected: str
) -> None:
    entry = titled_cloud_entry(hass, heat_pump_id, title)
    with (
        patch("custom_components.triplesolar.CloudClient.status", AsyncMock(return_value={})),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.title == expected


def cloud_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="cloud-HP1",
        data={
            CONF_CONNECTION: CONNECTION_CLOUD,
            CONF_HEAT_PUMP_ID: "HP1",
            "email": "a@b.de",
            "password": "x",
        },
    )
    entry.add_to_hass(hass)
    return entry


def sw_version(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.sw_version


async def test_cloud_firmware_update(hass: HomeAssistant, hass_ws_client) -> None:
    entry = cloud_entry(hass)
    status = AsyncMock(return_value={"id": "HP1", "softwareVersion": "2026.09.08.1"})
    with (
        patch("custom_components.triplesolar.CloudClient.status", status),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert sw_version(hass, entry) == "2026.09.08.1"
        update = er.async_get(hass).async_get_entity_id("update", DOMAIN, "cloud-HP1-firmware")
        state = hass.states.get(update)
        assert state.state == STATE_ON
        assert state.attributes["installed_version"] == "2026.09.08.1"
        assert state.attributes["latest_version"] == "2026.12.01.1"
        assert state.attributes["release_url"] == LATEST.url

        client = await hass_ws_client(hass)
        await client.send_json({"id": 1, "type": "update/release_notes", "entity_id": update})
        assert (await client.receive_json())["result"] == "## Nieuwe features"

        # Die Anlage hat sich selbst aktualisiert: Gerät und Entity ziehen nach.
        status.return_value = {"id": "HP1", "softwareVersion": "2026.12.01.1"}
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert sw_version(hass, entry) == "2026.12.01.1"
    assert hass.states.get(update).state == STATE_OFF


async def test_cloud_without_release_notes(hass: HomeAssistant, release_notes) -> None:
    # Kennisbank weg oder umgebaut: nur das Update-Entity fehlt, die Cloud läuft.
    release_notes.side_effect = ReleaseNotesError("HTTP 503")
    entry = cloud_entry(hass)
    with (
        patch(
            "custom_components.triplesolar.CloudClient.status",
            AsyncMock(return_value={"id": "HP1", "softwareVersion": "2026.09.08.1"}),
        ),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    update = registry.async_get_entity_id("update", DOMAIN, "cloud-HP1-firmware")
    assert hass.states.get(update).state == STATE_UNAVAILABLE
    version = registry.async_get_entity_id("sensor", DOMAIN, "cloud-HP1-software_version")
    assert hass.states.get(version).state == "2026.09.08.1"


@pytest.mark.parametrize("connection_type", ["SATELLITE", None])
async def test_cloud_unknown_connection_type(hass: HomeAssistant, connection_type: str | None) -> None:
    # Ein neuer oder fehlender Wert der Cloud ergibt „unbekannt", das Setup läuft weiter.
    entry = cloud_entry(hass)
    status = {"id": "HP1", "softwareVersion": "2026.09.08.1", "connectionType": connection_type}
    with (
        patch("custom_components.triplesolar.CloudClient.status", AsyncMock(return_value=status)),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    connection = registry.async_get_entity_id("sensor", DOMAIN, "cloud-HP1-connection_type")
    assert hass.states.get(connection).state == STATE_UNKNOWN
    version = registry.async_get_entity_id("sensor", DOMAIN, "cloud-HP1-software_version")
    assert hass.states.get(version).state == "2026.09.08.1"


@pytest.mark.parametrize("last_status", [{"lastStatus": None}, {}, {"lastStatus": "gestern"}])
async def test_cloud_unreadable_last_status(hass: HomeAssistant, last_status: dict) -> None:
    # null, ein fehlendes Feld oder Unlesbares ergibt „unbekannt", die übrigen Sensoren laufen weiter.
    entry = cloud_entry(hass)
    status = {"id": "HP1", "softwareVersion": "2026.09.08.1", **last_status}
    with (
        patch("custom_components.triplesolar.CloudClient.status", AsyncMock(return_value=status)),
        patch("custom_components.triplesolar.CloudClient.energy_totals", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    sync = registry.async_get_entity_id("sensor", DOMAIN, "cloud-HP1-last_status")
    assert hass.states.get(sync).state == STATE_UNKNOWN
    version = registry.async_get_entity_id("sensor", DOMAIN, "cloud-HP1-software_version")
    assert hass.states.get(version).state == "2026.09.08.1"


async def test_modbus_has_no_update_entity(hass: HomeAssistant, server: FakeModbusServer) -> None:
    entry = await setup_modbus(hass, server)
    assert not [
        e
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "update"
    ]
