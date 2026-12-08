# nvfancurve

A small, fail-safe fan-curve daemon for NVIDIA GPUs on headless Linux servers.
No X server, no Coolbits, no dummy display plugs, no Python packages: one file
that talks to the driver's NVML library through `ctypes`, run by systemd.

Built for blower-style workstation cards (such as the RTX PRO 6000 Blackwell Max-Q)
in 24/7 rental or render servers, where the stock VBIOS fan curve is tuned for desk
acoustics and lets the GPU sit in the high 80s °C under sustained load.

## Results on an RTX PRO 6000 Blackwell Max-Q (300 W)

Two identical servers, same full load (GPU ~260–280 W plus CPU/RAM stress), case fans at 100 %,
room ~21 °C. Steady state = mean of the last 8 minutes of each step.

| GPU fan | GPU temp | GPU power | Throughput |
|---|---|---|---|
| Stock VBIOS curve (settles ~64 %) | 85.5 °C | 281 W | 100 % |
| Fixed 75 % | 77.5 °C | 263 W | 100 % |
| Fixed 90 % | 71.5 °C | 256 W | 100 % |
| Fixed 100 % | 68.8 °C | 253 W | 100 % |
| **nvfancurve (default curve)** | **71–73 °C** (peak 74) | 254–263 W | 100 % |

- Same performance at every setting: the cards were not throttling, so the gain is thermal
  headroom and component life, not speed.
- A cooler GPU drew 25–30 W less for the same work (less leakage).
- Diminishing returns past 90 %: 90→100 % bought only ~2.5 °C, so the default curve settles at 85–90 %.
- The daemon made 6 fan changes in 42 minutes of mixed load (no flapping).

## How it works

```
fan % = max( curve(temperature), power_floor(watts) )   →  100 % at emergency_c
```

| Default curve | | Default power floors | |
|---|---|---|---|
| ≤ 50 °C | 30 % | ≥ 200 W | at least 75 % |
| 60 °C | 50 % | ≥ 250 W | at least 85 % |
| 70 °C | 75 % | | |
| 75 °C | 90 % | | |
| ≥ 80 °C | 100 % | | |
| ≥ 85 °C | 100 % immediately (emergency) | | |

- **Power floor** ramps the fan as soon as a job starts, before the die heats up.
- **Hysteresis:** goes up immediately; comes down only after the temperature has fallen
  `hyst_c` (3 °C) and stayed there `down_hold_s` (30 s), judged against the peak power of the
  last 30 s, so bursty workloads don't make the fan hunt.
- Speeds are rounded **up** to 5 % steps and written only when they change.
- One persistent NVML handle polled every 2 s (no `nvidia-smi` subprocess loops).

### Fail-safes

| Situation | What happens |
|---|---|
| NVML read/write error | Fan forced to 100 %; after 30 errors in a row the daemon exits and systemd restarts it |
| Daemon stopped (`systemctl stop`) | Hands every fan back to the driver's automatic curve |
| Daemon crashes or is `kill -9`'d | systemd `ExecStopPost` runs `nvfancurve-ctl auto`, then restarts the daemon after 10 s (never gives up) |
| NVML call hangs (GPU firmware fault) | systemd watchdog (30 s) kills it, restores auto, restarts |
| Driver resets the fan policy | Detected every 60 s and re-applied |
| Fan not following its command | `fan_fault` state in the status file / monitoring |

Note: NVML's fan % is the *commanded* speed, so a seized fan is not visible there; it shows up as
temperature. Monitor GPU temperature too (the bundled Checkmk check warns at 80 °C, CRIT at 85 °C).

## Install

Requirements: Linux with the NVIDIA driver (`libnvidia-ml.so.1`), Python 3.10+, systemd, root.
The GPU must expose a controllable fan (`nvidia-smi --query-gpu=fan.speed` shows a %); passively
cooled server cards (fans = 0) are skipped.

```bash
git clone https://github.com/thetanishqrathore/nvfancurve.git
cd nvfancurve
sudo ./install.sh --start            # add --checkmk to install the Checkmk local check
```

Check it:

```bash
systemctl status nvfancurve
journalctl -u nvfancurve -f           # logs only on changes
nvfancurve-ctl status                 # speed / target / policy per fan
cat /run/nvfancurve/status.json
```

Remove it (fans go back to automatic control): `sudo ./uninstall.sh`

## Configure

Edit `/etc/nvfancurve.json` (keys you leave out use the defaults) and `sudo systemctl restart nvfancurve`.

```json
{
  "curve": [[50, 30], [60, 50], [70, 75], [75, 90], [80, 100]],
  "power_floors": [[200, 75], [250, 85]],
  "emergency_c": 85,
  "hyst_c": 3,
  "down_hold_s": 30,
  "name_match": ""
}
```

| Key | Default | Meaning |
|---|---|---|
| `curve` | see above | `[temp °C, fan %]` points, linear in between |
| `power_floors` | `[[200,75],[250,85]]` | `[watts, minimum fan %]` |
| `emergency_c` | 85 | at or above: 100 % immediately |
| `hyst_c` / `down_hold_s` | 3 / 30 | how much and how long the temperature must fall before slowing down |
| `power_window_s` | 30 | peak power over this window is used when slowing down |
| `step_pct` / `min_pct` | 5 / 30 | speed granularity and floor |
| `poll_s` | 2.0 | NVML poll interval |
| `name_match` | `""` | only control GPUs whose name contains this (empty = all GPUs with fans) |

**Tuning tip:** measure first. Hold the fan at fixed speeds under your real load
(`sudo systemctl stop nvfancurve; sudo nvfancurve-ctl 75`, then 90, then 100; ~15 min each)
and note where the temperature settles. Put the curve's upper points where you want to land,
and set the power floors to roughly the speed that holds your target at your typical load.

## Notes

- Fan control needs `CAP_SYS_ADMIN`, so processes in default Docker containers can't change it.
- Tested on Ubuntu 24.04, NVIDIA open kernel driver 595.x, RTX PRO 6000 Blackwell Max-Q.
  Other NVIDIA GPUs with NVML fan control (R535+) should work; please open an issue with results.
- Run `pytest` for the offline test suite (a scripted fake GPU covers the curve, hysteresis and
  every failure path).

## Credits

Ideas from [zmarty/nvidia-fan-control](https://github.com/zmarty/nvidia-fan-control) (NVML policy
restore) and the [GPU firmware crash write-up by Tyler Wall](https://tylerrwall.com/blog/gpu-firmware-crash)
(hysteresis band, 100 % on NVML failure).

## License

MIT
