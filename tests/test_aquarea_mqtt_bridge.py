import asyncio
import copy
import json
import os
import sys

import pytest

os.environ.setdefault("AQUAREA_USERNAME", "u")
os.environ.setdefault("AQUAREA_PASSWORD", "p")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import aquarea_mqtt_bridge as app  # noqa: E402
from aioaquarea.data import ExtendedOperationMode, ForceDHW, ForceHeater, OperationStatus, SpecialStatus  # noqa: E402

RAW = {
    "operationStatus": 1,
    "specialStatus": 0,
    "waterPressure": 1.8,
    "zoneStatus": [{"zoneId": 1, "operationStatus": 1, "temperatureNow": 30, "heatSet": 0, "heatMin": -5, "heatMax": 5}],
    "tankStatus": {"operationStatus": 1, "temperatureNow": 48, "heatSet": 50, "heatMin": 40, "heatMax": 65},
}


class FakeMqtt:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, retain=False):
        self.sent.append((topic, payload, retain))

    def last(self, suffix):
        return [p for t, p, _ in self.sent if t.endswith(suffix)][-1]


class FakeTank:
    def __init__(self, cloud):
        self.cloud = cloud
        self.operation_status = OperationStatus.ON
        self.temperature = 48
        self.target_temperature = 50

    async def turn_on(self):
        self.cloud.calls.append(("tank_on",))
        self.cloud.raw["tankStatus"]["operationStatus"] = 1

    async def turn_off(self):
        self.cloud.calls.append(("tank_off",))
        self.cloud.raw["tankStatus"]["operationStatus"] = 0

    async def set_target_temperature(self, v):
        self.cloud.calls.append(("tank_set", v))
        self.cloud.raw["tankStatus"]["heatSet"] = v


class FakeDevice:
    device_name, model, firmware_version, long_id = "PAC", "WH", "1", "DEV1"
    operation_status = OperationStatus.OFF  # the specialStatus trap
    mode = ExtendedOperationMode.HEAT
    current_action = "IDLE"
    temperature_outdoor = 10
    pump_duty = "OFF"
    quiet_mode = "OFF"
    is_on_error = False
    current_error = None
    has_tank = True
    support_special_status = True

    def __init__(self, cloud):
        self.cloud = cloud
        self.tank = FakeTank(cloud)

    @property
    def special_status(self):
        return {0: None, 1: SpecialStatus.ECO, 2: SpecialStatus.COMFORT}[self.cloud.raw["specialStatus"]]

    force_dhw = None
    force_heater = None

    async def set_force_dhw(self, v):
        self.cloud.calls.append(("force_dhw", v.name))
        self.cloud.force["dhw"] = v.value

    async def set_force_heater(self, v):
        self.cloud.calls.append(("force_heater", v.name))
        self.cloud.force["heater"] = v.value

    async def set_special_status(self, status):
        self.cloud.calls.append(("special", status.name if status else None))
        self.cloud.raw["specialStatus"] = status.value if status else 0

    async def set_mode(self, mode, zone_id=None):
        self.cloud.calls.append(("set_mode", mode.name, zone_id))
        self.cloud.raw["zoneStatus"][0]["operationStatus"] = 0 if mode.name == "OFF" else 1
        if self.cloud.heating_off_kills_tank and mode.name == "OFF":
            self.cloud.raw["tankStatus"]["operationStatus"] = 0


class Info:
    device_id = "DEV1"


class FakeClient:
    def __init__(self):
        self.raw = copy.deepcopy(RAW)
        self.calls = []
        self.heating_off_kills_tank = False
        self.force = {"dhw": 0, "heater": 0}

    async def get_device(self, device_info=None):
        d = FakeDevice(self)
        d.force_dhw = ForceDHW(self.force["dhw"])
        d.force_heater = ForceHeater(self.force["heater"])
        return d

    async def login(self):
        self.calls.append(("login",))


@pytest.fixture
def env(monkeypatch):
    cloud = FakeClient()

    async def fake_raw(client, device_id):
        return copy.deepcopy(cloud.raw)

    async def fake_zone(client, long_id, zone_id, value):
        cloud.calls.append(("zone_set", zone_id, value))
        cloud.raw["zoneStatus"][0]["heatSet"] = value

    monkeypatch.setattr(app, "fetch_raw_status", fake_raw)
    monkeypatch.setattr(app, "post_zone_heat_setpoint", fake_zone)

    def make(**kw):
        cfg = app.Config(
            control_enabled=kw.pop("enabled", True),
            command_device_id="dev",
            command_features={"fa": "heating_on", "fb": "tank_on", "fc": "heating_setpoint", "fd": "tank_setpoint",
                              "fe": "preset_eco", "ff": "preset_comfort"},
            coalesce_seconds=0.05, confirm_retries=2, confirm_interval=0.01, **kw,
        )
        mq = FakeMqtt()
        b = app.Bridge(cfg, cloud, mq, asyncio.Event())
        b.device_info = Info()
        return b, cloud, mq

    return make


def run(coro):
    return asyncio.run(coro)


def result(mq):
    return json.loads(mq.last("last_command"))


def test_parsers():
    assert app.parse_feature_map("heating_on=a, tank_on=b") == {"a": "heating_on", "b": "tank_on"}
    with pytest.raises(ValueError):
        app.parse_feature_map("truc=a")
    assert app.parse_integer("55") == 55 and app.parse_integer("55.0") == 55
    for bad in ("55.5", "abc", "nan"):
        with pytest.raises(app.Refused):
            app.parse_integer(bad)
    assert app.parse_onoff("1") == 1 and app.parse_onoff("false") == 0
    with pytest.raises(app.Refused):
        app.parse_onoff("2")
    assert app.parse_gladys_topic("gladys/device/d/feature/f/state") == ("d", "f")
    assert app.parse_gladys_topic("aquarea/x/state") is None


def test_extract_state_real_values_and_payload():
    s = app.extract_state(RAW, 1)
    assert s["heating_on"] == 1 and s["tank_on"] == 1 and "unit_on_off" not in s
    assert s["heating_setpoint_min"] == -5 and s["tank_setpoint_max"] == 65
    p = app.build_payload(FakeDevice(FakeClient()), RAW, 1)
    assert p["unit_on"] == "OFF"
    assert p["heating_on"] == 1 and p["water_pressure_bar"] == 1.8
    assert "_tank_setpoint_raw" not in p
    assert "heating_setpoint_min" not in p and "heating_setpoint_max" not in p
    assert p["heating_setpoint"] == 0
    assert app.extract_state({}, 1)["heating_on"] is None


def test_handle_message(env):
    b, _, _ = env()
    b.handle_message("gladys/device/dev/feature/fb/state", "0", True)  # retained
    b.handle_message("gladys/device/autre/feature/fb/state", "0", False)
    b.handle_message("gladys/device/dev/feature/inconnue/state", "0", False)
    assert b.queue.empty()
    b.handle_message("gladys/device/dev/feature/fb/state", "0", False)
    c = b.queue.get_nowait()
    assert (c.name, c.raw_value) == ("tank_on", "0")


