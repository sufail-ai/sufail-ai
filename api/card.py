"""Vercel serverless endpoint serving live SVG cards for the sufail-ai profile."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    from scripts import update_profile as up
except ModuleNotFoundError:
    _root = str(Path(__file__).resolve().parent.parent)
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from scripts import update_profile as up

ROOT_DIR = Path(__file__).resolve().parent.parent
CACHE_TTL_SECONDS = 60.0
VALID_CARDS = {"activity", "rhythm", "achievements", "stack", "languages"}

_CACHE_LOCK = threading.Lock()
_CACHE_TS: float = 0.0
_CACHE_DATA: dict[str, Any] | None = None


def _get_live_data(force_refresh: bool = False) -> dict[str, Any]:
    global _CACHE_TS, _CACHE_DATA
    now = time.monotonic()
    with _CACHE_LOCK:
        if not force_refresh and _CACHE_DATA is not None and (now - _CACHE_TS) < CACHE_TTL_SECONDS:
            return _CACHE_DATA

    try:
        fresh: dict[str, Any] = up.generate_cards(include_stack=False)
        with _CACHE_LOCK:
            _CACHE_DATA = fresh
            _CACHE_TS = time.monotonic()
        return fresh
    except Exception:
        with _CACHE_LOCK:
            if _CACHE_DATA is not None:
                return _CACHE_DATA
        raise


def _disk_fallback(card_type: str) -> str | None:
    path = ROOT_DIR / "assets" / f"{card_type}.svg"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return None


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        raw_type = (params.get("type", ["activity"])[0] or "activity").strip().lower()
        card_type = raw_type.removesuffix(".svg")

        if card_type == "health":
            try:
                data = _get_live_data()
                body = json.dumps({"ok": True, "meta": data["meta"]}).encode("utf-8")
                self._send_bytes(200, body, "application/json; charset=utf-8", "no-store")
            except Exception as exc:
                body = json.dumps({"ok": False, "error": type(exc).__name__}).encode("utf-8")
                self._send_bytes(500, body, "application/json; charset=utf-8", "no-store")
            return

        if card_type not in VALID_CARDS:
            body = json.dumps({"error": "Unsupported card type"}).encode("utf-8")
            self._send_bytes(400, body, "application/json; charset=utf-8", "no-store")
            return

        if card_type == "stack":
            svg_text = up.render_stack_svg()
            self._send_bytes(
                200,
                svg_text.encode("utf-8"),
                "image/svg+xml; charset=utf-8",
                "public, max-age=3600, s-maxage=3600, stale-while-revalidate=86400",
            )
            return

        try:
            data = _get_live_data()
            svgs: dict[str, str] = data["svgs"]
            svg_text = svgs[card_type]
            cache_header = "public, max-age=60, s-maxage=60, stale-while-revalidate=300"
        except Exception:
            fallback = _disk_fallback(card_type)
            if fallback is None:
                body = json.dumps({"error": "Failed to render card"}).encode("utf-8")
                self._send_bytes(503, body, "application/json; charset=utf-8", "no-store")
                return
            svg_text = fallback
            cache_header = "public, max-age=30, s-maxage=30"

        self._send_bytes(200, svg_text.encode("utf-8"), "image/svg+xml; charset=utf-8", cache_header)

    def _send_bytes(self, status: int, body: bytes, content_type: str, cache_control: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return
