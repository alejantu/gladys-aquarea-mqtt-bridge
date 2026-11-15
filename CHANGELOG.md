# Changelog

## 2.0.0 – 2026-11-15

**Breaking:** code, logs, command names and MQTT topic names are now in English (see the README, "Upgrading from 1.x"). Command names in `GLADYS_COMMAND_FEATURES` changed (`heating_on`, `tank_on`, `heating_setpoint`, `tank_setpoint`, `preset_eco`, `preset_comfort`). Result values of `last_command` are English too.

- New `AQUAREA_LANGUAGE` option (`en` default, `fr`) for the few texts shown in dashboards.
- Fix: the error time and the one-line error summary are now also published during normal polling, not only after a command.

## 1.2.2

- A setpoint requested while the matching unit is off is refused (nothing is sent) and the real state is published again so that the Gladys control returns to the real value.

## 1.2.1

- "Yes / No" text versions (`*_text`) of read-only flags, and a one-line error summary, for display in Gladys.

## 1.2.0

- New commands: Eco and Comfort presets (exclusive).
- The heating setpoint can be controlled once its bounds are configured.
- Booleans are published as `1` / `0`.
- Gladys ids accepted with or without the `mqtt:` prefix.
- Error time published, and error topics cleared when the error disappears.

## 1.1.x

- Migration to `aioaquarea-ng` (Panasonic now requires a confirmation code at login); refresh token kept in a volume.
- The bridge no longer exits when the login fails: growing pause, state published on `bridge/status`.
- `AQUAREA_IP_FAMILY` (`prefer6` by default): IPv6 first, because Panasonic's login server may refuse some IPv4 addresses with HTTP 403.
- Read-only values (data freshness, presets, defrost, powerful mode, holiday, forced modes, direction), configuration and weekly timer, and energy for day / month / 12 months / previous month with cost.
- Raw Panasonic answer published for discovery; optional detailed library logging.
- A new refresh token is saved even if the login fails right after obtaining it; password refusal now waits at least one hour.

## 1.0.x

- First version with control: heating and tank on/off, setpoints; real states read from the raw JSON; simulation mode by default.
