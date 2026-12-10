"""Release Notes der Firmware aus der Triple-Solar-Kennisbank.

Die Seite https://kennisbank.triplesolar.eu/release-notes (Tettra, Stand
10.12.2026) hat weder Feed noch API. Die Übersicht verlinkt je Ausgabe eine
Seite ``/release-notes/release-notes-<ziffern>`` mit dem Linktext
„Release notes <Version>"; die Detailseite trägt den Text in einem
``<article>`` mit Überschriften (h1–h3) und Absätzen. Beides wird hier
gelesen — ändert sich das Markup, liefert ``parse_index`` nichts und das
Update-Entity wird nicht verfügbar, statt Falsches zu melden.

Versionen sind datumsbasiert, mit oder ohne Build-Ziffer: ``2026.12.01.1``,
``2026.06.19``. Die Übersicht ist nicht streng nach Datum sortiert; die
neueste Ausgabe ergibt erst der Vergleich der Versionen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

import aiohttp
from yarl import URL

RELEASE_NOTES_URL = "https://kennisbank.triplesolar.eu/release-notes"
REQUEST_TIMEOUT_S = 30

_VERSION = re.compile(r"(\d{4})\.(\d{1,2})\.(\d{1,2})(?:\.(\d+))?")
_INDEX_LINK = re.compile(
    r'<a\b[^>]*\bhref="(/release-notes/[^"#?]+)"[^>]*>\s*Release notes\s+([0-9.]+)\s*</a>',
    re.IGNORECASE,
)


class ReleaseNotesError(Exception):
    """Kennisbank nicht erreichbar oder Seite nicht mehr wie erwartet aufgebaut."""


@dataclass(frozen=True)
class Release:
    version: str
    url: str


def version_key(version: str) -> tuple[int, int, int, int] | None:
    """Vergleichbarer Schlüssel; ``2026.06.19`` gleicht ``2026.06.19.0``.

    Gesucht statt exakt verglichen: die Cloud könnte die Version mit
    Präfix oder Zusatz liefern. ``None``, wenn keine Datumsversion darin steht.
    """
    match = _VERSION.search(version)
    if match is None:
        return None
    year, month, day, build = match.groups()
    return int(year), int(month), int(day), int(build or 0)


def parse_index(html: str, base_url: str = RELEASE_NOTES_URL) -> list[Release]:
    """Alle Ausgaben der Übersicht, in Reihenfolge der Seite, ohne Doppelte."""
    base = URL(base_url)
    seen: set[str] = set()
    releases: list[Release] = []
    for href, version in _INDEX_LINK.findall(html):
        version = version.strip(".")
        if version in seen or version_key(version) is None:
            continue
        seen.add(version)
        releases.append(Release(version, str(base.join(URL(href)))))
    return releases


def latest_release(releases: list[Release]) -> Release | None:
    dated = [(key, r) for r in releases if (key := version_key(r.version)) is not None]
    return max(dated, key=lambda pair: pair[0], default=(None, None))[1]


class _ArticleToMarkdown(HTMLParser):
    """Überschriften, Absätze und Listenpunkte aus ``<article>`` als Markdown.

    Die Seitenüberschrift (h1) entfällt — Home Assistant zeigt die Version
    selbst an. Navigation und Fußzeile liegen außerhalb von ``<article>``.
    """

    _BLOCKS = {"h2": "## ", "h3": "### ", "h4": "#### ", "p": "", "li": "- "}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._article_depth = 0
        self._block: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "article":
            self._article_depth += 1
        elif self._article_depth and tag in self._BLOCKS and self._block is None:
            self._block, self._text = tag, []
        elif tag == "br" and self._block is not None:
            self._text.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "article" and self._article_depth:
            self._article_depth -= 1
        elif tag == self._block:
            text = " ".join("".join(self._text).split())
            if text:
                self.blocks.append(self._BLOCKS[tag] + text)
            self._block = None

    def handle_data(self, data: str) -> None:
        if self._block is not None:
            self._text.append(data)


def notes_markdown(html: str) -> str:
    parser = _ArticleToMarkdown()
    parser.feed(html)
    parser.close()
    return "\n\n".join(parser.blocks)


class ReleaseNotesClient:
    def __init__(self, session: aiohttp.ClientSession, index_url: str = RELEASE_NOTES_URL) -> None:
        self._session = session
        self._index_url = index_url
        self._notes: dict[str, str] = {}

    async def _get(self, url: str) -> str:
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)) as resp:
                if resp.status != 200:
                    raise ReleaseNotesError(f"{url}: HTTP {resp.status}")
                return await resp.text()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ReleaseNotesError(f"{url}: {exc}") from exc

    async def latest(self) -> Release:
        release = latest_release(parse_index(await self._get(self._index_url), self._index_url))
        if release is None:
            raise ReleaseNotesError("Keine Release Notes auf der Übersichtsseite gefunden")
        return release

    async def notes(self, release: Release) -> str:
        """Text einer Ausgabe als Markdown; je Version nur einmal geladen."""
        if release.version not in self._notes:
            text = notes_markdown(await self._get(release.url))
            if not text:
                raise ReleaseNotesError(f"{release.url}: kein Text gefunden")
            self._notes[release.version] = text
        return self._notes[release.version]
