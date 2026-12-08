#!/usr/bin/python3 -I
"""nvfancurve: a small, fail-safe NVML fan-curve daemon for headless NVIDIA GPUs.

Fan % = max(temperature curve, power floor), with an emergency 100 % above EMERGENCY_C.

  - goes up at once; comes down only when the temperature has fallen HYST_C below the
    point that set the current speed AND has stayed lower for DOWN_HOLD_S
  - the power floor for coming down uses the max power of the last POWER_WINDOW_S
  - speeds are quantised to STEP_PCT and written only when the target changes
  - any NVML error -> 100 %; MAX_ERRORS in a row -> exit 1 (systemd restores the
    driver's automatic fan control and restarts the daemon)
  - re-applies its setting every REASSERT_S if the driver reset the fan policy
  - SIGTERM/SIGINT -> hands the fans back to the VBIOS curve; the systemd unit does it
    again in ExecStopPost after a crash, kill -9 or watchdog kill
  - logs only on changes; writes a status JSON for monitoring

Requires root (NVML fan control needs CAP_SYS_ADMIN). No X server, no Coolbits, no
third-party Python packages: it talks to libnvidia-ml.so.1 through ctypes.
"""
from __future__ import annotations

import collections
import ctypes as C
import json
import os
import signal
import socket
import sys
import time
from typing import Any, Callable

DEFAULTS: dict[str, Any] = {
    "curve": [[50, 30], [60, 50], [70, 75], [75, 90], [80, 100]],  # [temp C, fan %]
    "power_floors": [[200, 75], [250, 85]],                         # [watts, min fan %]
    "emergency_c": 85,
    "hyst_c": 3,
    "down_hold_s": 30,
    "power_window_s": 30,
    "step_pct": 5,
    "min_pct": 30,
    "poll_s": 2.0,
    "max_errors": 30,
    "reassert_s": 60,
    "fan_fault_pct": 15,
    "fan_fault_s": 30,
    "name_match": "",          # substring of the GPU name; "" = every GPU with a fan
    "status_path": "/run/nvfancurve/status.json",
    "summary_s": 1800,
}
CONFIG_PATH = os.environ.get("NVFANCURVE_CONFIG", "/etc/nvfancurve.json")
POLICY_AUTO, POLICY_MANUAL = 0, 1


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- NVML (ctypes)
class NvmlError(Exception):
    pass


class Nvml:
    """Minimal NVML binding with explicit, 64-bit-safe signatures."""

    def __init__(self) -> None:
        self.n = C.CDLL("libnvidia-ml.so.1")
        self.n.nvmlErrorString.restype = C.c_char_p
        self.n.nvmlErrorString.argtypes = [C.c_int]
        vp, u, pu = C.c_void_p, C.c_uint, C.POINTER(C.c_uint)
        sigs = {
            "nvmlInit_v2": [], "nvmlShutdown": [],
            "nvmlDeviceGetCount_v2": [pu],
            "nvmlDeviceGetHandleByIndex_v2": [u, C.POINTER(vp)],
            "nvmlDeviceGetName": [vp, C.c_char_p, u],
            "nvmlDeviceGetUUID": [vp, C.c_char_p, u],
            "nvmlDeviceGetNumFans": [vp, pu],
            "nvmlDeviceGetTemperature": [vp, u, pu],
            "nvmlDeviceGetPowerUsage": [vp, pu],
            "nvmlDeviceGetFanSpeed_v2": [vp, u, pu],
            "nvmlDeviceGetFanControlPolicy_v2": [vp, u, pu],
            "nvmlDeviceSetFanControlPolicy": [vp, u, u],
            "nvmlDeviceSetFanSpeed_v2": [vp, u, u],
            "nvmlDeviceSetDefaultFanSpeed_v2": [vp, u],
        }
        for name, args in sigs.items():
            fn = getattr(self.n, name)
            fn.argtypes, fn.restype = args, C.c_int

    def _ck(self, rc: int, what: str) -> None:
        if rc != 0:
            raise NvmlError(f"{what}: {self.n.nvmlErrorString(rc).decode(errors='replace')} ({rc})")

    def init(self) -> None:
        self._ck(self.n.nvmlInit_v2(), "init")

    def shutdown(self) -> None:
        self.n.nvmlShutdown()

    def devices(self) -> list[dict[str, Any]]:
        c = C.c_uint()
        self._ck(self.n.nvmlDeviceGetCount_v2(C.byref(c)), "count")
        out = []
        for i in range(c.value):
            h = C.c_void_p()
            self._ck(self.n.nvmlDeviceGetHandleByIndex_v2(i, C.byref(h)), "handle")
            name, uuid = C.create_string_buffer(96), C.create_string_buffer(96)
            self._ck(self.n.nvmlDeviceGetName(h, name, 96), "name")
            self._ck(self.n.nvmlDeviceGetUUID(h, uuid, 96), "uuid")
            nf = C.c_uint()
            self._ck(self.n.nvmlDeviceGetNumFans(h, C.byref(nf)), "numFans")
            out.append({"h": h, "name": name.value.decode(), "uuid": uuid.value.decode(), "fans": nf.value})
        return out

    def temp(self, h: Any) -> int:
        t = C.c_uint()
        self._ck(self.n.nvmlDeviceGetTemperature(h, 0, C.byref(t)), "temp")
        return t.value

    def power(self, h: Any) -> float:
        p = C.c_uint()
        self._ck(self.n.nvmlDeviceGetPowerUsage(h, C.byref(p)), "power")
        return p.value / 1000

    def fan(self, h: Any, f: int) -> int:
        s = C.c_uint()
        self._ck(self.n.nvmlDeviceGetFanSpeed_v2(h, f, C.byref(s)), "fanSpeed")
        return s.value

    def policy(self, h: Any, f: int) -> int:
        p = C.c_uint()
        self._ck(self.n.nvmlDeviceGetFanControlPolicy_v2(h, f, C.byref(p)), "policy")
        return p.value

    def set_speed(self, h: Any, f: int, pct: int) -> None:
        self._ck(self.n.nvmlDeviceSetFanControlPolicy(h, f, POLICY_MANUAL), "setPolicy manual")
        self._ck(self.n.nvmlDeviceSetFanSpeed_v2(h, f, int(pct)), "setSpeed")

    def set_auto(self, h: Any, f: int) -> None:
        try:
            self._ck(self.n.nvmlDeviceSetDefaultFanSpeed_v2(h, f), "setDefault")
        finally:
            self._ck(self.n.nvmlDeviceSetFanControlPolicy(h, f, POLICY_AUTO), "setPolicy auto")


