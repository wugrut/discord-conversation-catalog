"""LAN-accessible HTTP server and REST API for the Discord Conversation Catalog."""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from database import CatalogDatabase
from scanner import DiscordLocalScanner

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"
DEFAULT_DB_PATH = DATA_DIR / "catalog.db"
MAX_UPLOAD_BYTES = 250 * 1024 * 1024  # 250 MB


def detect_lan_ips() -> list[str]:
    """Return local LAN IPv4 addresses reachable from other machines on the network."""
    ips: list[str] = []
    # Primary outbound interface detection (does not send network packets)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        try:
            sock.connect(("8.8.8.8", 80))
            primary = sock.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
        finally:
            sock.close()
    except OSError:
        pass

    # Fallback: enumerate host addresses
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    return ips


class ScanManager:
    """Coordinates background scans and tracks live progress."""

    def __init__(self, db: CatalogDatabase, scanner: DiscordLocalScanner) -> None:
        self.db = db
        self.scanner = scanner
        self._lock = threading.Lock()
        self._running = False
        self._progress: dict[str, Any] = {}
        self._last_result: dict[str, Any] | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "progress": dict(self._progress),
                "last_result": self._last_result,
                "history": self.db.list_scan_history(limit=20),
            }

    def start_scan(self, paths: list[str]) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._progress = {
                "current_file": "Starting scan...",
                "files_scanned": 0,
                "conversations_found": 0,
                "messages_added": 0,
                "messages_skipped": 0,
                "paths_total": len(paths),
                "paths_done": 0,
            }

        thread = threading.Thread(target=self._run_worker, args=(paths,), daemon=True)
        thread.start()
        return True

    def _run_worker(self, paths: list[str]) -> None:
        results: list[dict[str, Any]] = []
        try:
            for idx, p in enumerate(paths):
                def on_progress(info: dict[str, Any], done_idx: int = idx) -> None:
                    with self._lock:
                        self._progress = {
                            **info,
                            "paths_total": len(paths),
                            "paths_done": done_idx,
                        }

                stats = self.scanner.scan_path(p, progress_cb=on_progress)
                results.append(stats.to_dict())
        finally:
            with self._lock:
                self._running = False
                self._last_result = {
                    "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "results": results,
                }


class CatalogAppContext:
    """Shared application state attached to the HTTP server."""

    def __init__(
        self,
        db: CatalogDatabase,
        host: str = "0.0.0.0",
        port: int = 8765,
        passcode: str = "",
        read_only: bool = False,
        uploads_dir: Path = UPLOADS_DIR,
    ) -> None:
        self.db = db
        self.scanner = DiscordLocalScanner(db)
        self.scan_manager = ScanManager(db, self.scanner)
        self.host = host
        self.port = port
        self.passcode = passcode.strip()
        self.read_only = read_only
        self.uploads_dir = Path(uploads_dir)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.session_secret = secrets.token_bytes(32)
        self.valid_sessions: set[str] = set()
        self._session_lock = threading.Lock()

    def create_session_token(self) -> str:
        raw = secrets.token_urlsafe(32)
        sig = hmac.new(self.session_secret, raw.encode("utf-8"), hashlib.sha256).hexdigest()
        token = f"{raw}.{sig}"
        with self._session_lock:
            self.valid_sessions.add(token)
        return token

    def verify_session_token(self, token: str) -> bool:
        if not self.passcode:
            return True
        if not token or "." not in token:
            return False
        raw, sig = token.rsplit(".", 1)
        expected = hmac.new(self.session_secret, raw.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        with self._session_lock:
            return token in self.valid_sessions

    def revoke_session_token(self, token: str) -> None:
        with self._session_lock:
            self.valid_sessions.discard(token)

    def check_passcode(self, candidate: str) -> bool:
        if not self.passcode:
            return True
        return hmac.compare_digest(candidate.encode("utf-8"), self.passcode.encode("utf-8"))


class CatalogHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], app_ctx: CatalogAppContext) -> None:
        self.app_ctx = app_ctx
        super().__init__(server_address, CatalogRequestHandler)


