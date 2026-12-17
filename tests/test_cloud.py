"""Cloud-Client gegen einen nachgebauten myTripleSolar-Server."""

from __future__ import annotations

import base64
import json
import logging
import time
from datetime import UTC, datetime

import aiohttp
import pytest
from aiohttp import web
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.triplesolar.cloud import (
    BASE_URL,
    ENERGY_FIELDS,
    CloudAuthError,
    CloudClient,
    CloudError,
    CloudRejectedError,
    _iso,
    jwt_expiry,
    latest_energy_totals,
    mask_id,
)
from custom_components.triplesolar.const import CONF_CONNECTION, CONF_HEAT_PUMP_ID, CONNECTION_CLOUD, DOMAIN
from custom_components.triplesolar.coordinator import CloudCoordinator
from custom_components.triplesolar.diagnostics import async_get_config_entry_diagnostics

SECRET_ID = "ciu7Hq2LmZx9p8u"
MASKED_ID = "ciu…p8u"

pytestmark = pytest.mark.usefixtures("socket_enabled")


def make_jwt(exp: float) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc({'exp': exp, 'sub': 'u1'})}.sig"


class FakeCloud:
    def __init__(self, token_lifetime: float = 3600) -> None:
        self.lifetime = token_lifetime
        self.logins = 0
        self.refreshes = 0
        self.valid: set[str] = set()
        self.queries: list[dict] = []
        self.password = "geheim"
        self.origin = ""  # wie der echte Server: nur die eigene Herkunft
        self.heat_pump_id = "HP1"
        self.series: list[dict] = [
            {
                "timestamp": "2026-10-09T09:00:00Z",
                "statistics": {
                    "spaceHeatingTotalElectricEnergyConsumedkWh": 100.0,
                    "dhwTotalElectricEnergyConsumedkWh": 50.0,
                },
            },
            {
                "timestamp": "2026-10-09T10:00:00Z",
                "statistics": {
                    "spaceHeatingTotalElectricEnergyConsumedkWh": 101.5,
                    "dhwTotalElectricEnergyConsumedkWh": None,
                },
            },
            {"timestamp": "2026-10-09T11:00:00Z", "__typename": "Other"},
        ]
        self.pumps: list[dict] = [{"id": "HP1", "name": "Dach", "isOnline": True}]
        self.graphql_http_error: int | None = None

    @web.middleware
    async def check_origin(self, request: web.Request, handler):
        if request.headers.get("Origin") != self.origin:
            return web.Response(status=403, text="Unknown origin")
        return await handler(request)

    def _issue(self) -> dict:
        access = make_jwt(time.time() + self.lifetime) + str(self.logins + self.refreshes)
        self.valid.add(access)
        return {"accessToken": access, "refreshToken": f"r{self.logins}{self.refreshes}"}

    async def login(self, request: web.Request) -> web.Response:
        body = await request.json()
        if body != {"email": "a@b.de", "password": self.password}:
            return web.Response(status=401, text="invalid credentials")
        self.logins += 1
        return web.json_response(self._issue())

    async def refresh(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not body.get("refreshToken"):
            return web.Response(status=400)
        self.refreshes += 1
        return web.json_response(self._issue())

    async def graphql(self, request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth.removeprefix("Bearer ") not in self.valid:
            return web.Response(status=401, text="no authorization header")
        body = await request.json()
        self.queries.append(body)
        q = body["query"]
        if self.graphql_http_error:
            hp_id = body["variables"].get("id")
            return web.Response(status=self.graphql_http_error, text=f"internal error for {hp_id}")
        if "heatPumps" in q:
            return web.json_response({"data": {"heatPumps": self.pumps}})
        if "HeatPumpStatus" in q:
            hp_id = body["variables"]["id"]
            if hp_id != self.heat_pump_id:
                return web.json_response(
                    {"data": {"heatPump": None}, "errors": [{"message": f"heat pump {hp_id} not found"}]}
                )
            return web.json_response({"data": {"heatPump": {"id": hp_id, "softwareVersion": "2026.09.08.1"}}})
        if "timeSeries" in q:
            # Wie der echte Server: die Zeitreihe trägt die Wärmepumpen-ID.
            series = {"id": body["variables"]["id"], "data": self.series}
            return web.json_response({"data": {"timeSeries": series}})
        return web.json_response({"errors": [{"message": "unknown query"}]})


@pytest.fixture
async def cloud():
    fake = FakeCloud()
    app = web.Application(middlewares=[fake.check_origin])
    app.router.add_post("/auth/login", fake.login)
    app.router.add_post("/auth/refresh", fake.refresh)
    app.router.add_post("/graphql", fake.graphql)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    fake.origin = fake.url
    async with aiohttp.ClientSession() as session:
        fake.session = session
        yield fake
    await runner.cleanup()


def client_for(fake: FakeCloud, password: str = "geheim") -> CloudClient:
    return CloudClient(fake.session, "a@b.de", password, base_url=fake.url)


NOW = datetime(2026, 10, 9, 11, 20, tzinfo=UTC)
NO_VALUES = dict.fromkeys(ENERGY_FIELDS, 0)


async def test_login_and_list(cloud: FakeCloud) -> None:
    client = client_for(cloud)
    pumps = await client.heat_pumps()
    assert [(p.id, p.name, p.is_online) for p in pumps] == [("HP1", "Dach", True)]
    assert cloud.logins == 1


async def test_wrong_password(cloud: FakeCloud) -> None:
    with pytest.raises(CloudAuthError):
        await client_for(cloud, "falsch").login()


async def test_foreign_origin_is_rejected_not_auth_error(cloud: FakeCloud) -> None:
    # Herkunftsprüfung schlägt vor den Zugangsdaten zu — kein Reauth auslösen.
    cloud.origin = "https://anders.example"
    with pytest.raises(CloudRejectedError) as exc_info:
        await client_for(cloud).login()
    assert not isinstance(exc_info.value, CloudAuthError)


async def test_origin_is_sent_on_every_request(cloud: FakeCloud) -> None:
    cloud.lifetime = 5  # erzwingt /auth/refresh
    client = CloudClient(cloud.session, "a@b.de", "geheim", base_url=cloud.url + "/")
    await client.status("HP1")
    await client.status("HP1")
    assert cloud.refreshes >= 1


def test_default_origin_is_the_web_frontend() -> None:
    assert BASE_URL == "https://my.triplesolar.eu"
    assert CloudClient(None, "a@b.de", "x")._origin == "https://my.triplesolar.eu"  # type: ignore[arg-type]


async def test_refresh_before_expiry(cloud: FakeCloud) -> None:
    cloud.lifetime = 5  # läuft innerhalb der 15-s-Marge ab
    client = client_for(cloud)
    await client.status("HP1")
    await client.status("HP1")
    assert cloud.logins == 1
    assert cloud.refreshes >= 1


async def test_relogin_after_server_side_logout(cloud: FakeCloud) -> None:
    client = client_for(cloud)
    await client.status("HP1")
    cloud.valid.clear()  # Token serverseitig verworfen
    status = await client.status("HP1")
    assert status["softwareVersion"] == "2026.09.08.1"
    assert cloud.logins == 2


async def test_graphql_error(cloud: FakeCloud) -> None:
    with pytest.raises(CloudError, match="not found"):
        await client_for(cloud).status("HP2")


async def test_heat_pump_without_name_shows_masked_id(cloud: FakeCloud) -> None:
    cloud.pumps = [{"id": SECRET_ID, "name": None, "isOnline": False}]
    (pump,) = await client_for(cloud).heat_pumps()
    assert (pump.id, pump.name) == (SECRET_ID, MASKED_ID)


async def test_graphql_error_masks_heat_pump_id(cloud: FakeCloud) -> None:
    with pytest.raises(CloudError) as exc_info:
        await client_for(cloud).status(SECRET_ID)
    assert SECRET_ID not in str(exc_info.value)
    assert f"heat pump {MASKED_ID} not found" in str(exc_info.value)


@pytest.mark.parametrize("status", [401, 500])
async def test_http_error_text_masks_heat_pump_id(cloud: FakeCloud, status: int) -> None:
    cloud.graphql_http_error = status
    client = client_for(cloud)
    with pytest.raises(CloudError) as exc_info:
        await client.energy_totals(SECRET_ID)
    assert SECRET_ID not in str(exc_info.value)
    assert f"internal error for {MASKED_ID}" in str(exc_info.value)


async def test_http_error_masks_ids_from_heat_pump_list(cloud: FakeCloud) -> None:
    # Schon die Auswahlliste macht eine ID bekannt — auch spätere Fehler ohne
    # diese ID als Variable zeigen sie nur maskiert.
    cloud.pumps = [{"id": SECRET_ID, "name": "Dach", "isOnline": True}]
    client = client_for(cloud)
    await client.heat_pumps()
    cloud.graphql_http_error = 500
    with pytest.raises(CloudError) as exc_info:
        await client.graphql("query X { x }", {"id": f"{SECRET_ID}-tail"})
    assert SECRET_ID not in str(exc_info.value)
    assert f"{MASKED_ID}-tail" in str(exc_info.value)


@pytest.mark.parametrize(
    ("heat_pump_id", "masked"),
    [(SECRET_ID, MASKED_ID), ("abcdefghi", "abc…ghi"), ("abcdefgh", "…"), ("HP1", "…"), ("", "…")],
)
def test_mask_id(heat_pump_id: str, masked: str) -> None:
    assert mask_id(heat_pump_id) == masked


async def test_energy_totals(cloud: FakeCloud) -> None:
    client = client_for(cloud)
    totals = await client.energy_totals("HP1", now=datetime(2026, 10, 9, 11, 20, tzinfo=UTC))
    # Je Feld der jüngste Eintrag MIT Wert — null überschreibt nicht.
    assert totals == {
        "spaceHeatingTotalElectricEnergyConsumedkWh": 101.5,
        "dhwTotalElectricEnergyConsumedkWh": 50.0,
    }
    variables = cloud.queries[-1]["variables"]
    assert variables["interval"] == "01:00"
    assert variables["until"] == "2026-10-09T12:00:00.000Z"
    assert variables["from"] == "2026-10-07T12:00:00.000Z"


async def energy_series(cloud: FakeCloud) -> dict:
    client = client_for(cloud)
    await client.energy_totals(SECRET_ID, now=NOW)
    series = client.last_energy_series
    assert SECRET_ID not in repr(series)  # auch nicht über timeSeries.id
    return series


async def test_energy_series_empty(cloud: FakeCloud) -> None:
    cloud.series = []
    assert await energy_series(cloud) == {
        "from": "2026-10-07T12:00:00.000Z",
        "until": "2026-10-09T12:00:00.000Z",
        "entries": 0,
        "with_statistics": 0,
        "non_null": NO_VALUES,
        "oldest": None,
        "newest": None,
    }


async def test_energy_series_without_statistics(cloud: FakeCloud) -> None:
    # Einträge eines anderen Typs als PikaTimeSeriesEntry tragen keine statistics.
    cloud.series = [
        {"timestamp": "2026-10-09T11:00:00Z", "__typename": "Other"},
        {"timestamp": "2026-10-08T13:00:00Z", "__typename": "Other"},
    ]
    series = await energy_series(cloud)
    assert series["entries"] == 2
    assert series["with_statistics"] == 0
    assert series["non_null"] == NO_VALUES
    assert (series["oldest"], series["newest"]) == ("2026-10-08T13:00:00Z", "2026-10-09T11:00:00Z")


async def test_energy_series_with_values(cloud: FakeCloud) -> None:
    series = await energy_series(cloud)
    assert series["entries"] == 3
    assert series["with_statistics"] == 2
    assert series["non_null"] == {
        **NO_VALUES,
        "spaceHeatingTotalElectricEnergyConsumedkWh": 2,
        "dhwTotalElectricEnergyConsumedkWh": 1,  # null zählt nicht
    }
    assert (series["oldest"], series["newest"]) == ("2026-10-09T09:00:00Z", "2026-10-09T11:00:00Z")


EMPTY_WARNING = "Cloud liefert keine Energiezähler"
BACK_INFO = "Cloud liefert wieder Energiezähler"


async def test_missing_energy_logged_once_and_shown_in_diagnostics(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.triplesolar")
    cloud.heat_pump_id = SECRET_ID
    values = cloud.series
    cloud.series = [{"timestamp": "2026-10-09T11:00:00Z", "__typename": "Other"}]
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dach (Cloud)",
        data={CONF_CONNECTION: CONNECTION_CLOUD, CONF_HEAT_PUMP_ID: SECRET_ID},
    )
    entry.add_to_hass(hass)
    coordinator = CloudCoordinator(hass, entry, client_for(cloud))
    entry.runtime_data = coordinator

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert caplog.text.count(EMPTY_WARNING) == 1
    assert "'with_statistics': 0" in caplog.text
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["energy_series"]["entries"] == 1
    assert diag["energy_series"]["with_statistics"] == 0
    assert SECRET_ID not in repr(diag)

    cloud.series = values
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert caplog.text.count(BACK_INFO) == 1
    assert caplog.text.count(EMPTY_WARNING) == 1
    assert coordinator.data["energy"]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["energy_series"]["with_statistics"] == 2
    assert SECRET_ID not in caplog.text


def test_jwt_expiry() -> None:
    assert jwt_expiry(make_jwt(1234)) == 1234
    assert jwt_expiry("kaputt") is None


def test_latest_energy_totals_order_independent() -> None:
    entries = [
        {"timestamp": "2026-10-09T10:00:00Z", "statistics": {"dhwTotalThermalEnergyProducedkWh": 9}},
        {"timestamp": "2026-10-09T09:00:00Z", "statistics": {"dhwTotalThermalEnergyProducedkWh": 8}},
    ]
    assert latest_energy_totals(entries) == {"dhwTotalThermalEnergyProducedkWh": 9.0}


def test_iso() -> None:
    assert _iso(datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)) == "2026-01-02T03:04:05.678Z"
