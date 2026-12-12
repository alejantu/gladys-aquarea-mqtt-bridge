"""
Aquarea Smart Cloud <-> MQTT bridge, for Gladys Assistant.

READING: periodically polls the Aquarea Smart Cloud API (aioaquarea library)
and publishes the values on an MQTT broker (topics usable by Gladys' native
MQTT integration).

CONTROL (disabled by default): listens to the commands published by Gladys
(topics `gladys/device/<device>/feature/<feature>/state`), validates them,
runs them on the Panasonic cloud, reads the state back to confirm, then
publishes the outcome on `<prefix>/<id>/last_command`.

Safety: as long as AQUAREA_CONTROL_ENABLED is not "true", NO command is sent
to the heat pump; commands are only logged (simulation mode).
"""

__version__ = "2.2.0"
# History:
#   1.0.0  Control (heating / tank on-off, setpoints), real states read from the raw JSON,
#          simulation mode by default. Topics of the earlier read-only version unchanged.
#   1.0.1  Removed `unit_on_off` (field absent from the Panasonic JSON). The raw heating
#          bounds are no longer published (25-75 observed for a setpoint of 21: unreliable).
#   1.1.0  Migration to `aioaquarea-ng` (Panasonic now requires a confirmation code at login
#          and rejects the old library). The refresh token is kept in a volume
#          (`AQUAREA_TOKEN_FILE`): the code is only needed at the first login or when Panasonic
#          cancels the token. The bridge no longer exits when the login fails (no Docker restart
#          loop): 5 to 30 minute pause between attempts, state published on `<prefix>/bridge/status`.
#          The code is entered through a file (`AQUAREA_MFA_CODE_FILE`).
#   1.1.1  `AQUAREA_IP_FAMILY` option: IP family used to reach Panasonic (Panasonic answered
#          HTTP 403 for the installation's public IPv4 address but not for its IPv6).
#   1.1.2  New READ-ONLY values (data freshness, connection state, eco/comfort preset, defrost,
#          powerful mode, holiday, tank/heater forcing, direction, cooling available);
#          `configuration` and `weekly_timer` topics; energy for day / month / 12 months /
#          previous month with cost; raw Panasonic answer published on `<prefix>/<id>/raw`.
#   1.1.3  `AQUAREA_IP_FAMILY=prefer6` (default): IPv6 first for each Panasonic server, IPv4
#          only if the server has no IPv6 (the login server refuses our IPv4, the data server
#          has no IPv6).
#   1.1.4  `AQUAREA_LIB_LOG_LEVEL`: detailed library logging to diagnose a Panasonic refusal.
#   1.1.5  A new refresh token is saved even if the login fails right after obtaining it.
#          Password login refused: more careful message and a pause of at least one hour.
#   1.2.0  New commands `preset_eco` and `preset_comfort` (exclusive presets). The heating
#          setpoint can be controlled as soon as its bounds are configured
#          (`AQUAREA_HEAT_SETPOINT_MIN` / `_MAX`). Booleans are published as 1/0. Gladys ids
#          accepted with or without the "mqtt:" prefix. Error time and clearing of error topics.
#   1.2.1  "Yes / No" text states (`*_text`) and a one-line `error_summary` for display.
#   1.2.2  A setpoint requested while the matching unit is off is REFUSED (nothing is sent)
#          and the real state is published again so the Gladys control returns to the real value.
#   2.0.0  BREAKING: code, logs and MQTT topic names translated to English (see the README
#          for the old -> new topic table). Command names in GLADYS_COMMAND_FEATURES changed.
#          New option AQUAREA_LANGUAGE (en | fr) for the few texts shown in dashboards.
#   2.1.0  New option AQUAREA_COST_DIVISOR (default 1 = unchanged): divides the costs published
#          by the bridge, e.g. 100 to turn the cents of the Panasonic app into francs/euros.
#   2.2.0  Consumption and cost of the last completed hour (heating and tank separately) on
#          `<prefix>/<id>/energy_hour/*`, published a few minutes after each full hour and NOT
#          retained (a retained value replayed by the broker would be recorded again by Gladys).
#          For hourly / daily / monthly bar charts that sum these values. Option
#          AQUAREA_HOURLY_ENERGY (default true). Existing topics unchanged.

import asyncio
import datetime as dt
import json
import logging
import math
import os
import signal
import socket
import stat
import tempfile
import time
from dataclasses import asdict, dataclass, field, is_dataclass
from enum import Enum
from typing import Optional

import aiohttp
import paho.mqtt.client as mqtt
from aioaquarea import AquareaEnvironment, Client
from aioaquarea.data import (
    DeviceModeStatus,
    ExtendedOperationMode,
    ForceDHW,
    ForceHeater,
    HolidayTimer,
    PowerfulTime,
    SpecialStatus,
    UpdateOperationMode,
)
from aioaquarea.errors import (
    AgreementNotAcceptedError,
    AppVersionRejectedError,
    AuthenticationError,
    AuthenticationErrorCodes,
    MfaRequiredError,
    RequestFailedError,
)
from aioaquarea.statistics import DateType
from aiohttp.abc import AbstractResolver

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("aquarea-mqtt-bridge")


def configure_library_logging(level: Optional[str] = None) -> Optional[int]:
    """Enable detailed logging of the `aioaquarea` library (AQUAREA_LIB_LOG_LEVEL).

    Returns the applied level, or None if nothing is requested or the value is unknown.
    The library never logs the password or the token (only paths and HTTP codes).
    """
    value = (level if level is not None else os.environ.get("AQUAREA_LIB_LOG_LEVEL", "")).strip().upper()
    if not value:
        return None
    numeric = logging.getLevelName(value)
    if not isinstance(numeric, int):
        return None
    logging.getLogger("aioaquarea").setLevel(numeric)
    return numeric


configure_library_logging()

ALL_COMMANDS = (
    "heating_on", "tank_on", "heating_setpoint", "tank_setpoint", "preset_eco", "preset_comfort",
)

# Texts shown as-is by Gladys dashboards. Everything else (logs, diagnostics) is English.
TEXTS = {
    "en": {"yes": "Yes", "no": "No", "no_error": "No error", "since": "since"},
    "fr": {"yes": "Oui", "no": "Non", "no_error": "Aucune erreur", "since": "depuis"},
}


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _positive_float(value: str | None, name: str, default: float) -> float:
    """Strictly positive number read from an environment variable (empty = default)."""
    if value is None or not value.strip():
        return default
    try:
        number = float(value.replace(",", "."))
    except ValueError:
        raise ValueError(f"{name}: invalid number {value!r}") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name}: must be a number greater than 0 (got {value!r})")
    return number


def cost_decimals(divisor: float) -> int:
    """Decimals kept for a cost: 2, plus the digits gained by the division (100 -> 4),
    so that the cents' decimals of the Panasonic app are not lost when costs are in francs."""
    return 2 + max(0, math.ceil(math.log10(divisor)))


def _opt_int(value: str | None) -> Optional[int]:
    if value is None or not value.strip():
        return None
    return int(value.strip())