class CatalogRequestHandler(BaseHTTPRequestHandler):
    server: CatalogHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Clean concise server logging
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] {self.client_address[0]} - {format % args}")

    @property
    def ctx(self) -> CatalogAppContext:
        return self.server.app_ctx

    # ------------------------------------------------------------------
    # Response & Request Helpers
    # ------------------------------------------------------------------

    def _send_json(
        self,
        payload: Any,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 10 * 1024 * 1024:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _get_session_cookie(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return ""
        morsel = jar.get("catalog_session")
        return morsel.value if morsel else ""

    def _is_authenticated(self) -> bool:
        if not self.ctx.passcode:
            return True
        token = self._get_session_cookie()
        if self.ctx.verify_session_token(token):
            return True
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return self.ctx.check_passcode(auth_header[7:].strip())
        return False

    def _require_auth(self) -> bool:
        if not self._is_authenticated():
            self._send_json({"error": "Authentication required"}, status=401)
            return False
        return True

    def _require_writable(self) -> bool:
        if self.ctx.read_only:
            self._send_json({"error": "Server is running in read-only mode"}, status=403)
            return False
        return True

    # ------------------------------------------------------------------
    # HTTP Verb Dispatch
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/"):
            self._handle_api_get(path, qs)
            return
        self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        self._handle_api_post(parsed.path)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        self._handle_api_patch(parsed.path)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        self._handle_api_delete(parsed.path)

    # ------------------------------------------------------------------
    # Static File Serving
    # ------------------------------------------------------------------

    def _serve_static(self, req_path: str) -> None:
        rel = "index.html" if req_path in ("", "/") else req_path.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_json({"error": "Forbidden"}, status=403)
            return

        if not target.is_file():
            # SPA fallback for non-asset paths
            target = STATIC_DIR / "index.html"
            if not target.is_file():
                self._send_json({"error": "Frontend files missing"}, status=404)
                return

        mime, _ = mimetypes.guess_type(str(target))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        self._send_bytes(target.read_bytes(), content_type)

    # ------------------------------------------------------------------
    # API GET Routes
    # ------------------------------------------------------------------

    def _handle_api_get(self, path: str, qs: dict[str, list[str]]) -> None:
        def q(key: str, default: str = "") -> str:
            vals = qs.get(key)
            return vals[0] if vals else default

        def q_int(key: str, default: int, max_val: int = 500) -> int:
            try:
                val = int(q(key, str(default)))
                return max(0, min(val, max_val))
            except ValueError:
                return default

        if path == "/api/auth/status":
            self._send_json(
                {
                    "auth_required": bool(self.ctx.passcode),
                    "authenticated": self._is_authenticated(),
                    "read_only": self.ctx.read_only,
                }
            )
            return

        if not self._require_auth():
            return

        if path == "/api/network":
            lan_ips = detect_lan_ips()
            urls = [f"http://{ip}:{self.ctx.port}" for ip in lan_ips]
            self._send_json(
                {
                    "host": self.ctx.host,
                    "port": self.ctx.port,
                    "local_url": f"http://localhost:{self.ctx.port}",
                    "lan_ips": lan_ips,
                    "lan_urls": urls,
                    "auth_enabled": bool(self.ctx.passcode),
                    "read_only": self.ctx.read_only,
                }
            )
            return

        if path == "/api/overview":
            self._send_json(self.ctx.db.get_overview())
            return

        if path == "/api/users":
            data = self.ctx.db.list_users(
                search=q("search"),
                tag=q("tag"),
                sort=q("sort", "messages"),
                limit=q_int("limit", 100),
                offset=q_int("offset", 0, 100000),
            )
            self._send_json(data)
            return

        m_user = re.fullmatch(r"/api/users/(.+)", path)
        if m_user:
            user_id = urllib.parse.unquote(m_user.group(1))
            detail = self.ctx.db.get_user_detail(user_id)
            if not detail:
                self._send_json({"error": "User not found"}, status=404)
                return
            self._send_json(detail)
            return

        if path == "/api/conversations":
            data = self.ctx.db.list_conversations(
                search=q("search"),
                user_id=q("user_id"),
                channel_type=q("channel_type"),
                category=q("category"),
                tag=q("tag"),
                starred_only=q("starred") in ("1", "true", "yes"),
                sort=q("sort", "recent"),
                limit=q_int("limit", 100),
                offset=q_int("offset", 0, 100000),
            )
            self._send_json(data)
            return

        m_export = re.fullmatch(r"/api/conversations/([^/]+)/export", path)
        if m_export:
            channel_id = urllib.parse.unquote(m_export.group(1))
            fmt = q("format", "json").lower()
            rows = self.ctx.db.export_conversation_rows(channel_id)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", channel_id)
            if fmt == "csv":
                buf = io.StringIO()
                writer = csv.DictWriter(
                    buf,
                    fieldnames=[
                        "message_id",
                        "timestamp",
                        "author_id",
                        "author_name",
                        "content",
                        "attachments",
                        "is_pinned",
                    ],
                )
                writer.writeheader()
                for r in rows:
                    writer.writerow({**r, "attachments": " ".join(r["attachments"])})
                self._send_bytes(
                    buf.getvalue().encode("utf-8"),
                    "text/csv; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="conversation_{safe_name}.csv"'
                    },
                )
            else:
                self._send_bytes(
                    json.dumps(rows, indent=2, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="conversation_{safe_name}.json"'
                    },
                )
            return

        m_convo = re.fullmatch(r"/api/conversations/(.+)", path)
        if m_convo:
            channel_id = urllib.parse.unquote(m_convo.group(1))
            detail = self.ctx.db.get_conversation_detail(
                channel_id=channel_id,
                author_id=q("author_id"),
                q=q("q"),
                limit=q_int("limit", 200, 1000),
                offset=q_int("offset", 0, 500000),
            )
            if not detail:
                self._send_json({"error": "Conversation not found"}, status=404)
                return
            self._send_json(detail)
            return

        if path == "/api/search":
            data = self.ctx.db.search_messages(
                query=q("q"),
                user_id=q("user_id"),
                channel_id=q("channel_id"),
                date_from=q("date_from"),
                date_to=q("date_to"),
                limit=q_int("limit", 100),
                offset=q_int("offset", 0, 100000),
            )
            self._send_json(data)
            return

        if path == "/api/sources":
            self._send_json({"items": self.ctx.db.list_scan_sources()})
            return

        if path == "/api/scan/status":
            self._send_json(self.ctx.scan_manager.get_status())
            return

        self._send_json({"error": "Not found"}, status=404)

    # ------------------------------------------------------------------
    # API POST / PATCH / DELETE Routes
    # ------------------------------------------------------------------

    def _handle_api_post(self, path: str) -> None:
        if path == "/api/auth/login":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            passcode = str(body.get("passcode") or "")
            if not self.ctx.check_passcode(passcode):
                self._send_json({"error": "Invalid passcode"}, status=401)
                return
            token = self.ctx.create_session_token()
            self._send_json(
                {"ok": True},
                extra_headers={
                    "Set-Cookie": f"catalog_session={token}; Path=/; HttpOnly; SameSite=Lax"
                },
            )
            return

        if path == "/api/auth/logout":
            token = self._get_session_cookie()
            if token:
                self.ctx.revoke_session_token(token)
            self._send_json(
                {"ok": True},
                extra_headers={
                    "Set-Cookie": "catalog_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                },
            )
            return

        if not self._require_auth() or not self._require_writable():
            return

        if path == "/api/sources":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            raw_path = str(body.get("path") or "").strip().strip('"')
            label = str(body.get("label") or "").strip()
            if not raw_path:
                self._send_json({"error": "Path is required"}, status=400)
                return
            resolved = Path(raw_path).expanduser()
            if not resolved.exists():
                self._send_json({"error": f"Path not found on host PC: {resolved}"}, status=400)
                return
            item = self.ctx.db.add_scan_source(str(resolved), label)
            self._send_json(item, status=201)
            return

        if path == "/api/scan":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            single_path = str(body.get("path") or "").strip().strip('"')
            if single_path:
                paths = [single_path]
            else:
                paths = [s["path"] for s in self.ctx.db.list_scan_sources()]
            if not paths:
                self._send_json({"error": "No scan sources configured"}, status=400)
                return
            started = self.ctx.scan_manager.start_scan(paths)
            if not started:
                self._send_json({"error": "A scan is already running"}, status=409)
                return
            self._send_json({"started": True, "paths": paths}, status=202)
            return

        if path == "/api/upload":
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_UPLOAD_BYTES:
                self._send_json({"error": "Upload must be between 1 byte and 250 MB"}, status=400)
                return
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "upload.json"))
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_name).name)
            if Path(safe_name).suffix.lower() not in {".zip", ".json", ".csv", ".txt", ".ndjson"}:
                self._send_json(
                    {"error": "Supported file types: .zip, .json, .csv, .txt, .ndjson"},
                    status=400,
                )
                return
            dest = self.ctx.uploads_dir / f"{int(time.time())}_{safe_name}"
            remaining = length
            with dest.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)

            self.ctx.db.add_scan_source(str(dest), f"Uploaded: {safe_name}")
            stats = self.ctx.scanner.scan_path(dest)
            self._send_json({"uploaded": str(dest), "stats": stats.to_dict()}, status=201)
            return

        if path == "/api/demo":
            demo_dir = DATA_DIR / "demo_exports"
            _write_demo_exports(demo_dir)
            self.ctx.db.add_scan_source(str(demo_dir), "Sample Demo Exports")
            stats = self.ctx.scanner.scan_path(demo_dir)
            self._send_json({"ok": True, "stats": stats.to_dict()}, status=201)
            return

        self._send_json({"error": "Not found"}, status=404)

    def _handle_api_patch(self, path: str) -> None:
        if not self._require_auth() or not self._require_writable():
            return
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        m_user = re.fullmatch(r"/api/users/(.+)", path)
        if m_user:
            user_id = urllib.parse.unquote(m_user.group(1))
            notes = body.get("notes") if "notes" in body else None
            tags = body.get("tags") if "tags" in body else None
            if tags is not None and not isinstance(tags, list):
                self._send_json({"error": "tags must be a list of strings"}, status=400)
                return
            updated = self.ctx.db.update_user_metadata(user_id, notes=notes, tags=tags)
            if not updated:
                self._send_json({"error": "User not found"}, status=404)
                return
            self._send_json(updated)
            return

        m_convo = re.fullmatch(r"/api/conversations/(.+)", path)
        if m_convo:
            channel_id = urllib.parse.unquote(m_convo.group(1))
            category = body.get("category") if "category" in body else None
            notes = body.get("notes") if "notes" in body else None
            starred = body.get("starred") if "starred" in body else None
            tags = body.get("tags") if "tags" in body else None
            if tags is not None and not isinstance(tags, list):
                self._send_json({"error": "tags must be a list of strings"}, status=400)
                return
            updated = self.ctx.db.update_conversation_metadata(
                channel_id, category=category, tags=tags, notes=notes, starred=starred
            )
            if not updated:
                self._send_json({"error": "Conversation not found"}, status=404)
                return
            self._send_json(updated)
            return

        self._send_json({"error": "Not found"}, status=404)

    def _handle_api_delete(self, path: str) -> None:
        if not self._require_auth() or not self._require_writable():
            return

        m_src = re.fullmatch(r"/api/sources/(\d+)", path)
        if m_src:
            deleted = self.ctx.db.delete_scan_source(int(m_src.group(1)))
            if not deleted:
                self._send_json({"error": "Source not found"}, status=404)
                return
            self._send_json({"deleted": True})
            return

        self._send_json({"error": "Not found"}, status=404)


