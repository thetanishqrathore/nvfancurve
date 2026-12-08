"""Offline tests for nvfancurve using a scripted fake NVML. Run: pytest -q"""
import json

import pytest

import nvfancurve as g


class FakeNvml:
    """Scripted GPU: one temp/power sample per loop; errors raise NvmlError."""

    def __init__(self, temps, powers=None, read_errors=(), fan_lag=None, policy_resets=(), fans=1,
                 name="NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition"):
        self.temps = list(temps)
        self.powers = list(powers or [100] * len(self.temps))
        self.read_errors = set(read_errors)
        self.fan_lag = fan_lag
        self.policy_resets = set(policy_resets)
        self.fans, self.name = fans, name
        self.i = -1
        self.speed = 30
        self.policy_val = g.POLICY_AUTO
        self.writes = []
        self.auto_restores = 0
        self.shut = False

    def init(self): pass
    def shutdown(self): self.shut = True

    def devices(self):
        return [{"h": "h0", "name": self.name, "uuid": "GPU-test-0000-1111", "fans": self.fans}]

    def temp(self, h):
        self.i += 1
        if self.i in self.read_errors:
            raise g.NvmlError("simulated GSP timeout")
        return self.temps[min(self.i, len(self.temps) - 1)]

    def power(self, h): return self.powers[min(self.i, len(self.powers) - 1)]
    def fan(self, h, f): return self.fan_lag if self.fan_lag is not None else self.speed

    def policy(self, h, f):
        if self.i in self.policy_resets:
            self.policy_val = g.POLICY_AUTO
        return self.policy_val

    def set_speed(self, h, f, pct):
        self.policy_val, self.speed = g.POLICY_MANUAL, pct
        self.writes.append(pct)

    def set_auto(self, h, f):
        self.policy_val, self.speed = g.POLICY_AUTO, 30
        self.auto_restores += 1


def cfg(tmp_path, **over):
    c = dict(g.DEFAULTS, status_path=str(tmp_path / "status.json"))
    c.update(over)
    return c


def run_fake(nv, c, loops):
    t = {"now": 0.0}
    g.run(nv, c, clock=lambda: t["now"], sleep=lambda s: t.__setitem__("now", t["now"] + s), max_loops=loops)


# ------------------------------------------------------------------ pure curve
@pytest.mark.parametrize("temp,expected", [(20, 30), (50, 30), (55, 40), (60, 50), (70, 75),
                                           (75, 90), (80, 100), (95, 100)])
def test_curve_points(temp, expected):
    assert g.curve_pct(temp, g.DEFAULTS["curve"]) == pytest.approx(expected)


def test_quantise_rounds_up_and_clamps():
    assert g.quantise(71, 5) == 75
    assert g.quantise(75, 5) == 75
    assert g.quantise(10, 5) == 30
    assert g.quantise(140, 5) == 100


def test_power_floor_applies_before_temperature_rises():
    assert g.raw_target(45, 280, g.DEFAULTS) == 85
    assert g.raw_target(45, 210, g.DEFAULTS) == 75
    assert g.raw_target(45, 100, g.DEFAULTS) == 30


def test_emergency_is_100():
    assert g.raw_target(85, 0, g.DEFAULTS) == 100


def test_full_load_operating_point():
    # measured: 90 % blower holds ~71-72 C at ~255 W on an RTX PRO 6000 Max-Q
    assert g.raw_target(72, 255, g.DEFAULTS) >= 85


# ------------------------------------------------------------------ hysteresis
def test_goes_up_immediately_and_down_only_after_hold():
    c = g.Controller(dict(g.DEFAULTS))
    assert c.decide(0, 76, 260) == 95
    c.current = 95
    assert c.decide(2, 74, 260) == 95           # inside the 3 C band
    assert c.decide(4, 70, 260) == 95           # lower candidate, hold timer starts
    assert c.decide(20, 70, 260) == 95
    assert c.decide(34, 70, 260) == 85          # held 30 s -> step down (power floor 85)
    c.current = 85
    assert c.decide(40, 60, 20) == 85           # power window still remembers 260 W
    assert c.decide(80, 55, 20) == 85           # window cleared; hold starts
    assert c.decide(110, 55, 20) == 50          # 55+3 = 58 C -> 46 % -> 50


