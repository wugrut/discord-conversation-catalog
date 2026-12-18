"""Automated unit & integration tests for Discord Conversation Catalog."""

from __future__ import annotations

import http.cookiejar
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from database import CatalogDatabase
from scanner import DiscordLocalScanner
from server import CatalogAppContext, CatalogHTTPServer


class TestDiscordCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db = CatalogDatabase(self.tmp_path / "test.db")
        self.scanner = DiscordLocalScanner(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_discord_package_zip(self) -> Path:
        zip_path = self.tmp_path / "discord_package.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "account/user.json",
                json.dumps({"id": "999001", "username": "owner_user", "global_name": "Owner"}),
            )
            zf.writestr(
                "messages/index.json",
                json.dumps({"c111": "Direct Message with Alice", "222": "#engineering"}),
            )
            zf.writestr(
                "messages/c111/channel.json",
                json.dumps({"id": "111", "type": 1, "recipients": ["999001", "888001"]}),
            )
            zf.writestr(
                "messages/c111/messages.json",
                json.dumps(
                    [
                        {
                            "ID": "10001",
                            "Timestamp": "2026-05-01 10:00:00",
                            "Contents": "Hey Alice, checking the quarterly report.",
                            "Attachments": "",
                        },
                        {
                            "ID": "10002",
                            "Timestamp": "2026-05-01 10:05:00",
                            "Contents": "Sent over the backup archive.",
                            "Attachments": "https://cdn.example/report.pdf",
                        },
                    ]
                ),
            )
            zf.writestr(
                "messages/c222/channel.json",
                json.dumps(
                    {
                        "id": "222",
                        "type": "GUILD_TEXT",
                        "name": "engineering",
                        "guild": {"id": "555", "name": "Dev Guild"},
                    }
                ),
            )
            zf.writestr(
                "messages/c222/messages.csv",
                "ID,Timestamp,Contents,Attachments\n20001,2026-05-02 12:30:00,Deploying v2 to production,\n",
            )
        return zip_path

    def _create_dce_files(self) -> Path:
        folder = self.tmp_path / "dce_exports"
        folder.mkdir()

        dce_json = {
            "guild": {"id": "700", "name": "Support Server"},
            "channel": {"id": "701", "type": "GuildTextChat", "name": "help-desk"},
            "messages": [
                {
                    "id": "30001",
                    "timestamp": "2026-06-10T09:00:00+00:00",
                    "content": "My router keeps dropping LAN packets.",
                    "author": {"id": "u_bob", "name": "bob_net", "nickname": "Bob", "isBot": False},
                    "attachments": [],
                    "mentions": [],
                    "isPinned": False,
                },
                {
                    "id": "30002",
                    "timestamp": "2026-06-10T09:02:00+00:00",
                    "content": "Try checking port 8765 firewall rules.",
                    "author": {"id": "u_claire", "name": "claire_it", "nickname": "Claire", "isBot": False},
                    "attachments": [],
                    "mentions": [{"id": "u_bob", "nickname": "Bob"}],
                    "isPinned": True,
                },
            ],
        }
        (folder / "help_desk.json").write_text(json.dumps(dce_json), encoding="utf-8")

        (folder / "team_sync.csv").write_text(
            "AuthorID,Author,Date,Content,Attachments,Reactions\n"
            "u_bob,Bob,2026-06-11 14:00:00,Thanks Claire that fixed it!,,\n",
            encoding="utf-8",
        )

        (folder / "quick_notes.txt").write_text(
            "[2026-06-12 08:15] Bob: Remember to archive the Discord logs.\n"
            "[2026-06-12 08:16] Claire: Already scheduled!\n",
            encoding="utf-8",
        )
        return folder

    def test_scan_package_zip_and_deduplication(self) -> None:
        zip_path = self._create_discord_package_zip()
        stats1 = self.scanner.scan_path(zip_path)
        self.assertEqual(stats1.files_scanned, 2)
        self.assertEqual(stats1.conversations_found, 2)
        self.assertEqual(stats1.messages_added, 3)
        self.assertEqual(stats1.messages_skipped, 0)

        # Rescan should deduplicate cleanly
        stats2 = self.scanner.scan_path(zip_path)
        self.assertEqual(stats2.messages_added, 0)
        self.assertEqual(stats2.messages_skipped, 3)

        overview = self.db.get_overview()
        self.assertEqual(overview["totals"]["total_messages"], 3)
        self.assertEqual(overview["totals"]["total_conversations"], 2)

    def test_scan_dce_and_search_and_metadata(self) -> None:
        folder = self._create_dce_files()
        stats = self.scanner.scan_path(folder)
        self.assertEqual(stats.files_scanned, 3)
        self.assertEqual(stats.messages_added, 5)

        # FTS5 search
        res = self.db.search_messages("firewall")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["author_name"], "Claire")
        self.assertIn("<mark>", res["items"][0]["snippet"])

        # User detail and metadata update
        updated_user = self.db.update_user_metadata("u_bob", notes="Network engineer", tags=["vip", "network"])
        self.assertIsNotNone(updated_user)
        assert updated_user is not None
        self.assertEqual(updated_user["notes"], "Network engineer")
        self.assertEqual(updated_user["tags"], ["network", "vip"])

        user_detail = self.db.get_user_detail("u_bob")
        self.assertIsNotNone(user_detail)
        assert user_detail is not None
        self.assertEqual(user_detail["user"]["message_count"], 2)
        self.assertEqual(len(user_detail["conversations"]), 2)

        # Conversation metadata update
        updated_convo = self.db.update_conversation_metadata(
            "701", category="IT Support", tags=["lan", "firewall"], notes="Resolved", starred=True
        )
        self.assertIsNotNone(updated_convo)
        assert updated_convo is not None
        self.assertTrue(updated_convo["starred"])
        self.assertEqual(updated_convo["category"], "IT Support")

    def test_http_server_auth_and_api(self) -> None:
        folder = self._create_dce_files()
        self.scanner.scan_path(folder)

        ctx = CatalogAppContext(
            db=self.db,
            host="127.0.0.1",
            port=0,
            passcode="secret123",
            uploads_dir=self.tmp_path / "uploads",
        )
        server = CatalogHTTPServer(("127.0.0.1", 0), ctx)
        port = server.server_address[1]
        ctx.port = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            base = f"http://127.0.0.1:{port}"
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

            # Unauthenticated request to protected API returns 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                opener.open(f"{base}/api/overview")
            self.assertEqual(cm.exception.code, 401)

            # Login with passcode
            req = urllib.request.Request(
                f"{base}/api/auth/login",
                data=json.dumps({"passcode": "secret123"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req) as resp:
                self.assertEqual(resp.status, 200)

            # Now overview works
            with opener.open(f"{base}/api/overview") as resp:
                overview = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(overview["totals"]["total_messages"], 5)

            # Export CSV works
            with opener.open(f"{base}/api/conversations/701/export?format=csv") as resp:
                csv_text = resp.read().decode("utf-8")
                self.assertIn("author_name", csv_text)
                self.assertIn("Claire", csv_text)

            # Upload endpoint works
            upload_payload = json.dumps(
                [{"author": "Dana", "timestamp": "2026-07-01T10:00:00Z", "content": "Uploaded over LAN!"}]
            ).encode("utf-8")
            up_req = urllib.request.Request(
                f"{base}/api/upload",
                data=upload_payload,
                headers={"X-Filename": "lan_chat.json"},
                method="POST",
            )
            with opener.open(up_req) as resp:
                self.assertEqual(resp.status, 201)
                up_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(up_data["stats"]["messages_added"], 1)

            # Static HTML served
            with opener.open(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("Discord Conversation Catalog", html)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