def test_discovery_mode_queues_nothing(env):
    b, _, _ = env()
    b.cfg.command_device_id = ""
    b.handle_message("gladys/device/x/feature/y/state", "1", False)
    assert b.queue.empty()


def test_simulation_sends_nothing(env):
    b, cloud, mq = env(enabled=False)
    run(b.run_command(app.Command("tank_on", "0")))
    assert cloud.calls == [] and result(mq)["result"] == "simulated"


def test_tank_off_ok_and_zone_untouched(env):
    b, cloud, mq = env()
    run(b.run_command(app.Command("tank_on", "0")))
    assert cloud.calls == [("tank_off",)]
    r = result(mq)
    assert r["result"] == "ok" and "heating_stopped" not in r
    assert mq.last("/tank_on") == "0" and mq.last("/heating_on") == "1"


def test_already_in_state(env):
    b, cloud, mq = env()
    run(b.run_command(app.Command("tank_on", "1")))
    assert cloud.calls == [] and result(mq)["result"] == "already_in_state"


@pytest.mark.parametrize("name,val", [
    ("heating_setpoint", "21"), ("heating_setpoint", "9"), ("tank_setpoint", "70"),
    ("tank_setpoint", "39"), ("tank_setpoint", "abc"), ("tank_on", "2"),
])
def test_refusals(env, name, val):
    b, cloud, mq = env()
    run(b.run_command(app.Command(name, val)))
    assert cloud.calls == [] and result(mq)["result"] == "refused"


def test_heating_setpoint_bloquee_meme_valide(env):
    b, cloud, mq = env()
    cloud.raw["zoneStatus"][0].update(heatMin=25, heatMax=75, heatSet=21)
    run(b.run_command(app.Command("heating_setpoint", "30")))
    assert cloud.calls == [] and result(mq)["result"] == "refused"


def test_refuse_when_bounds_missing(env):
    b, cloud, mq = env()
    del cloud.raw["tankStatus"]["heatMax"]
    run(b.run_command(app.Command("tank_setpoint", "55")))
    assert cloud.calls == [] and result(mq)["result"] == "refused"


def test_setpoints(env):
    b, cloud, mq = env()
    run(b.run_command(app.Command("tank_setpoint", "55")))
    assert cloud.calls == [("tank_set", 55)]
    assert result(mq)["result"] == "ok"


def test_not_allowed(env):
    b, cloud, mq = env(control_allowed=("tank_on",))
    run(b.run_command(app.Command("heating_on", "0")))
    assert cloud.calls == [] and result(mq)["result"] == "refused"


def test_heating_off_flags_tank_regression(env):
    b, cloud, mq = env()
    cloud.heating_off_kills_tank = True
    run(b.run_command(app.Command("heating_on", "0")))
    assert cloud.calls == [("set_mode", "OFF", 1)]
    r = result(mq)
    assert r["result"] == "ok" and r["tank_stopped"] is True


def test_heating_on_uses_heat_mode(env):
    b, cloud, mq = env()
    cloud.raw["zoneStatus"][0]["operationStatus"] = 0
    run(b.run_command(app.Command("heating_on", "1")))
    assert cloud.calls == [("set_mode", "HEAT", 1)]


def test_unconfirmed(env):
    b, cloud, mq = env()

    async def noop(*a, **k):
        cloud.calls.append(("noop",))
    b.client.get_device  # keep
    orig = FakeTank.turn_off
    FakeTank.turn_off = lambda self: noop()
    try:
        run(b.run_command(app.Command("tank_on", "0")))
    finally:
        FakeTank.turn_off = orig
    assert result(mq)["result"] == "ok_not_confirmed"


def test_error_is_reported_not_raised(env):
    b, cloud, mq = env()

    async def boom(self, v):
        raise RuntimeError("cloud KO")
    orig = FakeTank.set_target_temperature
    FakeTank.set_target_temperature = boom
    try:
        run(b.run_command(app.Command("tank_setpoint", "55")))
    finally:
        FakeTank.set_target_temperature = orig
    assert result(mq)["result"] == "error"


def test_coalescing_keeps_last_value(env):
    b, cloud, mq = env()

    async def scenario():
        w = asyncio.create_task(b.command_worker())
        for v in ("45", "50", "52", "58"):
            b.queue.put_nowait(app.Command("tank_setpoint", v))
        await asyncio.sleep(0.5)
        b.stop.set()
        await w
    run(scenario())
    assert cloud.calls == [("tank_set", 58)]


# ==========================================================================
# 1.1.0 : connexion Panasonic (jeton, code de confirmation, pauses)
# ==========================================================================
import stat  # noqa: E402

from aioaquarea.errors import (  # noqa: E402
    AgreementNotAcceptedError,
    AppVersionRejectedError,
    AuthenticationError,
    AuthenticationErrorCodes,
    MfaRequiredError,
)
from aioaquarea.mfa import MfaChallenge  # noqa: E402


def test_backoff_sequence_and_reset():
    b = app.Backoff(300, 1800)
    assert [b.failure() for _ in range(6)] == [300, 600, 1200, 1800, 1800, 1800]
    b.reset()
    assert b.failure() == 300


def test_token_roundtrip_permissions_and_missing(tmp_path):
    path = str(tmp_path / "sub" / "refresh_token")
    assert app.load_token(path) is None  # absent
    app.save_token(path, "secret-1")
    assert app.load_token(path) == "secret-1"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    app.save_token(path, "secret-2")  # remplacement
    assert app.load_token(path) == "secret-2"
    assert [f for f in os.listdir(tmp_path / "sub") if f.startswith(".token-")] == []
    open(path, "w").close()
    assert app.load_token(path) is None  # vide


def test_read_mfa_code_consumes_file(tmp_path):
    path = str(tmp_path / "mfa_code")
    assert app.read_mfa_code(path) is None
    open(path, "w").write(" 123 456\n")
    assert app.read_mfa_code(path) == "123456"
    assert not os.path.exists(path)
    open(path, "w").write("  \n")
    assert app.read_mfa_code(path) is None


def test_classify_auth_error():
    etat, msg, long = app.classify_auth_error(AppVersionRejectedError(["5.1.1"]))
    assert etat == "app_version_rejected" and long and "aioaquarea-ng" in msg
    etat, _, long = app.classify_auth_error(AgreementNotAcceptedError())
    assert etat == "terms_to_accept" and long
    etat, _, long = app.classify_auth_error(
        AuthenticationError(AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD, "x")
    )
    assert etat == "credentials_refused" and long
    etat, msg, long = app.classify_auth_error(AuthenticationError("API_ERROR", "Unexpected status code 403"))
    assert etat == "connection_refused" and not long and "403" in msg


