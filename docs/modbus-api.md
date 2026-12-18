# Modbus-API der Triple Solar PVT-Wärmepumpe 5.0

Abschrift von **Triple Solar, „Modbus API"** aus der Kennisbank
(<https://kennisbank.triplesolar.eu/modbus/modbus-api>), abgerufen 10.12.2026. Ab welcher
Firmware ein Register vorhanden ist, steht in der Spalte „seit Firmware" (im Original
„Available since"; „–" = keine Angabe). Maßgeblich ist das Original; Abweichungen hier sind
Abschreibfehler.
Die Tabelle in `custom_components/triplesolar/registers.py` folgt dieser Abschrift, und
`tests/test_registers.py` prüft beide Listen gegeneinander.

Referenz-Implementierung des Herstellers für die TLS-Kopplung:
<https://gitlab.com/triple-solar/public/modbus-demo> (Python, pymodbus, Stand 22.09.2026).

## Schnittstellen

| Weg | Transport | Voraussetzung |
|---|---|---|
| **Modbus TLS** | Port **802**, gegenseitige X.509-Authentifizierung | Ethernet-Anschluss; **ab Werk aktiv** |
| Modbus TCP | Port **502**, unverschlüsselt | Ethernet; muss der Betreiber in myTripleSolar **ausdrücklich einschalten** (I/O → Modbus-TCP-Modus „Unsicher") |
| Modbus RTU | RS485, **19200 8N1, Adresse 43** | über Register 0x520F–0x5211 bzw. myTripleSolar änderbar |

mDNS-SD: `_mbap-s._tcp` (TLS) und `_mbap._tcp` (TCP), Host `hpcb-xxxxxx.local`. Bei einer
**Duo-Kaskade** melden sich zwei Anlagen.

## Kopplung (Modbus TLS Bootstrapping)

1. Kopplungsmodus in myTripleSolar einschalten → die Anlage startet einen
   **einmaligen** CSR-Signierdienst, angekündigt als `_ts-csr._tcp`; er läuft höchstens
   **eine Minute** oder bis eine CSR eintrifft.
2. Client erzeugt Schlüssel (Demo: EC P-256) + CSR und schickt sie per
   `POST https://<host>:<port>/csr` (Body = CSR als PEM). Der Dienst ist selbstsigniert —
   es gibt noch keinen Vertrauensanker, also ohne Zertifikatsprüfung.
3. Antwort 200: **Client-Zertifikat + Root-CA** der Anlage, PEM hintereinander.
4. Gespeichert werden Schlüssel, Zertifikat, Root-CA und der Hostname; der Hostname bindet
   spätere Verbindungen an genau diese Anlage (Prüfung über den SAN des Server-Zertifikats,
   weil per IP verbunden wird).

## Registerkarte

Alle Register sind 16 Bit (**int16**). „value/10" heißt: Rohwert durch 10.

### Holding-Register (lesen/schreiben)

| Adresse | Funktion | Format | seit Firmware |
|---|---|---|---|
| **Heizen** | | | |
| 0x1101 | Freigabe | 0 = aus, 1 = an | – |
| 0x1108 | Profil | -1 = gesperrt, 0 = eco, 1 = normal, 2 = comfort | – |
| **Kühlen** | | | |
| 0x2101 | Freigabe | 0 / 1 | – |
| 0x2107 | Profil | -1 … 2 wie oben | – |
| **Warmwasser** | | | |
| 0x3101 | Freigabe | 0 / 1 | – |
| 0x310A | Profil | -1 … 2 wie oben | – |
| **Warmwasserprofil eco** | | | |
| 0x3601 | Speicher-Soll | (10 … 70) × 10 | – |
| 0x3602 | untere Hysterese | (0 … 50) × 10 | – |
| 0x3603 | Modulation | (0 … 100) × 10 | – |
| **Warmwasserprofil normal** | 0x3701 / 0x3702 / 0x3703 | wie eco | – |
| **Warmwasserprofil comfort** | 0x3801 / 0x3802 / 0x3803 | wie eco | – |
| **Hardware** | | | |
| 0x520F | RTU-Adresse | 1 … 247 (Standard 43) | – |
| 0x5210 | RTU-Baudrate | Standard 19200 | – |
| 0x5211 | RTU-Parität | 0 = keine (Standard), 1 = gerade, 2 = ungerade | – |
| **Steuerung** | | | |
| 0xB101 | Betriebsart | 0 = aus, 1 = heizen, 2 = kühlen | – |
| 0xB102 | Modulationsgrad | (0 … 100) × 10 | – |
| 0xB103 | **Leistungsbudget (W)** | 0 … 65535 (**0 = keine Grenze**) | 2026.07.10.0 |

### Input-Register (nur lesen)

| Adresse | Funktion | Format | seit Firmware |
|---|---|---|---|
| **Allgemein** | | | |
| 0x0 | Zustand der Wärmepumpe | -1 Störung · 0 aus · 1 WW Vorrang · 2 WW · 3 Heizen Vorrang · 4 Heizen · 5 Kühlen Vorrang · 6 Kühlen · 7 Programm aktiv · 8 Übergabe WW · 9 Übergabe Heizen · 10 Übergabe Kühlen | – |
| 0x1 … 0x14 | die ersten 20 aktiven Fehler-/Warn-/Info-Meldungen | (Format nicht beschrieben) | – |
| 0x16 | Nennleistung (max.) aller angeschlossenen Wärmeerzeuger (W) | Wert | 2026.07.10.0 |
| 0x1A | Leistungsaufnahme gesamt (W) | Wert (uint16, 0xFFFF = nicht unterstützt) | 2026.11.12.0 |
| 0x1B | Leistungsaufnahme Phase L1 (W) | wie 0x1A | 2026.11.12.0 |
| 0x1C | Leistungsaufnahme Phase L2 (W) | wie 0x1A | 2026.11.12.0 |
| 0x1D | Leistungsaufnahme Phase L3 (W) | wie 0x1A | 2026.11.12.0 |
| **Warmwasser** | | | |
| 0x20 | Status | -1 Störung · 0 aus · 1 läuft · 2 gesperrt · 3 wartet auf Wärmeerzeuger · 4 WW-Ventil öffnet · 5 WW-Ventil schließt | – |
| 0x21 | Anforderung | 0 / 1 | – |
| 0x22 | Modulation | value/10 | – |
| 0x25 | Speichertemperatur | value/10 | – |
| 0x26 | Speicher-Soll (aktuelles Profil) | value/10 | – |
| 0x27 | WW-Ventil offen | 0 / 1 | – |
| 0x28 | aktuelles Profil | -1 … 2 | – |
| **Heizen** | | | |
| 0x40 | Status | -1 Störung · 0 aus · 1 läuft · 2 gesperrt · 3 wartet auf Wärmeerzeuger | – |
| 0x41 | Anforderung | 0 / 1 | – |
| 0x42 | Modulation | value/10 | – |
| 0x45 | Vorlauftemperatur | value/10 | – |
| 0x46 | Vorlauf-Soll (aktuelle Regelart) | value/10 | – |
| 0x4A | aktuelles Profil | -1 … 2 | – |
| **Kühlen** | | | |
| 0x60 | Status | wie 0x40 | – |
| 0x61 | Anforderung | 0 / 1 | – |
| 0x62 | Modulation | value/10 | – |
| 0x65 | Vorlauftemperatur | value/10 | – |
| 0x66 | Vorlauf-Soll — ohne aktive Kühlung antwortet die Anlage mit Exception 4 (Firmware 2026.11.05.0, siehe Offener Punkt 3) | value/10 | – |
| 0x69 | Modulations-Soll (OpenTherm, optional) | value/10 | – |
| **Eingänge Raumregelung** | | | |
| 0x120 | Raumtemperatur (optional; ohne Fühler Exception 4, siehe Offener Punkt 3) | value/10 | 2026.09.01.0 |
| 0x121 | Außentemperatur (optional) | value/10 | 2026.09.01.0 |
| 0x122 | rel. Feuchte (optional; ohne Fühler Exception 4, siehe Offener Punkt 3) | value/10 | 2026.09.01.0 |
| 0x123 | Raum-Soll (optional; ohne Fühler Exception 4, siehe Offener Punkt 3) | value/10 | 2026.09.01.0 |
| 0x124 | Modulation (optional; ohne Fühler Exception 4, siehe Offener Punkt 3) | value/10 | 2026.09.01.0 |
| **Wärmepumpenmodul 1 / 2** | | | |
| 0x400 / 0x800 | Zustand | -1 Störung · 0 aus · 1 Heizen Bereitschaft · 2 Pumpenanlauf · 3 Verdichteranlauf · 4 Heizen aktiv · 5 Nachlauf · 6 Kühlen Bereitschaft · 7 Pumpenanlauf · 8 Verdichteranlauf · 9 Kühlen aktiv · 10 Nachlauf | – |
| 0x422 / 0x822 | Verdichterfrequenz | value/10 | – |
| 0x441 / 0x841 | Quellenpumpe Ansteuerung % | value/10 | – |
| 0x461 / 0x861 | Umwälzpumpe Ansteuerung % | value/10 | – |
| 0x4A1 / 0x8A1 | Kühlventil | 0 = Heizen, 1 = Kühlen | – |
| 0x4C0 / 0x8C0 | Quelle Rücklauf (PVT → WP) | value/10 | – |
| 0x4C1 / 0x8C1 | Quelle Vorlauf (WP → PVT) | value/10 | – |
| 0x500 / 0x900 | Senke Rücklauf (Verteilung → WP) | value/10 | – |
| 0x501 / 0x901 | Senke Vorlauf (WP → Verteilung) | value/10 | – |
| 0x680 / 0xA80 | **elektrische Leistungsaufnahme (W)** | Wert | – |
| 0x681 / 0xA81 | Wärmeleistung (W), **negativ beim Kühlen** | Wert | – |
| 0x683 / 0xA83 | Verdichterstarts | Wert | – |

## Blocklesen

Ein Lesezugriff über mehrere Register (FC 3/4 mit Anzahl > 1) verhält sich je nach Firmware
unterschiedlich, wenn darin Register liegen, die die Anlage nicht implementiert:

- **Ab Firmware 2026.09.30.0** liefert die Anlage für jedes nicht implementierte Register im
  Block **0xFFFF**, statt den ganzen Zugriff mit Exception 2 („Illegal Data Address")
  abzulehnen.
- **Ist kein einziges Register im Bereich implementiert**, antwortet die Anlage auf **allen**
  Firmware-Versionen mit Exception 2.

Achtung: als int16 gelesen ist 0xFFFF = **−1**, und −1 ist bei den Zustands- und
Profil-Registern ein gültiger Wert (Störung bzw. gesperrt). 0xFFFF allein verrät also nicht,
ob ein Register fehlt.

## Direkte Modbus-Steuerung

- **0xB101 (Betriebsart) und 0xB102 (Modulationsgrad)** wirken nur, wenn als Steuerungstyp
  **Modbus** eingestellt ist.
- In diesem Steuerungstyp **schaltet die Anlage ab, wenn 30 s lang kein Modbus-Verkehr
  stattfindet**. Lesezugriffe genügen, um das zu verhindern.
- **0xB103 (Leistungsbudget)** gilt unabhängig vom Steuerungstyp, wird aber **ignoriert, wenn
  es nicht laufend neu geschrieben wird**.

## Wie die Integration die Tabelle liest

- **Gelesen wird nur, was eine Entität anzeigt.** Jede Entität meldet beim Hinzufügen die
  Register an, aus denen sie ihren Wert bildet (abgeleitete wie COP, Energiezähler und aktive
  Meldungen ihre Quellen), und beim Entfernen wieder ab. Standardmäßig deaktivierte Entitäten
  (Kühlen, Phasenleistung, Raum-Soll, Feuchte, Modulation 0x124) legt Home Assistant gar nicht
  an, ihre Register kosten also keine Anfrage; ebenso die Holding-Register, solange die
  Schreib-Plattformen nicht geladen werden. Wer eine solche Entität einschaltet, lädt den
  Eintrag neu, danach wird ihr Register wieder gelesen. 0x0 (Gesamtzustand) wird immer gelesen,
  damit jeder Abruf die Verbindung prüft. Der Leseplan entsteht vor dem nächsten Abruf aus den
  angemeldeten Registern; ein abgemeldetes Register verschwindet auch aus den Gerätefehlern.
- **Lesepläne nur über lückenlose Adressen.** 0x15 ist undokumentiert, also wird 0x0–0x14
  und 0x16 getrennt gelesen; ein Server darf eine Lücke mit „Illegal Data Address"
  beantworten, und dann wäre der ganze Block verloren.
- **Exception 2 auf einen Block** (ältere Firmware, fehlendes Zubehör, oder kein Register des
  Blocks implementiert): jedes Register des Blocks wird einzeln nachgelesen. Antwortet ein
  einzelnes Register mit Exception 2, wird es ausgelassen und die Entität ist „nicht
  verfügbar"; der Rest des Blocks wird danach in lückenlosen Teilblöcken gelesen (fehlt etwa
  0x122, dann 0x120–0x121 und 0x123–0x124).
- **Exception 4 („Server Device Failure") auf einen Block**: ebenfalls registerweise
  nachlesen. Ein einzelnes Register mit Exception 4 ist „nicht verfügbar", wird aber **nicht**
  dauerhaft ausgelassen, weil undokumentiert ist, ob die Anlage damit ein fehlendes Register
  oder einen vorübergehenden Gerätefehler meint: es wird **alle 10 min** erneut einzeln
  gelesen (fest, `DEVICE_FAILURE_RETRY_S`), dazwischen gar nicht — bei dauerhaft fehlendem
  Zubehör (#3: 0x120–0x124) änderte ein Zugriff in jedem Abruf nichts am Ergebnis. Solange ein
  Register des Blocks scheitert, wird der Rest des Blocks in lückenlosen Teilblöcken gelesen
  (Fehler auf 0x120 und 0x122: 0x121 und 0x123–0x124); lehnt die Anlage einen Teilblock ab,
  wird er registerweise nachgelesen. Antwortet das Register nach der Pause wieder, ist die
  Entität wieder verfügbar und der Block wird wieder als Ganzes gelesen. Beim Übergang in den
  Fehler meldet das Log das einmal mit Registerschlüssel und Adresse („… wird alle 10 min
  erneut gelesen"): als **Warnung**, außer bei den optionalen Registern (`optional` in
  `registers.py`: Kühlen 0x60–0x62, 0x65, 0x66, 0x69 und Eingänge Raumregelung 0x120–0x124).
  Die haben nur mit dem zugehörigen Fühler bzw. Zubehör oder bei aktiver Kühlung einen Wert,
  Exception 4 dort heißt vermutlich, dass der Fühler bzw. das Zubehör fehlt oder die Funktion
  nicht aktiv ist (#3) — dafür nur eine **Info** mit diesem Hinweis, ohne einen bestimmten
  Fühler zu nennen (0x121 lieferte in #3 auch ohne Raumfühler/Thermostat einen Wert). Pausiert und wiederholt werden sie trotzdem wie jedes andere Register, denn ob ein
  angeschlossener Fühler die Exception beseitigt, ist nicht belegt. Scheitern in einem Abruf
  **alle** tatsächlich gelesenen Register mit Exception 4 (nicht unterstützte mit Exception 2
  und pausierte zählen nicht mit), ist der Abruf fehlgeschlagen (die Entitäten sind nicht
  verfügbar, der nächste Versuch folgt im Abfrageintervall); dann warnt nur diese eine
  Fehlermeldung, keine Warnung oder Info je Register, auch nicht bei jedem Neuversuch. Erst während des Ausfalls gescheiterte Register werden nicht pausiert,
  sondern im nächsten Abruf wieder gelesen. Ein Register, das schon vor dem Ausfall scheiterte
  und danach weiter scheitert, wird nicht erneut gemeldet. Jede Exception-Meldung nennt
  Startadresse und Anzahl des Lesezugriffs.
- **Scheitert schon der erste Abruf** (keine Verbindung oder jede Anfrage mit Exception),
  lädt der Eintrag trotzdem: die Entitäten sind „nicht verfügbar", der Abruf wird im
  Abfrageintervall wiederholt, und die Diagnosedaten lassen sich herunterladen (das bietet
  Home Assistant nur für geladene Einträge an). Sie enthalten den letzten Fehlertext, den
  Zeitpunkt des letzten erfolgreichen Abrufs und je Leseblock Typ, Startadresse, Anzahl und
  Ergebnis des letzten Versuchs: `ok`, `Exception <Code>`, `Verbindungsfehler`,
  `in Teilblöcken` (ein Register des Blocks fehlt oder scheitert gerade, der Rest wurde in
  lückenlosen Teilblöcken gelesen), `registerweise` (ebenso, aber ein Teilblock wurde abgelehnt
  und einzeln nachgelesen, oder außer fälligen Wiederholungen nach Exception 4 war nichts zu
  lesen, die einzeln gelesen wurden), `pausiert` (jedes noch unterstützte Register des Blocks wartet auf
  seine Wiederholung nach Exception 4), `ausgelassen` (kein Register des Blocks unterstützt)
  oder `nicht gelesen` (Abruf vorher abgebrochen). Denselben Blockbericht schreibt das Log
  einmal als Warnung; antwortet die Anlage später, meldet es das einmal als Info.
- **0xFFFF als „nicht unterstützt"** wertet die Integration nur bei der Leistungsaufnahme
  0x1A–0x1D aus (`ffff_unsupported` in `registers.py`), weil dort 65535 W physikalisch
  unmöglich ist: das Register wird dann wie bei Exception 2 ausgelassen. Bei allen anderen
  Registern wird 0xFFFF normal dekodiert (int16 → −1, uint16 → 65535), weil −1 dort ein
  gültiger Zustand sein kann (siehe „Blocklesen").
- **uint16 statt int16** für Leistungsbudget (0…65535 laut Doku), Verdichterstarts,
  Meldungscodes, Nennleistung und Leistungsaufnahme 0x1A–0x1D.
- **RTU-Hardwareregister 0x520F–0x5211 werden nicht angeboten.** Wer sie per TCP verstellt,
  legt eine RS485-Kaskade (Duo) lahm.
- **Schreibzugriffe** werden gegen den dokumentierten Bereich geprüft, bevor sie die Anlage
  erreichen, und sofort zurückgelesen.
- **Keep-Alive der Steuerung** (siehe „Direkte Modbus-Steuerung"). Nach einem Budget > 0
  schreibt die Integration 0xB103 alle 10 s erneut (eigener Timer, der Abfragetakt bleibt
  30 s); ist nur eine Betriebsart ≠ aus auf 0xB101 gesetzt, liest sie stattdessen 0x0, weil
  Lesezugriffe die Modbus-Steuerung am Leben halten. Budget 0 und Betriebsart „aus" beenden
  den Takt. Das wirkt nur, solange Home Assistant läuft. 10 s sind eine Annahme: für das
  Budget nennt die Doku kein Timeout.

## Offene Punkte (am laufenden System zu prüfen)

Mit `tools/probe_modbus.py read` lässt sich jeder Punkt in einer Minute klären.

Bis diese Punkte geklärt und alle Schreib-Entitäten an einer echten Anlage geprüft sind,
lädt die Integration nur lesende Plattformen (`MODBUS_WRITE_PLATFORMS` in `__init__.py`).

| # | Frage | Annahme in der Integration |
|---|---|---|
| 1 | **Unit-ID** bei TCP/TLS — die Doku nennt nur die RTU-Adresse 43 | 1 (wie das Hersteller-Demo, pymodbus-Standard); in den Optionen änderbar |
| 2 | **Einheit der Verdichterfrequenz** (0x422) | Hz |
| 3 | Was steht in den **„optional"**-Registern 0x120–0x124 ohne Fühler? **Teilweise beantwortet** (Log aus #3, Firmware 2026.11.05.0, Modbus TLS): einzeln gelesen antworten 0x120 (Raumtemperatur), 0x122 (rel. Feuchte), 0x123 (Raum-Soll) und 0x124 (Modulation) mit **Exception 4**, 0x121 (Außentemperatur) liefert einen Wert. Auch 0x66 (Kühlen, Vorlauf-Soll) antwortet ohne aktive Kühlung mit Exception 4. Offen: ob ein angeschlossener Fühler die Exception beseitigt, und welche 3 weiteren Register scheitern (das Log nennt 8 Register mit Exception 4, Home Assistant zeigt nur die letzten 5). | Register mit Exception 4 werden nicht ausgelassen, sondern weiter gelesen; die Entität ist so lange „nicht verfügbar" (siehe „Wie die Integration die Tabelle liest"). Bei den optionalen Registern (Kühlen, Raumregelung) meldet das Log das nur als Info mit Hinweis auf fehlenden Fühler bzw. fehlendes Zubehör. Feuchte, Raum-Soll, Modulation standardmäßig deaktiviert und dann nicht gelesen |
| 4 | **Format der Meldungscodes** 0x1–0x14 | roh als Zahl, 0 = kein Eintrag |
| 5 | ~~Wirken **0xB101–0xB103** nur mit Steuerungstyp „Modbus-Steuerung"? Insbesondere: begrenzt das **Leistungsbudget** auch bei Heizkurve/OpenTherm?~~ **Beantwortet** (Kennisbank, 12/2026): 0xB101/0xB102 nur im Steuerungstyp Modbus, 0xB103 immer — siehe „Direkte Modbus-Steuerung" | Entitäten standardmäßig deaktiviert |
| 6 | Überlebt ein geschriebenes Profil einen **Zeitplanwechsel** in myTripleSolar? (Zeitpläne schalten Profile) | Automationen sollten Zeitpläne in myTripleSolar abschalten oder das Profil zyklisch setzen |
| 7 | Speichert die Anlage Schreibzugriffe im **Flash** (Verschleiß bei häufigem Schreiben)? Für **0xB103** verlangt der Hersteller zyklisches Schreiben (siehe „Direkte Modbus-Steuerung"); für die übrigen Register bleibt die Frage offen. | Automationen schreiben nur bei Zustandswechsel, nicht zyklisch — außer dem Leistungsbudget 0xB103, das die Integration per Keep-Alive alle 10 s neu schreibt |