def test_no_flapping_on_noisy_temperature():
    c = g.Controller(dict(g.DEFAULTS))
    c.current = c.decide(0, 72, 150)
    seen = {c.current}
    for i, t in enumerate([71, 73, 72, 71, 73, 72, 71, 73] * 5):
        c.current = c.decide(2 * (i + 1), t, 150)
        seen.add(c.current)
    assert len(seen) <= 2, seen


# ------------------------------------------------------------------ main loop
def test_writes_only_on_change_and_restores_auto(tmp_path):
    nv = FakeNvml(temps=[40] * 5 + [76] * 10)
    run_fake(nv, cfg(tmp_path), loops=15)
    assert nv.writes == [30, 95]
    assert nv.auto_restores == 1 and nv.policy_val == g.POLICY_AUTO and nv.shut


def test_read_error_forces_100_then_recovers(tmp_path):
    nv = FakeNvml(temps=[60] * 10, read_errors={3})
    run_fake(nv, cfg(tmp_path), loops=10)
    assert 100 in nv.writes
    assert nv.auto_restores == 1


def test_persistent_errors_exit_and_still_restore_auto(tmp_path):
    nv = FakeNvml(temps=[60] * 50, read_errors=set(range(2, 50)))
    with pytest.raises(SystemExit):
        run_fake(nv, cfg(tmp_path, max_errors=5), loops=50)
    assert nv.auto_restores == 1 and nv.policy_val == g.POLICY_AUTO


def test_implausible_temperature_treated_as_error(tmp_path):
    nv = FakeNvml(temps=[60, 60, 0, 60])
    run_fake(nv, cfg(tmp_path), loops=4)
    assert 100 in nv.writes


def test_write_error_tries_100_and_keeps_running(tmp_path):
    class Flaky(FakeNvml):
        def set_speed(self, h, f, pct):
            if self.i == 6 and pct != 100:
                raise g.NvmlError("simulated set failure")
            super().set_speed(h, f, pct)

    nv = Flaky(temps=[40] * 6 + [78] * 10)
    run_fake(nv, cfg(tmp_path), loops=16)
    assert 100 in nv.writes and nv.auto_restores == 1


def test_finally_survives_non_nvml_exception(tmp_path):
    class Broken(FakeNvml):
        def set_auto(self, h, f):
            raise UnicodeDecodeError("utf-8", b"", 0, 1, "bad")

    nv = Broken(temps=[60] * 3)
    run_fake(nv, cfg(tmp_path), loops=3)
    assert nv.shut


def test_policy_reset_is_reasserted(tmp_path):
    nv = FakeNvml(temps=[65] * 40, policy_resets={30})  # loop 30 = t 60 s, when the check runs
    run_fake(nv, cfg(tmp_path, reassert_s=60), loops=40)
    assert nv.writes.count(nv.writes[0]) >= 2


def test_fan_fault_detected_in_status(tmp_path):
    c = cfg(tmp_path)
    nv = FakeNvml(temps=[78] * 30, fan_lag=40)
    run_fake(nv, c, loops=25)
    assert json.load(open(c["status_path"]))["gpus"][0]["state"] == "fan_fault"


def test_status_file_contents(tmp_path):
    c = cfg(tmp_path)
    nv = FakeNvml(temps=[70] * 3, powers=[255] * 3)
    run_fake(nv, c, loops=3)
    s = json.load(open(c["status_path"]))["gpus"][0]
    assert s["temp_c"] == 70 and s["fan_target"] == 85 and s["state"] == "ok"


def test_name_match_filters_gpus(tmp_path):
    nv = FakeNvml(temps=[60] * 3, name="NVIDIA L40S")
    with pytest.raises(SystemExit):
        run_fake(nv, cfg(tmp_path, name_match="RTX PRO 6000"), loops=3)


def test_gpu_without_fans_is_skipped(tmp_path):
    nv = FakeNvml(temps=[60] * 3, fans=0)
    with pytest.raises(SystemExit):
        run_fake(nv, cfg(tmp_path), loops=3)


def test_config_file_overrides_defaults(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"curve": [[70, 80], [40, 30]], "emergency_c": 90}))
    c = g.load_cfg(str(p))
    assert c["curve"] == [[40, 30], [70, 80]] and c["emergency_c"] == 90 and c["hyst_c"] == 3


def test_config_rejects_out_of_range_curve(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"curve": [[40, 10], [70, 80]]}))
    with pytest.raises(SystemExit):
        g.load_cfg(str(p))
