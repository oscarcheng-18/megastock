"""Vercel Python Serverless Function entrypoint for 台股選股小幫手."""

import os
import sys
import urllib.parse

# Ensure project root modules (db, data_fetcher, server) are importable
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Mark Vercel environment before importing db so SQLite uses /tmp
os.environ.setdefault("VERCEL", "1")

import db  # noqa: E402
from server import AppHandler  # noqa: E402

db.init_db()


class handler(AppHandler):
    def _normalize_vercel_path(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        subpath = None
        remaining = []
        for k, v in params:
            if k == "__path" and subpath is None:
                subpath = v
            else:
                remaining.append((k, v))
        if subpath is not None:
            clean = subpath.lstrip("/")
            new_path = f"/api/{clean}" if clean else "/api"
            new_qs = urllib.parse.urlencode(remaining)
            self.path = f"{new_path}?{new_qs}" if new_qs else new_path

    def do_GET(self):
        self._normalize_vercel_path()
        return super().do_GET()

    def do_POST(self):
        self._normalize_vercel_path()
        return super().do_POST()

    def do_DELETE(self):
        self._normalize_vercel_path()
        return super().do_DELETE()
