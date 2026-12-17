"""Client für die myTripleSolar-Cloud (GraphQL) — INOFFIZIELL.

Die Schnittstelle ist nicht dokumentiert. Alles hier ist aus dem
Web-Frontend https://my.triplesolar.eu (SvelteKit + Houdini, Stand
09.10.2026) abgeleitet; Einzelheiten in ``docs/cloud-api.md``. Sie kann
sich mit jedem Frontend-Update ändern — die lokale Modbus-Schnittstelle
ist der dokumentierte Weg, die Cloud die Ergänzung für das, was Modbus
nicht liefert: die kumulierten Energiezähler je Betriebsart.

Authentifizierung: ``POST /auth/login`` mit ``{email, password}`` →
``{accessToken, refreshToken}`` (JWT mit ``exp``); ``POST /auth/refresh``
mit ``{refreshToken}`` und dem alten Access-Token als Bearer. Das Frontend
erneuert 15 s vor Ablauf; dasselbe hier.

Der Server nimmt nur Anfragen mit ``Origin: https://my.triplesolar.eu`` an
(sonst HTTP 403 „Unknown origin", noch vor der Prüfung der Zugangsdaten).
Der Browser setzt den Header selbst; hier wird er mitgeschickt.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from yarl import URL

BASE_URL = "https://my.triplesolar.eu"
REFRESH_MARGIN_S = 15
# Sichtbare Zeichen am Anfang und Ende einer maskierten Wärmepumpen-ID; IDs
# bis MASK_MIN_LEN Zeichen werden ganz verborgen (sonst bliebe kaum etwas geheim).
MASK_KEEP = 3
MASK_MIN_LEN = 8

QUERY_HEAT_PUMPS = """
query HeatPumps {
  heatPumps { id name isOnline alerts { code severity message } }
}
"""

# Gekürzt auf die Felder, die die Integration auswertet — dieselbe Struktur
# wie die Abfrage des Frontends, ohne Cache-Felder (__typename).
QUERY_STATUS = """
query HeatPumpStatus($id: String!, $refresh: Boolean) {
  heatPump(id: $id, refresh: $refresh) {
    id
    alerts { code severity message }
    softwareVersion
    connectionType
    lastStatus
    controller {
      spaceConditioning {
        heatingStatus coolingStatus isHeatingActive isCoolingActive
        hasHeatingDemand hasCoolingDemand
        roomTemp roomSetpTemp sinkSupplySetpTemp ambientTemp
        heatingModulationLevels { heatPump resistanceHeater external }
        coolingModulationLevels { heatPump }
      }
      domesticHotWater {
        status isActive hasDemand tankTemp tankSetpTemp
        modulationLevels { heatPump resistanceHeater }
      }
    }
    heatPumpModule {
      sensors {
        sourceReturnTemp sourceSupplyTemp sinkReturnTemp sinkSupplyTemp
        sinkPumpFlow sourcePumpFlow
      }
    }
    ... on PikaHeatPump { pressures { sink source } }
  }
}
"""

QUERY_PERFORMANCE = """
query Performance($id: String!, $from: Time!, $until: Time, $interval: Duration) {
  timeSeries(id: $id, from: $from, until: $until, interval: $interval) {
    id
    data {
      timestamp
      ... on PikaTimeSeriesEntry {
        statistics {
          coolingTotalElectricEnergyConsumedkWh
          coolingTotalThermalEnergyProducedkWh
          dhwTotalElectricEnergyConsumedkWh
          dhwTotalThermalEnergyProducedkWh
          spaceHeatingTotalElectricEnergyConsumedkWh
          spaceHeatingTotalThermalEnergyProducedkWh
        }
      }
    }
  }
}
"""

ENERGY_FIELDS = (
    "spaceHeatingTotalElectricEnergyConsumedkWh",
    "spaceHeatingTotalThermalEnergyProducedkWh",
    "dhwTotalElectricEnergyConsumedkWh",
    "dhwTotalThermalEnergyProducedkWh",
    "coolingTotalElectricEnergyConsumedkWh",
    "coolingTotalThermalEnergyProducedkWh",
)


class CloudError(Exception):
    """Cloud nicht erreichbar oder Antwort unbrauchbar."""


class CloudAuthError(CloudError):
    """Anmeldung abgelehnt — Zugangsdaten prüfen (Reauth)."""


class CloudRejectedError(CloudError):
    """Server weist den Client ab, bevor er die Zugangsdaten prüft.

    Bisher nur die Herkunftsprüfung (HTTP 403 „Unknown origin"). Tritt das
    trotz ``Origin``-Header auf, hat sich die inoffizielle Schnittstelle
    geändert — ein Reauth hilft dann nicht.
    """


@dataclass(frozen=True, slots=True)
class CloudHeatPump:
    id: str
    name: str
    is_online: bool | None


def mask_id(heat_pump_id: str) -> str:
    """Wärmepumpen-ID für Titel, Auswahlliste, Log und Fehlermeldungen.

    Laut myTripleSolar „gewährt die ID Zugriff auf die Wärmepumpe" — außerhalb
    von ``entry.data``, ``unique_id`` und Geräte-Kennung erscheint sie nur so:
    Anfang und Ende zum Wiedererkennen, die Mitte nie.
    """
    if len(heat_pump_id) <= MASK_MIN_LEN:
        return "…"
    return f"{heat_pump_id[:MASK_KEEP]}…{heat_pump_id[-MASK_KEEP:]}"


def cloud_entry_title(name: str) -> str:
    """Titel des Config-Entrys einer Cloud-Wärmepumpe."""
    return f"{name} (Cloud)"


def jwt_expiry(token: str) -> float | None:
    """``exp`` aus einem JWT, ohne Signaturprüfung (die prüft der Server)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError, TypeError):
        return None


