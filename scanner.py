"""Local file scanner for Discord Data Packages, DiscordChatExporter, and chat logs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from database import CatalogDatabase

CHANNEL_TYPE_MAP: dict[Any, str] = {
    0: "SERVER_CHANNEL",
    1: "DM",
    2: "VOICE",
    3: "GROUP_DM",
    5: "ANNOUNCEMENT",
    10: "THREAD",
    11: "THREAD",
    12: "THREAD",
    15: "FORUM",
    "GUILD_TEXT": "SERVER_CHANNEL",
    "DM": "DM",
    "GROUP_DM": "GROUP_DM",
    "GUILD_ANNOUNCEMENT": "ANNOUNCEMENT",
    "PUBLIC_THREAD": "THREAD",
    "PRIVATE_THREAD": "THREAD",
    "GuildTextChat": "SERVER_CHANNEL",
    "DirectTextChat": "DM",
    "DirectGroupTextChat": "GROUP_DM",
    "GuildPublicThread": "THREAD",
    "GuildPrivateThread": "THREAD",
}

TXT_DCE_HEADER_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)\]\s+(?P<author>.+?)\s*$"
)
TXT_SIMPLE_LINE_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\]\s+(?P<author>[^:]{1,64}):\s*(?P<content>.*)$"
)


@dataclass
class ScanStats:
    source_path: str
    files_scanned: int = 0
    conversations_found: int = 0
    messages_added: int = 0
    messages_skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "files_scanned": self.files_scanned,
            "conversations_found": self.conversations_found,
            "messages_added": self.messages_added,
            "messages_skipped": self.messages_skipped,
            "errors": self.errors[:20],
        }


def normalize_timestamp(raw: Any) -> str:
    """Normalize various Discord timestamp formats to ISO-8601 UTC string."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""

    # ISO-8601 with or without Z / offset
    iso_candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass

    formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%d %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y %H:%M",
        "%d-%b-%y %I:%M %p",
    )
    for fmt in formats:
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    return text


def _stable_id(*parts: str) -> str:
    h = hashlib.sha256("|".join(parts).encode("utf-8", errors="replace")).hexdigest()
    return h[:20]


def _normalize_channel_type(raw_type: Any, guild_name: str = "") -> str:
    if raw_type in CHANNEL_TYPE_MAP:
        return CHANNEL_TYPE_MAP[raw_type]
    if isinstance(raw_type, str):
        upper = raw_type.upper()
        if "DM" in upper and "GROUP" in upper:
            return "GROUP_DM"
        if "DM" in upper or "DIRECT" in upper:
            return "DM"
        if "THREAD" in upper:
            return "THREAD"
        if "GUILD" in upper or "SERVER" in upper:
            return "SERVER_CHANNEL"
    return "SERVER_CHANNEL" if guild_name else "UNKNOWN"