def parse_feature_map(text: str) -> dict[str, str]:
    """'heating_on=abc,tank_on=def' -> {'abc': 'heating_on', ...}
    (key = external_id of the Gladys feature, value = command name)."""
    mapping: dict[str, str] = {}
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, ext_id = item.partition("=")
        name, ext_id = name.strip(), ext_id.strip()
        if name not in ALL_COMMANDS:
            raise ValueError(f"Unknown command in GLADYS_COMMAND_FEATURES: {name!r}")
        if not ext_id:
            raise ValueError(f"Missing external_id for {name!r}")
        mapping[ext_id] = name
    return mapping


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
@dataclass
class Config:
    username: str = ""
    password: str = ""
    mqtt_host: str = "mosquitto"
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    prefix: str = "aquarea"
    poll_interval: int = 60
    language: str = "en"  # language of the texts shown in dashboards: en | fr
    cost_divisor: float = 1.0  # costs are divided by this number (100: cents -> francs / euros)
    # --- control ---
    control_enabled: bool = False
    control_allowed: tuple = ALL_COMMANDS
    command_device_id: str = ""  # external_id of the Gladys device (empty = discovery mode)
    command_features: dict = field(default_factory=dict)  # feature external_id -> command
    heating_zone_id: int = 1
    heat_setpoint_min: Optional[int] = None  # heating setpoint bounds (unset = command refused)
    heat_setpoint_max: Optional[int] = None
    coalesce_seconds: float = 1.5
    confirm_retries: int = 6
    confirm_interval: float = 8.0
    # --- Panasonic connection ---
    token_file: str = "/data/refresh_token"
    mfa_code_file: str = "/data/mfa_code"
    login_backoff_min: float = 300.0  # 5 min after a first refusal, then doubled
    login_backoff_max: float = 1800.0  # cap: 30 min
    mfa_wait_seconds: float = 600.0  # how long to wait for the confirmation code
    mfa_retry_delay: float = 1800.0  # before asking for a new code (new SMS)
    ip_family: str = "prefer6"  # prefer6 | auto | 4 | 6: IP family used to reach Panasonic
    token_retry_delay: float = 30.0  # "token not recognised yet": quick retry
    token_retry_max: int = 3  # then the normal pause
    extras_every_seconds: float = 3600.0  # energy, configuration, weekly timer
    hourly_energy: bool = True  # publish the last completed hour on <prefix>/<id>/energy_hour/*
    hour_state_file: str = "/data/last_hour"  # last hour published (survives a restart: no duplicate)

    @property
    def energy_every_n_polls(self) -> int:
        return max(1, 3600 // self.poll_interval)

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        allowed = tuple(
            x.strip() for x in e("AQUAREA_CONTROL_ALLOWED", ",".join(ALL_COMMANDS)).split(",") if x.strip()
        )
        for x in allowed:
            if x not in ALL_COMMANDS:
                raise ValueError(f"AQUAREA_CONTROL_ALLOWED: unknown command {x!r}")
        language = e("AQUAREA_LANGUAGE", "en").strip().lower()
        if language not in TEXTS:
            raise ValueError(f"AQUAREA_LANGUAGE: unsupported value {language!r} (expected: en or fr)")
        return cls(
            username=os.environ["AQUAREA_USERNAME"],
            password=os.environ["AQUAREA_PASSWORD"],
            mqtt_host=e("MQTT_HOST", "mosquitto"),
            mqtt_port=int(e("MQTT_PORT", "1883")),
            mqtt_username=e("MQTT_USERNAME") or None,
            mqtt_password=e("MQTT_PASSWORD") or None,
            prefix=e("MQTT_TOPIC_PREFIX", "aquarea"),
            poll_interval=int(e("POLL_INTERVAL_SECONDS", "60")),
            language=language,
            cost_divisor=_positive_float(e("AQUAREA_COST_DIVISOR"), "AQUAREA_COST_DIVISOR", 1.0),
            control_enabled=_bool(e("AQUAREA_CONTROL_ENABLED"), False),
            control_allowed=allowed,
            command_device_id=e("GLADYS_COMMAND_DEVICE_ID", "").strip(),
            command_features=parse_feature_map(e("GLADYS_COMMAND_FEATURES", "")),
            heat_setpoint_min=_opt_int(e("AQUAREA_HEAT_SETPOINT_MIN")),
            heat_setpoint_max=_opt_int(e("AQUAREA_HEAT_SETPOINT_MAX")),
            heating_zone_id=int(e("HEATING_ZONE_ID", "1")),
            coalesce_seconds=float(e("COMMAND_COALESCE_SECONDS", "1.5")),
            confirm_retries=int(e("CONFIRM_RETRIES", "6")),
            confirm_interval=float(e("CONFIRM_INTERVAL_SECONDS", "8")),
            token_file=e("AQUAREA_TOKEN_FILE", "/data/refresh_token"),
            mfa_code_file=e("AQUAREA_MFA_CODE_FILE", "/data/mfa_code"),
            login_backoff_min=float(e("AQUAREA_LOGIN_BACKOFF_MIN_SECONDS", "300")),
            login_backoff_max=float(e("AQUAREA_LOGIN_BACKOFF_MAX_SECONDS", "1800")),
            mfa_wait_seconds=float(e("AQUAREA_MFA_WAIT_SECONDS", "600")),
            mfa_retry_delay=float(e("AQUAREA_MFA_RETRY_DELAY_SECONDS", "1800")),
            ip_family=e("AQUAREA_IP_FAMILY", "prefer6").strip().lower(),
            token_retry_delay=float(e("AQUAREA_TOKEN_RETRY_SECONDS", "30")),
            extras_every_seconds=float(e("AQUAREA_EXTRAS_EVERY_SECONDS", "3600")),
            hourly_energy=_bool(e("AQUAREA_HOURLY_ENERGY"), True),
            hour_state_file=e("AQUAREA_HOUR_STATE_FILE", "/data/last_hour"),
        )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def enum_or_value(v):
    """Convert a value coming from aioaquarea (enums in particular) into
    something serialisable and readable on MQTT."""
    if v is None:
        return None
    if isinstance(v, Enum):
        return v.name
    return v


def onoff(value) -> int | None:
    """Raw Panasonic value (operationStatus) -> 1 / 0 / None."""
    if value in (0, 1):
        return int(value)
    return None


# --------------------------------------------------------------------------
# Panasonic connection: token, pause after a refusal, confirmation code
# --------------------------------------------------------------------------
def load_token(path: str) -> str | None:
    """Saved refresh token, or None (missing, empty or unreadable)."""
    try:
        with open(path, encoding="utf-8") as f:
            token = f.read().strip()
    except OSError:
        return None
    return token or None


def save_token(path: str, token: str) -> None:
    """Save the token (a secret) atomically, readable by its owner only.
    Never logs its value."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".token-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_mfa_code(path: str) -> str | None:
    """Read then delete the file holding the confirmation code.
    Returns None if it is missing or empty. The code is never logged."""
    try:
        with open(path, encoding="utf-8") as f:
            code = f.read().strip().replace(" ", "")
    except OSError:
        return None
    try:
        os.unlink(path)
    except OSError:
        pass
    return code or None


class Backoff:
    """Growing pause between two login attempts: initial, x2, ... up to a cap."""

    def __init__(self, initial: float, maximum: float):
        self.initial = initial
        self.maximum = max(initial, maximum)
        self.failures = 0

    def failure(self) -> float:
        delay = min(self.initial * (2 ** self.failures), self.maximum)
        self.failures += 1
        return delay

    def reset(self) -> None:
        self.failures = 0


PASSWORD_REFUSED_PAUSE = 3600.0  # minimum pause after a refused password login


def classify_auth_error(err: Exception) -> tuple[str, str, bool]:
    """(published state, explanation, long pause?) for a login error.
    "Long pause" = retrying quickly is pointless (a human action is needed)."""
    if isinstance(err, AppVersionRejectedError):
        return (
            "app_version_rejected",
            "Panasonic rejects the application version announced by the library: "
            "update aioaquarea-ng (rebuild the bridge image).",
            True,
        )
    if isinstance(err, AgreementNotAcceptedError):
        return (
            "terms_to_accept",
            "Panasonic changed its terms: open the Panasonic Comfort Cloud app and accept them.",
            True,
        )
    code = getattr(err, "error_code", None)
    if code in (
        AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD,
        AuthenticationErrorCodes.INVALID_CREDENTIALS,
    ):
        return (
            "credentials_refused",
            "Panasonic refused the password login: wrong credentials, or a temporary lock after "
            "too many attempts (check AQUAREA_USERNAME / AQUAREA_PASSWORD, do not retry repeatedly).",
            True,
        )
    hint = ""
    if " 403" in str(err):
        hint = (
            " (403: Panasonic may be blocking the public IP address in use; "
            "try AQUAREA_IP_FAMILY=prefer6 to go through IPv6 when available)"
        )
    return ("connection_refused", f"Connection to Panasonic refused: {err}{hint}", False)


def connector_family(value: str) -> int:
    """'prefer6' | 'auto' | '4' | '6' -> socket family for aiohttp (0 = automatic)."""
    families = {
        "prefer6": socket.AF_UNSPEC,
        "auto": socket.AF_UNSPEC,
        "4": socket.AF_INET,
        "6": socket.AF_INET6,
    }
    try:
        return families[(value or "prefer6").strip().lower()]
    except KeyError:
        raise ValueError(
            f"Invalid AQUAREA_IP_FAMILY: {value!r} (expected: prefer6, auto, 4 or 6)"
        ) from None


class Ipv6FirstResolver(AbstractResolver):
    """DNS resolver that puts IPv6 addresses before IPv4 ones (stable sort).

    With `happy_eyeballs_delay=None`, aiohttp tries the addresses in the order received: IPv6
    is used when the server has one, IPv4 only otherwise (or if IPv6 is unreachable).
    """

    def __init__(self, inner: Optional[AbstractResolver] = None) -> None:
        self._inner = inner or aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        hosts = await self._inner.resolve(host, port, socket.AF_UNSPEC)
        return sorted(hosts, key=lambda h: 0 if h["family"] == socket.AF_INET6 else 1)

    async def close(self) -> None:
        await self._inner.close()


def build_connector(value: str) -> aiohttp.TCPConnector:
    """aiohttp connector according to AQUAREA_IP_FAMILY (see `connector_family`)."""
    family = connector_family(value)
    if (value or "prefer6").strip().lower() == "prefer6":
        return aiohttp.TCPConnector(
            family=family, resolver=Ipv6FirstResolver(), happy_eyeballs_delay=None
        )
    return aiohttp.TCPConnector(family=family)


def build_mqtt_client(cfg: Config) -> mqtt.Client:
    client = mqtt.Client(client_id="aquarea-mqtt-bridge")
    if cfg.mqtt_username:
        client.username_pw_set(cfg.mqtt_username, cfg.mqtt_password)
    return client


async def fetch_raw_status(client: Client, device_id: str) -> dict:
    """Raw answer of the Panasonic API (`status` field). Used for the values that the
    library's DeviceStatus dataclass does not map, or maps badly (water pressure, real
    on/off states, setpoint bounds)."""
    payload = {
        "apiName": f"/remote/v1/api/devices?gwid={device_id}&deviceDirect=1",
        "requestMethod": "GET",
    }
    response = await client._api_client.request(  # noqa: SLF001 (deliberate access)
        "POST",
        url="remote/v1/app/common/transfer",
        json=payload,
        throw_on_error=True,
    )
    raw = await response.json()
    return raw.get("status", {}) or {}


async def post_zone_heat_setpoint(client: Client, long_id: str, zone_id: int, value: int) -> None:
    """Heating setpoint of a zone (same request as aioaquarea, but with error checking)."""
    body = {
        "apiName": "/remote/v1/api/devices",
        "requestMethod": "POST",
        "bodyParam": {"gwid": long_id, "zoneStatus": [{"zoneId": zone_id, "heatSet": value}]},
    }
    await client._api_client.request(  # noqa: SLF001
        "POST", url="remote/v1/app/common/transfer", json=body, throw_on_error=True
    )


def extract_state(raw: dict, zone_id: int) -> dict:
    """"Real" states read directly from the raw JSON."""
    zone = next(
        (z for z in raw.get("zoneStatus", []) or [] if isinstance(z, dict) and z.get("zoneId") == zone_id),
        {},
    )
    tank = raw.get("tankStatus") or {}
    special = raw.get("specialStatus")
    return {
        "preset_eco": None if special is None else int(special == 1),
        "preset_comfort": None if special is None else int(special == 2),
        "heating_on": onoff(zone.get("operationStatus")),
        "heating_temperature": zone.get("temperatureNow"),
        "heating_setpoint": zone.get("heatSet"),
        "heating_setpoint_min": zone.get("heatMin"),
        "heating_setpoint_max": zone.get("heatMax"),
        "tank_on": onoff(tank.get("operationStatus")) if tank else None,
        "tank_setpoint_min": tank.get("heatMin") if tank else None,
        "tank_setpoint_max": tank.get("heatMax") if tank else None,
        "_tank_setpoint_raw": tank.get("heatSet") if tank else None,
    }


# Binary values that also get a "Yes / No" text version (Gladys shows a red "inactive"
# badge for a read-only binary at 0, which would wrongly suggest a fault).
TEXT_FLAGS = (
    ("error_active", "error_active_text"),
    ("holiday_mode", "holiday_mode_text"),
    ("tank_forced", "tank_forced_text"),
    ("heater_forced", "heater_forced_text"),
    ("defrost", "defrost_text"),
)


def build_payload(device, raw: dict, zone_id: int, language: str = "en") -> dict:
    """Values published for Gladys."""
    texts = TEXTS[language]
    payload = {
        "name": device.device_name,
        "model": device.model,
        "firmware": device.firmware_version,
        "unit_on": enum_or_value(device.operation_status),
        "mode": enum_or_value(device.mode),
        "current_action": enum_or_value(device.current_action),
        "outdoor_temperature": device.temperature_outdoor,
        "water_pressure_bar": raw.get("waterPressure"),
        "pump_duty": enum_or_value(device.pump_duty),
        "quiet_mode": enum_or_value(device.quiet_mode),
        "error_active": device.is_on_error,
    }

    if device.is_on_error and device.current_error:
        payload["error_code"] = device.current_error.error_code
        payload["error_message"] = device.current_error.error_message
    else:
        payload["error_code"] = None
        payload["error_message"] = None

    if device.has_tank and device.tank:
        payload["tank_state"] = enum_or_value(device.tank.operation_status)
        payload["tank_temperature"] = device.tank.temperature
        payload["tank_setpoint"] = device.tank.target_temperature

    state = extract_state(raw, zone_id)
    # Internal fields, not published: the raw tank setpoint is already published as
    # `tank_setpoint`, and the raw heating bounds are unreliable (see 1.0.1).
    for internal in ("_tank_setpoint_raw", "heating_setpoint_min", "heating_setpoint_max"):
        state.pop(internal)
    payload.update(state)
    payload.update(build_extra_payload(device))
    for source, target in TEXT_FLAGS:
        if payload.get(source) is not None:
            payload[target] = texts["yes"] if payload[source] else texts["no"]
    return payload


_MISSING = object()


def _attr(device, name):
    """Value of a library property, or _MISSING if absent or unreadable."""
    try:
        return getattr(device, name, _MISSING)
    except Exception:  # noqa: BLE001  (an unreadable property must never block the reading)
        return _MISSING


def _flag(value) -> int | None:
    return None if value in (None, _MISSING) else int(bool(value))


POWERFUL_MINUTES = {
    PowerfulTime.OFF: 0,
    PowerfulTime.ON_30MIN: 30,
    PowerfulTime.ON_60MIN: 60,
    PowerfulTime.ON_90MIN: 90,
}


def build_extra_payload(device) -> dict:
    """Read-only values provided by the library. An unknown value is None (not published).
    None of them triggers an action on the heat pump."""
    special = _attr(device, "special_status")
    mode_status = _attr(device, "device_mode_status")
    powerful = _attr(device, "powerful_time")
    holiday = _attr(device, "holiday_timer")
    force_dhw = _attr(device, "force_dhw")
    force_heater = _attr(device, "force_heater")
    data_mode = _attr(device, "status_data_mode")
    connection = _attr(device, "connection_status")
    direction = _attr(device, "current_direction")
    return {
        # Freshness: LIVE = live reading; CACHED = last state known by the cloud.
        "data_status": None if data_mode is _MISSING else enum_or_value(data_mode),
        # Raw `connectionStatus` code of the cloud (exact meaning not documented by Panasonic).
        "connection_state": None if connection is _MISSING else connection,
        # Eco / comfort preset (NORMAL = no preset).
        "special_mode": None if special is _MISSING else ("NORMAL" if special is None else enum_or_value(special)),
        "defrost": None if mode_status in (None, _MISSING) else int(mode_status == DeviceModeStatus.DEFROST),
        "powerful_minutes": None if powerful in (None, _MISSING) else POWERFUL_MINUTES.get(powerful),
        "holiday_mode": None if holiday in (None, _MISSING) else int(holiday == HolidayTimer.ON),
        "tank_forced": None if force_dhw in (None, _MISSING) else int(force_dhw == ForceDHW.ON),
        "heater_forced": None if force_heater in (None, _MISSING) else int(force_heater == ForceHeater.ON),
        "direction": None if direction in (None, _MISSING) else enum_or_value(direction),
        "cooling_available": _flag(_attr(device, "cool_mode")),
    }


CONFIG_FLAGS = (
    "bivalent", "bivalent_actual", "external_heater", "electric_anode", "control_box",
    "uncontrollable", "service_type", "multi_od_connection", "model_series_selection",
    "stand_alone", "dhw_flag", "has_tank", "support_special_status",
)


def build_config_payload(device) -> dict:
    """Installation flags and eco/comfort offsets of the zones (rarely modified)."""
    config: dict = {}
    for name in CONFIG_FLAGS:
        value = _attr(device, name)
        if value is not _MISSING and value is not None:
            config[name] = enum_or_value(value) if isinstance(value, Enum) else value
    zones = _attr(device, "zones")
    if zones is not _MISSING and zones:
        listed = []
        for zone in (zones.values() if isinstance(zones, dict) else zones):
            try:
                info = {"zone_id": zone.zone_id, "name": zone.name}
                if zone.supports_special_status:
                    info["eco"] = {"heating": zone.eco.heat, "cooling": zone.eco.cool}
                    info["comfort"] = {"heating": zone.comfort.heat, "cooling": zone.comfort.cool}
                listed.append(info)
            except Exception:  # noqa: BLE001
                log.warning("Unreadable zone in the configuration, ignored", exc_info=True)
        config["zones"] = listed
    return config


def to_plain(obj):
    """Library dataclasses / enums -> JSON structure (without the `raw_data` fields)."""
    if is_dataclass(obj) and not isinstance(obj, type):
        obj = asdict(obj)
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items() if k != "raw_data"}
    if isinstance(obj, (list, tuple)):
        return [to_plain(v) for v in obj]
    if isinstance(obj, Enum):
        return obj.name
    return obj


def error_summary(code, message, since_iso, language: str = "en") -> str:
    """One readable line for display: "No error" or "H99 – message (since 15.11 10:32)"."""
    texts = TEXTS[language]
    if code is None:
        return texts["no_error"]
    text = f"{code} – {message}" if message else str(code)
    if since_iso:
        try:
            text += f" ({texts['since']} " + dt.datetime.fromisoformat(since_iso).strftime("%d.%m %H:%M") + ")"
        except ValueError:
            pass
    return text


CLEARED_WHEN_ABSENT = ("error_code", "error_message", "error_since")


def publish_device_state(mqtt_client, prefix: str, device_id: str, payload: dict) -> None:
    """Publish the state of an Aquarea device on separate MQTT topics."""
    base = f"{prefix}/{device_id}"

    mqtt_client.publish(f"{base}/state", json.dumps(payload, ensure_ascii=False), retain=True)

    for key in CLEARED_WHEN_ABSENT:
        if payload.get(key) is None and key in payload:
            mqtt_client.publish(f"{base}/{key}", "", retain=True)  # clears the old retained value

    for key, value in payload.items():
        if value is not None:
            if isinstance(value, bool):
                text = "1" if value else "0"
            else:
                text = str(value)
            mqtt_client.publish(f"{base}/{key}", text, retain=True)

    log.info("Published state for %s -> %s", device_id, payload)


ENERGY_KINDS = ("heat", "cool", "tank")


def summarize_buckets(buckets, cost_divisor: float = 1.0) -> dict:
    """Sum of the consumption (kWh) and cost of a list of hourly / daily / monthly buckets.
    Future buckets are zero: adding them changes nothing. The cost is divided by `cost_divisor`
    (AQUAREA_COST_DIVISOR) and keeps `cost_decimals` decimals."""
    kwh = {kind: 0.0 for kind in ENERGY_KINDS}
    cost = 0.0
    for b in buckets or []:
        kwh["heat"] += b.heat_consumption or 0
        kwh["cool"] += b.cool_consumption or 0
        kwh["tank"] += b.tank_consumption or 0
        cost += (b.heat_cost or 0) + (b.cool_cost or 0) + (b.tank_cost or 0)
    out = {kind: round(value, 2) for kind, value in kwh.items()}
    out["total"] = round(sum(kwh.values()), 2)
    out["total_cost"] = round(cost / cost_divisor, cost_decimals(cost_divisor))
    return out


def previous_month(now: dt.datetime) -> str:
    return (now.replace(day=1) - dt.timedelta(days=1)).strftime("%Y%m")


def local_tz():
    """Local time zone (TZ variable), so that "day" and "month" follow local time."""
    name = os.environ.get("TZ", "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:  # noqa: BLE001
            log.warning("Time zone %r not found: consumption computed in UTC", name)
    return dt.timezone.utc


async def publish_energy(
    mqtt_client, prefix: str, client: Client, device, device_id: str, now=None, cost_divisor: float = 1.0
) -> None:
    """Consumption (kWh) and costs: day, current month, rolling 12 months, previous month.
    Costs are computed by the cloud with the tariff entered in the Panasonic app (not measured),
    then divided by `cost_divisor`. The tariff topics are published as Panasonic gives them."""
    now = now or dt.datetime.now()
    base = f"{prefix}/{device_id}"
    periods = (
        ("energy_day", DateType.DAY, now.strftime("%Y%m%d")),
        ("energy_month", DateType.MONTH, now.strftime("%Y%m01")),
        ("energy_12_months", DateType.YEAR, now.strftime("%Y%m01")),
    )
    tariff_done = False
    for topic, kind, date in periods:
        try:
            report = await client.get_device_consumption_report(device.long_id, kind, date)
        except (AuthenticationError, AgreementNotAcceptedError):
            raise
        except Exception:  # noqa: BLE001
            log.exception("Unable to get the consumption (%s)", topic)
            continue
        if not report or not report.history:
            continue
        summary = summarize_buckets(report.history, cost_divisor)
        for key, value in summary.items():
            mqtt_client.publish(f"{base}/{topic}/{key}", str(value), retain=True)
        log.info("Published %s for %s -> %s", topic, device_id, summary)
        if kind is DateType.YEAR:
            months = [
                {"month": b.data_time, **summarize_buckets([b], cost_divisor)}
                for b in report.history
                if not b.is_future
            ]
            mqtt_client.publish(f"{base}/energy_monthly", json.dumps(months, ensure_ascii=False), retain=True)
            wanted = previous_month(now)
            last = [b for b in report.history if b.data_time == wanted]
            if last:
                for key, value in summarize_buckets(last, cost_divisor).items():
                    mqtt_client.publish(f"{base}/energy_previous_month/{key}", str(value), retain=True)
        rate = report.electric_rate
        if rate and not tariff_done:
            tariff_done = True
            for key, value in (("currency", rate.currency), ("weekday", rate.weekday_base_rate), ("weekend", rate.weekend_base_rate)):
                if value is not None:
                    mqtt_client.publish(f"{base}/energy_tariff/{key}", str(value), retain=True)


HOUR_PUBLISH_MINUTE = 5  # wait a few minutes after the full hour: the cloud has closed the hour


def previous_hour_label(now: dt.datetime) -> str:
    """Label of the hour that just ended, as the cloud writes it in `dataTime` ("YYYYMMDD HH")."""
    return (now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)).strftime("%Y%m%d %H")


def hour_due(cfg: "Config", now: dt.datetime, last_label: str | None) -> bool:
    """True once per hour, a few minutes after the full hour, if that hour is not published yet."""
    return cfg.hourly_energy and now.minute >= HOUR_PUBLISH_MINUTE and previous_hour_label(now) != last_label


def load_last_hours(path: str) -> dict:
    """Last hour published for each device ({device_id: "YYYYMMDD HH"}); empty if unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_last_hours(path: str, hours: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(hours, f)
    except OSError as err:
        log.warning("Cannot save the last published hour (%s): %s", path, err)


async def publish_last_hour(
    mqtt_client, prefix: str, client: Client, device, device_id: str, now=None, cost_divisor: float = 1.0
) -> str | None:
    """Consumption (kWh) and cost of the hour that just ended, heating / tank / cooling apart,
    on `<prefix>/<id>/energy_hour/*`. Returns the label of the published hour, or None when the
    cloud has no real data for it yet (the caller tries again at the next reading).
    The topics are NOT retained: a retained value replayed to Gladys after a restart of the broker
    or of Gladys would be recorded a second time, with the wrong time."""
    now = now or dt.datetime.now()
    label = previous_hour_label(now)
    date = label.split(" ")[0]
    try:
        report = await client.get_device_consumption_report(device.long_id, DateType.DAY, date)
    except (AuthenticationError, AgreementNotAcceptedError):
        raise
    except Exception:  # noqa: BLE001
        log.exception("Unable to get the consumption of the last hour")
        return None
    bucket = next(
        (b for b in (report.history if report else []) if (b.data_time or "").strip() == label and not b.is_future),
        None,
    )
    if bucket is None:
        log.info("No data yet for the hour %s: nothing published", label)
        return None
    base = f"{prefix}/{device_id}/energy_hour"
    kwh = {"heat": bucket.heat_consumption or 0, "cool": bucket.cool_consumption or 0, "tank": bucket.tank_consumption or 0}
    costs = {"heat": bucket.heat_cost or 0, "cool": bucket.cool_cost or 0, "tank": bucket.tank_cost or 0}
    decimals = cost_decimals(cost_divisor)
    values = {kind: round(float(v), 3) for kind, v in kwh.items()}
    values["total"] = round(float(sum(kwh.values())), 3)
    for kind, v in costs.items():
        values[f"{kind}_cost"] = round(v / cost_divisor, decimals)
    values["total_cost"] = round(sum(costs.values()) / cost_divisor, decimals)
    for key, value in values.items():
        mqtt_client.publish(f"{base}/{key}", str(value), retain=False)
    hour = int(label.split(" ")[1])
    mqtt_client.publish(f"{base}/period", f"{date[:4]}-{date[4:6]}-{date[6:]} {hour:02d}:00-{(hour + 1) % 24:02d}:00", retain=False)
    log.info("Published energy_hour %s for %s -> %s", label, device_id, values)
    return label


async def publish_hourly_extras(mqtt_client, prefix: str, device, device_id: str) -> None:
    """Installation configuration and weekly timer of the app (read-only)."""
    base = f"{prefix}/{device_id}"
    config = build_config_payload(device)
    if config:
        mqtt_client.publish(f"{base}/configuration", json.dumps(config, ensure_ascii=False), retain=True)
    try:
        timer = await device.get_weekly_timer()
    except (AuthenticationError, AgreementNotAcceptedError):
        raise
    except Exception as err:  # noqa: BLE001
        log.warning("Weekly timer unavailable (%s: %s)", type(err).__name__, err)
        return
    mqtt_client.publish(
        f"{base}/weekly_timer", json.dumps(to_plain(timer), ensure_ascii=False, default=str), retain=True
    )
    log.info("Published configuration and weekly timer for %s", device_id)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
@dataclass
class Command:
    name: str
    raw_value: str


class Refused(Exception):
    """Command refused by a safeguard (nothing is sent to the heat pump)."""


def parse_onoff(raw: str) -> int:
    v = raw.strip().lower()
    if v in ("1", "true", "on", "1.0"):
        return 1
    if v in ("0", "false", "off", "0.0"):
        return 0
    raise Refused(f"invalid on/off value: {raw!r} (expected 1 or 0)")


def parse_integer(raw: str) -> int:
    try:
        f = float(raw.strip())
    except ValueError:
        raise Refused(f"non-numeric value: {raw!r}") from None
    if f != f or abs(f - round(f)) > 1e-6:
        raise Refused(f"the setpoint must be an integer (received {raw!r})")
    return int(round(f))


def norm_id(value: str) -> str:
    """Gladys identifier without the "mqtt:" prefix: depending on the version, Gladys puts
    this prefix in the command topic or not; both spellings are accepted."""
    return value[5:] if value.startswith("mqtt:") else value


def parse_gladys_topic(topic: str):
    """gladys/device/<dev>/feature/<feat>/state -> (dev, feat) or None."""
    p = topic.split("/")
    if len(p) == 6 and p[0] == "gladys" and p[1] == "device" and p[3] == "feature" and p[5] == "state":
        return p[2], p[4]
    return None


class Bridge:
    def __init__(self, cfg: Config, client, mqtt_client, stop: asyncio.Event):
        self.cfg = cfg
        self.client = client
        self.mqtt = mqtt_client
        self.stop = stop
        self.lock = asyncio.Lock()  # one exchange at a time with the cloud
        self.queue: asyncio.Queue = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.device_info = None
        self.backoff = Backoff(cfg.login_backoff_min, cfg.login_backoff_max)
        self.status_state: str | None = None
        self.token_failures = 0
        self.raw_logged = False
        self.last_extras: float | None = None  # time.monotonic() of the last hourly publication
        self.last_hours: dict = load_last_hours(cfg.hour_state_file)  # device id -> last full hour published

    # ---- MQTT reception (called from the paho thread) ----
    def on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            log.error("MQTT connection refused (rc=%s)", rc)
            return
        topic = "gladys/device/+/feature/+/state"  # filtering on the device is done on reception
        client.subscribe(topic)
        log.info("Connected to the MQTT broker; listening for commands on %s", topic)

    def on_message(self, client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace")
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.handle_message, msg.topic, payload, bool(msg.retain))

    def handle_message(self, topic: str, payload: str, retained: bool) -> None:
        parsed = parse_gladys_topic(topic)
        if not parsed:
            return
        dev, feat = parsed
        if retained:
            log.info("Retained message ignored on %s: %r", topic, payload)
            return
        if not self.cfg.command_device_id or not self.cfg.command_features:
            # Discovery mode: lets you find the real external_ids.
            log.info("[DISCOVERY] Gladys message device=%s feature=%s value=%r", dev, feat, payload)
            return
        if norm_id(dev) != norm_id(self.cfg.command_device_id):
            return
        name = {norm_id(k): v for k, v in self.cfg.command_features.items()}.get(norm_id(feat))
        if name is None:
            log.info("Feature %s is not mapped to a command, ignored (value=%r)", feat, payload)
            return
        log.info("Command received: %s = %r", name, payload)
        self.queue.put_nowait(Command(name, payload))

    # ---- reading ----
    async def fetch(self):
        """Fresh status: (aioaquarea device, raw JSON). Call while holding the lock."""
        device = await self.client.get_device(device_info=self.device_info)
        raw = await fetch_raw_status(self.client, self.device_info.device_id)
        return device, raw

    _error_seen: tuple = (None, None)

    def publish_state(self, device, raw) -> dict:
        payload = build_payload(device, raw, self.cfg.heating_zone_id, self.cfg.language)
        # Panasonic does not give the date of an error: we publish the time at which the
        # bridge first saw this code (lost if the bridge restarts during the error).
        code = payload.get("error_code")
        if code is None:
            self._error_seen = (None, None)
        elif self._error_seen[0] != code:
            self._error_seen = (code, dt.datetime.now().astimezone().isoformat(timespec="seconds"))
        payload["error_since"] = self._error_seen[1]
        payload["error_summary"] = error_summary(
            code, payload.get("error_message"), self._error_seen[1], self.cfg.language
        )
        publish_device_state(self.mqtt, self.cfg.prefix, self.device_info.device_id, payload)
        return payload

    # ---- commands ----
    def publish_result(self, cmd: Command, result: str, detail: str = "", **extra) -> None:
        data = {
            "command": cmd.name,
            "value": cmd.raw_value,
            "result": result,
            "detail": detail,
            "timestamp": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            **extra,
        }
        did = self.device_info.device_id if self.device_info else "unknown"
        self.mqtt.publish(
            f"{self.cfg.prefix}/{did}/last_command", json.dumps(data, ensure_ascii=False), retain=True
        )
        log.info("Command result: %s", data)

    def validate(self, cmd: Command, device, state: dict):
        """Return (target_value, already_reached). Raise Refused otherwise."""
        if cmd.name not in self.cfg.control_allowed:
            raise Refused(f"command {cmd.name} not allowed (AQUAREA_CONTROL_ALLOWED)")
        if cmd.name == "heating_on":
            want = parse_onoff(cmd.raw_value)
            if state["heating_on"] is None:
                raise Refused("heating state unknown")
            return want, state["heating_on"] == want
        if cmd.name == "tank_on":
            want = parse_onoff(cmd.raw_value)
            if not device.has_tank or state["tank_on"] is None:
                raise Refused("no tank, or tank state unknown")
            return want, state["tank_on"] == want
        if cmd.name == "heating_setpoint":
            # The raw Panasonic bounds (25-75 observed for a setpoint of 21) are unreliable:
            # only the bounds given by the configuration are used.
            lo, hi = self.cfg.heat_setpoint_min, self.cfg.heat_setpoint_max
            if lo is None or hi is None:
                raise Refused("heating setpoint cannot be controlled: bounds not configured "
                              "(AQUAREA_HEAT_SETPOINT_MIN / AQUAREA_HEAT_SETPOINT_MAX)")
            value = parse_integer(cmd.raw_value)
            if not lo <= value <= hi:
                raise Refused(f"heating setpoint {value} out of bounds [{lo}, {hi}]")
            if state["heating_on"] != 1:
                raise Refused("heating is off: setpoint not applied")
            if state["heating_setpoint"] is None:
                raise Refused("current heating setpoint unknown")
            return value, state["heating_setpoint"] == value
        if cmd.name in ("preset_eco", "preset_comfort"):
            want = parse_onoff(cmd.raw_value)
            if not _attr(device, "support_special_status") is True:
                raise Refused("eco / comfort presets not supported by this installation")
            key = cmd.name
            if state[key] is None:
                raise Refused("current preset unknown")
            return want, state[key] == want
        if cmd.name == "tank_setpoint":
            value = parse_integer(cmd.raw_value)
            lo, hi = state["tank_setpoint_min"], state["tank_setpoint_max"]
            if not device.has_tank or lo is None or hi is None:
                raise Refused("tank setpoint bounds unavailable")
            if not lo <= value <= hi:
                raise Refused(f"setpoint {value} out of bounds [{lo}, {hi}]")
            if state["tank_on"] != 1:
                raise Refused("tank is off: setpoint not applied")
            return value, state["_tank_setpoint_raw"] == value
        raise Refused(f"unknown command: {cmd.name}")

    async def send(self, cmd: Command, device, target: int) -> None:
        if cmd.name == "heating_on":
            if target == 0:
                mode = UpdateOperationMode.OFF
            elif device.mode in (ExtendedOperationMode.AUTO_HEAT, ExtendedOperationMode.AUTO_COOL):
                mode = UpdateOperationMode.AUTO
            else:
                mode = UpdateOperationMode.HEAT
            await device.set_mode(mode, zone_id=self.cfg.heating_zone_id)
        elif cmd.name == "tank_on":
            await (device.tank.turn_on() if target else device.tank.turn_off())
        elif cmd.name == "heating_setpoint":
            await post_zone_heat_setpoint(self.client, device.long_id, self.cfg.heating_zone_id, target)
        elif cmd.name == "tank_setpoint":
            await device.tank.set_target_temperature(target)
        elif cmd.name in ("preset_eco", "preset_comfort"):
            preset = SpecialStatus.ECO if cmd.name == "preset_eco" else SpecialStatus.COMFORT
            # Turning a preset off = back to "normal" (no preset). validate() guarantees that
            # the active preset is the one being turned off.
            await device.set_special_status(preset if target else None)

    @staticmethod
    def reached(cmd: Command, target: int, state: dict) -> bool:
        key = {
            "heating_on": "heating_on",
            "tank_on": "tank_on",
            "heating_setpoint": "heating_setpoint",
            "tank_setpoint": "_tank_setpoint_raw",
            "preset_eco": "preset_eco",
            "preset_comfort": "preset_comfort",
        }[cmd.name]
        return state.get(key) == target

    async def run_command(self, cmd: Command) -> None:
        try:
            async with self.lock:
                if self.device_info is None:
                    raise Refused("device not discovered yet (no successful reading)")
                device, raw = await self.fetch()
                state = extract_state(raw, self.cfg.heating_zone_id)
                state.update(build_extra_payload(device))
                try:
                    target, already = self.validate(cmd, device, state)
                except Refused:
                    if cmd.name in ("heating_setpoint", "tank_setpoint"):
                        # the Gladys control must return to the real value right away
                        self.publish_state(device, raw)
                    raise
                if already:
                    self.publish_result(cmd, "already_in_state", f"target value {target} already in place")
                    return
                if not self.cfg.control_enabled:
                    log.warning("SIMULATION (AQUAREA_CONTROL_ENABLED=false): %s -> %s not sent", cmd.name, target)
                    self.publish_result(cmd, "simulated", f"target value {target}; control disabled, nothing sent")
                    return
                before_tank = state["tank_on"]
                before_zone = state["heating_on"]
                try:
                    await self.send(cmd, device, target)
                except RequestFailedError:
                    log.warning("Send failed (token?), logging in again; the command is NOT replayed")
                    await self.client.login()
                    raise
                confirmed, state_after = False, state
                for _ in range(self.cfg.confirm_retries):
                    await asyncio.sleep(self.cfg.confirm_interval)
                    device, raw = await self.fetch()
                    self.publish_state(device, raw)
                    state_after = extract_state(raw, self.cfg.heating_zone_id)
                    state_after.update(build_extra_payload(device))
                    if self.reached(cmd, target, state_after):
                        confirmed = True
                        break
                extra = {}
                if cmd.name.startswith("heating") and before_tank == 1 and state_after["tank_on"] == 0:
                    log.error("ALERT: the tank went OFF after command %s", cmd.name)
                    extra["tank_stopped"] = True
                if cmd.name.startswith("tank") and before_zone == 1 and state_after["heating_on"] == 0:
                    log.error("ALERT: the heating went OFF after command %s", cmd.name)
                    extra["heating_stopped"] = True
                if confirmed:
                    self.publish_result(cmd, "ok", f"value {target} observed", **extra)
                else:
                    self.publish_result(
                        cmd,
                        "ok_not_confirmed",
                        f"value {target} not observed after {self.cfg.confirm_retries} readings",
                        **extra,
                    )
        except Refused as e:
            log.warning("Command refused: %s (%s)", cmd.name, e)
            self.publish_result(cmd, "refused", str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("Error while running command %s", cmd.name)
            self.publish_result(cmd, "error", f"{type(e).__name__}: {e}")

    async def command_worker(self) -> None:
        while not self.stop.is_set():
            try:
                first = await asyncio.wait_for(self.queue.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            # Group commands that arrive close together (e.g. dragging a setpoint):
            # only the last value of each command is executed.
            await asyncio.sleep(self.cfg.coalesce_seconds)
            batch = [first]
            while not self.queue.empty():
                batch.append(self.queue.get_nowait())
            merged: dict[str, Command] = {}
            for c in batch:
                merged.pop(c.name, None)
                merged[c.name] = c
            if len(batch) != len(merged):
                log.info("%d commands grouped into %d", len(batch), len(merged))
            for c in merged.values():
                await self.run_command(c)

    # ---- Panasonic connection ----
    def set_status(self, state: str, detail: str = "") -> None:
        """Publish the bridge state on `<prefix>/bridge/status` (JSON) and
        `<prefix>/bridge/state` (text), only when it changes."""
        if state == self.status_state:
            return
        self.status_state = state
        data = {
            "state": state,
            "detail": detail,
            "version": __version__,
            "timestamp": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        self.mqtt.publish(f"{self.cfg.prefix}/bridge/status", json.dumps(data, ensure_ascii=False), retain=True)
        self.mqtt.publish(f"{self.cfg.prefix}/bridge/state", state, retain=True)

    async def ensure_logged_in(self) -> None:
        """Log in if needed (refresh token first, then password).
        Raises MfaRequiredError / AuthenticationError on refusal."""
        if not self.client.is_logged:
            try:
                await self.client.login()
            except BaseException:
                self.save_pending_token()
                raise

    def save_pending_token(self) -> None:
        """Save the refresh token held by the library if the login failed after obtaining it
        (otherwise it would be lost although Panasonic invalidated the old one).
        Never logs its value."""
        token = getattr(getattr(self.client, "_settings", None), "refresh_token", None)  # noqa: SLF001
        if not token or token == getattr(self, "pending_saved", None):
            return
        try:
            save_token(self.cfg.token_file, token)
        except OSError as err:
            log.error("Refresh token not saved (%s)", type(err).__name__)
            return
        self.pending_saved = token
        log.info("Refresh token saved despite the login failure (%s)", self.cfg.token_file)

    async def sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def publish_raw(self, device_id: str, raw: dict) -> None:
        """Raw Panasonic answer (heat pump state, no credentials): a discovery tool.
        Logged once; published again at each reading on `<prefix>/<id>/raw`."""
        text = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
        self.mqtt.publish(f"{self.cfg.prefix}/{device_id}/raw", text, retain=True)
        if not self.raw_logged:
            self.raw_logged = True
            log.info("Raw Panasonic answer (state) for %s: %s", device_id, text)

    def extras_due(self) -> bool:
        """True at the first successful reading, then once per hour."""
        return self.last_extras is None or time.monotonic() - self.last_extras >= self.cfg.extras_every_seconds

    def on_login_failure(self, err: Exception) -> float:
        """Log the refusal and return the pause (seconds) before the next attempt."""
        if (
            getattr(err, "error_code", None) == AuthenticationErrorCodes.TOKEN_EXPIRED
            and self.token_failures < self.cfg.token_retry_max
        ):
            # Panasonic sometimes does not recognise the token in the seconds after the
            # login: a transient incident, quick retry (seen on 2026-11-15).
            self.token_failures += 1
            delay = self.cfg.token_retry_delay
            log.warning(
                "Token not recognised yet by Panasonic (attempt %d/%d): retrying in %d s.",
                self.token_failures, self.cfg.token_retry_max, round(delay),
            )
            self.set_status("token_pending", "token not recognised yet by Panasonic")
            return delay
        state, message, long_pause = classify_auth_error(err)
        delay = self.cfg.login_backoff_max if long_pause else self.backoff.failure()
        if state == "credentials_refused":
            delay = max(delay, PASSWORD_REFUSED_PAUSE)  # each attempt counts towards the lock
        log.error("%s Next attempt in %d min.", message, round(delay / 60))
        self.set_status(state, message)
        return delay

    async def wait_for_mfa(self, challenge) -> float:
        """Wait for the confirmation code to be dropped in the AQUAREA_MFA_CODE_FILE file.
        Returns the pause before the next reading loop."""
        where = f" ({challenge.destination})" if challenge.destination else ""
        how = {
            "sms": "an SMS with the code has just been sent" if challenge.code_sent else "an SMS code is expected",
            "otp": "open the authenticator app and read the 6-digit code",
        }.get(challenge.factor, f"confirmation method: {challenge.factor}")
        message = (
            f"Panasonic confirmation code required{where}: {how}. Enter it with: "
            f"docker exec aquarea-mqtt-bridge sh -c 'echo CODE > {self.cfg.mfa_code_file}'"
        )
        log.warning(message)
        self.set_status("mfa_required", message)
        deadline = time.monotonic() + self.cfg.mfa_wait_seconds
        while not self.stop.is_set() and time.monotonic() < deadline:
            code = read_mfa_code(self.cfg.mfa_code_file)
            if code:
                try:
                    await self.client.complete_mfa(code)
                except AuthenticationError as err:
                    if err.error_code == AuthenticationErrorCodes.MFA_INVALID_CODE:
                        log.warning("Confirmation code refused: enter it again (it stays valid for a short time).")
                    else:
                        log.error("Confirmation code unusable (%s): a new code will be requested later.", err.error_code)
                        break
                else:
                    log.info("Confirmation code accepted: connected to Panasonic.")
                    self.backoff.reset()
                    return 1.0
            await self.sleep_or_stop(2.0)
        if self.stop.is_set():
            return 0.0
        log.error(
            "No valid code received: a new request will be made in %d min (a new SMS is sent if the method is SMS).",
            round(self.cfg.mfa_retry_delay / 60),
        )
        self.set_status("mfa_expired", "confirmation code not received in time")
        return self.cfg.mfa_retry_delay

    # ---- reading loop ----
    async def poll_loop(self) -> None:
        while not self.stop.is_set():
            delay: float = self.cfg.poll_interval
            published = False
            try:
                await self.ensure_logged_in()
                async with self.lock:
                    devices_info = await self.client.get_devices()
                    for info in devices_info:
                        if self.device_info is None:
                            self.device_info = info
                        try:
                            device = await self.client.get_device(device_info=info)
                            raw = await fetch_raw_status(self.client, info.device_id)
                        except RequestFailedError:
                            # aioaquarea swallows the "TOKEN_EXPIRED" errors returned by the
                            # Panasonic cloud right after a login and reports them as a plain
                            # RequestFailedError: we force a new login, the next cycle retries.
                            log.warning(
                                "Status unavailable for %s (token probably not yet propagated "
                                "on Panasonic's side) -> logging in again, retrying at the next cycle",
                                info.device_id,
                            )
                            await self.client.login()
                            continue

                        if info is self.device_info:
                            self.publish_state(device, raw)  # also adds the error time and summary
                        else:
                            publish_device_state(
                                self.mqtt, self.cfg.prefix, info.device_id,
                                build_payload(device, raw, self.cfg.heating_zone_id, self.cfg.language),
                            )
                        self.publish_raw(info.device_id, raw)
                        published = True

                        if self.extras_due():
                            await publish_energy(
                                self.mqtt, self.cfg.prefix, self.client, device, info.device_id,
                                cost_divisor=self.cfg.cost_divisor,
                            )
                            await publish_hourly_extras(self.mqtt, self.cfg.prefix, device, info.device_id)
                            self.last_extras = time.monotonic()
                        if hour_due(self.cfg, dt.datetime.now(), self.last_hours.get(info.device_id)):
                            done = await publish_last_hour(
                                self.mqtt, self.cfg.prefix, self.client, device, info.device_id,
                                cost_divisor=self.cfg.cost_divisor,
                            )
                            if done:
                                self.last_hours[info.device_id] = done
                                save_last_hours(self.cfg.hour_state_file, self.last_hours)
                if published:
                    self.token_failures = 0
                    self.backoff.reset()
                    self.set_status("ok", "connected to Panasonic")
            except MfaRequiredError as err:
                delay = await self.wait_for_mfa(err.challenge)
            except (AuthenticationError, AgreementNotAcceptedError) as err:
                delay = self.on_login_failure(err)
            except Exception:
                log.exception("Error while querying Aquarea Smart Cloud")

            await self.sleep_or_stop(delay)


# --------------------------------------------------------------------------
# Startup
# --------------------------------------------------------------------------
stop_event = asyncio.Event()


def handle_stop(*_args) -> None:
    stop_event.set()


async def main() -> None:
    cfg = Config.from_env()
    log.info(
        "Starting Aquarea <-> MQTT bridge v%s (broker=%s:%s, interval=%ss, control=%s, language=%s)",
        __version__,
        cfg.mqtt_host,
        cfg.mqtt_port,
        cfg.poll_interval,
        "ACTIVE" if cfg.control_enabled else "disabled (simulation)",
        cfg.language,
    )
    if cfg.control_enabled and not (cfg.command_device_id and cfg.command_features):
        log.warning(
            "Control is active but GLADYS_COMMAND_DEVICE_ID / GLADYS_COMMAND_FEATURES are not set: "
            "no command will be processed"
        )

    mqtt_client = build_mqtt_client(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle_stop)

    token = load_token(cfg.token_file)
    log.info(
        "Refresh token: %s (%s)",
        "found" if token else "missing (a confirmation code will be requested at the first login)",
        cfg.token_file,
    )

    def store_token(new_token: str) -> None:
        save_token(cfg.token_file, new_token)
        log.info("Refresh token saved in %s", cfg.token_file)

    connector = build_connector(cfg.ip_family)  # raises ValueError if the value is invalid
    log.info("IP address family used to reach Panasonic: %s", cfg.ip_family)
    async with aiohttp.ClientSession(connector=connector) as session:
        client = Client(
            session,
            username=cfg.username,
            password=cfg.password,
            environment=AquareaEnvironment.PRODUCTION,
            refresh_token=token,
            refresh_token_callback=store_token,
        )
        try:  # day / month of the consumption in local time (default: UTC)
            client._consumption_manager._timezone = local_tz()  # noqa: SLF001
        except AttributeError:
            log.warning("Consumption time zone cannot be set with this version of the library")
        # The login is attempted by the reading loop (Bridge.poll_loop): a refusal must
        # never stop the program (otherwise Docker restarts it in a loop).
        bridge = Bridge(cfg, client, mqtt_client, stop_event)
        bridge.loop = loop
        mqtt_client.on_connect = bridge.on_connect
        mqtt_client.on_message = bridge.on_message
        mqtt_client.connect(cfg.mqtt_host, cfg.mqtt_port, keepalive=60)
        mqtt_client.loop_start()

        await asyncio.gather(bridge.poll_loop(), bridge.command_worker())

    mqtt_client.loop_stop()
    mqtt_client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
