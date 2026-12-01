import importlib
import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient

from app.main import app
from app.routers import games as games_router
from app.routers.covers import _detect_verified_image
from app.scrapers.providers.torznab_provider import TorznabSearchProvider
from app.services.downloader import _safe_extract_zip
from app.services.mirror_resolver import _platform_conflicts, build_release_bundles
from app.services.url_validation import ALLOWED_COVER_HOSTS, validate_url


class SecurityAndCoreTests(unittest.TestCase):
    def test_no_insecure_tls_or_hardcoded_consoleroms_in_backend(self):
        py_files = list(APP_DIR.rglob("*.py")) + [
            BACKEND_DIR / "batch_wiki_enrichment.py",
            BACKEND_DIR / "enrich_top_libraries.py",
            BACKEND_DIR / "populate_50k_catalog.py",
        ]
        for path in py_files:
            txt = path.read_text(encoding="utf-8")
            self.assertNotIn("verify=False", txt, f"Found verify=False in {path}")
            self.assertNotIn("_create_unverified_context", txt, f"Found _create_unverified_context in {path}")

        downloader_txt = (APP_DIR / "services" / "downloader.py").read_text(encoding="utf-8")
        self.assertNotIn("--check-certificate=false", downloader_txt)

        enrich_txt = (BACKEND_DIR / "enrich_top_libraries.py").read_text(encoding="utf-8")
        self.assertNotIn("consoleroms.com", enrich_txt.lower())

    def test_populate_50k_catalog_import_has_no_side_effects(self):
        mod = importlib.import_module("populate_50k_catalog")
        self.assertTrue(callable(mod.main))

    def test_url_validation_ssrf_and_torznab_loopback(self):
        self.assertEqual(
            validate_url("https://example.com/api", allow_loopback=False),
            "https://example.com/api",
        )
        # Local Prowlarr / Jackett must remain allowed for Torznab
        self.assertEqual(
            validate_url("http://127.0.0.1:9696/api/v1/indexer/1/newznab", allow_loopback=True),
            "http://127.0.0.1:9696/api/v1/indexer/1/newznab",
        )
        self.assertEqual(
            validate_url("http://localhost:9117/api/v2.0/indexers/all/results/torznab", allow_loopback=True),
            "http://localhost:9117/api/v2.0/indexers/all/results/torznab",
        )

        # Public mirror / non-Torznab routes block loopback & private hosts
        for bad_url in (
            "http://127.0.0.1:9696/api",
            "http://localhost:8080/test",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
        ):
            with self.assertRaises(ValueError, msg=f"Should have rejected {bad_url}"):
                validate_url(bad_url, allow_loopback=False)

        # Cloud metadata stays blocked even when allow_loopback=True
        with self.assertRaises(ValueError):
            validate_url("http://169.254.169.254/latest/meta-data/", allow_loopback=True)

        # Cover host allowlist
        self.assertEqual(
            validate_url("https://cdn.thegamesdb.net/images/original/boxart/front/1-1.jpg", allowed_hosts=ALLOWED_COVER_HOSTS),
            "https://cdn.thegamesdb.net/images/original/boxart/front/1-1.jpg",
        )
        with self.assertRaises(ValueError):
            validate_url("https://evil.example.com/payload.png", allowed_hosts=ALLOWED_COVER_HOSTS)

        # Magnet URIs
        self.assertTrue(
            validate_url("magnet:?xt=urn:btih:" + ("a" * 40), allow_magnet=True, allow_loopback=False).startswith("magnet:?")
        )
        with self.assertRaises(ValueError):
            validate_url("magnet:?xt=urn:btih:" + ("a" * 40), allow_magnet=False, allow_loopback=False)

    def test_cover_image_magic_bytes_validation(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        webp_bytes = b"RIFF" + b"\x10\x00\x00\x00" + b"WEBP" + b"\x00" * 16
        self.assertEqual(_detect_verified_image(png_bytes), (".png", "image/png"))
        self.assertEqual(_detect_verified_image(jpg_bytes), (".jpg", "image/jpeg"))
        self.assertEqual(_detect_verified_image(webp_bytes), (".webp", "image/webp"))

        self.assertIsNone(_detect_verified_image(b"<svg onload=alert(1)></svg>"))
        self.assertIsNone(_detect_verified_image(b"<html><body>Not an image</body></html>"))
        self.assertIsNone(_detect_verified_image(b"short"))

    def test_api_secret_redaction_and_cors(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            conn = sqlite3.connect(db_file)
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "CREATE TABLE custom_providers (id TEXT PRIMARY KEY, name TEXT, type TEXT, endpoint_url TEXT, api_key TEXT, config_json TEXT, is_enabled INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
            conn.execute("INSERT INTO settings VALUES ('realdebrid_api_key', 'SUPER_SECRET_RD_TOKEN')")
            conn.execute("INSERT INTO settings VALUES ('cloud_storage_config', '{\"password\":\"WEBDAV_SECRET\"}')")
            conn.execute("INSERT INTO settings VALUES ('theme', 'dark')")
            conn.execute(
                "INSERT INTO custom_providers (id, name, type, endpoint_url, api_key, config_json, is_enabled) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("p1", "Local Prowlarr", "torznab", "http://127.0.0.1:9696/1/api", "PROWLARR_SECRET_KEY", "{}", 1),
            )
            conn.commit()
            conn.close()

            def _get_test_conn():
                c = sqlite3.connect(db_file)
                c.row_factory = sqlite3.Row
                return c

            with (
                patch("app.main.get_db_connection", side_effect=_get_test_conn),
                patch("app.scrapers.providers.manager.get_db_connection", side_effect=_get_test_conn),
            ):
                client = TestClient(app)

                settings_resp = client.get("/api/settings")
                self.assertEqual(settings_resp.status_code, 200)
                settings_data = settings_resp.json()
                self.assertEqual(settings_data["theme"], "dark")
                self.assertEqual(settings_data["realdebrid_api_key"], "***configured***")
                self.assertEqual(settings_data["cloud_storage_config"], "***configured***")
                self.assertNotIn("SUPER_SECRET_RD_TOKEN", settings_resp.text)
                self.assertNotIn("WEBDAV_SECRET", settings_resp.text)

                prov_resp = client.get("/api/providers")
                self.assertEqual(prov_resp.status_code, 200)
                provs = prov_resp.json()["providers"]
                self.assertEqual(len(provs), 1)
                self.assertEqual(provs[0]["api_key"], "")
                self.assertTrue(provs[0]["has_api_key"])
                self.assertNotIn("PROWLARR_SECRET_KEY", prov_resp.text)

                cors_ok = client.options(
                    "/api/health",
                    headers={"Origin": "http://127.0.0.1:19842", "Access-Control-Request-Method": "GET"},
                )
                self.assertEqual(cors_ok.headers.get("access-control-allow-origin"), "http://127.0.0.1:19842")

                cors_bad = client.options(
                    "/api/health",
                    headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
                )
                self.assertNotEqual(cors_bad.headers.get("access-control-allow-origin"), "https://evil.example")

    def test_safe_extract_zip_blocks_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evil_zip = tmp_path / "evil.zip"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../escaped.txt", "pwnd")
            evil_zip.write_bytes(buf.getvalue())

            out_dir = tmp_path / "extract"
            out_dir.mkdir()
            with self.assertRaises(ValueError):
                _safe_extract_zip(evil_zip, out_dir)
            self.assertFalse((tmp_path / "escaped.txt").exists())

            good_zip = tmp_path / "good.zip"
            buf2 = io.BytesIO()
            with zipfile.ZipFile(buf2, "w") as zf:
                zf.writestr("sub/rom.sfc", "SNESDATA")
            good_zip.write_bytes(buf2.getvalue())

            extracted = _safe_extract_zip(good_zip, out_dir)
            self.assertEqual(extracted, ["sub/rom.sfc"])
            self.assertEqual((out_dir / "sub" / "rom.sfc").read_text(), "SNESDATA")

    def test_torznab_json_parsing_and_infohash_validation(self):
        prov = TorznabSearchProvider("test-tz", "TestTz", "http://127.0.0.1:9696/api", "key123")
        raw = {
            "channel": {
                "item": [
                    {
                        "title": "Super Mario World (USA) [SNES]",
                        "link": "https://indexer.example/dl/1.torrent",
                        "magneturl": None,
                        "size": 5242880,
                        "seeders": "not-a-number",
                        "peers": 4,
                        "enclosure": {"@url": "https://indexer.example/dl/1.torrent"},
                    }
                ]
            }
        }

        class FakeResp:
            status_code = 200
            headers = {"content-type": "application/json"}
            text = json.dumps(raw)

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, *args, **kwargs):
                return FakeResp()

        import asyncio

        with patch("app.scrapers.providers.torznab_provider.httpx.AsyncClient", return_value=FakeClient()):
            res = asyncio.run(prov.search("Super Mario World", "SNES"))
        self.assertEqual(len(res), 1)
        self.assertIsNone(res[0]["magnet_uri"])
        self.assertEqual(res[0]["torrent_url"], "https://indexer.example/dl/1.torrent")
        self.assertEqual(res[0]["seeders"], 0)
        self.assertTrue(res[0]["id"].startswith("torznab-"))

        # Check info_hash validation pattern
        pattern = r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|[A-Za-z2-7]{32}"
        self.assertIsNotNone(re.fullmatch(pattern, "a" * 40))
        self.assertIsNone(re.fullmatch(pattern, "bad_hash&dn=evil"))

    def test_release_bundles_and_platform_conflicts(self):
        # Cross-console conflict detection (PS4 tag on Switch search, Switch tag on PS4 search)
        self.assertTrue(_platform_conflicts("Hollow Knight [PS4]", "Switch", "Hollow Knight"))
        self.assertTrue(_platform_conflicts("Hollow Knight [Switch]", "PS4", "Hollow Knight"))
        self.assertFalse(_platform_conflicts("Gran Turismo 7 [PS5]", "PS5", "Gran Turismo 7"))

        mirrors = [
            {
                "source_id": "s1",
                "source_name": "SwitchSource",
                "title": "Metroid Dread (Base Part 2)",
                "filename": "Metroid Dread.part2.rar",
                "direct_url": "https://cdn.example.com/md.part2.rar",
                "is_downloadable": True,
                "release_role": "base",
                "part_number": 2,
            },
            {
                "source_id": "s1",
                "source_name": "SwitchSource",
                "title": "Metroid Dread (Base Part 1)",
                "filename": "Metroid Dread.part1.rar",
                "direct_url": "https://cdn.example.com/md.part1.rar",
                "is_downloadable": True,
                "release_role": "base",
                "part_number": 1,
            },
            {
                "source_id": "s1",
                "source_name": "SwitchSource",
                "title": "Metroid Dread Update v2.1.0",
                "filename": "Metroid Dread [UPD].nsp",
                "direct_url": "https://cdn.example.com/md-upd.nsp",
                "is_downloadable": True,
                "release_role": "update",
            },
            {
                "source_id": "s1",
                "source_name": "SwitchSource",
                "title": "Metroid Dread [DLC]",
                "filename": "Metroid Dread [DLC].nsp",
                "direct_url": "https://cdn.example.com/md-dlc.nsp",
                "is_downloadable": True,
                "release_role": "dlc",
            },
        ]
        bundles = build_release_bundles(mirrors, "Metroid Dread", "Switch")
        self.assertEqual(len(bundles), 1)
        ordered_urls = [it["direct_url"] for it in bundles[0]["items"]]
        self.assertEqual(
            ordered_urls,
            [
                "https://cdn.example.com/md.part1.rar",
                "https://cdn.example.com/md.part2.rar",
                "https://cdn.example.com/md-upd.nsp",
                "https://cdn.example.com/md-dlc.nsp",
            ],
        )

    def test_smart_search_console_and_genre_parsing(self):
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE games (id TEXT PRIMARY KEY, platform TEXT, genre TEXT)")
        cur.execute("CREATE TABLE game_genres (game_id TEXT, genre TEXT)")
        for gid, plat, genre in [
            ("1", "Switch2", "Action"),
            ("2", "PS5", "Racing"),
            ("3", "SNES", "RPG"),
            ("4", "Genesis", "Action"),
        ]:
            cur.execute("INSERT INTO games VALUES (?, ?, ?)", (gid, plat, genre))
            cur.execute("INSERT INTO game_genres VALUES (?, ?)", (gid, genre))
        conn.commit()

        games_router.invalidate_catalog_meta_cache()
        games_router._PLATFORM_CANONICAL_MAP.clear()
        games_router._GENRE_CANONICAL_MAP.clear()
        try:
            p, g, q, info = games_router._parse_smart_search(cur, "switch 2", None, None)
            self.assertEqual((p, g, q), ("Switch2", None, ""))
            self.assertEqual(info["platform"], "Switch2")

            p, g, q, info = games_router._parse_smart_search(cur, "ps5 racing", None, None)
            self.assertEqual((p, g, q), ("PS5", "Racing", ""))

            p, g, q, info = games_router._parse_smart_search(cur, "snes rpg final fantasy", None, None)
            self.assertEqual((p, g, q), ("SNES", "RPG", "final fantasy"))

            # Literal title guard for "Action 52"
            p, g, q, info = games_router._parse_smart_search(cur, "Action 52", None, None)
            self.assertEqual((p, g, q, info), (None, None, "Action 52", None))
        finally:
            games_router.invalidate_catalog_meta_cache()
            games_router._PLATFORM_CANONICAL_MAP.clear()
            games_router._GENRE_CANONICAL_MAP.clear()
            conn.close()


if __name__ == "__main__":
    unittest.main()
