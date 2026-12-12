# gladys-aquarea-mqtt-bridge

*Français : [README.fr.md](README.fr.md)*

Read and control a **Panasonic Aquarea** heat pump from **Gladys Assistant**, through MQTT.

The bridge polls the Aquarea Smart Cloud, publishes the heat pump state on MQTT topics that Gladys' native MQTT integration can use, and sends back the commands issued from Gladys.

> **Unofficial project.** Not affiliated with or endorsed by Panasonic or Gladys. It relies on Panasonic's cloud and on an unofficial client library, so it may stop working without notice. Use it at your own risk: it sends real commands to a real heat pump.

## What you get

![Gladys dashboard showing the heat pump widgets](docs/images/gladys-dashboard.png)

*A Gladys dashboard built from the bridge's topics (labels are in French here: you name the features yourself).*

- Read: outdoor temperature, water pressure, heating and hot-water-tank temperatures and setpoints, on/off states, mode, eco/comfort presets, quiet mode, turbo, holiday, forced modes, defrost, errors, and energy (day / month / 12 months, with cost).
- Control (from Gladys): heating on/off, tank on/off, heating setpoint, tank setpoint, Eco preset, Comfort preset.
- Safety: control is **off by default** (commands are only logged), setpoints are bounded, a setpoint is refused when the matching unit is off, retained MQTT messages are ignored, and a command is never replayed.

## Limitations

- **Cloud only.** Everything goes through Panasonic's cloud: it needs an internet connection and your Panasonic account. A fully local mode (for example through a HeishaMon-type gateway) is being considered, but compatibility with every adapter is not confirmed and nothing is promised.
- Developed and tested on a WH-WXG09ME8 with a CZ-TAW1B adapter, one heating zone and one tank. Other models may differ.
- Panasonic does not report compressor frequency, flow or inlet/outlet temperatures through the cloud.

## Requirements

- Docker (with Docker Compose) on a machine that runs 24/7.
- An MQTT broker reachable by both Gladys and the bridge.
- Gladys Assistant with the MQTT integration enabled.
- A Panasonic Comfort Cloud / Aquarea Smart Cloud account with your heat pump registered.

## Quick start

1. Clone this repository and go into the folder.
2. Copy `.env.example` to `.env` and fill in at least `AQUAREA_USERNAME`, `AQUAREA_PASSWORD` and `MQTT_HOST`. Never commit `.env`.
3. Copy `docker-compose.example.yml` to `docker-compose.yml` and adapt it if needed.
4. Start it: `docker compose up -d --build`.
5. Panasonic asks for a **confirmation code** (SMS or authenticator app) at the first login. Watch the logs (`docker logs -f aquarea-mqtt-bridge`), then give the code:

   ```
   docker exec aquarea-mqtt-bridge sh -c 'echo 123456 > /data/mfa_code'
   ```

   The refresh token is then kept in the `/data` volume: the code is not asked again.
6. Check that the topics appear (for example with MQTT Explorer): `aquarea/<device id>/...`.

## Configuration