class AuthClient:
    """Fake Panasonic client: login scenarios driven by the `script` list."""

    def __init__(self, script, cloud=None):
        self.script = list(script)  # items: "ok" or an exception raised by login()
        self.logged = False
        self.calls = []
        self.codes_ok = {"123456"}
        self.cloud = cloud or FakeClient()

    @property
    def is_logged(self):
        return self.logged

    async def login(self):
        self.calls.append("login")
        step = self.script.pop(0) if self.script else "ok"
        if step == "ok":
            self.logged = True
            return
        raise step

    async def complete_mfa(self, code):
        self.calls.append(("complete_mfa", code))
        if code not in self.codes_ok:
            raise AuthenticationError(AuthenticationErrorCodes.MFA_INVALID_CODE, "bad")
        self.logged = True

    async def get_devices(self):
        return [Info()]

    async def get_device(self, device_info=None):
        return FakeDevice(self.cloud)


@pytest.fixture
def poll(monkeypatch, tmp_path):
    cloud = FakeClient()

    async def fake_raw(client, device_id):
        return copy.deepcopy(cloud.raw)

    monkeypatch.setattr(app, "fetch_raw_status", fake_raw)

    def make(script, max_cycles=1, **cfgkw):
        cfg = app.Config(
            mfa_code_file=str(tmp_path / "mfa_code"),
            token_file=str(tmp_path / "token"),
            login_backoff_min=300, login_backoff_max=1800,
            mfa_wait_seconds=cfgkw.pop("mfa_wait_seconds", 5), mfa_retry_delay=1800, poll_interval=60,
            **cfgkw,
        )
        client = AuthClient(script, cloud)
        mq = FakeMqtt()
        stop = asyncio.Event()
        b = app.Bridge(cfg, client, mq, stop)
        delays = []

        async def fake_sleep(seconds):
            delays.append(seconds)
            if len([d for d in delays if d != 2.0]) >= max_cycles:  # 2 s = wait for the MFA code
                stop.set()

        b.sleep_or_stop = fake_sleep
        return b, client, mq, delays, cfg

    return make


def statuses(mq):
    return [json.loads(p)["state"] for t, p, _ in mq.sent if t.endswith("/bridge/status")]


def test_poll_ok_publishes_state_and_status(poll):
    b, client, mq, delays, _ = poll(["ok"])
    run(b.poll_loop())
    assert statuses(mq) == ["ok"]
    assert mq.last("/DEV1/state")  # state published
    assert delays == [60]


def test_login_refused_keeps_running_with_growing_pause(poll):
    err = lambda: AuthenticationError("API_ERROR", "Unexpected status code 403")  # noqa: E731
    b, client, mq, delays, _ = poll([err(), err(), err(), "ok"], max_cycles=4)
    run(b.poll_loop())
    # the bridge does not stop: 300 s, 600 s, 1200 s, then normal reading (60 s)
    assert delays == [300, 600, 1200, 60]
    assert statuses(mq) == ["connection_refused", "ok"]
    assert b.backoff.failures == 0  # reset after success


def test_app_version_rejected_long_pause(poll):
    b, _, mq, delays, _ = poll([AppVersionRejectedError(["5.1.1"])])
    run(b.poll_loop())
    assert delays == [1800] and statuses(mq) == ["app_version_rejected"]


def test_agreement_not_accepted_long_pause(poll):
    b, _, mq, delays, _ = poll([AgreementNotAcceptedError()])
    run(b.poll_loop())
    assert delays == [1800] and statuses(mq) == ["terms_to_accept"]


def test_mfa_flow_code_accepted(poll):
    challenge = MfaChallenge("sms", "***62", code_sent=True)
    b, client, mq, delays, cfg = poll([MfaRequiredError(challenge)])

    async def scenario():
        async def user():
            await asyncio.sleep(0.05)
            open(cfg.mfa_code_file, "w").write("123456\n")

        async def sleep_stop_when_polling(seconds):
            delays.append(seconds)
            if seconds != 2.0:  # 2 s = wait for the code; the rest = end of a reading cycle
                b.stop.set()
            await asyncio.sleep(0.01)

        b.sleep_or_stop = sleep_stop_when_polling
        await asyncio.gather(b.poll_loop(), user())

    run(scenario())
    assert ("complete_mfa", "123456") in client.calls
    assert statuses(mq)[0] == "mfa_required"
    assert not os.path.exists(cfg.mfa_code_file)  # code consumed
    assert 1.0 in delays  # immediate reading after acceptance


def test_mfa_wrong_code_then_right_code(poll):
    challenge = MfaChallenge("otp", None)
    b, client, mq, delays, cfg = poll([MfaRequiredError(challenge)])

    async def scenario():
        async def user():
            await asyncio.sleep(0.03)
            open(cfg.mfa_code_file, "w").write("000000")
            await asyncio.sleep(0.1)
            open(cfg.mfa_code_file, "w").write("123456")

        async def fast_sleep(seconds):
            delays.append(seconds)
            if seconds == 1.0:
                b.stop.set()
            await asyncio.sleep(0.01)

        b.sleep_or_stop = fast_sleep
        await asyncio.gather(b.poll_loop(), user())

    run(scenario())
    codes = [c[1] for c in client.calls if isinstance(c, tuple)]
    assert codes == ["000000", "123456"]


def test_mfa_timeout_asks_again_later(poll):
    challenge = MfaChallenge("sms", "***62", code_sent=True)
    b, client, mq, delays, _ = poll([MfaRequiredError(challenge)], mfa_wait_seconds=0.05)

    async def quick(seconds):
        delays.append(seconds)
        if seconds >= 1800:
            b.stop.set()
        await asyncio.sleep(0.02)

    b.sleep_or_stop = quick
    run(b.poll_loop())
    assert 1800 in delays
    assert statuses(mq) == ["mfa_required", "mfa_expired"]
    assert [c for c in client.calls if isinstance(c, tuple)] == []  # no code received


def test_set_status_only_publishes_on_change():
    cfg = app.Config()
    mq = FakeMqtt()
    b = app.Bridge(cfg, AuthClient([]), mq, asyncio.Event())
    b.set_status("ok", "a")
    b.set_status("ok", "a")
    b.set_status("mfa_required", "b")
    assert statuses(mq) == ["ok", "mfa_required"]
    assert mq.last("/bridge/state") == "mfa_required"


def test_connector_family():
    import socket
    assert app.connector_family("auto") == socket.AF_UNSPEC
    assert app.connector_family("4") == socket.AF_INET
    assert app.connector_family(" 6 ") == socket.AF_INET6
    assert app.connector_family("") == socket.AF_UNSPEC
    with pytest.raises(ValueError):
        app.connector_family("ipv6")


def test_403_gives_ip_hint():
    etat, msg, long = app.classify_auth_error(AuthenticationError("API_ERROR", "Error in authorize: Unexpected status code 403"))
    assert etat == "connection_refused" and not long and "AQUAREA_IP_FAMILY=prefer6" in msg
    _, msg2, _ = app.classify_auth_error(AuthenticationError("API_ERROR", "Unexpected status code 500"))
    assert "AQUAREA_IP_FAMILY" not in msg2


