"""A webhook receiver for inkback events, standard library only.

    INKBACK_WEBHOOK_SECRET=change-me python examples/harnesses/webhook/receiver.py --port 8787

inkback.toml on the watching machine:

    [[hooks]]
    url = "http://localhost:8787/ink"
    secret_env = "INKBACK_WEBHOOK_SECRET"

Every POST is checked against X-Inkback-Signature-256 (HMAC-SHA256 of the raw body). Set SLACK_WEBHOOK_URL to
forward a one-line summary to a Slack channel; point the same hook at n8n, Zapier or Linear the same way.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer


def verify(secret: str, body: bytes, header: str | None) -> bool:
    want = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return bool(header) and hmac.compare_digest(want, header or "")


def summary(event: dict) -> str:
    if event.get("event") == "approved":
        return f"Approved: {event.get('note')} (round {event.get('round')})"
    lines = ", ".join(map(str, event.get("lines") or [])) or "no text lines"
    return f"New ink on {event.get('note')} (round {event.get('round')}): {event.get('new_strokes')} new strokes on lines {lines}"


class Handler(BaseHTTPRequestHandler):
    secret = os.environ.get("INKBACK_WEBHOOK_SECRET", "")

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.secret and not verify(self.secret, body, self.headers.get("X-Inkback-Signature-256")):
            self.send_response(401)
            self.end_headers()
            return
        event = json.loads(body)
        print(summary(event), flush=True)
        slack = os.environ.get("SLACK_WEBHOOK_URL")
        if slack:
            req = urllib.request.Request(slack, data=json.dumps({"text": summary(event)}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).close()  # noqa: S310
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    HTTPServer(("127.0.0.1", ap.parse_args().port), Handler).serve_forever()
