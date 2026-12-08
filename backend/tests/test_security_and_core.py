import asyncio
import importlib
import io
import json
import re
import socket
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient

from app import main as main_mod
from app.main import API_SESSION_TOKEN, app
from app.routers import games as games_router
from app.routers.covers import _detect_verified_image
from app.scrapers.providers.json_torrent_provider import JsonTorrentApiProvider
from app.scrapers.providers.rss_torrent_provider import RssTorrentFeedProvider
from app.scrapers.providers.stremio_addon_provider import StremioAddonProvider
from app.scrapers.providers.torznab_provider import TorznabSearchProvider
from app.services import cloud_storage_service as cloud_svc
from app.services import downloader as dl_svc
from app.services import realdebrid_service as rd_svc
from app.services import thegamesdb_service as tgdb_svc
from app.services.downloader import (
    ArchivePlatformMismatchError,
    _is_valid_failover_candidate,
    _safe_extract_zip,
    extract_and_resolve_rom_files,
)
from app.services.mirror_resolver import (
    _has_positive_platform_evidence,
    _infer_release_role,
    _platform_conflicts,
    _url_matches_slug,
    build_release_bundles,
    clean_title_for_search,
    mirror_resolver,
    title_matches_game,
    validate_archive_member_names,
)
from app.services.torrent_policy import check_torrent_download_allowed, normalize_torrent_mode
from app.services.url_validation import ALLOWED_COVER_HOSTS, make_ssrf_redirect_hook, validate_url

AUTH_HEADERS = {"X-OmniVault-Token": API_SESSION_TOKEN}


