#!/usr/bin/env python3
"""
lib/mark2-httpd.py — Mark II backlight control server.

Minimal HTTP server on port 8088 for display power management.
Called by kiosk.sh at boot.

Endpoints:
  GET /screen-off  → turns off the DSI panel (see mark2_display_power.py)
  GET /screen-on   → turns on the DSI panel
  GET /sounds/<f>  → serves LVA sound files (used by HA action button)

The face overlay (face.html) reads /tmp/mark2-face-event.json directly
via file:// — no HTTP proxy needed for that.

Screen blanking is driven server-side by mark2-idle-monitor.py, which
watches input devices and calls the same power-control code after
SCREEN_BLANK_SECONDS of inactivity (default 300s = 5 min). face.html's
in-page timer also calls these endpoints when the overlay is enabled.

Bug fix notes:
  - Previously hardcoded `wlopm --off HDMI-A-1` — wrong output (the Mark II
    panel is DSI-1) and wlopm was not installed, so screen-off was a no-op.
    Output detection + wlopm/sysfs fallback now live in mark2_display_power.py.
"""
import http.server
import os
import sys

# mark2_display_power.py is installed next to this file (~/mark2_display_power.py)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mark2_display_power import screen_off, screen_on  # noqa: E402

PORT = 8088


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # silence access log

    def do_GET(self):
        path = self.path.split('?')[0]

        if path == '/screen-off':
            ok, method = screen_off()
            print(f'[httpd] screen-off via {method} (ok={ok})', flush=True)
            self._ok(200 if ok else 500)
            return

        if path == '/screen-on':
            ok, method = screen_on()
            print(f'[httpd] screen-on via {method} (ok={ok})', flush=True)
            self._ok(200 if ok else 500)
            return

        # LVA sound files via /sounds/<filename>
        # Used by the action button wake trigger in HA automations.
        if path.startswith('/sounds/'):
            fname = os.path.basename(path)
            fpath = os.path.expanduser(f'~/lva/sounds/{fname}')
            ext = fname.rsplit('.', 1)[-1].lower()
            ctype = {'flac': 'audio/flac', 'wav': 'audio/wav',
                     'mp3': 'audio/mpeg'}.get(ext, 'application/octet-stream')
            try:
                data = open(fpath, 'rb').read()
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(data)
            except FileNotFoundError:
                self.send_response(404)
                self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def _ok(self, code=200):
        self.send_response(code)
        self.send_header('Content-Length', '0')
        self.end_headers()


if __name__ == '__main__':
    server = http.server.HTTPServer(('127.0.0.1', PORT), Handler)
    print(f'mark2-httpd listening on http://127.0.0.1:{PORT}')
    server.serve_forever()