def test_config_ip_family_from_env(monkeypatch):
    monkeypatch.setenv("AQUAREA_IP_FAMILY", "6")
    assert app.Config.from_env().ip_family == "6"
    monkeypatch.delenv("AQUAREA_IP_FAMILY")
    assert app.Config.from_env().ip_family == "prefer6"


def test_config_cost_divisor_from_env(monkeypatch):
    monkeypatch.delenv("AQUAREA_COST_DIVISOR", raising=False)
    assert app.Config.from_env().cost_divisor == 1.0
    monkeypatch.setenv("AQUAREA_COST_DIVISOR", "100")
    assert app.Config.from_env().cost_divisor == 100.0
    monkeypatch.setenv("AQUAREA_COST_DIVISOR", " 0,5 ")
    assert app.Config.from_env().cost_divisor == 0.5
    monkeypatch.setenv("AQUAREA_COST_DIVISOR", "")
    assert app.Config.from_env().cost_divisor == 1.0
    for bad in ("0", "-100", "abc", "nan", "inf"):
        monkeypatch.setenv("AQUAREA_COST_DIVISOR", bad)
        with pytest.raises(ValueError, match="AQUAREA_COST_DIVISOR"):
            app.Config.from_env()


def test_connector_family_prefer6():
    import socket

    assert app.connector_family("prefer6") == socket.AF_UNSPEC
    assert app.connector_family("") == socket.AF_UNSPEC