# ---------------------------------------------------------------- curve logic (pure)
def curve_pct(temp: float, curve: list[list[float]]) -> float:
    """Linear interpolation over [temp, pct] points, clamped at both ends."""
    if temp <= curve[0][0]:
        return curve[0][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if temp <= t1:
            return p0 + (p1 - p0) * (temp - t0) / (t1 - t0)
    return curve[-1][1]


def floor_pct(power: float, floors: list[list[float]]) -> float:
    return max([p for w, p in floors if power >= w], default=0)


def quantise(pct: float, step: int, lo: int = 30) -> int:
    q = -(-pct // step) * step  # round up to the next step
    return int(max(lo, min(100, q)))


def raw_target(temp: float, power: float, cfg: dict[str, Any]) -> int:
    if temp >= cfg["emergency_c"]:
        return 100
    want = max(curve_pct(temp, cfg["curve"]), floor_pct(power, cfg["power_floors"]))
    return quantise(want, cfg["step_pct"], cfg["min_pct"])


class Controller:
    """Hysteresis state for one GPU."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.current: int | None = None
        self.lower_since: float | None = None
        self.powers: collections.deque[tuple[float, float]] = collections.deque()

    def decide(self, now: float, temp: float, power: float) -> int:
        cfg = self.cfg
        self.powers.append((now, power))
        while self.powers and self.powers[0][0] < now - cfg["power_window_s"]:
            self.powers.popleft()
        up = raw_target(temp, power, cfg)
        if self.current is None or up >= self.current:
            self.lower_since = None
            return up
        down = raw_target(temp + cfg["hyst_c"], max(p for _, p in self.powers), cfg)
        if down >= self.current:
            self.lower_since = None
            return self.current
        if self.lower_since is None:
            self.lower_since = now
        if now - self.lower_since >= cfg["down_hold_s"]:
            self.lower_since = None
            return down
        return self.current


# ---------------------------------------------------------------- systemd + status
def sd_notify(msg: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def write_status(path: str, data: dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def load_cfg(path: str = CONFIG_PATH) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))
    cfg["curve"] = sorted(cfg["curve"])
    if not all(cfg["min_pct"] <= p <= 100 for _, p in cfg["curve"]):
        raise SystemExit("nvfancurve: curve fan % must be between min_pct and 100")
    return cfg


# ---------------------------------------------------------------- main loop
def _force_100(nv: Any, g: dict[str, Any]) -> None:
    try:
        for f in range(g["fans"]):
            nv.set_speed(g["h"], f, 100)
        g["ctl"].current, g["ctl"].lower_since = 100, None
    except NvmlError as e:
        log(f"{g['uuid']}: cannot set 100%: {e}")


def run(nv: Any, cfg: dict[str, Any], clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep, max_loops: int | None = None) -> None:
    nv.init()
    gpus = [g for g in nv.devices() if cfg["name_match"] in g["name"] and g["fans"] > 0]
    if not gpus:
        raise SystemExit("nvfancurve: no matching GPU with a controllable fan")
    for g in gpus:
        g.update(ctl=Controller(cfg), errors=0, fault_since=None, state="ok")
        log(f"attached {g['name']} {g['uuid']} fans={g['fans']}")

    stop = {"flag": False}

    def on_signal(_signum: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    sd_notify("READY=1")
    last_reassert = last_summary = clock()
    loops = 0
    try:
        while not stop["flag"]:
            now = clock()
            status: dict[str, Any] = {"ts": time.time(), "gpus": []}
            for g in gpus:
                h = g["h"]
                try:
                    temp, power = nv.temp(h), nv.power(h)
                    if not 0 < temp < 120:
                        raise NvmlError(f"implausible temperature {temp}")
                    target = g["ctl"].decide(now, temp, power)
                    if target != g["ctl"].current:
                        for f in range(g["fans"]):
                            nv.set_speed(h, f, target)
                        prev = g["ctl"].current if g["ctl"].current is not None else "-"
                        log(f"fan {prev}% -> {target}% (gpu {temp} C, {power:.0f} W)")
                        g["ctl"].current = target
                        g["fault_since"] = None
                    if now - last_reassert >= cfg["reassert_s"]:
                        for f in range(g["fans"]):
                            if nv.policy(h, f) != POLICY_MANUAL:
                                log(f"{g['uuid']} fan{f}: policy was reset, re-applying {target}%")
                                nv.set_speed(h, f, target)
                    actual = min(nv.fan(h, f) for f in range(g["fans"]))
                    g["errors"] = 0
                except NvmlError as e:
                    g["errors"] += 1
                    g["state"] = "nvml_error"
                    log(f"{g['uuid']}: NVML error #{g['errors']}: {e} -> 100%")
                    _force_100(nv, g)
                    if g["errors"] >= cfg["max_errors"]:
                        raise SystemExit(f"nvfancurve: {g['errors']} NVML errors in a row, exiting")
                    status["gpus"].append({"uuid": g["uuid"], "state": g["state"], "errors": g["errors"]})
                    continue

                if abs(actual - target) > cfg["fan_fault_pct"]:
                    g["fault_since"] = g["fault_since"] or now
                else:
                    g["fault_since"] = None
                fault = g["fault_since"] is not None and now - g["fault_since"] >= cfg["fan_fault_s"]
                state = "emergency" if temp >= cfg["emergency_c"] else "fan_fault" if fault else "ok"
                if state != g["state"]:
                    log(f"{g['uuid']}: state {g['state']} -> {state} (gpu {temp} C, fan {actual}%/{target}%)")
                    g["state"] = state
                status["gpus"].append({"uuid": g["uuid"], "name": g["name"], "state": state, "temp_c": temp,
                                       "power_w": round(power), "fan_target": target,
                                       "fan_actual": actual, "errors": 0})
            if now - last_reassert >= cfg["reassert_s"]:
                last_reassert = now
            if now - last_summary >= cfg["summary_s"]:
                last_summary = now
                log("summary: " + "; ".join(
                    f"{s['uuid'][-8:]} {s.get('temp_c')}C {s.get('fan_target')}% {s['state']}" for s in status["gpus"]))
            write_status(cfg["status_path"], status)
            sd_notify("WATCHDOG=1")
            loops += 1
            if max_loops and loops >= max_loops:
                break
            sleep(cfg["poll_s"])
    finally:
        for g in gpus:
            for f in range(g["fans"]):
                try:
                    nv.set_auto(g["h"], f)
                except Exception as e:  # never let one failure skip the other fans or shutdown
                    log(f"{g['uuid']}: restore auto failed: {e}")
        log("fan control handed back to the driver (auto)")
        sd_notify("STOPPING=1")
        nv.shutdown()


def main() -> None:
    if os.geteuid() != 0:
        sys.exit("nvfancurve: must run as root (NVML fan control needs CAP_SYS_ADMIN)")
    run(Nvml(), load_cfg())


if __name__ == "__main__":
    main()
