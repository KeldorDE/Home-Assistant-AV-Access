# CLAUDE.md

This file provides guidance to Claude Code when working with code in this repository.

## Project

Custom Home Assistant integration (`av_access`, distributed via HACS) that controls
AV Access HDMI matrix switches (developed against the **4KMX44-H2**) over their
Telnet port. Pure Python, no external requirements. Targets Python 3.13 and
Home Assistant ≥ 2025.8.0 (the first release with `OptionsFlowWithReload`; keep
the minimum in [hacs.json](hacs.json) and the README in sync when using newer APIs).

## Development environment

```bash
make up              # starts the Docker environment (Home Assistant + matrix emulator)
make down            # stops it
make restart         # down + up — needed after code changes, HA loads the integration at startup
make logs            # follow logs of all containers
make emulator-logs   # follow the emulator logs only
make emulator-reset  # return the emulated matrix to its factory state
```

- Home Assistant is reachable at **http://localhost:8124/**
- Login for the AI user: **user `claude`, password `claude`**
- The emulator also serves the web page with the EDID list on port 80 (`localhost:8023` from the host machine).
- `custom_components/av_access` is bind-mounted into the container; `dev/config` is the HA config directory (mostly git-ignored).
- Add the integration in HA with host `matrix-emulator`, port `23`. From the host machine the emulator listens on `localhost:2323`.
- Talk to the emulator by hand: `printf 'GET MP all\r\n' | nc localhost 2323`
- Emulator behaviour (timeouts, unsupported command groups, front-panel "drift", greeting delay, …) is configured via `AVA_*` env vars in [dev/docker-compose.yml](dev/docker-compose.yml); all of them are documented in [dev/emulator/README.md](dev/emulator/README.md).

## Lint / format

There is no test suite. CI ([.github/workflows](.github/workflows)) runs Ruff, HACS validation and hassfest.

```bash
ruff check custom_components/
ruff format --check custom_components/
```

Ruff config lives in [pyproject.toml](pyproject.toml) (broad rule set incl. pydocstyle pep257 — every module, class and function needs a docstring).

## Architecture

All code is in [custom_components/av_access/](custom_components/av_access/):

- [client.py](custom_components/av_access/client.py) — `AVAccessClient`: Telnet protocol, response parsers, device info (model → port count via `ports_from_model`). Key device quirks it handles:
  - one connection per command; the matrix greets with `Welcome to the <model> matrix!` and closes after answering. The client waits for the greeting before sending (`GREETING_TIMEOUT`), and a greeting-only answer means "discarded" (retried, `DISCARDED_COMMAND_RETRIES`) or "unsupported command".
  - every command goes through a per-host/port `_CommandGate` that sends one command at a time without any pause. A load test with firmware 3.3 (thousands of SET/GET commands back to back, even 4 connections in parallel) showed the matrix needs no pause, so do not reintroduce one without new evidence. `CommandPriority` lets user commands jump ahead of queued polling commands, and a polling command that hangs for `POLL_YIELD_TIMEOUT` is ended and repeated once a user command waits. User commands are sent again after a failed connection (`CONNECTION_RETRIES`), but not after a timeout. The gate is shared module-wide so config flow validation and reloads also respect it.
