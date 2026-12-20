#!/usr/bin/env python3
"""
lib/mark2_display_power.py — Mark II display power control (shared module).

Turns the Mark II touchscreen panel on/off. Used by:
  - mark2-httpd.py        (/screen-on and /screen-off endpoints)
  - mark2-idle-monitor.py (blank after SCREEN_BLANK_SECONDS of inactivity)

Why this exists (bug fix):
  The old code shelled out to `wlopm --off HDMI-A-1`, which was a no-op for
  two reasons: the Mark II panel is DSI-1, not HDMI-A-1, and wlopm was never
  installed by the setup scripts. This module:

    1. Detects the active output name (MARK2_DISPLAY env override, then
       weston-info probing; defaults to DSI-1 — the Mark II panel).
    2. Uses wlopm when available (preferred — proper Wayland DPMS).
    3. Falls back to sysfs backlight control (/sys/class/backlight/*) when
       wlopm is missing, so screen-off still works without it.

Install location on the device: ~/mark2_display_power.py (next to
mark2-httpd.py and mark2-idle-monitor.py).
"""
import glob
import os
import shutil
import subprocess

# Preferred output order — DSI-1 is the Mark II 800x480 touchscreen panel.
_OUTPUT_CANDIDATES = ("DSI-1", "DSI-2", "HDMI-A-1", "HDMI-A-2")

_display_cache = {"name": None}


def wayland_env():
    """Environment with a sane Wayland socket for subprocess calls."""
    return {
        **os.environ,
        'WAYLAND_DISPLAY': os.environ.get('WAYLAND_DISPLAY', 'wayland-1'),
        'XDG_RUNTIME_DIR': f'/run/user/{os.getuid()}',
    }


def detect_output():
    """Return the name of the output to control (e.g. 'DSI-1').

    Resolution order:
      1. $MARK2_DISPLAY if set (manual override).
      2. First candidate present in `weston-info` connected-output list.
      3. Fallback: DSI-1 (the Mark II panel — correct even if probing fails).
    """
    env_override = os.environ.get('MARK2_DISPLAY')
    if env_override:
        return env_override

    if _display_cache["name"]:
        return _display_cache["name"]

    detected = None
    try:
        out = subprocess.run(
            ['weston-info'], capture_output=True, text=True, timeout=5,
            env=wayland_env(),
        ).stdout
        # weston-info lists outputs like:  Outputs: DSI-1 connected ...
        for name in _OUTPUT_CANDIDATES:
            if name in out and 'connected' in out:
                detected = name
                break
    except Exception:
        pass

    result = detected or 'DSI-1'
    _display_cache["name"] = result
    return result


# Cache wlopm availability per process: this Weston build lacks
# wlr-output-power-management-v1, so retrying (and logging an error) every
# blank cycle is pure noise. Re-evaluated on each service restart.
_wlopm_state = {"checked": False, "works": False}


def _wlopm(action, output):
    """Try wlopm. Returns True on success."""
    if not shutil.which('wlopm'):
        return False
    if _wlopm_state["checked"] and not _wlopm_state["works"]:
        return False  # known broken on this Weston build — skip silently
    try:
        subprocess.run(
            ['wlopm', '--' + action, output],
            env=wayland_env(), timeout=10, check=True,
            capture_output=True,
        )
        _wlopm_state.update(checked=True, works=True)
        return True
    except Exception as exc:
        if not _wlopm_state["checked"]:
            print(f'[display-power] wlopm unavailable ({exc}); '
                  f'using sysfs backlight fallback')
        _wlopm_state.update(checked=True, works=False)
        return False


def _sysfs_backlights():
    return sorted(glob.glob('/sys/class/backlight/*'))


def _sysfs_set(power_on):
    """Fallback: control panel backlight via sysfs. Returns True on success.

    Saves/restores the previous brightness so wake-up restores the level
    that was in effect before blanking.
    """
    ok = False
    for dev in _sysfs_backlights():
        try:
            bpath = os.path.join(dev, 'brightness')
            if not os.access(bpath, os.W_OK):
                continue
            max_path = os.path.join(dev, 'max_brightness')
            with open(max_path) as f:
                max_brightness = int(f.read().strip())
            if power_on:
                saved_file = '/tmp/mark2-backlight-saved'
                brightness = 255
                if os.path.exists(saved_file):
                    try:
                        brightness = int(open(saved_file).read().strip())
                    except Exception:
                        brightness = max_brightness // 2 or 1
                    os.remove(saved_file)
                brightness = max(1, min(brightness, max_brightness))
            else:
                with open(bpath) as f:
                    current = int(f.read().strip())
                if current > 0:
                    with open('/tmp/mark2-backlight-saved', 'w') as f:
                        f.write(str(current))
                brightness = 0
            with open(bpath, 'w') as f:
                f.write(str(brightness))
            ok = True
        except Exception as exc:
            print(f'[display-power] sysfs {dev} failed: {exc}')
    return ok


def screen_is_off():
    """Best-effort: is the panel currently blanked?

    Checks sysfs backlight brightness — all readable backlights at 0 means
    off. Used by the idle monitor to sync state after a restart so it can
    still wake the panel on first touch.
    """
    readings = []
    for dev in _sysfs_backlights():
        try:
            with open(os.path.join(dev, 'brightness')) as f:
                readings.append(int(f.read().strip()))
        except Exception:
            pass
    return bool(readings) and all(b == 0 for b in readings)


def ensure_min_brightness(fraction=0.25):
    """Restore full brightness if a backlight came up stuck dim at boot.

    The I2C panel backlight chip can retain a low PWM value across warm
    reboots, leaving the screen dim even through Plymouth. Backlights at 0
    are left alone (that is a deliberate blank). Returns True if fixed."""
    fixed = False
    for dev in _sysfs_backlights():
        try:
            with open(os.path.join(dev, 'brightness')) as f:
                cur = int(f.read().strip())
            with open(os.path.join(dev, 'max_brightness')) as f:
                max_b = int(f.read().strip())
            if 0 < cur < max_b * fraction:
                with open(os.path.join(dev, 'brightness'), 'w') as f:
                    f.write(str(max_b))
                fixed = True
        except Exception:
            pass
    return fixed


def screen_off():
    """Blank the display. Returns (ok, method) tuple."""
    output = detect_output()
    if _wlopm('off', output):
        return True, f'wlopm:{output}'
    if _sysfs_set(power_on=False):
        return True, 'sysfs-backlight'
    return False, 'none'


def screen_on():
    """Un-blank the display. Returns (ok, method) tuple."""
    output = detect_output()
    if _wlopm('on', output):
        return True, f'wlopm:{output}'
    if _sysfs_set(power_on=True):
        return True, 'sysfs-backlight'
    return False, 'none'


if __name__ == '__main__':
    # Manual test hook: python3 mark2_display_power.py off|on|status
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if cmd == 'off':
        print(screen_off())
    elif cmd == 'on':
        print(screen_on())
    elif cmd == 'is-off':
        print(screen_is_off())
    else:
        print('output:', detect_output())
        print('wlopm available:', bool(shutil.which('wlopm')))
        print('backlights:', _sysfs_backlights() or 'none')
        print('screen off:', screen_is_off())
