"""Release Notes der Kennisbank: Übersicht, Versionsvergleich, Text, Client."""

from __future__ import annotations

import aiohttp
import pytest
from aiohttp import web

from custom_components.triplesolar.release_notes import (
    Release,
    ReleaseNotesClient,
    ReleaseNotesError,
    latest_release,
    notes_markdown,
    parse_index,
    version_key,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")

# Gekürzt nach dem Markup der echten Seite (Tettra, 10.12.2026): je Ausgabe ein
# Link mit Symbol und einer mit Text; Reihenfolge nicht streng nach Datum.
INDEX = """
<nav><a href="/release-notes">Release Notes</a></nav>
<ul>
 <li><a href="/release-notes/release-notes-202611050"><img alt="Page Icon" src="/x.svg"/></a>
     <a class="font-medium" href="/release-notes/release-notes-202611050">Release notes 2026.11.05.0</a></li>
 <li><a href="/release-notes/release-notes-20260202">Release Notes 2026.02.02</a></li>
 <li><a href="/release-notes/release-notes-202612011">Release notes 2026.12.01.1</a></li>
 <li><a href="/release-notes/release-notes-20260413">Release Notes 2026.04.13</a></li>
 <li><a href="/release-notes/overzicht">Release notes overzicht</a></li>
</ul>
"""

DETAIL = """
<header><h1>Triple Solar Kennisbank</h1></header>
<nav><ul><li><a href="/modbus">Modbus</a></li></ul></nav>
<article class="mx-auto"><article><div><h1>Release notes 2026.12.01.1</h1><div>
<p>Een nieuwe update van de firmware voor de HP5 bevat het volgende.</p><p><br></p>
<h2>   Nieuwe features   <a href="#nieuwe-features"></a></h2>
<h3>  EEBus (B&egrave;ta)  <a href="#eebus"></a></h3>
<p>Er is b&egrave;taondersteuning voor EEBus.</p>
<ul><li>LPC &amp; meer</li></ul>
</div></div></article></article>
<footer><p>Powered by Tettra</p></footer>
"""


def test_parse_index() -> None:
    releases = parse_index(INDEX)
    assert [r.version for r in releases] == ["2026.11.05.0", "2026.02.02", "2026.12.01.1", "2026.04.13"]
    assert releases[2].url == "https://kennisbank.triplesolar.eu/release-notes/release-notes-202612011"


def test_latest_release_compares_versions_not_order() -> None:
    assert latest_release(parse_index(INDEX)).version == "2026.12.01.1"
    assert latest_release([]) is None


def test_version_key() -> None:
    assert version_key("2026.06.19") == version_key("2026.06.19.0")
    assert version_key("2026.12.01.1") > version_key("2026.12.01.0") > version_key("2026.11.05.0")
    assert version_key("v2026.09.08.1-hp5") == (2026, 9, 8, 1)
    assert version_key("unbekannt") is None


def test_notes_markdown() -> None:
    assert notes_markdown(DETAIL) == (
        "Een nieuwe update van de firmware voor de HP5 bevat het volgende.\n\n"
        "## Nieuwe features\n\n"
        "### EEBus (Bèta)\n\n"
        "Er is bètaondersteuning voor EEBus.\n\n"
        "- LPC & meer"
    )


@pytest.fixture
async def kennisbank():
    pages = {"/release-notes": INDEX, "/release-notes/release-notes-202612011": DETAIL}
    hits: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        hits.append(request.path)
        if request.path not in pages:
            return web.Response(status=404)
        return web.Response(text=pages[request.path], content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    async with aiohttp.ClientSession() as session:
        yield session, url, pages, hits
    await runner.cleanup()


async def test_client_latest_and_notes(kennisbank) -> None:
    session, url, _, hits = kennisbank
    client = ReleaseNotesClient(session, f"{url}/release-notes")
    release = await client.latest()
    assert release == Release("2026.12.01.1", f"{url}/release-notes/release-notes-202612011")
    assert (await client.notes(release)).startswith("Een nieuwe update")
    await client.notes(release)
    assert hits.count("/release-notes/release-notes-202612011") == 1  # je Version einmal


async def test_client_changed_markup_is_an_error(kennisbank) -> None:
    session, url, pages, _ = kennisbank
    pages["/release-notes"] = "<html><body>Neue Seite</body></html>"
    with pytest.raises(ReleaseNotesError, match="Keine Release Notes"):
        await ReleaseNotesClient(session, f"{url}/release-notes").latest()


async def test_client_http_error(kennisbank) -> None:
    session, url, _, _ = kennisbank
    client = ReleaseNotesClient(session, f"{url}/release-notes")
    with pytest.raises(ReleaseNotesError, match="HTTP 404"):
        await client.notes(Release("2026.01.01", f"{url}/fehlt"))