def _write_demo_exports(demo_dir: Path) -> None:
    """Write realistic sample DiscordChatExporter JSON files for instant testing."""
    demo_dir.mkdir(parents=True, exist_ok=True)
    server_export = {
        "guild": {"id": "900001", "name": "Homelab & Makers"},
        "channel": {"id": "100101", "type": "GuildTextChat", "name": "general-chat"},
        "messages": [
            {
                "id": "m1001",
                "timestamp": "2026-10-12T14:22:10+00:00",
                "content": "Hey everyone! Just set up my local NAS backup script on Windows.",
                "author": {"id": "u_alex", "name": "alex_dev", "nickname": "Alex", "isBot": False},
                "attachments": [],
                "mentions": [],
                "isPinned": False,
            },
            {
                "id": "m1002",
                "timestamp": "2026-10-12T14:24:05+00:00",
                "content": "Nice! Are you exposing the web dashboard over LAN or Tailscale?",
                "author": {"id": "u_maya", "name": "maya_ops", "nickname": "Maya", "isBot": False},
                "attachments": [],
                "mentions": [{"id": "u_alex", "nickname": "Alex"}],
                "isPinned": False,
            },
            {
                "id": "m1003",
                "timestamp": "2026-10-12T14:25:40+00:00",
                "content": "Both! LAN on port 8765 with a passcode enabled so my laptop can connect.",
                "author": {"id": "u_alex", "name": "alex_dev", "nickname": "Alex", "isBot": False},
                "attachments": [],
                "mentions": [],
                "isPinned": True,
            },
            {
                "id": "m1004",
                "timestamp": "2026-10-12T15:01:12+00:00",
                "content": "Reminder: weekly server maintenance window is Sunday at 02:00 UTC.",
                "author": {"id": "u_bot", "name": "LabHelperBot", "nickname": "LabHelper", "isBot": True},
                "attachments": [],
                "mentions": [],
                "isPinned": False,
            },
        ],
    }
    dm_export = {
        "guild": {"id": "0", "name": ""},
        "channel": {"id": "200202", "type": "DirectTextChat", "name": "DM with Sam"},
        "messages": [
            {
                "id": "m2001",
                "timestamp": "2026-11-03T18:10:00+00:00",
                "content": "Did you find that wiring diagram PDF from last month?",
                "author": {"id": "u_sam", "name": "sam_hw", "nickname": "Sam", "isBot": False},
                "attachments": [],
                "mentions": [],
                "isPinned": False,
            },
            {
                "id": "m2002",
                "timestamp": "2026-11-03T18:12:30+00:00",
                "content": "Yes! Uploaded it to the shared folder and tagged the conversation under Hardware.",
                "author": {"id": "u_alex", "name": "alex_dev", "nickname": "Alex", "isBot": False},
                "attachments": [{"url": "https://cdn.example.local/wiring_v2.pdf"}],
                "mentions": [],
                "isPinned": False,
            },
        ],
    }
    (demo_dir / "homelab_general.json").write_text(
        json.dumps(server_export, indent=2), encoding="utf-8"
    )
    (demo_dir / "dm_sam.json").write_text(json.dumps(dm_export, indent=2), encoding="utf-8")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Discord Conversation Catalog — Local Scanner & LAN Web Interface"
    )
    parser.add_argument("--host", default=os.environ.get("CATALOG_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CATALOG_PORT", "8765")))
    parser.add_argument("--db", default=os.environ.get("CATALOG_DB", str(DEFAULT_DB_PATH)))
    parser.add_argument(
        "--passcode",
        default=os.environ.get("CATALOG_PASSCODE", ""),
        help="Optional passcode required to access the web interface from any computer",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=os.environ.get("CATALOG_READ_ONLY", "").lower() in ("1", "true", "yes"),
        help="Disable scanning, uploads, and metadata edits",
    )
    parser.add_argument(
        "--scan",
        action="append",
        default=[],
        help="Optional local folder or .zip path to scan automatically on startup (repeatable)",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    db = CatalogDatabase(args.db)
    ctx = CatalogAppContext(
        db=db,
        host=args.host,
        port=args.port,
        passcode=args.passcode,
        read_only=args.read_only,
    )

    for path_str in args.scan:
        resolved = Path(path_str).expanduser()
        if resolved.exists():
            db.add_scan_source(str(resolved))
            stats = ctx.scanner.scan_path(resolved)
            print(
                f"Startup scan [{resolved}]: {stats.files_scanned} files, "
                f"+{stats.messages_added} messages ({stats.messages_skipped} skipped)"
            )

    server = CatalogHTTPServer((args.host, args.port), ctx)
    lan_ips = detect_lan_ips()
    print("=" * 64)
    print("  Discord Conversation Catalog Server is running!")
    print(f"  This PC:       http://localhost:{args.port}")
    for ip in lan_ips:
        print(f"  Other PCs/LAN: http://{ip}:{args.port}")
    print(f"  Database:      {Path(args.db).resolve()}")
    print(f"  Passcode:      {'ENABLED' if ctx.passcode else 'DISABLED (open on LAN)'}")
    print(f"  Mode:          {'READ-ONLY' if ctx.read_only else 'READ/WRITE'}")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
