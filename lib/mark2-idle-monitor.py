#!/usr/bin/env python3
"""
lib/mark2-idle-monitor.py — Mark II screen blanking daemon.

Bug fix: after the combined.html architecture was removed, the kiosk opens
Home Assistant directly in Chromium and nothing ever called /screen-off —
the idle-timer JS only existed in dead templates (kiosk.html/face.html).
SCREEN_BLANK_SECONDS was read but never acted on, so the display stayed on
forever.

This daemon restores screen blanking server-side:

  - Watches all input devices (/dev/input/event*) for activity using pure
    stdlib (select + struct — no new dependencies). Touches, key presses and
    mouse movement count as activity; hardware volume buttons wake the screen.
  - After SCREEN_BLANK_SECONDS with no input → blanks the panel via
    mark2_display_power.py (wlopm on DSI-1, sysfs backlight fallback).
  - Any subsequent input event wakes the panel immediately.

Config:
  ~/.config/mark2/config          SCREEN_BLANK_SECONDS=300   (default)
                                  MARK2_DISPLAY=DSI-1        (optional override)
  /tmp/mark2-kiosk-config.json    screen_blank_seconds — written by
                                  face-event-bridge.py, lets HA change the
                                  timeout at runtime. Takes precedence when set.

  SCREEN_BLANK_SECONDS=0 disables blanking entirely.

Installed as a systemd user service: mark2-idle-monitor.service
"""
import glob
import json
import os
import select
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mark2_display_power import (screen_off, screen_on, screen_is_off,  # noqa: E402
                                 ensure_min_brightness)

CONFIG_FILE = os.path.expanduser('~/.config/mark2/config')
KIOSK_CONFIG_JSON = '/tmp/mark2-kiosk-config.json'
DEFAULT_TIMEOUT = 300          # seconds
POLL_INTERVAL = 5              # select() timeout — also used to rescan devices
RELOAD_INTERVAL = 30           # re-read config every N seconds

def log(msg):
    """Timestamped log line (systemd append: logging has no timestamps)."""
    print(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}', flush=True)


# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; }
# timeval is two longs (8 bytes each on 64-bit); the whole struct is padded.
_EVENT_FMT = 'llHHi'
try:
    EVENT_SIZE = struct.calcsize(_EVENT_FMT)
except TypeError:  # pragma: no cover — non-standard platform
    EVENT_SIZE = 24


def load_timeout():
    """Resolve SCREEN_BLANK_SECONDS. HA runtime config wins over the file."""
    timeout = DEFAULT_TIMEOUT

    # 1. Static config file
    try:
        with open(CONFIG_FILE) as f:
            for line in f:
                line = line.strip()
                if line.startswith('SCREEN_BLANK_SECONDS='):
                    timeout = int(line.split('=', 1)[1].strip('"\''))
    except Exception:
        pass

    # 2. Runtime config written by face-event-bridge.py (HA UI changes)
    try:
        with open(KIOSK_CONFIG_JSON) as f:
            data = json.load(f)
        val = data.get('screen_blank_seconds')
        if isinstance(val, (int, float)) and val >= 0:  # 0 = disabled
            timeout = int(val)
    except Exception:
        pass

    return max(0, timeout)


class InputWatcher:
    """select()-based watcher over /dev/input/event* devices.

    Devices are keyed by path so rescan() never re-opens an already-open
    device (re-opening every cycle leaked one fd per device per poll and
    eventually hit EMFILE — 'Too many open files').
    """

    def __init__(self):
        self.fds = {}    # device path -> file object
        self.last_activity = time.monotonic()

    def rescan(self):
        """Open any new input devices, drop closed ones. Cheap; called often."""
        current = set(glob.glob('/dev/input/event*'))
        # Drop fds whose device disappeared
        for path in list(self.fds):
            if not os.path.exists(path):
                try:
                    self.fds[path].close()
                except Exception:
                    pass
                del self.fds[path]
        for path in current - set(self.fds):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue  # not permitted / vanished — skip
            self.fds[path] = os.fdopen(fd, 'rb', buffering=0)

    def poll(self):
        """Return True if any input activity happened since last call."""
        if not self.fds:
            # No devices yet (boot race / permissions) — sleep instead of
            # busy-spinning; main() will rescan after this returns.
            time.sleep(POLL_INTERVAL)
            return False
        try:
            readable, _, _ = select.select(
                list(self.fds.values()), [], [], POLL_INTERVAL)
        except (OSError, ValueError):
            self.rescan()
            return False
        active = False
        for fobj in readable:
            try:
                data = fobj.read(4096)
            except (BlockingIOError, OSError):
                continue
            if not data:
                # Device vanished — drop it; rescan() will reopen if it returns
                for path, fo in list(self.fds.items()):
                    if fo is fobj:
                        try:
                            fo.close()
                        except Exception:
                            pass
                        del self.fds[path]
                continue
            # Any well-formed input event counts as activity. (We deliberately
            # count EV_SYN/EV_MSC too — simpler and harmless.)
            if len(data) >= EVENT_SIZE:
                active = True
        return active


def main():
    log('starting')
    if ensure_min_brightness():
        log('backlight was stuck dim at boot — restored to max')
    watcher = InputWatcher()
    watcher.rescan()

    timeout = load_timeout()
    log(f'SCREEN_BLANK_SECONDS={timeout} '
        f'({"disabled" if timeout <= 0 else str(timeout) + "s"})')

    # Sync with reality: if the panel is already blanked (e.g. we restarted
    # while idle-blanked), mark ourselves blanked so the first touch wakes it.
    blanked = screen_is_off()
    if blanked:
        log('display already off at startup — will wake on first input')
    last_reload = time.monotonic()

    while True:
        now = time.monotonic()

        # Periodic config reload (HA can change the timeout at runtime)
        if now - last_reload >= RELOAD_INTERVAL:
            new_timeout = load_timeout()
            if new_timeout != timeout:
                log(f'timeout changed {timeout} → {new_timeout}')
                timeout = new_timeout
                blanked = screen_is_off()  # re-sync with actual panel state
            last_reload = now

        active = watcher.poll()

        if active:
            watcher.last_activity = time.monotonic()
            if blanked:
                ok, method = screen_on()
                log(f'activity → screen-on via {method} (ok={ok})')
                blanked = not ok
            continue

        # Rescan for hotplugged devices once per select timeout
        watcher.rescan()

        if (timeout > 0 and not blanked
                and now - watcher.last_activity >= timeout):
            ok, method = screen_off()
            log(f'idle {int(now - watcher.last_activity)}s '
                f'→ screen-off via {method} (ok={ok})')
            if ok:
                blanked = True
            else:
                # Nothing worked (no wlopm, no writable backlight). Don't spin —
                # wait another full timeout before retrying.
                watcher.last_activity = now


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