def test_ipv6_first_resolver_orders_ipv6_before_ipv4():
    import asyncio
    import socket

    class Fake:
        async def resolve(self, host, port=0, family=0):
            assert family == socket.AF_UNSPEC
            return [
                {"hostname": host, "host": "1.2.3.4", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0},
                {"hostname": host, "host": "2001:db8::1", "port": port, "family": socket.AF_INET6, "proto": 0, "flags": 0},
                {"hostname": host, "host": "5.6.7.8", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0},
            ]

        async def close(self):
            pass

    res = app.Ipv6FirstResolver(Fake())
    out = asyncio.run(res.resolve("exemple.test", 443))
    assert [h["host"] for h in out] == ["2001:db8::1", "1.2.3.4", "5.6.7.8"]

    class V4Only(Fake):
        async def resolve(self, host, port=0, family=0):
            return [{"hostname": host, "host": "9.9.9.9", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

    out = asyncio.run(app.Ipv6FirstResolver(V4Only()).resolve("exemple.test", 443))
    assert [h["host"] for h in out] == ["9.9.9.9"]


def test_build_connector_modes():
    import asyncio

    async def run():
        c1 = app.build_connector("prefer6")
        c2 = app.build_connector("auto")
        c3 = app.build_connector("4")
        try:
            assert isinstance(c1._resolver, app.Ipv6FirstResolver)
            assert not isinstance(c2._resolver, app.Ipv6FirstResolver)
            assert c3._family != 0
        finally:
            await c1.close()
            await c2.close()
            await c3.close()

    asyncio.run(run())
    with pytest.raises(ValueError):
        app.build_connector("ipv6")


# ==========================================================================
# 1.1.2 : valeurs en lecture seule, consommations, programme hebdo, jeton passager
# ==========================================================================
import datetime as dt  # noqa: E402

from aioaquarea.data import (  # noqa: E402
    DeviceDirection,
    DeviceModeStatus,
    ForceDHW,
    ForceHeater,
    HolidayTimer,
    PowerfulTime,
    SpecialStatus,
    StatusDataMode,
)
from aioaquarea.statistics import Consumption, ConsumptionReport, DateType  # noqa: E402
from aioaquarea.weekly_timer import WeeklyTimer  # noqa: E402


class RichDevice(FakeDevice):
    status_data_mode = StatusDataMode.LIVE
    connection_status = 1
    special_status = None
    device_mode_status = DeviceModeStatus.NORMAL
    powerful_time = PowerfulTime.OFF
    holiday_timer = HolidayTimer.OFF
    force_dhw = ForceDHW.OFF
    force_heater = ForceHeater.OFF
    current_direction = DeviceDirection.PUMP
    cool_mode = False
    bivalent = False
    external_heater = None
    service_type = 0
    support_special_status = False
    zones = {}


def test_extra_payload_values():
    p = app.build_extra_payload(RichDevice(FakeClient()))
    assert p["data_status"] == "LIVE" and p["connection_state"] == 1
    assert p["special_mode"] == "NORMAL" and p["defrost"] == 0
    assert p["powerful_minutes"] == 0 and p["holiday_mode"] == 0
    assert p["tank_forced"] == 0 and p["heater_forced"] == 0
    assert p["direction"] == "PUMP" and p["cooling_available"] == 0


def test_extra_payload_active_states():
    d = RichDevice(FakeClient())
    d.special_status = SpecialStatus.ECO
    d.device_mode_status = DeviceModeStatus.DEFROST
    d.powerful_time = PowerfulTime.ON_60MIN
    d.holiday_timer = HolidayTimer.ON
    d.force_dhw = ForceDHW.ON
    d.force_heater = ForceHeater.ON
    d.status_data_mode = StatusDataMode.CACHED
    p = app.build_extra_payload(d)
    assert p["special_mode"] == "ECO" and p["defrost"] == 1 and p["powerful_minutes"] == 60
    assert p["holiday_mode"] == 1 and p["tank_forced"] == 1 and p["heater_forced"] == 1
    assert p["data_status"] == "CACHED"


def test_extra_payload_tolerates_missing_attributes():
    class Bare:
        pass
    p = app.build_extra_payload(Bare())
    assert set(p.values()) == {None}  # nothing invented: everything is "unknown"


def test_extra_payload_in_main_payload_and_published(env):
    cloud = FakeClient()
    dev = RichDevice(cloud)
    p = app.build_payload(dev, RAW, 1)
    assert p["special_mode"] == "NORMAL" and p["heating_on"] == 1
    mq = FakeMqtt()
    app.publish_device_state(mq, "aquarea", "DEV1", p)
    assert mq.last("/DEV1/defrost") == "0" and mq.last("/DEV1/data_status") == "LIVE"


def test_config_payload_flags_and_zones():
    class Mod:
        def __init__(self, heat, cool):
            self.heat, self.cool = heat, cool

    class Zone:
        zone_id, name, supports_special_status = 1, "Zone1", True
        eco, comfort = Mod(-2, None), Mod(2, None)

    d = RichDevice(FakeClient())
    d.support_special_status = True
    d.zones = {1: Zone()}
    c = app.build_config_payload(d)
    assert c["has_tank"] is True and c["service_type"] == 0 and "external_heater" not in c
    assert c["zones"] == [{"zone_id": 1, "name": "Zone1",
                           "eco": {"heating": -2, "cooling": None},
                           "comfort": {"heating": 2, "cooling": None}}]
    json.dumps(c)  # serialisable


def bucket(heat=0, cool=0, tank=0, cost=0, when="20261115 10", future=False):
    d = {"heatConsumption": heat, "coolConsumption": cool, "tankConsumption": tank,
         "heatCost": cost, "coolCost": 0, "tankCost": 0, "dataTime": when}
    if not future:
        d["outdoorTemp"] = 5
    return Consumption(d)


def test_summarize_buckets():
    s = app.summarize_buckets([bucket(1.234, 0, 0.5, 0.3), bucket(0.1, 0, 0, 0.02), bucket(future=True)])
    assert s == {"heat": 1.33, "cool": 0.0, "tank": 0.5, "total": 1.83, "total_cost": 0.32}
    assert app.summarize_buckets(None)["total"] == 0.0


def test_summarize_buckets_cost_divisor():
    buckets = [bucket(1.0, 0, 0, 14.0), bucket(0.1, 0, 0, 0.01)]
    assert app.summarize_buckets(buckets)["total_cost"] == 14.01  # default: unchanged
    assert app.summarize_buckets(buckets, 100)["total_cost"] == 0.1401  # cents -> francs, decimals kept
    assert app.summarize_buckets(buckets, 100)["total"] == 1.1  # kWh never divided


def test_cost_decimals():
    assert app.cost_decimals(1) == 2 and app.cost_decimals(0.5) == 2
    assert app.cost_decimals(10) == 3 and app.cost_decimals(100) == 4 and app.cost_decimals(1000) == 5


def test_previous_month():
    assert app.previous_month(dt.datetime(2026, 11, 15)) == "202610"
    assert app.previous_month(dt.datetime(2026, 1, 3)) == "202512"


class EnergyClient:
    def __init__(self):
        self.calls = []

    async def get_device_consumption_report(self, long_id, kind, date):
        self.calls.append((long_id, kind, date))
        rate = {"weekdayBaseRate": 0.25, "weekendBaseRate": 0.2, "currency": "CHF"}
        if kind is DateType.DAY:
            return ConsumptionReport.from_dict({"historyDataList": [
                {"heatConsumption": 0.03, "tankConsumption": 0, "heatCost": 0.0075, "dataTime": "20261115 09", "outdoorTemp": 4}],
                "electricRate": rate})
        if kind is DateType.MONTH:
            return ConsumptionReport.from_dict({"historyDataList": [
                {"heatConsumption": 5.0, "tankConsumption": 1.0, "heatCost": 1.25, "tankCost": 0.25, "dataTime": "20261101", "outdoorTemp": 6}],
                "electricRate": rate})
        return ConsumptionReport.from_dict({"historyDataList": [
            {"heatConsumption": 100, "tankConsumption": 20, "heatCost": 25, "tankCost": 5, "dataTime": "202610", "outdoorTemp": 8},
            {"heatConsumption": 6, "tankConsumption": 1, "heatCost": 1.5, "tankCost": 0.25, "dataTime": "202611", "outdoorTemp": 6},
            {"dataTime": "202612"}], "electricRate": rate})


def test_publish_energy_topics():
    mq, client = FakeMqtt(), EnergyClient()
    run(app.publish_energy(mq, "aquarea", client, FakeDevice(FakeClient()), "DEV1", now=dt.datetime(2026, 11, 15, 10, 0)))
    assert [(c[1], c[2]) for c in client.calls] == [
        (DateType.DAY, "20261115"), (DateType.MONTH, "20261101"), (DateType.YEAR, "20261101")]
    assert mq.last("/energy_day/heat") == "0.03"  # legacy topic kept
    assert mq.last("/energy_day/total") == "0.03" and mq.last("/energy_day/total_cost") == "0.01"
    assert mq.last("/energy_month/total") == "6.0" and mq.last("/energy_month/total_cost") == "1.5"
    assert mq.last("/energy_12_months/total") == "127.0"
    assert mq.last("/energy_previous_month/total") == "120.0"
    months = json.loads(mq.last("/energy_monthly"))
    assert [m["month"] for m in months] == ["202610", "202611"]  # the future month is dropped
    assert mq.last("/energy_tariff/currency") == "CHF" and mq.last("/energy_tariff/weekday") == "0.25"


def test_publish_energy_cost_divisor_applies_to_all_cost_topics():
    mq, client = FakeMqtt(), EnergyClient()
    run(app.publish_energy(mq, "aquarea", client, FakeDevice(FakeClient()), "DEV1",
                           now=dt.datetime(2026, 11, 15, 10, 0), cost_divisor=100))
    assert mq.last("/energy_day/total_cost") == "0.0001"  # 0.0075 cent -> 0.000075 franc, 4 decimals
    assert mq.last("/energy_month/total_cost") == "0.015" and mq.last("/energy_12_months/total_cost") == "0.3175"
    assert mq.last("/energy_previous_month/total_cost") == "0.3"
    months = json.loads(mq.last("/energy_monthly"))
    assert [m["total_cost"] for m in months] == [0.3, 0.0175]
    assert mq.last("/energy_12_months/total") == "127.0"  # kWh untouched
    assert mq.last("/energy_tariff/weekday") == "0.25"  # tariff published as Panasonic gives it


def test_publish_energy_survives_one_period_failing():
    class Flaky(EnergyClient):
        async def get_device_consumption_report(self, long_id, kind, date):
            if kind is DateType.MONTH:
                raise RuntimeError("boom")
            return await super().get_device_consumption_report(long_id, kind, date)

    mq = FakeMqtt()
    run(app.publish_energy(mq, "aquarea", Flaky(), FakeDevice(FakeClient()), "DEV1", now=dt.datetime(2026, 11, 15)))
    assert mq.last("/energy_day/total") and mq.last("/energy_12_months/total")
    assert not [t for t, _, _ in mq.sent if "/energy_month/" in t]


def test_publish_energy_lets_auth_errors_through():
    class Denied(EnergyClient):
        async def get_device_consumption_report(self, *a):
            raise AuthenticationError(AuthenticationErrorCodes.TOKEN_EXPIRED, "x")

    with pytest.raises(AuthenticationError):
        run(app.publish_energy(FakeMqtt(), "aquarea", Denied(), FakeDevice(FakeClient()), "DEV1"))


def test_hourly_extras_config_and_weekly_timer():
    data = {"weeklyTimer": {"operation": 1, "timer": [
        {"patternList": [{"startTime": "06:00", "mode": 2, "zone1OnOff": 1, "zone1Heat": 21, "tankOnOff": 1, "tankTemperature": 50}]}]},
        "status": {"zoneStatus": [{"zoneId": 1, "heatMin": 15, "heatMax": 25}], "tankStatus": {"heatMin": 40, "heatMax": 65}}}

    class WDevice(RichDevice):
        async def get_weekly_timer(self):
            return WeeklyTimer.from_dict(data)

    mq = FakeMqtt()
    run(app.publish_hourly_extras(mq, "aquarea", WDevice(FakeClient()), "DEV1"))
    assert json.loads(mq.last("/DEV1/configuration"))["has_tank"] is True
    plan = json.loads(mq.last("/DEV1/weekly_timer"))
    assert plan["operation"] == 1 and "raw_data" not in json.dumps(plan)
    assert plan["days"][0]["slots"][0]["start_time"] == "06:00"


def test_hourly_extras_weekly_timer_failure_is_not_fatal():
    class Broken(RichDevice):
        async def get_weekly_timer(self):
            raise ValueError("format inattendu")

    mq = FakeMqtt()
    run(app.publish_hourly_extras(mq, "aquarea", Broken(FakeClient()), "DEV1"))
    assert mq.last("/DEV1/configuration") and not [t for t, _, _ in mq.sent if t.endswith("weekly_timer")]


def test_extras_due_first_then_hourly(poll):
    b, *_ = poll(["ok"])
    assert b.extras_due() is True
    b.last_extras = app.time.monotonic()
    assert b.extras_due() is False
    b.last_extras = app.time.monotonic() - 3601
    assert b.extras_due() is True


def test_energy_published_on_first_successful_poll_even_after_failures(poll, monkeypatch):
    calls = []

    async def fake_energy(mq, prefix, client, device, device_id, now=None, cost_divisor=1.0):
        calls.append("energie")
        assert cost_divisor == 1.0  # default option: costs unchanged

    async def fake_extras(mq, prefix, device, device_id):
        calls.append("extras")

    monkeypatch.setattr(app, "publish_energy", fake_energy)
    monkeypatch.setattr(app, "publish_hourly_extras", fake_extras)
    err = AuthenticationError("API_ERROR", "Unexpected status code 403")
    b, client, mq, delays, _ = poll([err, "ok"], max_cycles=3)
    run(b.poll_loop())
    assert calls == ["energie", "extras"]  # only once: 2nd successful reading < 1 h later


def test_token_expired_is_transient_then_falls_back_to_backoff(poll):
    te = lambda: AuthenticationError(AuthenticationErrorCodes.TOKEN_EXPIRED, "Token expires")  # noqa: E731
    b, client, mq, delays, _ = poll([te(), te(), te(), te(), "ok"], max_cycles=5)
    run(b.poll_loop())
    # 3 quick retries (30 s), then the normal pause (300 s), then the reading
    assert delays == [30, 30, 30, 300, 60]
    assert statuses(mq)[:2] == ["token_pending", "connection_refused"]


def test_token_expired_counter_resets_after_success(poll):
    te = lambda: AuthenticationError(AuthenticationErrorCodes.TOKEN_EXPIRED, "Token expires")  # noqa: E731
    b, client, mq, delays, _ = poll([te(), "ok", te()], max_cycles=3)
    b.cfg.token_retry_max = 1
    # force a 2nd connection loss after a success
    orig = client.get_devices
    state = {"n": 0}

    async def get_devices():
        state["n"] += 1
        if state["n"] == 1:  # the connection is lost right after the 1st successful reading
            client.logged = False
        return await orig()

    client.get_devices = get_devices
    run(b.poll_loop())
    assert delays == [30, 60, 30]  # the counter is reset after the success


def test_publish_raw_topic_and_single_log(poll, caplog):
    b, client, mq, delays, _ = poll(["ok"])
    caplog.set_level("INFO", logger="aquarea-mqtt-bridge")
    b.publish_raw("DEV1", {"waterPressure": 1.2, "compressorFreq": 31})
    b.publish_raw("DEV1", {"waterPressure": 1.3})
    assert json.loads(mq.last("/DEV1/raw")) == {"waterPressure": 1.3}
    assert len([r for r in caplog.records if "Raw Panasonic answer" in r.getMessage()]) == 1


def test_poll_publishes_raw(poll):
    b, client, mq, delays, _ = poll(["ok"])
    run(b.poll_loop())
    raw = json.loads(mq.last("/DEV1/raw"))
    assert raw["waterPressure"] == 1.8 and "tankStatus" in raw


def test_configure_library_logging():
    import logging

    lib = logging.getLogger("aioaquarea")
    before = lib.level
    try:
        assert app.configure_library_logging("") is None
        assert app.configure_library_logging("nimporte") is None
        assert app.configure_library_logging("debug") == logging.DEBUG
        assert lib.level == logging.DEBUG
    finally:
        lib.setLevel(before)


def test_pending_token_saved_when_login_fails_after_refresh(tmp_path):
    class Settings:
        refresh_token = "NOUVEAU-SECRET"

    class Client:
        is_logged = False
        _settings = Settings()

        async def login(self):
            raise app.AuthenticationError(app.AuthenticationErrorCodes.API_ERROR, "get_acc_client_id 403")

    cfg = app.Config(token_file=str(tmp_path / "token"))
    b = app.Bridge(cfg, Client(), FakeMqtt(), asyncio.Event())
    with pytest.raises(app.AuthenticationError):
        asyncio.run(b.ensure_logged_in())
    assert (tmp_path / "token").read_text(encoding="utf-8") == "NOUVEAU-SECRET"
    assert oct((tmp_path / "token").stat().st_mode & 0o777) == "0o600"


def test_no_token_saved_when_library_has_none(tmp_path):
    class Settings:
        refresh_token = None

    class Client:
        is_logged = False
        _settings = Settings()

        async def login(self):
            raise app.AuthenticationError(app.AuthenticationErrorCodes.API_ERROR, "x")

    cfg = app.Config(token_file=str(tmp_path / "token"))
    b = app.Bridge(cfg, Client(), FakeMqtt(), asyncio.Event())
    with pytest.raises(app.AuthenticationError):
        asyncio.run(b.ensure_logged_in())
    assert not (tmp_path / "token").exists()


def test_password_refused_pause_at_least_one_hour(tmp_path):
    cfg = app.Config(token_file=str(tmp_path / "token"), login_backoff_max=1800)
    b = app.Bridge(cfg, object(), FakeMqtt(), asyncio.Event())
    err = app.AuthenticationError(app.AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD, "x")
    assert b.on_login_failure(err) >= 3600


# ---- 1.2.0: eco / comfort, bounded heating setpoint, 1/0 booleans ----
def test_extract_state_special():
    assert app.extract_state({"specialStatus": 1}, 1)["preset_eco"] == 1
    assert app.extract_state({"specialStatus": 2}, 1)["preset_comfort"] == 1
    s = app.extract_state({"specialStatus": 0}, 1)
    assert s["preset_eco"] == 0 and s["preset_comfort"] == 0
    assert app.extract_state({}, 1)["preset_eco"] is None


def test_eco_on_off_cycle(env):
    b, cloud, mq = env()
    run(b.run_command(app.Command("preset_eco", "1")))
    assert cloud.calls == [("special", "ECO")] and result(mq)["result"] == "ok"
    assert mq.last("/preset_eco") == "1" and mq.last("/preset_comfort") == "0"
    cloud.calls.clear()
    run(b.run_command(app.Command("preset_eco", "1")))
    assert cloud.calls == [] and result(mq)["result"] == "already_in_state"
    run(b.run_command(app.Command("preset_comfort", "1")))  # comfort replaces eco
    assert cloud.calls == [("special", "COMFORT")]
    assert mq.last("/preset_eco") == "0" and mq.last("/preset_comfort") == "1"
    cloud.calls.clear()
    run(b.run_command(app.Command("preset_eco", "0")))  # eco is not active: nothing to do
    assert cloud.calls == [] and result(mq)["result"] == "already_in_state"
    run(b.run_command(app.Command("preset_comfort", "0")))
    assert cloud.calls == [("special", None)] and cloud.raw["specialStatus"] == 0


def test_eco_simulation_and_unsupported(env, monkeypatch):
    b, cloud, mq = env(enabled=False)
    run(b.run_command(app.Command("preset_eco", "1")))
    assert cloud.calls == [] and result(mq)["result"] == "simulated"
    b, cloud, mq = env()
    monkeypatch.setattr(FakeDevice, "support_special_status", False)
    run(b.run_command(app.Command("preset_eco", "1")))
    assert cloud.calls == [] and result(mq)["result"] == "refused"


def test_heating_setpoint_avec_bornes(env):
    b, cloud, mq = env(heat_setpoint_min=16, heat_setpoint_max=26)
    cloud.raw["zoneStatus"][0]["heatSet"] = 21
    run(b.run_command(app.Command("heating_setpoint", "23")))
    assert cloud.calls == [("zone_set", 1, 23)] and result(mq)["result"] == "ok"
    cloud.calls.clear()
    for bad in ("30", "10", "abc", "22.5"):
        run(b.run_command(app.Command("heating_setpoint", bad)))
        assert cloud.calls == [] and result(mq)["result"] == "refused"
    run(b.run_command(app.Command("heating_setpoint", "23")))
    assert result(mq)["result"] == "already_in_state"


def test_booleans_published_as_1_0():
    mq = FakeMqtt()
    app.publish_device_state(mq, "aquarea", "D", {"error_active": False, "x": True, "n": 3})
    assert mq.last("/error_active") == "0" and mq.last("/x") == "1" and mq.last("/n") == "3"


def test_config_heating_bounds(monkeypatch):
    monkeypatch.setenv("AQUAREA_HEAT_SETPOINT_MIN", "16")
    monkeypatch.setenv("AQUAREA_HEAT_SETPOINT_MAX", "26")
    c = app.Config.from_env()
    assert (c.heat_setpoint_min, c.heat_setpoint_max) == (16, 26)
    monkeypatch.delenv("AQUAREA_HEAT_SETPOINT_MIN")
    assert app.Config.from_env().heat_setpoint_min is None



def test_error_since_et_effacement(env):
    b, cloud, mq = env()

    class Err:
        error_code, error_message = "H99", "Test"

    dev = FakeDevice(cloud)
    dev.is_on_error, dev.current_error = True, Err()
    p = b.publish_state(dev, copy.deepcopy(cloud.raw))
    since = p["error_since"]
    assert since and mq.last("/error_code") == "H99" and mq.last("/error_since") == since
    assert b.publish_state(dev, copy.deepcopy(cloud.raw))["error_since"] == since  # unchanged
    dev.is_on_error, dev.current_error = False, None
    b.publish_state(dev, copy.deepcopy(cloud.raw))
    assert mq.last("/error_code") == "" and mq.last("/error_message") == "" and mq.last("/error_since") == ""


def test_gladys_ids_with_or_without_prefix(env):
    b, cloud, mq = env()
    b.cfg.command_device_id = "mqtt:pac"
    b.cfg.command_features = {"mqtt:aa": "tank_on"}
    for dev, feat in (("pac", "aa"), ("mqtt:pac", "mqtt:aa"), ("mqtt:pac", "aa")):
        b.handle_message(f"gladys/device/{dev}/feature/{feat}/state", "0", False)
    assert b.queue.qsize() == 3
    b.handle_message("gladys/device/autre/feature/aa/state", "0", False)
    assert b.queue.qsize() == 3


def test_error_summary_line(env):
    b, cloud, mq = env()

    class Err:
        error_code, error_message = "H99", "Test"

    dev = FakeDevice(cloud)
    b.publish_state(dev, copy.deepcopy(cloud.raw))
    assert mq.last("/error_summary") == "No error"
    dev.is_on_error, dev.current_error = True, Err()
    b.publish_state(dev, copy.deepcopy(cloud.raw))
    assert mq.last("/error_summary").startswith("H99 – Test (since ")
    dev.is_on_error, dev.current_error = False, None
    b.publish_state(dev, copy.deepcopy(cloud.raw))
    assert mq.last("/error_summary") == "No error"


def test_yes_no_states(env):
    b, cloud, mq = env()
    p = b.publish_state(FakeDevice(cloud), copy.deepcopy(cloud.raw))
    assert p["error_active_text"] == "No" and mq.last("/error_active_text") == "No"
    assert mq.last("/error_active") == "0"
    for k in ("holiday_mode", "tank_forced", "heater_forced", "defrost"):
        assert p.get(k + "_text") in (None, "Yes", "No")


def test_tank_setpoint_refused_when_tank_off(env):
    b, cloud, mq = env()
    cloud.raw["tankStatus"]["operationStatus"] = 0
    run(b.run_command(app.Command("tank_setpoint", "55")))
    assert cloud.calls == []
    r = result(mq)
    assert r["result"] == "refused" and "off" in r["detail"]
    assert mq.last("/tank_on") == "0"  # real state published again


def test_heating_setpoint_refused_when_heating_off(env):
    b, cloud, mq = env(heat_setpoint_min=16, heat_setpoint_max=28)
    cloud.raw["zoneStatus"][0].update(operationStatus=0, heatSet=21)
    run(b.run_command(app.Command("heating_setpoint", "22")))
    assert cloud.calls == [] and result(mq)["result"] == "refused"
    assert mq.last("/heating_setpoint") == "21"
    assert mq.last("/heating_on") == "0"


def test_setpoint_accepted_when_unit_running(env):
    b, cloud, mq = env(heat_setpoint_min=16, heat_setpoint_max=28)
    cloud.raw["zoneStatus"][0].update(operationStatus=1, heatSet=21)
    run(b.run_command(app.Command("heating_setpoint", "22")))
    assert result(mq)["result"] in ("ok", "ok_not_confirmed")


# ---- 2.0.0: display language and error summary during normal polling ----
def test_french_display_texts():
    assert app.error_summary(None, None, None, "fr") == "Aucune erreur"
    assert app.error_summary("H99", "Test", "2026-11-15T10:32:00+01:00", "fr") == "H99 – Test (depuis 15.11 10:32)"
    p = app.build_payload(FakeDevice(FakeClient()), RAW, 1, "fr")
    assert p["error_active_text"] == "Non"


def test_language_option_validated(monkeypatch):
    monkeypatch.setenv("AQUAREA_LANGUAGE", "fr")
    assert app.Config.from_env().language == "fr"
    monkeypatch.setenv("AQUAREA_LANGUAGE", "de")
    with pytest.raises(ValueError):
        app.Config.from_env()
    monkeypatch.delenv("AQUAREA_LANGUAGE")
    assert app.Config.from_env().language == "en"


def test_poll_publishes_error_summary(poll):
    b, client, mq, delays, _ = poll(["ok"])
    run(b.poll_loop())
    assert mq.last("/error_summary") == "No error"


# --- 2.2.0: consumption and cost of the last completed hour -------------------------------
class HourClient:
    """Cloud answering the DAY report asked for the date of the hour that just ended."""

    def __init__(self, buckets, fail=None):
        self.buckets, self.fail, self.calls = buckets, fail, []

    async def get_device_consumption_report(self, long_id, kind, date):
        self.calls.append((long_id, kind, date))
        if self.fail:
            raise self.fail
        return ConsumptionReport.from_dict({"historyDataList": self.buckets})


def hour_bucket(when, heat=0.0, tank=0.0, heat_cost=0.0, tank_cost=0.0, future=False):
    d = {"heatConsumption": heat, "coolConsumption": 0, "tankConsumption": tank,
         "heatCost": heat_cost, "coolCost": 0, "tankCost": tank_cost, "dataTime": when}
    if not future:
        d["outdoorTemp"] = 3
    return d


def test_previous_hour_label():
    assert app.previous_hour_label(dt.datetime(2026, 12, 12, 4, 7)) == "20261212 03"
    assert app.previous_hour_label(dt.datetime(2026, 12, 12, 0, 24)) == "20261211 23"  # midnight: previous day
    assert app.previous_hour_label(dt.datetime(2027, 1, 1, 0, 5)) == "20261231 23"


def test_hour_due():
    cfg = app.Config(username="u", password="p")
    now = dt.datetime(2026, 12, 12, 4, 7)
    assert app.hour_due(cfg, now, None) is True
    assert app.hour_due(cfg, now, "20261212 02") is True
    assert app.hour_due(cfg, now, "20261212 03") is False  # already published
    assert app.hour_due(cfg, dt.datetime(2026, 12, 12, 4, 4), None) is False  # wait a few minutes
    off = app.Config(username="u", password="p", hourly_energy=False)
    assert app.hour_due(off, now, None) is False


def test_publish_last_hour_topics():
    mq = FakeMqtt()
    client = HourClient([hour_bucket("20261212 02", 0.1), hour_bucket("20261212 03", 0.25, 0.75, 5.0, 15.0)])
    label = run(app.publish_last_hour(mq, "aquarea", client, FakeDevice(FakeClient()), "DEV1",
                                      now=dt.datetime(2026, 12, 12, 4, 7)))
    assert label == "20261212 03"
    assert client.calls == [("DEV1", DateType.DAY, "20261212")]
    assert mq.last("/energy_hour/heat") == "0.25" and mq.last("/energy_hour/tank") == "0.75"
    assert mq.last("/energy_hour/total") == "1.0" and mq.last("/energy_hour/cool") == "0.0"
    assert mq.last("/energy_hour/heat_cost") == "5.0" and mq.last("/energy_hour/tank_cost") == "15.0"
    assert mq.last("/energy_hour/total_cost") == "20.0"
    assert mq.last("/energy_hour/period") == "2026-12-12 03:00-04:00"
    assert all(t.startswith("aquarea/DEV1/energy_hour/") for t, _, _ in mq.sent)
    assert all(retain is False for _, _, retain in mq.sent)  # never retained


def test_publish_last_hour_cost_divisor_and_precision():
    mq = FakeMqtt()
    client = HourClient([hour_bucket("20261212 03", 0.0123, 0.5, 1.25, 3.5)])
    run(app.publish_last_hour(mq, "aquarea", client, FakeDevice(FakeClient()), "DEV1",
                              now=dt.datetime(2026, 12, 12, 4, 7), cost_divisor=100))
    assert mq.last("/energy_hour/heat") == "0.012"  # kWh: 3 decimals, never divided
    assert mq.last("/energy_hour/heat_cost") == "0.0125" and mq.last("/energy_hour/tank_cost") == "0.035"
    assert mq.last("/energy_hour/total_cost") == "0.0475"


def test_publish_last_hour_midnight_asks_for_the_previous_day():
    mq = FakeMqtt()
    client = HourClient([hour_bucket("20261211 23", 0.5, 0, 2.0, 0)])
    label = run(app.publish_last_hour(mq, "aquarea", client, FakeDevice(FakeClient()), "DEV1",
                                      now=dt.datetime(2026, 12, 12, 0, 8)))
    assert label == "20261211 23" and client.calls[0][2] == "20261211"
    assert mq.last("/energy_hour/period") == "2026-12-11 23:00-00:00"


def test_publish_last_hour_nothing_without_real_data():
    now = dt.datetime(2026, 12, 12, 4, 7)
    for buckets in ([], [hour_bucket("20261212 02", 1)], [hour_bucket("20261212 03", future=True)]):
        mq = FakeMqtt()
        label = run(app.publish_last_hour(mq, "aquarea", HourClient(buckets), FakeDevice(FakeClient()), "DEV1", now=now))
        assert label is None and mq.sent == []  # tried again at the next reading


def test_publish_last_hour_cloud_error_is_not_fatal_but_login_errors_are_raised():
    now = dt.datetime(2026, 12, 12, 4, 7)
    mq = FakeMqtt()
    assert run(app.publish_last_hour(mq, "aquarea", HourClient([], fail=RuntimeError("boom")),
                                     FakeDevice(FakeClient()), "DEV1", now=now)) is None
    with pytest.raises(AuthenticationError):
        run(app.publish_last_hour(mq, "aquarea", HourClient([], fail=AuthenticationError(None, "x")),
                                  FakeDevice(FakeClient()), "DEV1", now=now))


def test_last_hours_file_round_trip(tmp_path):
    path = str(tmp_path / "sub" / "last_hour")
    assert app.load_last_hours(path) == {}  # missing file
    app.save_last_hours(path, {"DEV1": "20261212 03"})
    assert app.load_last_hours(path) == {"DEV1": "20261212 03"}
    (tmp_path / "sub" / "last_hour").write_text("not json")
    assert app.load_last_hours(path) == {}  # corrupted file: start again, never crash
    (tmp_path / "sub" / "last_hour").write_text('["a"]')
    assert app.load_last_hours(path) == {}


def test_config_hourly_energy_from_env(monkeypatch):
    monkeypatch.delenv("AQUAREA_HOURLY_ENERGY", raising=False)
    monkeypatch.delenv("AQUAREA_HOUR_STATE_FILE", raising=False)
    cfg = app.Config.from_env()
    assert cfg.hourly_energy is True and cfg.hour_state_file == "/data/last_hour"
    monkeypatch.setenv("AQUAREA_HOURLY_ENERGY", "false")
    monkeypatch.setenv("AQUAREA_HOUR_STATE_FILE", "/tmp/x")
    cfg = app.Config.from_env()
    assert cfg.hourly_energy is False and cfg.hour_state_file == "/tmp/x"