def _parse_attachments_field(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        urls = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
            elif isinstance(item, dict):
                url = item.get("url") or item.get("fileName") or item.get("filename")
                if url:
                    urls.append(str(url))
        return urls
    if isinstance(raw, str):
        return [part.strip() for part in re.split(r"[\s,]+", raw.strip()) if part.strip()]
    return []


class DiscordLocalScanner:
    """Scans local directories and zip archives for Discord conversation exports."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def scan_path(
        self,
        target_path: str | Path,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> ScanStats:
        path = Path(target_path).expanduser()
        stats = ScanStats(source_path=str(path))
        history_id = self.db.record_scan_start(str(path))

        if not path.exists():
            err = f"Path does not exist: {path}"
            stats.errors.append(err)
            self.db.record_scan_finish(history_id, str(path), "failed", 0, 0, 0, 0, err)
            return stats

        try:
            with self.db.write_conn() as conn:
                if path.is_file():
                    self._scan_single_file(conn, path, stats, progress_cb)
                else:
                    self._scan_directory(conn, path, stats, progress_cb)
                self.db.rebuild_aggregates(conn)

            status = "completed" if not stats.errors else "completed_with_warnings"
            self.db.record_scan_finish(
                history_id,
                str(path),
                status,
                stats.files_scanned,
                stats.conversations_found,
                stats.messages_added,
                stats.messages_skipped,
                "; ".join(stats.errors[:3]),
            )
        except Exception as exc:
            err = str(exc)
            stats.errors.append(err)
            self.db.record_scan_finish(
                history_id,
                str(path),
                "failed",
                stats.files_scanned,
                stats.conversations_found,
                stats.messages_added,
                stats.messages_skipped,
                err,
            )

        return stats

    def _emit_progress(
        self, progress_cb: Callable[[dict[str, Any]], None] | None, stats: ScanStats, current: str
    ) -> None:
        if progress_cb:
            progress_cb({**stats.to_dict(), "current_file": current})

    # ------------------------------------------------------------------
    # Directory & Zip dispatch
    # ------------------------------------------------------------------

    def _scan_directory(
        self,
        conn: Any,
        root: Path,
        stats: ScanStats,
        progress_cb: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        # Check if root itself is an extracted Discord Data Package
        if self._is_discord_package_dir(root):
            self._scan_discord_package_dir(conn, root, stats, progress_cb)
            return

        # Walk subdirectories: handle any nested Discord Data Packages or loose export files
        visited_package_dirs: set[Path] = set()
        for item in sorted(root.rglob("*")):
            if any(parent in visited_package_dirs for parent in item.parents):
                continue
            if item.is_dir():
                if self._is_discord_package_dir(item):
                    visited_package_dirs.add(item)
                    self._scan_discord_package_dir(conn, item, stats, progress_cb)
            elif item.is_file():
                if item.suffix.lower() in {".zip", ".json", ".csv", ".txt", ".ndjson"}:
                    self._scan_single_file(conn, item, stats, progress_cb)

    def _scan_single_file(
        self,
        conn: Any,
        file_path: Path,
        stats: ScanStats,
        progress_cb: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        suffix = file_path.suffix.lower()
        self._emit_progress(progress_cb, stats, str(file_path))
        try:
            if suffix == ".zip":
                self._scan_zip_archive(conn, file_path, stats, progress_cb)
            elif suffix in {".json", ".ndjson"}:
                text = file_path.read_text(encoding="utf-8", errors="replace")
                self._ingest_json_text(conn, text, str(file_path), file_path.stem, stats)
            elif suffix == ".csv":
                text = file_path.read_text(encoding="utf-8-sig", errors="replace")
                self._ingest_csv_text(conn, text, str(file_path), file_path.stem, stats)
            elif suffix == ".txt":
                text = file_path.read_text(encoding="utf-8", errors="replace")
                self._ingest_txt_text(conn, text, str(file_path), file_path.stem, stats)
        except Exception as exc:
            stats.errors.append(f"{file_path.name}: {exc}")

    # ------------------------------------------------------------------
    # Official Discord Data Package (directory or .zip)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_discord_package_dir(directory: Path) -> bool:
        messages_dir = directory / "messages"
        if not messages_dir.is_dir():
            return False
        if (messages_dir / "index.json").is_file():
            return True
        return any(
            (child / "channel.json").is_file()
            for child in messages_dir.iterdir()
            if child.is_dir()
        )

    def _scan_discord_package_dir(
        self,
        conn: Any,
        package_dir: Path,
        stats: ScanStats,
        progress_cb: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        owner_id, owner_name = self._read_package_owner_dir(package_dir)
        messages_dir = package_dir / "messages"
        index_map: dict[str, str] = {}
        index_file = messages_dir / "index.json"
        if index_file.is_file():
            try:
                index_map = json.loads(index_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                index_map = {}

        for channel_dir in sorted(messages_dir.iterdir()):
            if not channel_dir.is_dir():
                continue
            channel_json_path = channel_dir / "channel.json"
            msg_json_path = channel_dir / "messages.json"
            msg_csv_path = channel_dir / "messages.csv"
            if not msg_json_path.is_file() and not msg_csv_path.is_file():
                continue

            self._emit_progress(progress_cb, stats, str(channel_dir))
            channel_meta: dict[str, Any] = {}
            if channel_json_path.is_file():
                try:
                    channel_meta = json.loads(
                        channel_json_path.read_text(encoding="utf-8", errors="replace")
                    )
                except Exception:
                    channel_meta = {}

            raw_cid = str(channel_meta.get("id") or channel_dir.name.lstrip("c"))
            msg_path = msg_json_path if msg_json_path.is_file() else msg_csv_path
            raw_text = msg_path.read_text(encoding="utf-8-sig", errors="replace")
            is_json = msg_path.suffix.lower() == ".json"

            self._ingest_package_channel(
                conn=conn,
                channel_id=raw_cid,
                channel_meta=channel_meta,
                index_label=index_map.get(raw_cid, ""),
                owner_id=owner_id,
                owner_name=owner_name,
                raw_messages=raw_text,
                is_json=is_json,
                source_path=str(msg_path),
                stats=stats,
            )

    @staticmethod
    def _read_package_owner_dir(package_dir: Path) -> tuple[str, str]:
        user_file = package_dir / "account" / "user.json"
        if user_file.is_file():
            try:
                data = json.loads(user_file.read_text(encoding="utf-8", errors="replace"))
                uid = str(data.get("id") or "local_owner")
                uname = (
                    data.get("global_name")
                    or data.get("username")
                    or data.get("name")
                    or "You (Local Account)"
                )
                return uid, str(uname)
            except Exception:
                pass
        return "local_owner", "You (Local Account)"

    def _scan_zip_archive(
        self,
        conn: Any,
        zip_path: Path,
        stats: ScanStats,
        progress_cb: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            # Detect Discord Data Package inside zip (either at root or nested 1 folder deep)
            pkg_prefix = ""
            is_pkg = False
            for name in names:
                norm = name.replace("\\", "/")
                if norm.endswith("messages/index.json"):
                    pkg_prefix = norm[: -len("messages/index.json")]
                    is_pkg = True
                    break
                if "/messages/c" in f"/{norm}" and norm.endswith("/channel.json"):
                    idx = norm.find("messages/")
                    pkg_prefix = norm[:idx]
                    is_pkg = True
                    break

            if is_pkg:
                self._scan_discord_package_zip(conn, zf, zip_path, pkg_prefix, stats, progress_cb)
                return

            # Otherwise scan any .json/.csv/.txt exports inside the zip
            for member in sorted(names):
                if member.endswith("/"):
                    continue
                lower = member.lower()
                source_label = f"{zip_path}::{member}"
                self._emit_progress(progress_cb, stats, source_label)
                if lower.endswith((".json", ".ndjson")):
                    text = zf.read(member).decode("utf-8", errors="replace")
                    self._ingest_json_text(conn, text, source_label, Path(member).stem, stats)
                elif lower.endswith(".csv"):
                    text = zf.read(member).decode("utf-8-sig", errors="replace")
                    self._ingest_csv_text(conn, text, source_label, Path(member).stem, stats)
                elif lower.endswith(".txt"):
                    text = zf.read(member).decode("utf-8", errors="replace")
                    self._ingest_txt_text(conn, text, source_label, Path(member).stem, stats)

    def _scan_discord_package_zip(
        self,
        conn: Any,
        zf: zipfile.ZipFile,
        zip_path: Path,
        prefix: str,
        stats: ScanStats,
        progress_cb: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        owner_id, owner_name = "local_owner", "You (Local Account)"
        user_member = f"{prefix}account/user.json"
        if user_member in zf.namelist():
            try:
                data = json.loads(zf.read(user_member).decode("utf-8", errors="replace"))
                owner_id = str(data.get("id") or owner_id)
                owner_name = str(
                    data.get("global_name") or data.get("username") or owner_name
                )
            except Exception:
                pass

        index_map: dict[str, str] = {}
        index_member = f"{prefix}messages/index.json"
        if index_member in zf.namelist():
            try:
                index_map = json.loads(zf.read(index_member).decode("utf-8", errors="replace"))
            except Exception:
                index_map = {}

        # Group members by channel directory
        msg_prefix = f"{prefix}messages/"
        channels: dict[str, dict[str, str]] = {}
        for member in zf.namelist():
            norm = member.replace("\\", "/")
            if not norm.startswith(msg_prefix) or norm.endswith("/"):
                continue
            rel = norm[len(msg_prefix) :]
            parts = rel.split("/")
            if len(parts) != 2:
                continue
            folder, fname = parts
            if fname in {"channel.json", "messages.json", "messages.csv"}:
                channels.setdefault(folder, {})[fname] = member

        for folder, files in sorted(channels.items()):
            msg_member = files.get("messages.json") or files.get("messages.csv")
            if not msg_member:
                continue
            source_label = f"{zip_path}::{msg_member}"
            self._emit_progress(progress_cb, stats, source_label)

            channel_meta: dict[str, Any] = {}
            if "channel.json" in files:
                try:
                    channel_meta = json.loads(
                        zf.read(files["channel.json"]).decode("utf-8", errors="replace")
                    )
                except Exception:
                    channel_meta = {}

            raw_cid = str(channel_meta.get("id") or folder.lstrip("c"))
            raw_text = zf.read(msg_member).decode("utf-8-sig", errors="replace")
            is_json = msg_member.lower().endswith(".json")

            self._ingest_package_channel(
                conn=conn,
                channel_id=raw_cid,
                channel_meta=channel_meta,
                index_label=index_map.get(raw_cid, ""),
                owner_id=owner_id,
                owner_name=owner_name,
                raw_messages=raw_text,
                is_json=is_json,
                source_path=source_label,
                stats=stats,
            )

    def _ingest_package_channel(
        self,
        conn: Any,
        channel_id: str,
        channel_meta: dict[str, Any],
        index_label: str,
        owner_id: str,
        owner_name: str,
        raw_messages: str,
        is_json: bool,
        source_path: str,
        stats: ScanStats,
    ) -> None:
        guild = channel_meta.get("guild")
        guild_name = guild.get("name", "") if isinstance(guild, dict) else ""
        channel_type = _normalize_channel_type(channel_meta.get("type"), guild_name)
        name = (
            channel_meta.get("name")
            or index_label
            or (f"DM ({channel_id})" if channel_type == "DM" else f"Channel {channel_id}")
        )

        self.db.upsert_user(conn, owner_id, owner_name, owner_name)
        self.db.upsert_conversation(
            conn,
            channel_id=channel_id,
            name=str(name),
            channel_type=channel_type,
            guild_name=str(guild_name),
            source_path=source_path,
            source_format="discord_data_package",
        )

        # Register recipients if present (even if they only appear in metadata)
        recipients = channel_meta.get("recipients")
        if isinstance(recipients, list):
            for rec in recipients:
                rec_id = str(rec).strip()
                if rec_id and rec_id != owner_id:
                    rec_name = index_label.replace("Direct Message with ", "").strip() if channel_type == "DM" and index_label else f"User {rec_id}"
                    self.db.upsert_user(conn, rec_id, rec_name, rec_name)

        rows: list[tuple[str, str, str, str, str, str, str, str, int, str]] = []
        if is_json:
            items = json.loads(raw_messages) if raw_messages.strip() else []
            if not isinstance(items, list):
                items = []
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                msg_id = str(item.get("ID") or item.get("id") or _stable_id(channel_id, str(idx), str(item.get("Timestamp", ""))))
                ts = normalize_timestamp(item.get("Timestamp") or item.get("timestamp"))
                content = str(item.get("Contents") or item.get("content") or "")
                attachments = _parse_attachments_field(item.get("Attachments") or item.get("attachments"))
                rows.append(
                    (
                        msg_id,
                        channel_id,
                        owner_id,
                        owner_name,
                        ts,
                        content,
                        json.dumps(attachments),
                        "[]",
                        0,
                        source_path,
                    )
                )
        else:
            reader = csv.DictReader(io.StringIO(raw_messages))
            for idx, row in enumerate(reader):
                msg_id = str(
                    row.get("ID")
                    or row.get("id")
                    or _stable_id(channel_id, str(idx), str(row.get("Timestamp", "")))
                )
                ts = normalize_timestamp(row.get("Timestamp") or row.get("timestamp"))
                content = str(row.get("Contents") or row.get("Content") or "")
                attachments = _parse_attachments_field(row.get("Attachments"))
                rows.append(
                    (
                        msg_id,
                        channel_id,
                        owner_id,
                        owner_name,
                        ts,
                        content,
                        json.dumps(attachments),
                        "[]",
                        0,
                        source_path,
                    )
                )

        added, skipped = self.db.insert_messages_batch(conn, rows)
        stats.files_scanned += 1
        if rows:
            stats.conversations_found += 1
        stats.messages_added += added
        stats.messages_skipped += skipped

    # ------------------------------------------------------------------
    # DiscordChatExporter JSON & Generic JSON / NDJSON
    # ------------------------------------------------------------------

    def _ingest_json_text(
        self, conn: Any, text: str, source_path: str, fallback_name: str, stats: ScanStats
    ) -> None:
        stripped = text.strip()
        if not stripped:
            return

        # Support NDJSON if file isn't a single JSON document
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            lines = [json.loads(line) for line in stripped.splitlines() if line.strip()]
            data = lines

        # Case 1: DiscordChatExporter JSON object
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            channel = data.get("channel") or {}
            guild = data.get("guild") or {}
            guild_name = str(guild.get("name") or "") if isinstance(guild, dict) else ""
            channel_id = str(channel.get("id") or _stable_id(source_path, fallback_name))
            channel_name = str(channel.get("name") or fallback_name)
            channel_type = _normalize_channel_type(channel.get("type"), guild_name)

            self.db.upsert_conversation(
                conn,
                channel_id=channel_id,
                name=channel_name,
                channel_type=channel_type,
                guild_name=guild_name,
                source_path=source_path,
                source_format="discord_chat_exporter_json",
            )

            rows = self._extract_dce_messages(conn, channel_id, data["messages"], source_path)
            added, skipped = self.db.insert_messages_batch(conn, rows)
            stats.files_scanned += 1
            if rows:
                stats.conversations_found += 1
            stats.messages_added += added
            stats.messages_skipped += skipped
            return

        # Case 2: Generic JSON list of message objects
        if isinstance(data, list) and data and isinstance(data[0], dict):
            # Ignore non-message JSON files (like index.json or package.json)
            sample = data[0]
            has_msg_keys = any(
                k in sample
                for k in ("content", "Contents", "message", "text", "author", "Author", "timestamp", "Timestamp")
            )
            if not has_msg_keys:
                return

            channel_id = _stable_id(source_path, fallback_name)
            self.db.upsert_conversation(
                conn,
                channel_id=channel_id,
                name=fallback_name,
                channel_type="UNKNOWN",
                guild_name="",
                source_path=source_path,
                source_format="generic_json",
            )
            rows = self._extract_dce_messages(conn, channel_id, data, source_path)
            added, skipped = self.db.insert_messages_batch(conn, rows)
            stats.files_scanned += 1
            if rows:
                stats.conversations_found += 1
            stats.messages_added += added
            stats.messages_skipped += skipped

    def _extract_dce_messages(
        self, conn: Any, channel_id: str, messages: list[dict[str, Any]], source_path: str
    ) -> list[tuple[str, str, str, str, str, str, str, str, int, str]]:
        rows: list[tuple[str, str, str, str, str, str, str, str, int, str]] = []
        seen_users: set[str] = set()

        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            author_raw = msg.get("author") or msg.get("Author") or msg.get("user") or {}
            if isinstance(author_raw, dict):
                author_name = str(
                    author_raw.get("name")
                    or author_raw.get("username")
                    or author_raw.get("nickname")
                    or "Unknown User"
                )
                display_name = str(
                    author_raw.get("nickname")
                    or author_raw.get("global_name")
                    or author_name
                )
                author_id = str(
                    author_raw.get("id") or f"name:{author_name.lower()}"
                )
                is_bot = bool(author_raw.get("isBot") or author_raw.get("bot"))
            else:
                author_name = str(author_raw or msg.get("author_name") or "Unknown User")
                display_name = author_name
                author_id = str(msg.get("author_id") or f"name:{author_name.lower()}")
                is_bot = False

            if author_id not in seen_users:
                self.db.upsert_user(conn, author_id, author_name, display_name, is_bot=is_bot)
                seen_users.add(author_id)

            ts = normalize_timestamp(
                msg.get("timestamp")
                or msg.get("Timestamp")
                or msg.get("date")
                or msg.get("created_at")
            )
            content = str(
                msg.get("content")
                if msg.get("content") is not None
                else (msg.get("Contents") or msg.get("text") or msg.get("message") or "")
            )
            attachments = _parse_attachments_field(
                msg.get("attachments") or msg.get("Attachments")
            )
            mentions_raw = msg.get("mentions") or []
            mentions = []
            if isinstance(mentions_raw, list):
                for m in mentions_raw:
                    if isinstance(m, dict):
                        mentions.append(str(m.get("nickname") or m.get("name") or m.get("id") or ""))
                    elif m:
                        mentions.append(str(m))
            is_pinned = 1 if msg.get("isPinned") or msg.get("pinned") else 0
            msg_id = str(
                msg.get("id")
                or msg.get("ID")
                or _stable_id(channel_id, author_id, ts, content[:80], str(idx))
            )

            rows.append(
                (
                    msg_id,
                    channel_id,
                    author_id,
                    display_name,
                    ts,
                    content,
                    json.dumps(attachments),
                    json.dumps([m for m in mentions if m]),
                    is_pinned,
                    source_path,
                )
            )
        return rows

    # ------------------------------------------------------------------
    # DiscordChatExporter CSV & Generic CSV
    # ------------------------------------------------------------------

    def _ingest_csv_text(
        self, conn: Any, text: str, source_path: str, fallback_name: str, stats: ScanStats
    ) -> None:
        if not text.strip():
            return
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            return
        fields = {f.strip() for f in reader.fieldnames if f}
        if not ({"Author", "Content"} <= fields or {"Contents", "Timestamp"} <= fields or {"author", "content"} <= fields):
            return

        channel_id = _stable_id(source_path, fallback_name)
        self.db.upsert_conversation(
            conn,
            channel_id=channel_id,
            name=fallback_name,
            channel_type="UNKNOWN",
            guild_name="",
            source_path=source_path,
            source_format="csv_export",
        )

        rows: list[tuple[str, str, str, str, str, str, str, str, int, str]] = []
        seen_users: set[str] = set()
        for idx, row in enumerate(reader):
            author_name = str(
                row.get("Author") or row.get("author") or row.get("Username") or "You (Local Account)"
            ).strip()
            author_id = str(
                row.get("AuthorID") or row.get("author_id") or f"name:{author_name.lower()}"
            ).strip()
            if author_id not in seen_users:
                self.db.upsert_user(conn, author_id, author_name, author_name)
                seen_users.add(author_id)

            ts = normalize_timestamp(
                row.get("Date") or row.get("Timestamp") or row.get("date") or row.get("timestamp")
            )
            content = str(
                row.get("Content") or row.get("Contents") or row.get("content") or ""
            )
            attachments = _parse_attachments_field(row.get("Attachments") or row.get("attachments"))
            msg_id = str(
                row.get("ID")
                or row.get("MessageID")
                or _stable_id(channel_id, author_id, ts, content[:80], str(idx))
            )
            rows.append(
                (
                    msg_id,
                    channel_id,
                    author_id,
                    author_name,
                    ts,
                    content,
                    json.dumps(attachments),
                    "[]",
                    0,
                    source_path,
                )
            )

        added, skipped = self.db.insert_messages_batch(conn, rows)
        stats.files_scanned += 1
        if rows:
            stats.conversations_found += 1
        stats.messages_added += added
        stats.messages_skipped += skipped

    # ------------------------------------------------------------------
    # Plain-text DiscordChatExporter & Transcript Logs
    # ------------------------------------------------------------------

    def _ingest_txt_text(
        self, conn: Any, text: str, source_path: str, fallback_name: str, stats: ScanStats
    ) -> None:
        lines = text.splitlines()
        parsed_msgs: list[tuple[str, str, str]] = []  # (timestamp, author, content)
        current_ts = ""
        current_author = ""
        current_lines: list[str] = []

        def flush_current() -> None:
            nonlocal current_ts, current_author, current_lines
            if current_author and current_lines:
                content = "\n".join(current_lines).strip()
                if content:
                    parsed_msgs.append((current_ts, current_author, content))
            current_ts = ""
            current_author = ""
            current_lines = []

        for line in lines:
            simple = TXT_SIMPLE_LINE_RE.match(line)
            if simple:
                flush_current()
                parsed_msgs.append(
                    (
                        normalize_timestamp(simple.group("ts")),
                        simple.group("author").strip(),
                        simple.group("content").strip(),
                    )
                )
                continue

            dce = TXT_DCE_HEADER_RE.match(line)
            if dce:
                flush_current()
                current_ts = normalize_timestamp(dce.group("ts"))
                current_author = dce.group("author").strip()
                continue

            if current_author:
                if line.strip() == "" and current_lines:
                    flush_current()
                elif line.strip():
                    current_lines.append(line)

        flush_current()
        if not parsed_msgs:
            return

        channel_id = _stable_id(source_path, fallback_name)
        self.db.upsert_conversation(
            conn,
            channel_id=channel_id,
            name=fallback_name,
            channel_type="UNKNOWN",
            guild_name="",
            source_path=source_path,
            source_format="txt_transcript",
        )

        rows: list[tuple[str, str, str, str, str, str, str, str, int, str]] = []
        seen_users: set[str] = set()
        for idx, (ts, author_name, content) in enumerate(parsed_msgs):
            author_id = f"name:{author_name.lower()}"
            if author_id not in seen_users:
                self.db.upsert_user(conn, author_id, author_name, author_name)
                seen_users.add(author_id)
            msg_id = _stable_id(channel_id, author_id, ts, content[:80], str(idx))
            rows.append(
                (
                    msg_id,
                    channel_id,
                    author_id,
                    author_name,
                    ts,
                    content,
                    "[]",
                    "[]",
                    0,
                    source_path,
                )
            )

        added, skipped = self.db.insert_messages_batch(conn, rows)
        stats.files_scanned += 1
        stats.conversations_found += 1
        stats.messages_added += added
        stats.messages_skipped += skipped