def latest_energy_totals(entries: list[dict[str, Any]]) -> dict[str, float]:
    """Neueste Zählerstände aus ``timeSeries.data``.

    Die ``…TotalkWh``-Felder sind ZÄHLERSTÄNDE, keine Intervallwerte — das
    Frontend bildet die Differenz aufeinanderfolgender Einträge. Je Feld
    zählt der jüngste Eintrag, der einen Wert trägt (``null`` heißt
    „noch kein Messwert", nicht 0).
    """
    with_stats = [e for e in entries if isinstance(e.get("statistics"), dict) and e.get("timestamp")]
    with_stats.sort(key=lambda e: e["timestamp"])
    totals: dict[str, float] = {}
    for entry in with_stats:
        for field in ENERGY_FIELDS:
            value = entry["statistics"].get(field)
            if isinstance(value, (int, float)):
                totals[field] = float(value)
    return totals


def summarize_energy_series(entries: list[dict[str, Any]], *, start: str, until: str) -> dict[str, Any]:
    """Form einer ``timeSeries.data``-Antwort — für Diagnose und Log.

    Zeigt, warum die kWh-Zähler leer bleiben können: keine Einträge,
    Einträge ohne ``statistics`` (etwa weil sie nicht vom Typ
    ``PikaTimeSeriesEntry`` sind) oder nur ``null``-Felder. Bewusst ohne
    ``timeSeries.id`` — das ist die Wärmepumpen-ID.
    """
    statistics = [e["statistics"] for e in entries if isinstance(e.get("statistics"), dict)]
    timestamps = sorted(str(e["timestamp"]) for e in entries if e.get("timestamp"))
    return {
        "from": start,
        "until": until,
        "entries": len(entries),
        "with_statistics": len(statistics),
        "non_null": {field: sum(s.get(field) is not None for s in statistics) for field in ENERGY_FIELDS},
        "oldest": timestamps[0] if timestamps else None,
        "newest": timestamps[-1] if timestamps else None,
    }


class CloudClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        *,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._base = base_url.rstrip("/")
        self._origin = str(URL(self._base).origin())
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._access: str | None = None
        self._refresh: str | None = None
        # Form der zuletzt abgerufenen Energie-Zeitreihe (``summarize_energy_series``).
        self.last_energy_series: dict[str, Any] | None = None
        # Bekannte Wärmepumpen-IDs: in Fehlermeldungen nur maskiert.
        self._hidden_ids: set[str] = set()

    def _hide_id(self, heat_pump_id: str) -> None:
        if heat_pump_id:
            self._hidden_ids.add(heat_pump_id)

    def _masked(self, text: str) -> str:
        """``text`` mit jeder bekannten ID maskiert — längste zuerst, damit
        eine ID, die eine andere enthält, nicht halb stehen bleibt."""
        for heat_pump_id in sorted(self._hidden_ids, key=len, reverse=True):
            text = text.replace(heat_pump_id, mask_id(heat_pump_id))
        return text

    async def login(self) -> None:
        data = await self._post_json(
            "/auth/login", {"email": self._email, "password": self._password}, auth=False
        )
        self._set_tokens(data)
        if not self._access:
            raise CloudAuthError("Login ohne Access-Token beantwortet")

    async def _ensure_token(self) -> None:
        if not self._access:
            await self.login()
            return
        exp = jwt_expiry(self._access)
        if exp is None or exp - REFRESH_MARGIN_S > time.time():
            return
        if self._refresh:
            try:
                data = await self._post_json("/auth/refresh", {"refreshToken": self._refresh}, auth=True)
            except CloudAuthError:
                data = None
            if data and data.get("accessToken"):
                self._set_tokens(data)
                return
        await self.login()

    def _set_tokens(self, data: dict[str, Any]) -> None:
        if data.get("accessToken"):
            self._access = data["accessToken"]
        if data.get("refreshToken"):
            self._refresh = data["refreshToken"]

    async def _post_json(self, path: str, body: dict[str, Any], *, auth: bool) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Origin": self._origin}
        if auth and self._access:
            headers["Authorization"] = f"Bearer {self._access}"
        try:
            async with self._session.post(
                self._base + path, json=body, headers=headers, timeout=self._timeout
            ) as resp:
                text = await resp.text()
                # Erst maskieren, dann kürzen: sonst bliebe eine angeschnittene ID stehen.
                detail = self._masked(text)[:200]
                if resp.status == 403 and "unknown origin" in text.lower():
                    raise CloudRejectedError(f"{path}: HTTP 403 {detail} (Herkunftsprüfung)")
                if resp.status in (400, 401, 403):
                    raise CloudAuthError(f"{path}: HTTP {resp.status} {detail}")
                if resp.status >= 300:
                    raise CloudError(f"{path}: HTTP {resp.status} {detail}")
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise CloudError(self._masked(f"{path}: {exc}")) from exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise CloudError(f"{path}: keine JSON-Antwort") from exc

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        await self._ensure_token()
        for attempt in (1, 2):
            try:
                result = await self._post_json(
                    "/graphql", {"query": query, "variables": variables or {}}, auth=True
                )
            except CloudAuthError:
                if attempt == 2:
                    raise
                # Token serverseitig verworfen (Logout an anderer Stelle):
                # einmal neu anmelden, dann aufgeben.
                self._access = None
                await self.login()
                continue
            errors = result.get("errors")
            if errors:
                raise CloudError(self._masked("; ".join(str(e.get("message", e)) for e in errors)))
            data = result.get("data")
            if not isinstance(data, dict):
                raise CloudError("GraphQL-Antwort ohne data")
            return data
        raise AssertionError("unreachable")

    async def heat_pumps(self) -> list[CloudHeatPump]:
        data = await self.graphql(QUERY_HEAT_PUMPS)
        pumps = []
        for hp in data.get("heatPumps") or []:
            heat_pump_id = str(hp["id"])
            self._hide_id(heat_pump_id)
            # Ohne Namen in myTripleSolar: die maskierte ID — der Name landet im Titel.
            pumps.append(
                CloudHeatPump(heat_pump_id, hp.get("name") or mask_id(heat_pump_id), hp.get("isOnline"))
            )
        return pumps

    async def status(self, heat_pump_id: str, *, refresh: bool = False) -> dict[str, Any]:
        """Momentaufnahme. ``refresh=True`` holt live von der Anlage (über
        SIM/VPN) — nur selten verwenden, nicht bei jedem Abruf."""
        self._hide_id(heat_pump_id)
        data = await self.graphql(QUERY_STATUS, {"id": heat_pump_id, "refresh": refresh})
        hp = data.get("heatPump")
        if not isinstance(hp, dict):
            raise CloudError("Wärmepumpe nicht gefunden oder kein Zugriff")
        return hp

    async def energy_totals(self, heat_pump_id: str, *, now: datetime | None = None) -> dict[str, float]:
        """Aktuelle Zählerstände (kWh) je Betriebsart.

        Abgefragt werden die letzten 48 h im Stundenraster — wie das
        Frontend für kurze Zeiträume (``01:00``); so liegt auch nach einem
        längeren Cloud-Ausfall der Anlage noch ein Wert im Fenster. Die Form
        der Antwort steht danach in ``last_energy_series``.
        """
        self._hide_id(heat_pump_id)
        now = now or datetime.now(UTC)
        until = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        start = _iso(until - timedelta(hours=48))
        end = _iso(until)
        data = await self.graphql(
            QUERY_PERFORMANCE,
            {"id": heat_pump_id, "from": start, "until": end, "interval": "01:00"},
        )
        entries = (data.get("timeSeries") or {}).get("data") or []
        self.last_energy_series = summarize_energy_series(entries, start=start, until=end)
        return latest_energy_totals(entries)


def _iso(value: datetime) -> str:
    """ISO 8601 in UTC mit Millisekunden — wie ``Date.toISOString()``."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"
