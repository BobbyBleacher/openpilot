#!/usr/bin/env python3

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse
import shutil

ROOT = Path(__file__).resolve().parent

FILES = {
    "/": (ROOT / "radar.html", "text/html"),
    "/radar.html": (ROOT / "radar.html", "text/html"),
    "/radar_history.jsonl": (Path("/data/radar_history.jsonl"), "text/plain"),
    "/radar_faults.jsonl": (Path("/data/radar_faults.jsonl"), "text/plain"),
}


class Handler(BaseHTTPRequestHandler):
    def serve_file(self, head_only=False):
        path = urlparse(self.path).path

        if path not in FILES:
            self.send_error(404)
            return

        file, content_type = FILES[path]

        if not file.is_file():
            self.send_error(404)
            return

        try:
            with file.open("rb") as f:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                if not head_only:
                    shutil.copyfileobj(f, self.wfile, 65536)

        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.serve_file()

    def do_HEAD(self):
        self.serve_file(head_only=True)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8082), Handler).serve_forever()