All settings are environment variables (see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `AQUAREA_USERNAME`, `AQUAREA_PASSWORD` | – | Panasonic account (required) |
| `MQTT_HOST`, `MQTT_PORT` | `mosquitto`, `1883` | Broker |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | – | Broker credentials, if any |
| `MQTT_TOPIC_PREFIX` | `aquarea` | Root of the published topics |
| `POLL_INTERVAL_SECONDS` | `60` | Reading period |
| `AQUAREA_LANGUAGE` | `en` | Language of texts shown in dashboards (`en` or `fr`) |
| `AQUAREA_COST_DIVISOR` | `1` | Number the published costs are divided by. The costs are in the unit of the tariff typed in the Panasonic app: with a tariff in cents, use `100` to get francs / euros (4 decimals kept). The tariff topics are not converted |
| `AQUAREA_HOURLY_ENERGY` | `true` | Publishes the consumption and cost of the last completed hour (`energy_hour/…`). `false` to disable. The last hour published is kept in `AQUAREA_HOUR_STATE_FILE` (`/data/last_hour`) so that a restart never publishes it twice |
| `AQUAREA_CONTROL_ENABLED` | `false` | `true` to really send commands |
| `AQUAREA_CONTROL_ALLOWED` | all six | Comma-separated list of commands you allow |
| `AQUAREA_HEAT_SETPOINT_MIN`, `_MAX` | unset | Heating setpoint range. **Required** to control the heating setpoint |
| `GLADYS_COMMAND_DEVICE_ID` | – | External id of the Gladys device (empty = discovery mode) |
| `GLADYS_COMMAND_FEATURES` | – | `command=feature_external_id,...` (see below) |
| `HEATING_ZONE_ID` | `1` | Heating zone to control |
| `AQUAREA_IP_FAMILY` | `prefer6` | `prefer6`, `auto`, `4` or `6` |
| `AQUAREA_TOKEN_FILE`, `AQUAREA_MFA_CODE_FILE` | `/data/...` | Token and code files |
| `TZ` | UTC | Time zone (day and month of the consumption) |
| `LOG_LEVEL`, `AQUAREA_LIB_LOG_LEVEL` | `INFO`, – | Logging |

Other tuning variables (command grouping, confirmation retries, login pauses) are documented at the top of `aquarea_mqtt_bridge.py`.

## Set it up in Gladys

1. In Gladys, create a device with the MQTT integration (a *virtual* device).
2. For every value you want, add a feature and set its **custom MQTT topic** to the matching topic below. Names, categories and units are your choice. For a read-only value, answer "yes" to "Is it a sensor?".
3. For a **command**, add a writable feature ("Is it a sensor?": no). Gladys then sends its orders on `gladys/device/<device id>/feature/<feature id>/state`.
4. Start the bridge without `GLADYS_COMMAND_DEVICE_ID` / `GLADYS_COMMAND_FEATURES`: it logs `[DISCOVERY]` lines showing the real ids when you act on a Gladys control. Then fill:

   ```
   GLADYS_COMMAND_DEVICE_ID=mqtt:my-device-xxxx
   GLADYS_COMMAND_FEATURES=heating_on=mqtt:heating-on-abcd,tank_on=...,heating_setpoint=...,tank_setpoint=...,preset_eco=...,preset_comfort=...
   ```
5. Test with `AQUAREA_CONTROL_ENABLED=false` first: each order is answered on `aquarea/<id>/last_command` with the result `simulated`. Switch to `true` when satisfied.

Binary values are published as `1` / `0`. Read-only flags also exist as "Yes / No" texts (`*_text`), because Gladys shows a read-only binary at 0 as a red "inactive" badge.

### Topics

All topics are under `aquarea/<device id>/` (retained, except `energy_hour/…`). Unit: °C unless stated.

| Topic | Meaning | Writable from Gladys |
|---|---|---|
| `outdoor_temperature`, `water_pressure_bar` | Outdoor temperature, circuit pressure | – |
| `heating_temperature`, `heating_setpoint` | Heating measured temperature and setpoint | setpoint: command `heating_setpoint` |
| `heating_on` | Heating on (1) / off (0) | command `heating_on` |
| `tank_temperature`, `tank_setpoint`, `tank_setpoint_min`, `tank_setpoint_max` | Tank temperature, setpoint and its bounds | setpoint: command `tank_setpoint` |
| `tank_on`, `tank_state` | Tank on / off | command `tank_on` |
| `preset_eco`, `preset_comfort`, `special_mode` | Presets (exclusive) | commands `preset_eco`, `preset_comfort` |
| `unit_on`, `mode`, `current_action`, `pump_duty`, `direction` | General state | – |
| `quiet_mode`, `powerful_minutes` | Quiet mode level, turbo duration | – |
| `holiday_mode`, `tank_forced`, `heater_forced`, `defrost` (+ `*_text`) | Special states | – |
| `error_active` (+ `error_active_text`), `error_code`, `error_message`, `error_since`, `error_summary` | Error, in one line in `error_summary` | – |
| `energy_day/…`, `energy_month/…`, `energy_12_months/…`, `energy_previous_month/…` | `heat`, `cool`, `tank`, `total` (kWh) and `total_cost` (unit of your Panasonic tariff, cents if you typed cents; see `AQUAREA_COST_DIVISOR`) | – |
| `energy_monthly`, `energy_tariff/…` | Monthly detail (JSON), tariff entered in the Panasonic app | – |
| `energy_hour/…` | Last **completed** hour: `heat`, `cool`, `tank`, `total` (kWh) and `heat_cost`, `cool_cost`, `tank_cost`, `total_cost` (divided by `AQUAREA_COST_DIVISOR`), `period` (text, e.g. `2026-12-12 03:00-04:00`). Published about 5 minutes after each full hour, **not retained** (a retained value would be recorded again by Gladys after a restart). In Gladys the value of the hour 03:00-04:00 is stored at about 04:05: a chart grouped by hour with the **sum** function shows it in the 04:00 bar | – |
| `last_command` | Result of the last command (JSON) | – |
| `configuration`, `weekly_timer`, `raw`, `state` | Diagnostics (JSON) | – |
| `bridge/status`, `bridge/state` | Bridge connection state | – |

Command results: `ok`, `ok_not_confirmed`, `already_in_state`, `refused`, `simulated`, `error`.

### Upgrading from 1.x

Version 2.0.0 renames the topics and commands to English. Old → new examples: `chauffage_marche_arret` → `heating_on`, `chauffage_consigne` → `heating_setpoint`, `ballon_marche_arret` → `tank_on`, `ballon_ecs_consigne` → `tank_setpoint`, `mode_eco` → `preset_eco`, `mode_confort` → `preset_comfort`, `derniere_commande` → `last_command`, `en_erreur` → `error_active`. See [CHANGELOG.md](CHANGELOG.md). After upgrading, update the custom topics of your Gladys features and the keys of `GLADYS_COMMAND_FEATURES`.

## Troubleshooting

- **Confirmation code asked.** Normal at the first login. See step 5 of the quick start.
- **HTTP 403 at login.** Panasonic may refuse your public IPv4 address. Keep `AQUAREA_IP_FAMILY=prefer6` and make sure the container sees the machine's IPv6 (`network_mode: host`).
- **Password refused.** The bridge waits at least one hour before retrying, because each password attempt can count towards a temporary lock. Check your credentials.
- **A control in Gladys jumps back.** Normal for about 20 seconds: Panasonic's cloud needs that long to reflect a command. A setpoint is also refused when the matching unit is off; check `last_command`.
- **More detail.** Set `AQUAREA_LIB_LOG_LEVEL=DEBUG` (no password or token is logged).

## Security

- Keep your Panasonic password in `.env`, never in a committed file. The refresh token is stored with owner-only permissions in the `/data` volume.
- Anonymous MQTT lets any device of your network publish commands. Enable broker authentication (`MQTT_USERNAME` / `MQTT_PASSWORD`) once control is on.

## Development

```
pip install -r requirements.txt pytest
python -m pytest tests
```

## License

[MIT](LICENSE). Built on [aioaquarea-ng](https://pypi.org/project/aioaquarea-ng/), an unofficial Python client for Panasonic Aquarea Smart Cloud.
