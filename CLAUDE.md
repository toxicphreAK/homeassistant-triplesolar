# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Home Assistant custom integration (`custom_components/triplesolar`, HACS) for the Triple Solar PVT heat pump 5.0 / 5.0 Duo. Code comments, docstrings, log messages, docs and the README are in **German** — keep it that way.

## Commands

```sh
uv sync                                                      # .venv from uv.lock; `uv lock --upgrade` bumps the dev tools

.venv/bin/python -m pytest                                   # all tests
.venv/bin/python -m pytest tests/test_init.py::test_writes_reach_the_heat_pump   # single test
.venv/bin/ruff check . && .venv/bin/ruff format --check .    # line length 110
.venv/bin/python tools/gen_translations.py                   # regenerate strings.json + translations/{en,de}.json
.venv/bin/python tools/quality/quality_scan.py --gate structural   # import cycles (config: .quality.json)
.venv/bin/python tools/quality/quality_scan.py [--update-baseline] # full maintainability scan / re-bank baseline
```

`tools/quality/` is vendored from llmdev (re-sync with `/quality-setup +update`, don't edit locally; excluded from ruff).
`/quality-triage` (`.claude/commands/quality-triage.md`) turns the ranked clusters into analysed GitHub issues; all `gh` calls run as `toxicphreAK` via `GH_TOKEN=$(gh auth token --user toxicphreAK)`.

`tools/probe_modbus.py` (`pair`, `read`) and `tools/probe_cloud.py` run against a real unit. They write `certs/` (gitignored, contains a private key). The integration has **not yet run against a real heat pump**. Open questions are tracked under "Offene Punkte" in `docs/modbus-api.md` and `docs/cloud-api.md`.

## Architecture

**One config entry = one connection type** (`CONF_CONNECTION`: `modbus_tls`, `modbus_tcp`, `cloud`). Local and cloud entries for the same unit may coexist, but they are deliberately separate devices, because there is no documented mapping between cloud ID and hostname (`entity.device_identifier`). Cloud is **read-only** (`sensor`, `binary_sensor`, and a display-only firmware `update` entity). Modbus is **read-only for now too**: `select`, `number` and `switch` are implemented and tested but kept out of `MODBUS_PLATFORMS` (in `MODBUS_WRITE_PLATFORMS`) until each write entity is verified on a real unit — HACS review (hacs/default#12715) asked for that. Tests enable them via the `write_platforms` fixture in `tests/test_init.py`. `entry.runtime_data` is a `ModbusCoordinator` or a `CloudCoordinator`.

**`registers.py` is the single source of truth** for Modbus addresses, scaling, signedness, enums and write ranges. Entities reference registers by key, and `plan_reads()` derives the read blocks. It only merges *gap-free contiguous* addresses, because one undocumented address would make the whole block fail. `Register.encode()` validates ranges before anything reaches the device. `tests/test_registers.py` keeps an independent copy of the documented addresses. When the register table changes, update that copy (and `docs/modbus-api.md`) too. RTU/RS485 settings (0x520F–0x5211) are intentionally excluded.

**`ModbusCoordinator`** (`coordinator.py`):
- Reads only registers an added entity needs: entities register their keys in `async_added_to_hass` (`TripleSolarEntity(register_keys=…)` → `async_register_keys()`, unregistered on removal; derived sensors register their sources, binary sensors their `register_keys`). Default-disabled entities are never added, so their registers (and the holding registers without write platforms) aren't read. `heat_pump_state` (0x0) is always read so every fetch checks the connection. The read plan (`plan_reads()` over the registered keys) is rebuilt before the next fetch, not per registration; an unregistered key is dropped from `device_failures`. Keep-alive and write read-back read directly, not via the plan.
- Reads blocks. On Modbus exception 2 (illegal address) it falls back to per-register reads and remembers those keys in `unsupported`.
- On exception 4 (server device failure) it also falls back to per-register reads, but only tracks the keys in `device_failures` (re-read singly at most every `DEVICE_FAILURE_RETRY_S` = 10 min, never dropped for good; entity unavailable meanwhile). A block with a key in `unsupported` or `device_failures` reads the rest as gap-free sub-blocks via `plan_reads()` (a rejected sub-block falls back to per-register reads) until all answer again. Only if every register actually read (not in `unsupported`, not paused) fails with exception 4 does it raise `UpdateFailed` (exception 2 is no answer).
- A Modbus entry loads even if the first fetch fails, because HA offers diagnostics only for loaded entries (`async_refresh()`, not `async_config_entry_first_refresh()`, run *after* the platforms are forwarded so the entities have registered their keys; cloud keeps `ConfigEntryNotReady` and refreshes first). Until that first fetch ends, `TripleSolarEntity.available` is `False` (it also checks `coordinator.data is None`), because `last_update_success` starts `True`. Entities are unavailable and the coordinator retries at the scan interval; entities read `coordinator_data` (`data or {}`), never `coordinator.data` directly. `block_results` / `block_report()` hold each read block's last result (`ok`, `Exception <code>`, `Verbindungsfehler`, `in Teilblöcken`, `registerweise`, `pausiert`, `ausgelassen`, `nicht gelesen`), `last_success` the last good fetch; both go into diagnostics. A failing first fetch logs the block report once as a warning, the first success after it once at info.
- On connection errors (TLS only) it rediscovers the unit's new IP via mDNS, by paired hostname, at most every 5 min, and persists the new IP into `entry.data`.
- `async_write()` writes FC 6, reads back immediately and pushes the value into coordinator data. Writes to `control_power_budget` / `control_operating_mode` start or stop the control keep-alive (see Domain constraints); writes and keep-alive ticks share a lock (a tick never re-writes a stale budget), a tick is skipped while the previous one still runs, `async_shutdown` stops the timer and cancels a running tick, and its errors are only logged, never `UpdateFailed`.
- The options update listener reloads only when `entry.options` differs from `options_snapshot`, so data-only updates (IP change) don't reload.

**`modbus.py`** is a self-written Modbus TCP/TLS client (FC 3/4/6). It deliberately avoids pymodbus because HA pins a version whose API keeps changing. TLS is mutual auth; the peer is verified by SAN against the paired hostname, not by IP.

**Pairing** (`pairing.py`, `config_flow.py`):
1. mDNS `_ts-csr._tcp`.
2. Generate an EC P-256 key and CSR, and get the cert signed.
3. Find `_mbap-s._tcp` with the **same hostname**.

The device's pairing window is 1 min, so the flow uses a progress step with timeouts from `const.py`. Certs and keys live in the config entry data and are redacted in diagnostics.

**Cloud** (`cloud.py`) uses the unofficial myTripleSolar GraphQL API (`docs/cloud-api.md`): login/refresh with JWT, status and kWh counters. Auth failures become `ConfigEntryAuthFailed`, which triggers reauth. The heat pump ID is treated as a secret: it is kept out of the coordinator name and logs, and redacted in diagnostics.

**Firmware version** comes only from the cloud (`softwareVersion`); Modbus has no version register. `entity.async_track_sw_version` keeps the device's `sw_version` current, because the unit updates itself OTA. `update.py` compares it with the newest release scraped from the Kennisbank release notes page (`release_notes.py`, Tettra, no API; polled every 12 h by `ReleaseNotesCoordinator`). Versions are date-based, with or without a build digit (`2026.12.01.1`, `2026.06.19`), and the page is not sorted by date, so compare via `version_key()`. No install feature: the unit installs updates itself. If the page can't be parsed, only the update entity goes unavailable.

**Sensors** (`sensor.py`):
- Register sensors use descriptions whose `key` equals the register key.
- Per-module entities use the `m{n}_` key prefix, with a `{module}` translation placeholder.
- Some sensors are derived: COP, active messages, and `IntegratedEnergySensor`. The latter uses trapezoid integration of power and is a `RestoreSensor`. It doesn't bridge gaps longer than `MAX_INTEGRATION_GAP_S`.

## Translations

Never edit `strings.json` or `translations/*.json` by hand. Edit the tables in `tools/gen_translations.py` (EN and DE tuples) and regenerate. `tests/test_misc.py` parses the platform sources (AST) and checks that every `translation_key` and enum state exists in all three files. Dynamically set keys must be added to `_used_translation_keys()` there.

## Tests

`tests/fakes.py` provides a fake Modbus server (TCP/TLS) with its own PKI that mimics the device's mutual TLS, plus a CSR signer. `test_cloud.py` contains a fake GraphQL cloud. `conftest.py` auto-enables custom integrations and mocks zeroconf for any test using `hass`. pytest runs with `asyncio_mode = "auto"`.

**Minimum Home Assistant is 2025.3** (`hacs.json`), on Python 3.13. The floor is `AddConfigEntryEntitiesCallback`. CI runs the suite against both 2025.3.4 and the version in `uv.lock`. Using a newer HA API means raising `hacs.json` and the CI's `tests-min` job together.

## Domain constraints

- § 14a EnWG power limiting is a hardware contact on the heat pump. Home Assistant only reads it and must never control it. See `docs/regelung-und-eingaenge.md`.
- Writes should happen only on change, not cyclically. It is unknown whether the device writes values to flash. The one exception is the power budget 0xB103: the manufacturer requires it to be rewritten continuously, so `ModbusCoordinator` re-writes a budget > 0 every `CONTROL_KEEP_ALIVE_S` (10 s) on its own timer. The same timer reads 0x0 while a control operating mode ≠ off is set, because in control type "Modbus" the unit switches off after 30 s without Modbus traffic. `DEFAULT_MODBUS_SCAN_S` stays 30 s.