- [coordinator.py](custom_components/av_access/coordinator.py) — `AVAccessCoordinator` (`DataUpdateCoordinator`). Every poll reads the routing (1 command, `scan_interval`); the settings of all ports (EDID/HDCP/mute/CEC, 20 commands) only every `SETTINGS_POLL_INTERVAL` (60 s) or right after a failed settings command (`_settings_stale`). Only the first refresh (`client.async_get_status`) detects HDCP/CEC support (unsupported only if no port answers); later polls query every port of a supported setting and keep the previous value when a read returns nothing, and an output missing from a routing answer keeps its input. Set-commands are sent even if the value is already shown, since it may be stale. Set-commands go through `_async_set_value`: the requested value is published before the command is sent (optimistic), replaced by the matrix confirmation, and reverted if the command fails or is cancelled; the latest command per port wins, and commands for one port are sent strictly in order (`_port_locks`). A failed command requests a poll and is remembered in `_failed_commands`, so a value the matrix applied anyway is not reported as an external change. Polls keep the last state until `MAX_FAILED_POLLS` failed in a row; a failed settings read never fails the poll. `_PendingState` keeps the value for `COMMAND_CONFIRM_TIMEOUT` so an in-flight poll doesn't overwrite it. Entities pass `self._context` so every entity a command changes (e.g. the input number sensor) carries the service call context into the logbook.
- [entity.py](custom_components/av_access/entity.py) — `AVAccessEntity` base. Detects changes that came from a poll (not from HA) and fires `EVENT_EXTERNAL_CHANGE` so [logbook.py](custom_components/av_access/logbook.py) shows "changed at the matrix". Also handles naming after user-defined port labels.
- Platforms: [select.py](custom_components/av_access/select.py) (output routing, EDID), [switch.py](custom_components/av_access/switch.py) (HDCP, audio mute, CEC auto), [number.py](custom_components/av_access/number.py) (CEC delay), [button.py](custom_components/av_access/button.py) (CEC power on/off), [sensor.py](custom_components/av_access/sensor.py) (port names, routed input number). HDCP/CEC entities are only created when the matrix supports those commands.
- [config_flow.py](custom_components/av_access/config_flow.py) — user step, reconfigure (same model may change host, unique ID from `build_unique_id`), options flow for port and EDID labels (`OptionsFlowWithReload`). Label helpers are in [labels.py](custom_components/av_access/labels.py).
- [edid.py](custom_components/av_access/edid.py) — reads the EDID list from the web interface of the matrix (`GET http://<host>/`, the `hdmiList` array in the page script; the Telnet API has no command for it). The config flow stores it in `entry.data["edid_options"]` (user step and reconfigure) and falls back to `DEFAULT_EDID_OPTIONS`; `async_start_edid_list_refresh` reads it again in the background on every start and after an outage, retries until it succeeds (`EDID_LIST_RETRY_INTERVAL`) and reloads the entry once the list differs. Only while the source is not `device` a failure raises a repair issue ([issues.py](custom_components/av_access/issues.py)). When the list changes, `remap_edid_labels` moves the `edid_labels` to the value with the same description and reports the rest as a repair issue, which saving the options dismisses. The select options are the descriptions of the matrix, or the names from the `edid_labels` options, so they have no state translations.
- [const.py](custom_components/av_access/const.py) — timing constants, translation keys, fallback EDID list.
- [diagnostics.py](custom_components/av_access/diagnostics.py) — redacts addresses.

## Conventions

- Entity names come from translation keys, select options do not (inputs are `HDMI n` or the label, matching the name sensor; EDIDs are the matrix description or the label). The selects expose `input_options`/`edid_options` (number → option, unrecorded) so automations can select by number. Keep [translations/en.json](custom_components/av_access/translations/en.json) and [translations/de.json](custom_components/av_access/translations/de.json) in sync. Ports with a custom label use a second key with the `_named` suffix.
- When adding a matrix command, also implement it in [dev/emulator/emulator.py](dev/emulator/emulator.py) and document it in the emulator README.
- Comments explain *why* (device behaviour) in full sentences — follow that style.
- Add user-facing changes to the `[Unreleased]` section of [CHANGELOG.md](CHANGELOG.md) (Keep a Changelog). Keep every entry a short one-liner that says what changed for the user, without the reason or the mechanism (e.g. "Send a command even if Home Assistant already shows the requested value"); the why belongs in commit messages and code comments. Releases: bump `version` in [manifest.json](custom_components/av_access/manifest.json), add a `## [x.y.z]` changelog section, tag `x.y.z` (no `v` prefix) — the release workflow checks that tag and manifest match.
- Work happens on `develop`; `main` is the release branch.
