#!/usr/bin/env python3
"""Preview yashhooda.ai's data dashboards locally against freshly built gold
JSON, with no Vercel and no publish.

Serves the site repo's static files and answers the read-only /api routes
that just return a gold file (/api/climate, /api/co2, /api/hurricanes,
/api/sealevel). Every other /api route (GET or POST) returns 404 quietly, so
chat, Strava and the other live panels stay empty in the preview.

    python scripts/preview_site.py                      # gold from this repo
    python scripts/preview_site.py --gold-dir /tmp/x    # gold from a run's output
    python scripts/preview_site.py --site ../yashhooda --port 8787 --no-open

A gold file missing from --gold-dir falls back to the site repo's copy.
Binds to 127.0.0.1 only. Stdlib only."""
import argparse
import http.server
import json
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOLD = {
    "climate":    "public_data_climate_gold.json",
    "co2":        "public_data_co2_gold.json",
    "hurricanes": "public_data_hurricanes_gold.json",
    "sealevel":   "public_data_sealevel_gold.json",
}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--site", default=str(ROOT.parent / "yashhooda"),
                    help="path to the yashhooda site repo (default: ../yashhooda)")
    ap.add_argument("--gold-dir", default=str(ROOT),
                    help="where the gold JSON lives (default: this repo)")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--no-open", action="store_true", help="don't open a browser")
    a = ap.parse_args()

    site, gold_dir = Path(a.site).resolve(), Path(a.gold_dir).resolve()
    if not (site / "index.html").is_file():
        raise SystemExit(f"no index.html in {site}; pass --site /path/to/yashhooda")

    def gold_path(name):
        for d in (gold_dir, site):
            p = d / GOLD[name]
            if p.is_file():
                return p
        return None

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kw):
            super().__init__(*args, directory=str(site), **kw)

        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.startswith("/api/"):
                name = path[len("/api/"):]
                p = gold_path(name) if name in GOLD else None
                if p is None:
                    return self._json(404, {"error": f"{path} isn't served by the local preview"})
                return self._json(200, p.read_bytes(), raw=True)
            return super().do_GET()

        def do_POST(self):
            # The page pings write endpoints (/api/views etc.). Not served here.
            return self._json(404, {"error": f"{self.path} isn't served by the local preview"})

        def _json(self, code, body, raw=False):
            data = body if raw else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            # Only the gold routes are worth a line; the site's other /api calls
            # (Strava, flights, views…) 404 here by design.
            name = self.path.split("?", 1)[0][len("/api/"):].rstrip("/")
            if self.path.startswith("/api/") and name in GOLD:
                super().log_message(fmt, *args)

    url = f"http://127.0.0.1:{a.port}/#climate"
    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            # The browser closing a connection mid-transfer (reload, navigating
            # away) is normal, not a server error — don't print a traceback.
            if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    srv = Server(("127.0.0.1", a.port), Handler)
    for name in GOLD:
        p = gold_path(name)
        print(f"   /api/{name:<10} ← {p if p else 'missing (section will show its fallback)'}")
    print(f">> preview at {url}  (Ctrl-C to stop)")
    if not a.no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n>> preview stopped")


if __name__ == "__main__":
    main()