class SecurityAndCoreTests(unittest.TestCase):
    def test_no_insecure_tls_or_hardcoded_consoleroms_or_author_defaults(self):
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

        for clean_path in (
            APP_DIR / "database.py",
            APP_DIR / "services" / "storage_service.py",
            APP_DIR / "scrapers" / "full_library_scraper.py",
            BACKEND_DIR / "batch_wiki_enrichment.py",
        ):
            self.assertNotIn("/Volumes/ROMS", clean_path.read_text(encoding="utf-8"), f"Found /Volumes/ROMS in {clean_path}")

    def test_populate_50k_catalog_import_has_no_side_effects(self):
        mod = importlib.import_module("populate_50k_catalog")
        self.assertTrue(callable(mod.main))

    def test_url_validation_ssrf_dns_and_redirect_hook(self):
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

        # DNS resolution SSRF block
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        with patch("app.services.url_validation.socket.getaddrinfo", return_value=fake_addr):
            with self.assertRaises(ValueError):
                validate_url("https://rebind.example.com/rom.zip", allow_loopback=False, resolve_dns=True)

        # Redirect SSRF hook
        hook = make_ssrf_redirect_hook(allow_loopback=False)
        req = httpx.Request("GET", "https://mirror.example.com/dl")
        resp_bad = httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"}, request=req)
        with self.assertRaises(ValueError):
            asyncio.run(hook(resp_bad))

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

    def test_api_auth_secret_redaction_and_cors(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            conn = sqlite3.connect(db_file)
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "CREATE TABLE custom_providers (id TEXT PRIMARY KEY, name TEXT, type TEXT, endpoint_url TEXT, api_key TEXT, config_json TEXT, is_enabled INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
            conn.execute(
                "CREATE TABLE games (id TEXT PRIMARY KEY, title TEXT, slug TEXT, platform TEXT, platform_name TEXT, genre TEXT, release_year INTEGER, developer TEXT, publisher TEXT, rating REAL, rating_count INTEGER, description TEXT, box_art_2d TEXT, box_art_3d TEXT, backdrop TEXT, trailer_url TEXT, screenshots TEXT, direct_download_url TEXT, magnet_uri TEXT, file_size_mb REAL, rom_format TEXT, is_featured INTEGER)"
            )
            conn.execute("INSERT INTO settings VALUES ('realdebrid_api_key', 'SUPER_SECRET_RD_TOKEN')")
            conn.execute("INSERT INTO settings VALUES ('cloud_storage_config', '{\"password\":\"WEBDAV_SECRET\"}')")
            conn.execute("INSERT INTO settings VALUES ('theme', 'dark')")
            conn.execute(
                "INSERT INTO custom_providers (id, name, type, endpoint_url, api_key, config_json, is_enabled) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("p1", "Local Prowlarr", "torznab", "http://127.0.0.1:9696/1/api", "PROWLARR_SECRET_KEY", "{}", 1),
            )
            conn.execute("INSERT INTO games (id, title, platform) VALUES ('existing-game-1', 'Super Mario World', 'SNES')")
            conn.commit()
            conn.close()

            def _get_test_conn():
                c = sqlite3.connect(db_file)
                c.row_factory = sqlite3.Row
                return c

            with (
                patch("app.main.get_db_connection", side_effect=_get_test_conn),
                patch("app.scrapers.providers.manager.get_db_connection", side_effect=_get_test_conn),
                patch("app.routers.scrape.get_db_connection", side_effect=_get_test_conn),
            ):
                client = TestClient(app)

                # Health is public, /api/settings requires X-OmniVault-Token
                self.assertEqual(client.get("/api/health").status_code, 200)
                self.assertEqual(client.get("/api/settings").status_code, 401)
                self.assertEqual(client.get("/api/providers").status_code, 401)

                settings_resp = client.get("/api/settings", headers=AUTH_HEADERS)
                self.assertEqual(settings_resp.status_code, 200)
                settings_data = settings_resp.json()
                self.assertEqual(settings_data["theme"], "dark")
                self.assertEqual(settings_data["realdebrid_api_key"], "***configured***")
                self.assertEqual(settings_data["cloud_storage_config"], "***configured***")
                self.assertNotIn("SUPER_SECRET_RD_TOKEN", settings_resp.text)
                self.assertNotIn("WEBDAV_SECRET", settings_resp.text)

                prov_resp = client.get("/api/providers", headers=AUTH_HEADERS)
                self.assertEqual(prov_resp.status_code, 200)
                provs = prov_resp.json()["providers"]
                self.assertEqual(len(provs), 1)
                self.assertEqual(provs[0]["api_key"], "")
                self.assertTrue(provs[0]["has_api_key"])
                self.assertNotIn("PROWLARR_SECRET_KEY", prov_resp.text)

                # H-5: Reject overwriting an existing game_id on /api/scrape/import
                dup_resp = client.post(
                    "/api/scrape/import",
                    headers=AUTH_HEADERS,
                    json={"id": "existing-game-1", "title": "Overwrite Attempt", "platform": "SNES"},
                )
                self.assertEqual(dup_resp.status_code, 409)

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

                # Emulator registry & nxnative status
                emu_resp = client.get("/api/emulators/platform/Switch", headers=AUTH_HEADERS)
                self.assertEqual(emu_resp.status_code, 200)
                emu_data = emu_resp.json()
                self.assertTrue(any("github.com/" in e["github_url"] for e in emu_data["emulators"]))
                self.assertEqual(emu_data["nxnative"]["required_macos"], "26.6+")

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

    def test_torznab_stremio_and_torrent_policy(self):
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
            def __init__(self, payload):
                self.status_code = 200
                self.headers = {"content-type": "application/json"}
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        class FakeClient:
            def __init__(self, payload):
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, *args, **kwargs):
                return FakeResp(self._payload)

        with patch("app.scrapers.providers.torznab_provider.httpx.AsyncClient", return_value=FakeClient(raw)):
            res = asyncio.run(prov.search("Super Mario World", "SNES"))
        self.assertEqual(len(res), 1)
        self.assertIsNone(res[0]["magnet_uri"])
        self.assertEqual(res[0]["torrent_url"], "https://indexer.example/dl/1.torrent")
        self.assertEqual(res[0]["seeders"], 0)
        self.assertTrue(res[0]["id"].startswith("torznab-"))

        # Stremio RD addon provider parses valid infoHash & rejects unsafe ones
        stremio_prov = StremioAddonProvider("strem-1", "DebridAddon", "https://addon.example.com/manifest.json")
        stremio_payload = {
            "streams": [
                {"title": "Super Mario World (USA) [12 MB]", "infoHash": "a" * 40, "seeders": 12},
                {"title": "Super Mario World [BAD]", "infoHash": "not_valid_hash"},
            ]
        }
        with patch("app.scrapers.providers.stremio_addon_provider.httpx.AsyncClient", return_value=FakeClient(stremio_payload)):
            s_res = asyncio.run(stremio_prov.search("Super Mario World", "SNES"))
        self.assertEqual(len(s_res), 1)
        self.assertTrue(s_res[0]["magnet_uri"].startswith("magnet:?xt=urn:btih:" + ("a" * 40)))

        # Torrent policy checks
        self.assertEqual(normalize_torrent_mode("RD_ONLY"), "rd_only")
        with self.assertRaises(ValueError):
            normalize_torrent_mode("invalid")

        with patch("app.services.torrent_policy.get_torrent_mode", return_value="off"):
            ok, _ = check_torrent_download_allowed(rd_active=True)
            self.assertFalse(ok)
        with patch("app.services.torrent_policy.get_torrent_mode", return_value="rd_only"):
            self.assertFalse(check_torrent_download_allowed(rd_active=False)[0])
            self.assertTrue(check_torrent_download_allowed(rd_active=True)[0])
        with patch("app.services.torrent_policy.get_torrent_mode", return_value="p2p"):
            self.assertTrue(check_torrent_download_allowed(rd_active=False)[0])

        # Info-hash regex guard
        pattern = r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|[A-Za-z2-7]{32}"
        self.assertIsNotNone(re.fullmatch(pattern, "a" * 40))
        self.assertIsNone(re.fullmatch(pattern, "bad_hash&dn=evil"))

    def test_release_bundles_and_platform_conflicts(self):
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

            p, g, q, info = games_router._parse_smart_search(cur, "Action 52", None, None)
            self.assertEqual((p, g, q, info), (None, None, "Action 52", None))
        finally:
            games_router.invalidate_catalog_meta_cache()
            games_router._PLATFORM_CANONICAL_MAP.clear()
            games_router._GENRE_CANONICAL_MAP.clear()
            conn.close()

    def test_realdebrid_resolve_magnet_files_keeps_all_game_files(self):
        class FakeRDResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class FakeRDClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                if url.endswith("/torrents/addMagnet"):
                    return FakeRDResp(201, {"id": "tor123"})
                if "/torrents/selectFiles/" in url:
                    return FakeRDResp(204, {})
                return FakeRDResp(404, {})

            async def get(self, url, **kwargs):
                return FakeRDResp(
                    200,
                    {
                        "status": "downloaded",
                        "files": [
                            {"id": 1, "path": "/Readme.nfo", "bytes": 1024, "selected": 1},
                            {"id": 2, "path": "/Game [DLC].nsp", "bytes": 50_000_000, "selected": 1},
                            {"id": 3, "path": "/Game [UPD v1.2].nsp", "bytes": 200_000_000, "selected": 1},
                            {"id": 4, "path": "/Game [Base].nsp", "bytes": 4_000_000_000, "selected": 1},
                        ],
                        "links": [
                            "https://real-debrid.com/d/NFO",
                            "https://real-debrid.com/d/DLC",
                            "https://real-debrid.com/d/UPD",
                            "https://real-debrid.com/d/BASE",
                        ],
                    },
                )

            async def delete(self, url, **kwargs):
                return FakeRDResp(204, {})

        async def _fake_unrestrict(link):
            mapping = {
                "https://real-debrid.com/d/BASE": {"download": "https://cdn.example/base.nsp", "filename": "Game [Base].nsp", "filesize": 4_000_000_000},
                "https://real-debrid.com/d/UPD": {"download": "https://cdn.example/upd.nsp", "filename": "Game [UPD v1.2].nsp", "filesize": 200_000_000},
                "https://real-debrid.com/d/DLC": {"download": "https://cdn.example/dlc.nsp", "filename": "Game [DLC].nsp", "filesize": 50_000_000},
            }
            return mapping.get(link)

        with (
            patch.object(rd_svc, "_get_rd_credentials", return_value={"enabled": True, "api_key": "k"}),
            patch.object(rd_svc.httpx, "AsyncClient", return_value=FakeRDClient()),
            patch.object(rd_svc, "unrestrict_link", side_effect=_fake_unrestrict),
        ):
            files = asyncio.run(rd_svc.resolve_magnet_files("magnet:?xt=urn:btih:" + ("a" * 40)))

        self.assertEqual([f["release_role"] for f in files], ["base", "update", "dlc"])
        self.assertEqual([f["filename"] for f in files], ["Game [Base].nsp", "Game [UPD v1.2].nsp", "Game [DLC].nsp"])

    def test_cloud_filename_truncation_guard(self):
        full_fb = "Pokemon Legends Z-A [0100F43008C44000][v0][Base].nsp"
        # Server truncated filename to 50 chars and lost .nsp
        cut_50 = full_fb[:50]
        self.assertEqual(len(cut_50), 50)
        resolved = cloud_svc.resolve_safe_cloud_filename(
            full_fb,
            f'attachment; filename="{cut_50}"',
            "https://cdn.example/dl/123",
            "Switch2",
        )
        self.assertEqual(resolved, full_fb)

        # Generic fallback still repairs truncated CD by restoring platform default .nsp
        repaired = cloud_svc.resolve_safe_cloud_filename(
            "rom_archive.zip",
            f'attachment; filename="{cut_50}"',
            "https://cdn.example/dl/123",
            "Switch2",
        )
        self.assertTrue(repaired.endswith(".nsp"))
        self.assertIn("Pokemon Legends Z-A", repaired)

        # RFC 5987 filename* wins when complete
        rfc_res = cloud_svc.resolve_safe_cloud_filename(
            "rom_archive.zip",
            'attachment; filename="short"; filename*=UTF-8\'\'Metroid%20Prime%204%20%5BBase%5D.nsp',
            "https://cdn.example/dl/999",
            "Switch2",
        )
        self.assertEqual(rfc_res, "Metroid Prime 4 [Base].nsp")

    def test_gdrive_resumable_upload_retry_unknown_length_and_quota(self):
        # 1. Retry after 503 with 308 Range probe recovery
        class RetryFakeClient:
            def __init__(self):
                self.calls = []

            async def put(self, url, content=b"", headers=None):
                self.calls.append(dict(headers or {}))
                req = httpx.Request("PUT", url)
                if len(self.calls) == 1:
                    return httpx.Response(503, text="backendError", request=req)
                if len(self.calls) == 2:
                    return httpx.Response(308, headers={"Range": "bytes=0-1023"}, request=req)
                return httpx.Response(200, request=req)

        rc = RetryFakeClient()
        with patch.object(cloud_svc.asyncio, "sleep", return_value=None):
            new_sent = asyncio.run(
                cloud_svc._put_cloud_chunk_with_retry(
                    rc,
                    "gdrive",
                    {"refresh_token": ""},
                    {"token": "tok"},
                    "https://upload.example/session",
                    b"x" * 2048,
                    0,
                    2048,
                    is_final=True,
                )
            )
        self.assertEqual(new_sent, 2048)
        self.assertEqual(rc.calls[1]["Content-Range"], "bytes */2048")
        # Third call resumes only unacknowledged tail bytes 1024-2047
        self.assertEqual(rc.calls[2]["Content-Range"], "bytes 1024-2047/2048")

        # 2. 403 storageQuotaExceeded raises CloudStorageQuotaError immediately
        class QuotaFakeClient:
            async def put(self, url, content=b"", headers=None):
                req = httpx.Request("PUT", url)
                return httpx.Response(403, text='{"error":{"errors":[{"reason":"storageQuotaExceeded"}]}}', request=req)

        with self.assertRaises(cloud_svc.CloudStorageQuotaError):
            asyncio.run(
                cloud_svc._put_cloud_chunk_with_retry(
                    QuotaFakeClient(),
                    "gdrive",
                    {"refresh_token": ""},
                    {"token": "tok"},
                    "https://upload.example/session",
                    b"x" * 2048,
                    0,
                    2048,
                    is_final=True,
                )
            )

        # 3. Google Drive streaming succeeds when mirror omits Content-Length
        captured_ranges = []
        payload_bytes = b"A" * 4096

        class UnknownLenStreamResp:
            status_code = 200
            headers = {"Content-Type": "application/octet-stream", "Content-Disposition": 'attachment; filename="Demo [Base].nsp"'}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, chunk_size=131072):
                for off in range(0, len(payload_bytes), 1024):
                    yield payload_bytes[off : off + 1024]

        class UnknownLenClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, headers=None):
                return UnknownLenStreamResp()

            async def put(self, url, content=b"", headers=None):
                captured_ranges.append((headers or {}).get("Content-Range"))
                return httpx.Response(200, request=httpx.Request("PUT", url))

        async def _fake_open_session(up_client, pid, pcfg, token_box, clean_plat, filename, total_bytes):
            self.assertEqual(total_bytes, 0)
            return ("https://upload.example/s1", 2048, f"Google Drive:/OmniVault/ROMs/{clean_plat}/{filename}")

        with (
            patch.object(cloud_svc, "_load_raw_cloud_config", return_value={"default_target": "gdrive", "providers": {"gdrive": {"access_token": "tok", "prefer_api": True}}}),
            patch.object(cloud_svc, "_find_rclone_binary", return_value=None),
            patch.object(cloud_svc.httpx, "AsyncClient", return_value=UnknownLenClient()),
            patch.object(cloud_svc, "_open_cloud_upload_session", side_effect=_fake_open_session),
        ):
            res = asyncio.run(
                cloud_svc.stream_url_to_cloud_api(
                    provider_id="gdrive",
                    source_url="https://mirror.example/game.nsp",
                    request_headers={},
                    fallback_filename="Demo [Base].nsp",
                    platform="Switch2",
                )
            )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["total_bytes"], 4096)
        self.assertEqual(captured_ranges, ["bytes 0-2047/*", "bytes 2048-4095/4096"])

    def test_failover_excludes_updates_and_pc_gog_archives(self):
        self.assertTrue(_platform_conflicts("Resident.Evil-GOG.rar", "Switch2", "Resident Evil"))
        self.assertTrue(_platform_conflicts("Some.Game.FitGirl.Repack.rar", "Switch", "Some Game"))
        self.assertEqual(_infer_release_role("Game [UPD]", "", "Game [0100123456789800].nsp"), "update")
        self.assertEqual(_infer_release_role("Game DLC Pack", "", "Game [0100123456789001].nsp"), "dlc")
        self.assertEqual(_infer_release_role("Game [Base].nsp", "", "Game [0100123456789000][v0].nsp"), "base")

        seen = {"https://dead.example/base.nsp"}
        bad_pc = {"title": "Resident Evil", "filename": "Resident.Evil-GOG.rar", "direct_url": "https://cdn.example/re-gog.rar", "is_direct": True}
        bad_upd = {"title": "Resident Evil [Update v1.2]", "filename": "RE_UPD.nsp", "direct_url": "https://cdn.example/re-upd.nsp", "is_direct": True, "release_role": "update"}
        good_base = {"title": "Resident Evil [Base]", "filename": "Resident Evil [Base].nsp", "direct_url": "https://cdn.example/re-base.nsp", "is_direct": True, "release_role": "base"}

        self.assertFalse(_is_valid_failover_candidate(bad_pc, "Switch2", "Resident Evil", "base", seen))
        self.assertFalse(_is_valid_failover_candidate(bad_upd, "Switch2", "Resident Evil", "base", seen))
        self.assertTrue(_is_valid_failover_candidate(good_base, "Switch2", "Resident Evil", "base", seen))

    def test_extract_and_resolve_rom_files_multi_file_switch_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "Metroid_Pack.zip"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("Metroid [Base].nsp", b"B" * 2048)
                zf.writestr("Metroid [UPD v1.1].nsp", b"U" * 1024)
                zf.writestr("Metroid [DLC].nsp", b"D" * 512)
            zip_path.write_bytes(buf.getvalue())

            resolved = extract_and_resolve_rom_files(zip_path, "Metroid", "Switch2")
            self.assertEqual([p.name for p in resolved], ["Metroid [Base].nsp", "Metroid [UPD v1.1].nsp", "Metroid [DLC].nsp"])
            self.assertFalse(zip_path.exists())

    def test_multipart_archive_detection_and_safe_extraction(self):
        self.assertEqual(dl_svc.is_multipart_archive_path(Path("Game.part1.rar")), (True, 1))
        self.assertEqual(dl_svc.is_multipart_archive_path(Path("Game.part02.rar")), (True, 2))
        self.assertEqual(dl_svc.is_multipart_archive_path(Path("Game.7z.001")), (True, 1))
        self.assertEqual(dl_svc.is_multipart_archive_path(Path("Game.r00")), (True, 2))
        self.assertEqual(dl_svc.is_multipart_archive_path(Path("NormalGame.zip")), (False, None))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Missing sibling part2 -> returns [archive_path] cleanly without crashing
            part1 = tmp_dir / "Metroid.part1.rar"
            part1.write_bytes(b"NOT_EXTRACTED")
            self.assertEqual(extract_and_resolve_rom_files(part1, "Metroid", "Switch2"), [part1])

            # Corrupt zip -> returns [corrupt_zip] cleanly without raising
            bad_zip = tmp_dir / "Corrupt.zip"
            bad_zip.write_bytes(b"not a zip archive")
            self.assertEqual(extract_and_resolve_rom_files(bad_zip, "Corrupt", "SNES"), [bad_zip])

    def test_multipart_group_abort_on_part_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1_file = Path(tmp) / "Game.part1.rar"
            p1_file.write_bytes(b"PART1DATA")

            saved_queue = list(dl_svc.DOWNLOAD_QUEUE)
            saved_states = dict(dl_svc.DOWNLOAD_STATES)
            saved_groups = dict(dl_svc.PART_GROUPS)
            updated_db_rows = []
            try:
                pg_id = "pg-test-base"
                dl_svc.PART_GROUPS[pg_id] = {"failed": False, "completed_paths": [str(p1_file)], "total": 3}
                dl_svc.DOWNLOAD_QUEUE[:] = [
                    {"download_id": "d3", "part_group_id": pg_id, "game_title": "Game [Base Part 3]"},
                    {"download_id": "other", "part_group_id": None, "game_title": "Unrelated Game"},
                ]
                dl_svc.DOWNLOAD_STATES["d3"] = {"id": "d3", "status": "queued", "eta": "Queued"}
                dl_svc.DOWNLOAD_STATES["other"] = {"id": "other", "status": "queued", "eta": "Queued"}

                with patch.object(dl_svc, "update_db_download", side_effect=lambda did, flds: updated_db_rows.append((did, dict(flds)))):
                    aborted = dl_svc._abort_part_group(pg_id, "d2", 2, "HTTP 404")

                self.assertEqual(aborted, 1)
                self.assertTrue(dl_svc.PART_GROUPS[pg_id]["failed"])
                self.assertEqual([j["download_id"] for j in dl_svc.DOWNLOAD_QUEUE], ["other"])
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d3"]["status"], "error")
                self.assertIn("Part 2 failed", dl_svc.DOWNLOAD_STATES["d3"]["error_message"])
                self.assertFalse(p1_file.exists())
                self.assertEqual(len(updated_db_rows), 1)
                self.assertEqual(updated_db_rows[0][0], "d3")
            finally:
                dl_svc.DOWNLOAD_QUEUE[:] = saved_queue
                dl_svc.DOWNLOAD_STATES.clear()
                dl_svc.DOWNLOAD_STATES.update(saved_states)
                dl_svc.PART_GROUPS.clear()
                dl_svc.PART_GROUPS.update(saved_groups)

    def test_tgdb_live_web_parsers_and_platform_mapping(self):
        tgdb_svc._PLATFORM_NAME_REVERSE_CACHE = None
        self.assertEqual(tgdb_svc._resolve_platform_from_tgdb_name("Nintendo Switch 2"), ("Switch2", "Nintendo Switch 2"))
        self.assertEqual(tgdb_svc._resolve_platform_from_tgdb_name("Sony Playstation 5"), ("PS5", "PlayStation 5"))
        self.assertEqual(tgdb_svc._resolve_platform_from_tgdb_name("PC"), ("Windows", "Windows (PC)"))
        self.assertEqual(tgdb_svc._resolve_platform_from_tgdb_name("Mac OS"), ("macOS", "macOS"))

        list_html = """
        <a href="./game.php?id=144478">
          <div class="card">
            <img src="https://cdn.thegamesdb.net/images/thumb/boxart/front/144478-1.jpg">
            <div class="card-footer">
              <p>Metroid Prime 4: Beyond</p>
              <p>NTSC</p>
              <p>2026-12-04</p>
              <p class="text-muted">Nintendo Switch 2</p>
            </div>
          </div>
        </a>
        """
        list_parsed = tgdb_svc._parse_tgdb_list_games_html(list_html)
        self.assertEqual(len(list_parsed), 1)
        self.assertEqual(list_parsed[0]["gid"], 144478)
        self.assertEqual(list_parsed[0]["title"], "Metroid Prime 4: Beyond")
        self.assertEqual(list_parsed[0]["release_date"], "2026-12-04")
        self.assertEqual(list_parsed[0]["platform_name"], "Nintendo Switch 2")
        self.assertIn("/images/large/", list_parsed[0]["box_url"])

        recent_html = """
        <div class="row">
          <div class="col-3"><a href="/game.php?id=145069"><img src="https://cdn.thegamesdb.net/images/thumb/boxart/front/145069-1.jpg"></a></div>
          <div class="col-9">
            <h4><a href="/game.php?id=145069">Future Release 2026</a></h4>
            <h6 class="text-muted">Platform: Sony Playstation 5</h6>
            <p>Released 2026-11-28. Brand new PS5 action adventure title.... <a href="/game.php?id=145069">Read More</a></p>
          </div>
        </div>
        """
        recent_parsed = tgdb_svc._parse_tgdb_recently_added_html(recent_html)
        self.assertEqual(len(recent_parsed), 1)
        self.assertEqual(recent_parsed[0]["gid"], 145069)
        self.assertEqual(recent_parsed[0]["platform_name"], "Sony Playstation 5")
        self.assertEqual(recent_parsed[0]["release_date"], "2026-11-28")
        self.assertTrue(recent_parsed[0]["overview"].startswith("Released 2026-11-28"))

    def test_strict_platform_isolation_and_extension_validation(self):
        # Strict cross-console conflict checks (no silent PS4->PS5, Switch<->Switch2, NDS->3DS, GC->Wii, X360->XSX)
        self.assertTrue(_platform_conflicts("Elden Ring [PS4]", "PS5", "Elden Ring"))
        self.assertTrue(_platform_conflicts("UP0001-CUSA12345_00-GAME.pkg", "PS5", "Some Game"))
        self.assertTrue(_platform_conflicts("Mario Kart [Nintendo Switch]", "Switch2", "Mario Kart"))
        self.assertTrue(_platform_conflicts("Donkey Kong Bananza [Switch 2]", "Switch", "Donkey Kong Bananza"))
        self.assertTrue(_platform_conflicts("Pokemon Black [NDS]", "3DS", "Pokemon Black"))
        self.assertTrue(_platform_conflicts("Mario Kart 7.cia", "NDS", "Mario Kart 7"))
        self.assertTrue(_platform_conflicts("Super Mario Sunshine [GameCube]", "Wii", "Super Mario Sunshine"))
        self.assertTrue(_platform_conflicts("Splatoon [Wii U]", "Wii", "Splatoon"))
        self.assertTrue(_platform_conflicts("Halo Reach [Xbox 360]", "XboxSeriesX", "Halo Reach"))
        self.assertTrue(_platform_conflicts("Halo Reach.xex", "Xbox", "Halo Reach"))

        # Extension-to-platform enforcement
        self.assertFalse(_platform_conflicts("Metroid Prime 4.nsp", "Switch2", "Metroid Prime 4"))
        self.assertFalse(_platform_conflicts("Metroid Dread.nsp", "Switch", "Metroid Dread"))
        self.assertTrue(_platform_conflicts("Metroid Dread.nsp", "PS4", "Metroid Dread"))
        self.assertTrue(_platform_conflicts("Metroid Dread.nsp", "Windows", "Metroid Dread"))
        self.assertTrue(_platform_conflicts("Bloodborne.pkg", "Switch", "Bloodborne"))
        self.assertFalse(_platform_conflicts("Bloodborne [PS4].pkg", "PS4", "Bloodborne"))
        self.assertTrue(_platform_conflicts("Super Metroid.gba", "SNES", "Super Metroid"))
        self.assertTrue(_platform_conflicts("Super Mario World.sfc", "NES", "Super Mario World"))
        self.assertTrue(_platform_conflicts("Hades-GOG.exe", "Switch", "Hades"))

        # Hostname branding must NOT cause false conflicts, while path segments DO enforce console checks
        self.assertFalse(_platform_conflicts("https://downloadgameps3.net/archives/12345", "PS4", "Bloodborne"))
        self.assertTrue(_platform_conflicts("https://example.com/ps4/game-pkg/", "PS5", "Bloodborne"))

        # Query-title exemption vs Switch 2 edition distinction
        self.assertFalse(_platform_conflicts("Classic NES Series - The Legend of Zelda (U).gba", "GBA", "Classic NES Series - The Legend of Zelda"))
        self.assertTrue(_platform_conflicts("The Legend of Zelda Tears of the Kingdom [Switch] [NSP]", "Switch2", "The Legend of Zelda: Tears of the Kingdom [Nintendo Switch 2 Edition]"))

        # URL slug boundary matcher (no substring leaking between playstation/playstation-4, wii/wii-u, gb/gba, nes/snes)
        self.assertFalse(_url_matches_slug("/roms/playstation-4/bloodborne", "playstation"))
        self.assertTrue(_url_matches_slug("/roms/playstation-4/bloodborne", "playstation-4"))
        self.assertFalse(_url_matches_slug("/roms/xbox-360/halo-3", "xbox"))
        self.assertFalse(_url_matches_slug("/roms/wii-u/splatoon", "wii"))
        self.assertTrue(_url_matches_slug("/roms/wii/mario-galaxy", "wii"))
        self.assertFalse(_url_matches_slug("/roms/gba/golden-sun", "gb"))
        self.assertTrue(_url_matches_slug("/roms/gb/tetris", "gb"))
        self.assertFalse(_url_matches_slug("/roms/snes/chrono-trigger", "nes"))
        self.assertFalse(_url_matches_slug("/roms/sega-genesis/sonic", "nes"))

    def test_torrent_providers_reject_untagged_pc_and_wrong_console(self):
        requested_urls = []

        class FakeResp:
            def __init__(self, status_code=200, json_data=None, text="", headers=None):
                self.status_code = status_code
                self._json = json_data
                self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
                self.headers = headers or {"content-type": "application/json"}

            def json(self):
                return self._json

        class FakeAsyncClient:
            def __init__(self, handler):
                self._handler = handler

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                requested_urls.append(url)
                return self._handler(url)

        # 1. JsonTorrentApiProvider: rejects untagged PC torrent & Switch 1 release when Switch2 is requested
        tpb_payload = [
            {"name": "Monster Hunter Stories 3: Twisted Reflection", "info_hash": "a" * 40, "seeders": 50, "size": 5_000_000_000},
            {"name": "Monster Hunter Stories 3: Twisted Reflection [Switch] [NSP]", "info_hash": "b" * 40, "seeders": 20, "size": 4_000_000_000},
            {"name": "Monster Hunter Stories 3: Twisted Reflection [Switch 2]", "info_hash": "c" * 40, "seeders": 15, "size": 6_000_000_000},
        ]
        json_prov = JsonTorrentApiProvider("tpb", "TPB", "https://apibay.example.org/q.php")
        with patch("app.scrapers.providers.json_torrent_provider.httpx.AsyncClient", return_value=FakeAsyncClient(lambda u: FakeResp(json_data=tpb_payload))):
            j_res = asyncio.run(json_prov.search("Monster Hunter Stories 3: Twisted Reflection", "Switch2"))
        self.assertEqual(len(j_res), 1)
        self.assertIn("[Switch 2]", j_res[0]["title"])
        # Ensure bare untagged query is NOT dispatched for Switch2
        self.assertFalse(any(u.endswith("q=Monster+Hunter+Stories+3+Twisted+Reflection&cat=400") for u in requested_urls))

        # 2. RssTorrentFeedProvider: rejects untagged and [PC] items when PS5 is requested
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
          <item><title>Elden Ring</title><link>magnet:?xt=urn:btih:1111111111111111111111111111111111111111</link></item>
          <item><title>Elden Ring [PS4]</title><link>magnet:?xt=urn:btih:2222222222222222222222222222222222222222</link></item>
          <item><title>Elden Ring [PS5]</title><link>magnet:?xt=urn:btih:3333333333333333333333333333333333333333</link></item>
        </channel></rss>"""
        rss_prov = RssTorrentFeedProvider("nyaa", "Nyaa", "https://nyaa.example.org")
        with patch("app.scrapers.providers.rss_torrent_provider.httpx.AsyncClient", return_value=FakeAsyncClient(lambda u: FakeResp(text=rss_xml, headers={"content-type": "application/xml"}))):
            r_res = asyncio.run(rss_prov.search("Elden Ring", "PS5"))
        self.assertEqual(len(r_res), 1)
        self.assertEqual(r_res[0]["title"], "Elden Ring [PS5]")

        # 3. TorznabSearchProvider: rejects wrong Torznab category (4050 Windows) & conflicting console tags
        torz_payload = {
            "channel": {
                "item": [
                    {"title": "Hollow Knight", "category": "4050", "link": "https://idx.example/pc.torrent", "size": 2000000, "seeders": 10},
                    {"title": "Hollow Knight [PS4]", "category": "1180", "link": "https://idx.example/ps4.torrent", "size": 2000000, "seeders": 10},
                    {"title": "Hollow Knight [Switch]", "category": "1000", "link": "https://idx.example/nsw.torrent", "size": 2000000, "seeders": 10},
                ]
            }
        }
        torz_prov = TorznabSearchProvider("tz2", "Tz2", "http://127.0.0.1:9696/api", "k")
        with patch("app.scrapers.providers.torznab_provider.httpx.AsyncClient", return_value=FakeAsyncClient(lambda u: FakeResp(json_data=torz_payload))):
            t_res = asyncio.run(torz_prov.search("Hollow Knight", "Switch"))
        self.assertEqual(len(t_res), 1)
        self.assertEqual(t_res[0]["title"], "Hollow Knight [Switch]")

    def test_get_rom_mirrors_drops_wrong_platform_after_rd_check(self):
        fake_source = {
            "id": "nsw-src",
            "name": "SwitchSource",
            "url": "https://switchsrc.example.com",
            "adapter": "wp_hoster",
            "platforms": ["Switch"],
            "supports_direct_download": True,
            "priority": 10,
            "config": {},
        }
        fake_scraped = [
            {
                "title": "Hades [Base Game]",
                "platform": "Switch",
                "filename": "Hades_Base.nsp",
                "direct_url": "https://1fichier.com/?wrongpcfile001",
                "source_id": "nsw-src",
                "source_name": "SwitchSource",
                "is_direct_downloadable": True,
                "match_score": 1.0,
                "release_role": "base",
            },
            {
                "title": "Hades [Base Game NSP]",
                "platform": "Switch",
                "filename": "Hades_Base.nsp",
                "direct_url": "https://1fichier.com/?validswitch002",
                "source_id": "nsw-src",
                "source_name": "SwitchSource",
                "is_direct_downloadable": True,
                "match_score": 1.0,
                "release_role": "base",
            },
        ]

        async def _fake_rd_check(url):
            if "wrongpcfile001" in url:
                return {"status": "ok", "filename": "Hades-GOG-Setup.exe", "filesize": 4_000_000_000}
            return {"status": "ok", "filename": "Hades [0100535012974000][v0].nsp", "filesize": 6_000_000_000}

        with (
            patch("app.services.mirror_resolver.list_mirror_sources", return_value=[fake_source]),
            patch("app.services.mirror_resolver.is_realdebrid_active", return_value=True),
            patch("app.services.mirror_resolver.get_torrent_mode", return_value="rd_only"),
            patch.object(mirror_resolver, "scrape_source", return_value=fake_scraped),
            patch("app.services.mirror_resolver.check_hoster_link", side_effect=_fake_rd_check),
            patch("app.scrapers.providers.manager.get_active_provider_instances", return_value=[]),
        ):
            mirrors = asyncio.run(mirror_resolver.get_rom_mirrors("Hades", "Switch"))
        self.assertEqual(len(mirrors), 1)
        self.assertIn("validswitch002", mirrors[0]["direct_url"])

    def test_archive_inner_member_validation_and_remote_peeking(self):
        # 1. Pure validate_archive_member_names helper
        ok, msg = validate_archive_member_names(["Hades-GOG/setup.exe", "readme.txt"], "Switch", "Hades")
        self.assertFalse(ok)
        self.assertIn("setup.exe", msg or "")
        self.assertFalse(validate_archive_member_names(["Super Metroid.gba"], "SNES", "Super Metroid")[0])
        self.assertFalse(validate_archive_member_names(["UP0001-CUSA12345_00-GAME.pkg"], "PS5", "Some Game")[0])
        self.assertFalse(validate_archive_member_names(["Game [Switch].nsp"], "Switch2", "Game")[0])

        self.assertTrue(validate_archive_member_names(["Hades.nsp", "readme.txt"], "Switch", "Hades")[0])
        self.assertTrue(validate_archive_member_names(["Hades/setup.exe"], "Windows", "Hades")[0])
        self.assertTrue(validate_archive_member_names(["Game.iso"], "PS2", "Game")[0])

        # 2. Local ZIP extraction guard (auto_extract enabled AND disabled)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_zip = tmp_path / "Metroid.zip"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("Hades-GOG/setup.exe", b"MZ" * 200)
                zf.writestr("readme.txt", b"info")
            bad_zip.write_bytes(buf.getvalue())

            with patch.object(dl_svc, "_is_auto_extract_enabled", return_value=True):
                with self.assertRaises(ArchivePlatformMismatchError):
                    extract_and_resolve_rom_files(bad_zip, "Metroid", "Switch")
            self.assertFalse(bad_zip.exists())
            self.assertFalse((tmp_path / "Hades-GOG" / "setup.exe").exists())

            # Even with auto_extract=False, readonly inspection rejects & cleans bad archive
            bad_zip.write_bytes(buf.getvalue())
            with patch.object(dl_svc, "_is_auto_extract_enabled", return_value=False):
                with self.assertRaises(ArchivePlatformMismatchError):
                    extract_and_resolve_rom_files(bad_zip, "Metroid", "Switch")
            self.assertFalse(bad_zip.exists())

            # Clean Switch ZIP extracts and removes archive cleanly
            good_zip = tmp_path / "Metroid_Clean.zip"
            buf_ok = io.BytesIO()
            with zipfile.ZipFile(buf_ok, "w") as zf:
                zf.writestr("Metroid.nsp", b"NSP" * 200)
                zf.writestr("readme.txt", b"info")
            good_zip.write_bytes(buf_ok.getvalue())
            with patch.object(dl_svc, "_is_auto_extract_enabled", return_value=True):
                resolved = extract_and_resolve_rom_files(good_zip, "Metroid", "Switch")
            self.assertEqual([p.name for p in resolved], ["Metroid.nsp"])
            self.assertFalse(good_zip.exists())

        # 3. Remote ZIP central-directory & RAR4 header parsers
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("Game-GOG/setup.exe", b"PAYLOAD" * 50)
        zip_bytes = zbuf.getvalue()
        parsed_zip_names = cloud_svc._parse_zip_tail_member_names(zip_bytes)
        self.assertEqual(parsed_zip_names, ["Game-GOG/setup.exe"])
        self.assertFalse(validate_archive_member_names(parsed_zip_names, "Switch", "Game")[0])

        # Valid minimal RAR4 archive signature + archive header (0x73) + file header (0x74)
        rar_sig = b"Rar!\x1a\x07\x00"
        arch_hdr = struct.pack("<HBHH", 0, 0x73, 0, 13) + b"\x00" * 6
        fname_bytes = b"Game-GOG.exe"
        file_hdr_size = 32 + len(fname_bytes)
        file_hdr = (
            struct.pack("<HBHH", 0, 0x74, 0x8000, file_hdr_size)
            + struct.pack("<IIBI I BB H I", 10, 10, 2, 0, 0, 29, 0x30, len(fname_bytes), 0x20)
            + fname_bytes
        )
        rar_bytes = rar_sig + arch_hdr + file_hdr
        parsed_rar_names = cloud_svc._parse_rar_head_member_names(rar_bytes)
        self.assertEqual(parsed_rar_names, ["Game-GOG.exe"])
        self.assertFalse(validate_archive_member_names(parsed_rar_names, "Switch", "Game")[0])

        # 4. stream_url_to_cloud_api rejects before upload on bad Content-Disposition & bad ZIP Range peek
        upload_opened = False

        async def _fail_if_opened(*args, **kwargs):
            nonlocal upload_opened
            upload_opened = True
            return ("https://upload.example/should_not_open", 2048, "remote")

        class PeekTestResp:
            def __init__(self, status_code=200, headers=None, content=b""):
                self.status_code = status_code
                self.headers = headers or {}
                self.content = content

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class PeekTestClient:
            def __init__(self, disp_name, total_len, range_bytes=b""):
                self._disp_name = disp_name
                self._total_len = total_len
                self._range_bytes = range_bytes

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, headers=None):
                hdrs = {
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": f'attachment; filename="{self._disp_name}"',
                    "Content-Length": str(self._total_len),
                }
                return PeekTestResp(200, hdrs)

            async def get(self, url, headers=None, timeout=None):
                return PeekTestResp(206, {}, self._range_bytes)

        with (
            patch.object(cloud_svc, "_load_raw_cloud_config", return_value={"default_target": "gdrive", "providers": {"gdrive": {"access_token": "tok", "prefer_api": True}}}),
            patch.object(cloud_svc, "_find_rclone_binary", return_value=None),
            patch.object(cloud_svc.httpx, "AsyncClient", return_value=PeekTestClient("Resident.Evil-GOG.rar", 5000)),
            patch.object(cloud_svc, "_open_cloud_upload_session", side_effect=_fail_if_opened),
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    cloud_svc.stream_url_to_cloud_api(
                        provider_id="gdrive",
                        source_url="https://mirror.example/dl/123",
                        request_headers={},
                        fallback_filename="Resident Evil.rar",
                        platform="Switch2",
                        game_title="Resident Evil",
                    )
                )
        self.assertFalse(upload_opened)

        with (
            patch.object(cloud_svc, "_load_raw_cloud_config", return_value={"default_target": "gdrive", "providers": {"gdrive": {"access_token": "tok", "prefer_api": True}}}),
            patch.object(cloud_svc, "_find_rclone_binary", return_value=None),
            patch.object(cloud_svc.httpx, "AsyncClient", return_value=PeekTestClient("HollowKnight.zip", len(zip_bytes), zip_bytes)),
            patch.object(cloud_svc, "_open_cloud_upload_session", side_effect=_fail_if_opened),
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    cloud_svc.stream_url_to_cloud_api(
                        provider_id="gdrive",
                        source_url="https://mirror.example/dl/456",
                        request_headers={},
                        fallback_filename="HollowKnight.zip",
                        platform="Switch",
                        game_title="Hollow Knight",
                    )
                )
        self.assertFalse(upload_opened)

    def test_switch2_scraping_and_false_rejection_fixes(self):
        from app.services import mirror_resolver as mr_svc

        # 1. NS2 / NSW2 tokens normalize cleanly and carry positive Switch2 evidence
        self.assertTrue(title_matches_game("Mario Kart World", "Mario Kart World NS2 NSP", platform="Switch2", strict=True)[0])
        self.assertTrue(_has_positive_platform_evidence("Mario Kart World NS2 NSP", "Switch2"))
        self.assertTrue(title_matches_game("Donkey Kong Bananza", "Donkey Kong Bananza NSW2 XCI", platform="Switch2", strict=True)[0])
        self.assertTrue(_has_positive_platform_evidence("Donkey Kong Bananza NSW2 XCI", "Switch2"))
        self.assertTrue(title_matches_game("Aggelos 2", "Aggelos 2 Switch 2 NSP", platform="Switch2", strict=True)[0])

        # 2. Switch 2 markers take precedence over parent '/switch/' path & clean site tagline
        self.assertFalse(
            _platform_conflicts(
                "https://nswsite.example/switch/mario-kart-world-switch-2/ Mario Kart World [Switch 2] [NSP]",
                "Switch2",
                "Mario Kart World",
            )
        )
        self.assertEqual(
            mr_svc._strip_html_title_site_suffix("Mario Kart World Switch 2 NSP - NSWMara | Free Nintendo Switch ROMs"),
            "Mario Kart World Switch 2 NSP",
        )
        # Switch 1 post without Switch 2 markers STILL conflicts with Switch2; PS5 still conflicts with Switch2
        self.assertTrue(_platform_conflicts("Hollow Knight [Nintendo Switch] [NSP]", "Switch2", "Hollow Knight"))
        self.assertTrue(_platform_conflicts("Mario Kart World [PS5]", "Switch2", "Mario Kart World"))

        # 3. En-dash & Switch 2 Edition cleanup for search queries
        self.assertEqual(
            clean_title_for_search("Super Mario Party Jamboree – Nintendo Switch 2 Edition + Jamboree TV"),
            "Super Mario Party Jamboree + Jamboree TV",
        )

        # 4. _scrape_wp_hoster on Switch-family source handles site <title>, parent breadcrumbs & Switch 2 exclusives
        sw_source = {
            "id": "nsw-fam",
            "name": "NSWVault",
            "url": "https://nswvault.example",
            "adapter": "wp_hoster",
            "platforms": ["Switch", "Switch2"],
            "supports_direct_download": False,
            "priority": 10,
            "config": {"search_path": "/?s={query}", "link_selector": "h2 a", "file_kind": "rom"},
        }

        class FakeWPResp:
            def __init__(self, status_code=200, text=""):
                self.status_code = status_code
                self.text = text

        class FakeWPClient:
            def __init__(self, pages):
                self._pages = pages

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                return FakeWPResp(200, self._pages.get(url, ""))

        pages = {
            "https://nswvault.example/?s=Mario%20Kart%20World": (
                "<html><body><h2><a href='/switch/mario-kart-world-switch-2/'>Mario Kart World [Switch 2] [NSP]</a></h2></body></html>"
            ),
            "https://nswvault.example/switch/mario-kart-world-switch-2/": (
                "<html><head><title>Mario Kart World Switch 2 NSP | Free Nintendo Switch ROMs</title></head>"
                "<body><div class='breadcrumb'>Home > Nintendo Switch > Switch 2</div>"
                "<h1>Mario Kart World Switch 2 NSP</h1>"
                "<a href='https://1fichier.com/?mkwswitch2nsp01'>Download Base NSP</a></body></html>"
            ),
            "https://nswvault.example/?s=Donkey%20Kong%20Bananza": (
                "<html><body><h2><a href='/roms/donkey-kong-bananza/'>Donkey Kong Bananza NSP</a></h2></body></html>"
            ),
            "https://nswvault.example/roms/donkey-kong-bananza/": (
                "<html><head><title>Donkey Kong Bananza NSP - NSWVault</title></head>"
                "<body><h1>Donkey Kong Bananza NSP</h1>"
                "<a href='https://1fichier.com/?dkbananzansp01'>Download Base NSP</a></body></html>"
            ),
            "https://nswvault.example/?s=Hollow%20Knight": (
                "<html><body><h2><a href='/roms/hollow-knight-switch/'>Hollow Knight [Nintendo Switch] [NSP]</a></h2></body></html>"
            ),
            "https://nswvault.example/roms/hollow-knight-switch/": (
                "<html><head><title>Hollow Knight Nintendo Switch NSP</title></head>"
                "<body><h1>Hollow Knight [Nintendo Switch] [NSP]</h1>"
                "<a href='https://1fichier.com/?hkswitch1nsp01'>Download Base NSP</a></body></html>"
            ),
        }

        with patch("app.services.mirror_resolver.httpx.AsyncClient", return_value=FakeWPClient(pages)):
            # a) Multi-platform/Switch2 post with site Switch tagline & parent breadcrumb succeeds
            with patch("app.services.mirror_resolver._game_exists_on_platform", return_value=True):
                res_mkw = asyncio.run(mirror_resolver._scrape_wp_hoster(sw_source, "Mario Kart World", platform="Switch2", strict=True))
                self.assertEqual(len(res_mkw), 1)
                self.assertIn("mkwswitch2nsp01", res_mkw[0]["direct_url"])

                # b) Cross-gen game Switch 1 release STILL rejected when Switch2 is requested
                res_hk = asyncio.run(mirror_resolver._scrape_wp_hoster(sw_source, "Hollow Knight", platform="Switch2", strict=True))
                self.assertEqual(res_hk, [])

            # c) Switch 2 exclusive (not on Switch 1) passes even when post omits explicit 'Switch 2' label
            with patch("app.services.mirror_resolver._game_exists_on_platform", return_value=False):
                res_dk = asyncio.run(mirror_resolver._scrape_wp_hoster(sw_source, "Donkey Kong Bananza", platform="Switch2", strict=True))
                self.assertEqual(len(res_dk), 1)
                self.assertIn("dkbananzansp01", res_dk[0]["direct_url"])

        # 5. Switch 2 .nup format, slug fallback on cluttered badge anchors & Switch1 exclusion of .nup
        self.assertTrue(title_matches_game("Donkey Kong Bananza", "Donkey Kong Bananza Switch 2 NUP ROM Download", platform="Switch2", strict=True)[0])
        self.assertFalse(_platform_conflicts("https://nswvault.com/nintendo-switch/roms/donkey-kong-bananza-nup-10.html", "Switch2", "Donkey Kong Bananza"))
        self.assertTrue(_has_positive_platform_evidence("https://nswvault.com/nintendo-switch/roms/donkey-kong-bananza-nup-10.html", "Switch2"))
        self.assertTrue(_platform_conflicts("Donkey Kong Bananza.nup", "Switch", "Donkey Kong Bananza"))

        nup_pages = {
            "https://nswvault.example/?s=Donkey%20Kong%20Bananza": (
                "<html><body><h2><a href='/nintendo-switch/roms/donkey-kong-bananza-nup-10.html'>EXCLUSIVES Donkey Kong Bananza 3.7 Nintendo 18 GB</a></h2></body></html>"
            ),
            "https://nswvault.example/nintendo-switch/roms/donkey-kong-bananza-nup-10.html": (
                "<html><head><title>Donkey Kong Bananza NUP Switch 2 ROM Download</title></head>"
                "<body><h1>Donkey Kong Bananza Switch 2 NUP ROM Download</h1>"
                "<a href='https://send.now/koouzfe55kg1'>Download Part 1</a></body></html>"
            ),
        }
        with (
            patch("app.services.mirror_resolver.httpx.AsyncClient", return_value=FakeWPClient(nup_pages)),
            patch("app.services.mirror_resolver._game_exists_on_platform", return_value=True),
        ):
            res_nup = asyncio.run(mirror_resolver._scrape_wp_hoster(sw_source, "Donkey Kong Bananza", platform="Switch2", strict=True))
            self.assertEqual(len(res_nup), 1)
            self.assertEqual(res_nup[0]["direct_url"], "https://send.now/koouzfe55kg1")
            self.assertTrue(res_nup[0]["filename"].endswith(".nup"))

    def test_web_hoster_preservation_and_stale_size_cleanup(self):
        from bs4 import BeautifulSoup
        from app.services.mirror_resolver import _extract_hoster_links

        # 1. check_hoster_link returns 'unsupported' (not 'dead') when RD reports supported=0
        class FakeRDResp:
            status_code = 200
            content = b'{"supported": 0}'
            def json(self):
                return {"supported": 0}

        class FakeRDClient:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def post(self, *args, **kwargs):
                return FakeRDResp()

        with (
            patch("app.services.realdebrid_service._get_rd_credentials", return_value={"enabled": True, "api_key": "testkey"}),
            patch("app.services.realdebrid_service.httpx.AsyncClient", return_value=FakeRDClient()),
        ):
            chk = asyncio.run(rd_svc.check_hoster_link("https://buzzheavier.com/abc123"))
        self.assertEqual(chk.get("status"), "unsupported")

        # 2. _extract_hoster_links surfaces buzzheavier/vikingfile as is_web_hoster=True, excluded from bundles
        soup = BeautifulSoup(
            "<div><a href='https://buzzheavier.com/mkwswitch2'>Base NSP Buzzheavier</a>"
            "<a href='https://vikingfile.com/f/mkwupd'>Update 1.1 Viking</a></div>",
            "html.parser",
        )
        with patch("app.services.mirror_resolver.is_realdebrid_active", return_value=True):
            extracted = _extract_hoster_links(
                soup,
                post_title="Mario Kart World",
                post_url="https://example.org/mkw/",
                platform="Switch2",
                source_id="src-wh",
                source_label="HosterSrc",
                limit=5,
            )
        self.assertEqual(len(extracted), 2)
        self.assertTrue(all(item.get("is_web_hoster") for item in extracted))
        self.assertTrue(all(item.get("is_direct_downloadable") is False for item in extracted))

        # 3. _check_rd_batch demotes unsupported RD hoster links to web_hoster instead of deleting them,
        # and build_release_bundles excludes non-downloadable web hosters
        fake_src = {
            "id": "src-wh",
            "name": "HosterSrc",
            "url": "https://example.org",
            "adapter": "wp_hoster",
            "platforms": ["Switch2"],
            "supports_direct_download": False,
            "priority": 10,
            "config": {},
        }
        fake_items = [
            *extracted,
            {
                "title": "Mario Kart World [Base Game NSP]",
                "platform": "Switch2",
                "filename": "Mario_Kart_World_Base.nsp",
                "direct_url": "https://pixeldrain.com/u/fake999",
                "source_id": "src-wh",
                "source_name": "HosterSrc [Base Game NSP]",
                "is_direct_downloadable": True,
                "is_web_hoster": False,
                "match_score": 1.0,
                "release_role": "base",
            },
        ]
        with (
            patch("app.services.mirror_resolver.list_mirror_sources", return_value=[fake_src]),
            patch("app.services.mirror_resolver.is_realdebrid_active", return_value=True),
            patch("app.services.mirror_resolver.get_torrent_mode", return_value="rd_only"),
            patch.object(mirror_resolver, "scrape_source", return_value=fake_items),
            patch("app.services.mirror_resolver.check_hoster_link", return_value={"status": "unsupported", "reason": "unsupported_hoster"}),
            patch("app.scrapers.providers.manager.get_active_provider_instances", return_value=[]),
        ):
            resolved = asyncio.run(mirror_resolver.get_rom_mirrors("Mario Kart World", "Switch2"))
        self.assertEqual(len(resolved), 3)
        self.assertTrue(all(m.get("is_web_hoster") for m in resolved))
        self.assertEqual(build_release_bundles(resolved, "Mario Kart World", "Switch2"), [])

        # 4. get_game_mirrors clears stale DB file_size_mb when 0 mirrors match and exposes source_groups['web_hosters']
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            tmp_db = tf.name
        try:
            conn = sqlite3.connect(tmp_db)
            conn.row_factory = sqlite3.Row
            conn.execute(
                """CREATE TABLE games (
                    id TEXT PRIMARY KEY, title TEXT, platform TEXT,
                    direct_download_url TEXT, magnet_uri TEXT,
                    file_size_mb REAL, rom_format TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO games VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("sw2-ff7r", "Final Fantasy VII Rebirth", "Switch2", None, None, 152693.18, "nsp"),
            )
            conn.commit()
            conn.close()

            def _open_tmp():
                c = sqlite3.connect(tmp_db)
                c.row_factory = sqlite3.Row
                return c

            with (
                patch("app.routers.games.get_db_connection", side_effect=_open_tmp),
                patch.object(mirror_resolver, "get_rom_mirrors", return_value=[]),
            ):
                resp_empty = asyncio.run(games_router.get_game_mirrors("sw2-ff7r", source_id=None))
            self.assertEqual(resp_empty["total_mirrors"], 0)
            self.assertEqual(resp_empty["file_size_mb"], 0.0)
            self.assertEqual(resp_empty["source_groups"]["web_hosters"], [])
            chk_conn = sqlite3.connect(tmp_db)
            row_sz = chk_conn.execute("SELECT file_size_mb FROM games WHERE id = 'sw2-ff7r'").fetchone()[0]
            chk_conn.close()
            self.assertEqual(row_sz, 0.0)
        finally:
            if Path(tmp_db).exists():
                Path(tmp_db).unlink()

    def test_download_integrity_and_http_resume_guards(self):
        saved_states = dict(dl_svc.DOWNLOAD_STATES)
        try:
            class FakeStreamResp:
                def __init__(self, status_code, headers, chunks):
                    self.status_code = status_code
                    self.headers = headers
                    self._chunks = chunks

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def aiter_bytes(self, chunk_size=65536):
                    for ch in self._chunks:
                        yield ch

            class ScriptedHttpClient:
                def __init__(self, responder):
                    self._responder = responder
                    self.requests = []

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                def stream(self, method, url, headers=None):
                    self.requests.append(dict(headers or {}))
                    return self._responder(url, dict(headers or {}), len(self.requests))

            def _make_zip_bytes(inner_name: str, payload: bytes) -> bytes:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
                    zf.writestr(inner_name, payload)
                return buf.getvalue()

            # 1. HTTP 200 resume bug: pre-existing .part MUST be overwritten (wb), NOT appended (ab)
            valid_zip = _make_zip_bytes("Game.sfc", b"S" * 4096)
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "Game.zip"
                part = dest.with_suffix(".zip.part")
                part.write_bytes(b"STALE_PARTIAL_BYTES" * 80)
                c1 = ScriptedHttpClient(lambda u, h, n: FakeStreamResp(
                    200,
                    {"Content-Type": "application/zip", "Content-Length": str(len(valid_zip))},
                    [valid_zip[:512], valid_zip[512:]],
                ))
                dl_svc.DOWNLOAD_STATES["d-200"] = {"id": "d-200", "status": "queued"}
                with (
                    patch.object(dl_svc.httpx, "AsyncClient", return_value=c1),
                    patch.object(dl_svc, "update_db_download"),
                    patch.object(dl_svc, "_is_auto_extract_enabled", return_value=True),
                ):
                    asyncio.run(dl_svc.download_file_worker(
                        "d-200", "https://cdn.example/game.zip", dest, game_title="Game", platform="SNES", allow_failover=False
                    ))
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d-200"]["status"], "completed")
                extracted_sfc = Path(tmp) / "Game.sfc"
                self.assertTrue(extracted_sfc.exists())
                self.assertEqual(len(extracted_sfc.read_bytes()), 4096)
                self.assertFalse(part.exists())

            # 2a. Silent premature EOF -> Range reconnect -> HTTP 206 assembles exact valid file
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "SplitGame.zip"
                split_zip = _make_zip_bytes("SplitGame.sfc", b"R" * 4096)
                half = len(split_zip) // 2

                def _split_resp(u, h, call_n):
                    if call_n == 1:
                        return FakeStreamResp(
                            200,
                            {"Content-Type": "application/zip", "Content-Length": str(len(split_zip))},
                            [split_zip[:half]],
                        )
                    self.assertEqual(h.get("Range"), f"bytes={half}-")
                    return FakeStreamResp(
                        206,
                        {
                            "Content-Type": "application/zip",
                            "Content-Length": str(len(split_zip) - half),
                            "Content-Range": f"bytes {half}-{len(split_zip)-1}/{len(split_zip)}",
                        },
                        [split_zip[half:]],
                    )

                c2 = ScriptedHttpClient(_split_resp)
                dl_svc.DOWNLOAD_STATES["d-eof-ok"] = {"id": "d-eof-ok", "status": "queued"}
                with (
                    patch.object(dl_svc.httpx, "AsyncClient", return_value=c2),
                    patch.object(dl_svc, "update_db_download"),
                    patch.object(dl_svc.asyncio, "sleep", return_value=None),
                    patch.object(dl_svc, "_is_auto_extract_enabled", return_value=True),
                ):
                    asyncio.run(dl_svc.download_file_worker(
                        "d-eof-ok", "https://cdn.example/split.zip", dest, game_title="SplitGame", platform="SNES", allow_failover=False
                    ))
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d-eof-ok"]["status"], "completed")
                self.assertEqual((Path(tmp) / "SplitGame.sfc").read_bytes(), b"R" * 4096)

            # 2b. Persistent premature truncation fails with error & removes .part
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "Trunc.zip"
                c3 = ScriptedHttpClient(lambda u, h, call_n: FakeStreamResp(
                    200 if call_n == 1 else 206,
                    {
                        "Content-Type": "application/zip",
                        "Content-Length": "4096" if call_n == 1 else "2048",
                        **({"Content-Range": "bytes 2048-4095/4096"} if call_n > 1 else {}),
                    },
                    [b"PK\x03\x04" + b"X" * 2044] if call_n == 1 else [],
                ))
                dl_svc.DOWNLOAD_STATES["d-trunc"] = {"id": "d-trunc", "status": "queued"}
                with (
                    patch.object(dl_svc.httpx, "AsyncClient", return_value=c3),
                    patch.object(dl_svc, "update_db_download"),
                    patch.object(dl_svc.asyncio, "sleep", return_value=None),
                ):
                    asyncio.run(dl_svc.download_file_worker(
                        "d-trunc", "https://cdn.example/trunc.zip", dest, game_title="Trunc", platform="SNES", allow_failover=False
                    ))
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d-trunc"]["status"], "error")
                self.assertFalse(dest.exists())
                self.assertFalse(dest.with_suffix(".zip.part").exists())

            # 3. HTML error page disguised as application/octet-stream is rejected
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "HtmlFake.sfc"
                html_payload = b"<!DOCTYPE html><html><head><title>404</title></head><body>Not found</body></html>" + b" " * 1500
                c4 = ScriptedHttpClient(lambda u, h, n: FakeStreamResp(
                    200,
                    {"Content-Type": "application/octet-stream", "Content-Length": str(len(html_payload))},
                    [html_payload],
                ))
                dl_svc.DOWNLOAD_STATES["d-html"] = {"id": "d-html", "status": "queued"}
                with patch.object(dl_svc.httpx, "AsyncClient", return_value=c4), patch.object(dl_svc, "update_db_download"):
                    asyncio.run(dl_svc.download_file_worker(
                        "d-html", "https://cdn.example/fake.sfc", dest, game_title="HtmlFake", platform="SNES", allow_failover=False
                    ))
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d-html"]["status"], "error")
                self.assertIn("webpage/error text", dl_svc.DOWNLOAD_STATES["d-html"]["error_message"])
                self.assertFalse(dest.exists())

            # 4. Misnamed ZIP archive served with .nsp extension auto-renames via PK magic & extracts cleanly
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "Misnamed.nsp"
                nsp_inside = b"PFS0" + (b"\x00" * 1_100_000)
                zip_misnamed = _make_zip_bytes("RealGame [Base].nsp", nsp_inside)
                c5 = ScriptedHttpClient(lambda u, h, n: FakeStreamResp(
                    200,
                    {"Content-Type": "application/octet-stream", "Content-Length": str(len(zip_misnamed))},
                    [zip_misnamed],
                ))
                dl_svc.DOWNLOAD_STATES["d-mis"] = {"id": "d-mis", "status": "queued"}
                with (
                    patch.object(dl_svc.httpx, "AsyncClient", return_value=c5),
                    patch.object(dl_svc, "update_db_download"),
                    patch.object(dl_svc, "_is_auto_extract_enabled", return_value=True),
                ):
                    asyncio.run(dl_svc.download_file_worker(
                        "d-mis", "https://cdn.example/misnamed.nsp", dest, game_title="RealGame", platform="Switch2", allow_failover=False
                    ))
                self.assertEqual(dl_svc.DOWNLOAD_STATES["d-mis"]["status"], "completed")
                self.assertTrue((Path(tmp) / "RealGame [Base].nsp").exists())

            # 5. raise_on_corrupt=True raises DownloadIntegrityError and deletes corrupt ZIP
            with tempfile.TemporaryDirectory() as tmp:
                bad_zip = Path(tmp) / "Broken.zip"
                bad_zip.write_bytes(b"PK\x03\x04CORRUPT_BODY" * 200)
                with self.assertRaises(dl_svc.DownloadIntegrityError):
                    extract_and_resolve_rom_files(bad_zip, "Broken", "SNES", raise_on_corrupt=True)
                self.assertFalse(bad_zip.exists())

            # 6. Cloud chunk iterator detects silent premature EOF, Range-resumes cleanly, and rejects HTML
            class CloudFakeClient:
                def stream(self, method, url, headers=None):
                    rng = (headers or {}).get("Range", "")
                    if rng == "bytes=1024-":
                        return FakeStreamResp(206, {"Content-Range": "bytes 1024-2047/2048"}, [b"B" * 1024])
                    return FakeStreamResp(200, {}, [b"Z" * 1024])

            async def _collect_cloud():
                init_r = FakeStreamResp(200, {}, [b"A" * 1024])
                out = bytearray()
                async for ch in cloud_svc._iter_source_chunks_resumable(
                    CloudFakeClient(), "https://cdn.example/c.bin", {}, init_r, 2048, chunk_size=1024
                ):
                    out.extend(ch)
                return bytes(out)

            with patch.object(cloud_svc.asyncio, "sleep", return_value=None):
                assembled = asyncio.run(_collect_cloud())
            self.assertEqual(len(assembled), 2048)
            self.assertEqual(assembled[:1024], b"A" * 1024)
            self.assertEqual(assembled[1024:], b"B" * 1024)

            async def _collect_html():
                init_r = FakeStreamResp(200, {}, [b"<html><body>Denied</body></html>"])
                async for _ in cloud_svc._iter_source_chunks_resumable(
                    CloudFakeClient(), "https://cdn.example/c.bin", {}, init_r, 32, chunk_size=1024
                ):
                    pass

            with self.assertRaises(ValueError):
                asyncio.run(_collect_html())
        finally:
            dl_svc.DOWNLOAD_STATES.clear()
            dl_svc.DOWNLOAD_STATES.update(saved_states)

    def test_byos_scraper_timeout_resilience_and_availability_status(self):
        # 1. search_all_sources isolates slow/hanging BYOS sources via per_source_timeout
        fast_src = {"id": "fast-src", "name": "FastBYOS", "url": "https://fast.example", "adapter": "wp_hoster", "platforms": ["SNES"]}
        slow_src = {"id": "slow-src", "name": "SlowBYOS", "url": "https://slow.example", "adapter": "wp_hoster", "platforms": ["SNES"]}

        async def _fake_scrape_src(src, query, platform=None, limit=10, strict=False):
            if src["id"] == "slow-src":
                await asyncio.sleep(30.0)
                return []
            return [{
                "title": "Chrono Trigger [Base]",
                "platform": platform or "SNES",
                "filename": "Chrono_Trigger.zip",
                "direct_url": "https://cdn.example/ct.zip",
                "source_id": "fast-src",
                "source_name": "FastBYOS",
                "file_size_mb": 4.2,
                "is_direct_downloadable": True,
                "match_score": 1.0,
            }]

        with (
            patch("app.services.mirror_resolver.list_mirror_sources", return_value=[slow_src, fast_src]),
            patch.object(mirror_resolver, "scrape_source", side_effect=_fake_scrape_src),
        ):
            res = asyncio.run(mirror_resolver.search_all_sources("Chrono Trigger", platform="SNES", per_source_timeout=0.15))
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source_id"], "fast-src")

        # 2. POST /api/scrape/search preserves BYOS results even if provider search fails/times out
        from app.routers import scrape as scrape_router

        async def _slow_prov(*args, **kwargs):
            raise asyncio.TimeoutError()

        async def _fast_mirrors(*args, **kwargs):
            return [{
                "title": "Chrono Trigger",
                "direct_url": "https://cdn.example/ct.zip",
                "source_id": "fast-src",
                "source_name": "FastBYOS",
                "file_size_mb": 4.2,
                "is_web_hoster": False,
            }]

        with (
            patch("app.services.mirror_resolver.list_mirror_sources", return_value=[fast_src]),
            patch("app.routers.scrape.search_all_providers", side_effect=_slow_prov),
            patch.object(mirror_resolver, "search_all_sources", side_effect=_fast_mirrors),
            patch("app.routers.scrape.scrape_game_metadata", return_value={
                "genre": "RPG", "release_year": 1995, "rating": 9.5, "rating_count": 100,
                "description": "Classic RPG", "box_art_2d": "", "box_art_3d": "", "backdrop": "",
                "trailer_url": "", "screenshots": [],
            }),
        ):
            client = TestClient(app)
            r_scrape = client.post("/api/scrape/search", headers=AUTH_HEADERS, json={"query": "Chrono Trigger", "platform": "SNES"})
        self.assertEqual(r_scrape.status_code, 200)
        body = r_scrape.json()
        self.assertEqual(body["byos_sources_queried"], 1)
        self.assertEqual(len(body["results"]), 1)
        self.assertEqual(body["results"][0]["source"], "FastBYOS")

        # 3. Persistent mirror_status tracking, available_only filter & batch check-availability
        from app import database as db_mod
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            tmp_db = tf.name
        old_db_path = db_mod.DB_PATH
        try:
            conn = sqlite3.connect(tmp_db)
            conn.executescript("""
                CREATE TABLE games (
                    id TEXT PRIMARY KEY, title TEXT, slug TEXT, platform TEXT, platform_name TEXT,
                    genre TEXT, release_year INTEGER, developer TEXT, publisher TEXT,
                    rating REAL DEFAULT 0.0, rating_count INTEGER DEFAULT 0, description TEXT,
                    box_art_2d TEXT, box_art_3d TEXT, backdrop TEXT, trailer_url TEXT, screenshots TEXT,
                    direct_download_url TEXT, magnet_uri TEXT, file_size_mb REAL DEFAULT 0.0,
                    rom_format TEXT, is_featured INTEGER DEFAULT 0
                );
                CREATE TABLE favorites (game_id TEXT PRIMARY KEY);
                CREATE TABLE user_ratings (game_id TEXT PRIMARY KEY, rating REAL, review TEXT);
            """)
            db_mod.ensure_games_extended_columns(conn=conn, force=True)
            conn.execute(
                "INSERT INTO games (id, title, slug, platform, platform_name, genre, rom_format) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("sw2-avail", "Donkey Kong Bananza", "sw2-avail", "Switch2", "Nintendo Switch 2", "Platformer", "nsp"),
            )
            conn.execute(
                "INSERT INTO games (id, title, slug, platform, platform_name, genre, rom_format) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("sw2-none", "Vaporware Fantasy", "sw2-none", "Switch2", "Nintendo Switch 2", "RPG", "nsp"),
            )
            conn.commit()
            conn.close()

            def _open_tmp():
                c = sqlite3.connect(tmp_db)
                c.row_factory = sqlite3.Row
                return c

            async def _fake_get_mirrors(title, platform, source_id=None):
                if "Donkey Kong" in title:
                    return [{
                        "id": "m1", "title": title, "platform": platform, "filename": "DKB.nsp",
                        "format": "NSP", "direct_url": "https://1fichier.com/?dkb001", "source_id": "nswvault",
                        "source_name": "NSWVault", "quality": "Verified", "file_size_mb": 5120.0,
                        "is_direct": True, "is_realdebrid": True, "is_torrent": False, "is_web_hoster": False,
                    }]
                return []

            with (
                patch.object(db_mod, "DB_PATH", Path(tmp_db)),
                patch("app.routers.games.get_db_connection", side_effect=_open_tmp),
                patch.object(mirror_resolver, "get_rom_mirrors", side_effect=_fake_get_mirrors),
            ):
                client = TestClient(app)
                # Before scanning: both unverified
                r_all = client.get("/api/games?platform=Switch2", headers=AUTH_HEADERS)
                self.assertEqual(r_all.status_code, 200)
                self.assertTrue(all(g["download_status"] == "unverified" for g in r_all.json()["games"]))

                # Batch check availability
                r_chk = client.post(
                    "/api/games/check-availability",
                    headers=AUTH_HEADERS,
                    json={"game_ids": ["sw2-avail", "sw2-none"]},
                )
                self.assertEqual(r_chk.status_code, 200)
                chk_map = r_chk.json()["results"]
                self.assertEqual(chk_map["sw2-avail"]["download_status"], "available")
                self.assertEqual(chk_map["sw2-none"]["download_status"], "unavailable")

                # available_only=true returns only sw2-avail
                r_only = client.get("/api/games?platform=Switch2&available_only=true", headers=AUTH_HEADERS)
                self.assertEqual(r_only.status_code, 200)
                only_games = r_only.json()["games"]
                self.assertEqual([g["id"] for g in only_games], ["sw2-avail"])
                self.assertEqual(only_games[0]["mirror_count"], 1)

            # Timeout during check-availability preserves unverified (does NOT falsely mark unavailable)
            conn2 = sqlite3.connect(tmp_db)
            conn2.execute(
                "INSERT INTO games (id, title, slug, platform, platform_name, genre, rom_format) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("sw2-to", "Timeout Game", "sw2-to", "Switch2", "Nintendo Switch 2", "RPG", "nsp"),
            )
            conn2.commit()
            conn2.close()

            async def _timeout_get_mirrors(title, platform, source_id=None):
                raise asyncio.TimeoutError()

            with (
                patch.object(db_mod, "DB_PATH", Path(tmp_db)),
                patch("app.routers.games.get_db_connection", side_effect=_open_tmp),
                patch.object(mirror_resolver, "get_rom_mirrors", side_effect=_timeout_get_mirrors),
            ):
                client = TestClient(app)
                r_to = client.post(
                    "/api/games/check-availability",
                    headers=AUTH_HEADERS,
                    json={"game_ids": ["sw2-to"]},
                )
                self.assertEqual(r_to.status_code, 200)
                self.assertEqual(r_to.json()["results"]["sw2-to"]["download_status"], "unverified")

            # 4. Source cooldown circuit breaker skips failing ConnectError sources until cleared by success
            from app.services import mirror_resolver as mr_mod
            try:
                mr_mod._record_source_failure("dead-src", httpx.ConnectError("refused"))
                self.assertTrue(mr_mod._is_source_in_cooldown("dead-src"))
                called_ids = []

                async def _spy_scrape(src, query, platform=None, limit=10, strict=False):
                    called_ids.append(src["id"])
                    return []

                with (
                    patch("app.services.mirror_resolver.list_mirror_sources", return_value=[
                        {"id": "dead-src", "name": "Dead", "url": "https://dead.example", "adapter": "wp_hoster", "platforms": ["SNES"]},
                        {"id": "live-src", "name": "Live", "url": "https://live.example", "adapter": "wp_hoster", "platforms": ["SNES"]},
                    ]),
                    patch.object(mirror_resolver, "scrape_source", side_effect=_spy_scrape),
                ):
                    asyncio.run(mirror_resolver.search_all_sources("Chrono Trigger", platform="SNES"))
                self.assertEqual(called_ids, ["live-src"])
                mr_mod._record_source_success("dead-src")
                self.assertFalse(mr_mod._is_source_in_cooldown("dead-src"))
            finally:
                mr_mod._SOURCE_COOLDOWN_UNTIL.clear()
                mr_mod._SOURCE_CONSEC_TIMEOUTS.clear()
        finally:
            db_mod.DB_PATH = old_db_path
            db_mod._EXTENDED_SCHEMA_READY_PATH = None
            if Path(tmp_db).exists():
                Path(tmp_db).unlink()


if __name__ == "__main__":
    unittest.main()
