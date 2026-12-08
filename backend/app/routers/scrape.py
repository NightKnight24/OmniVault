from fastapi import APIRouter, HTTPException, Body, Query
from typing import Dict, Any, List, Optional
import asyncio
import json
import uuid
import re
from ..database import get_db_connection
from ..scrapers.providers.manager import search_all_providers
from ..scrapers.metadata_scraper import scrape_game_metadata
from ..services.mirror_resolver import mirror_resolver

router = APIRouter(prefix="/api/scrape", tags=["scrape"])

@router.get("/search")
async def search_online_sources_get(
    q: str = Query(..., description="Game title to search"),
    platform: Optional[str] = Query("SNES", description="Console platform")
):
    return await search_online_sources({"query": q, "platform": platform})

@router.post("/search")
async def search_online_sources(payload: Dict[str, Any] = Body(...)):
    from ..services.mirror_resolver import list_mirror_sources

    query = payload.get("query", "").strip()
    platform = payload.get("platform", "SNES")

    if not query:
        raise HTTPException(status_code=400, detail="Search query is required")

    enabled_byos = [
        s for s in list_mirror_sources(enabled_only=True)
        if s.get("adapter") != "directory_link" and mirror_resolver._source_supports_platform(s, platform)
    ]
    sources_queried = len(enabled_byos)

    async def _run_prov():
        try:
            return await asyncio.wait_for(
                search_all_providers(query, platform=platform, limit=12),
                timeout=10.0,
            )
        except Exception:
            return []

    async def _run_mirrors():
        try:
            return await asyncio.wait_for(
                mirror_resolver.search_all_sources(
                    query, platform=platform, limit_per_source=4, per_source_timeout=8.5
                ),
                timeout=13.0,
            )
        except Exception:
            return []

    # Concurrently search both user-configured Torznab / Torrent feeds AND BYOS mirror sources independently
    prov_results, mirror_results = await asyncio.gather(_run_prov(), _run_mirrors())

    combined_candidates: List[Dict[str, Any]] = []

    # Prioritize dedicated mirror sites first for accurate console ROMs and direct PKG links
    if isinstance(mirror_results, list):
        for m in mirror_results:
            combined_candidates.append({
                "id": f"mirror-{uuid.uuid4().hex[:6]}",
                "title": m.get("title", query),
                "platform": platform,
                "platform_name": platform,
                "source": m.get("source_name", "Direct Mirror"),
                "source_id": m.get("source_id"),
                "filename": m.get("filename"),
                "direct_download_url": m.get("direct_url"),
                "magnet_uri": None,
                "torrent_url": None,
                "file_size_mb": m.get("file_size_mb", 0.0),
                "seeders": None,
                "leechers": None,
                "is_web_hoster": bool(m.get("is_web_hoster")),
                "requires_realdebrid": bool(m.get("requires_realdebrid")),
                "badge": m.get("badge"),
                "quality": m.get("quality"),
                "description": f"Retrieved from {m.get('source_name')} mirror.",
                "year": None,
            })

    if isinstance(prov_results, list):
        combined_candidates.extend(prov_results)

    # 1G1R deduplication: merge mirrors into unique title representations
    seen_titles: Dict[str, Dict[str, Any]] = {}
    for item in combined_candidates:
        clean_key = re.sub(r"\(.*?\)|\[.*?\]", "", item.get("title", "")).strip().lower()
        if not clean_key:
            clean_key = item.get("title", "").strip().lower()

        if clean_key not in seen_titles:
            seen_titles[clean_key] = item
        else:
            # Upgrade direct URL or magnet if previous candidate lacked it
            curr = seen_titles[clean_key]
            if not curr.get("direct_download_url") and item.get("direct_download_url"):
                curr["direct_download_url"] = item["direct_download_url"]
                curr["source"] = f"{curr.get('source')} + {item.get('source')}"
                curr["is_web_hoster"] = bool(item.get("is_web_hoster"))
            if not curr.get("magnet_uri") and item.get("magnet_uri"):
                curr["magnet_uri"] = item["magnet_uri"]
            if (not curr.get("file_size_mb") or curr.get("file_size_mb") == 0) and item.get("file_size_mb"):
                curr["file_size_mb"] = item["file_size_mb"]

    deduped_candidates = list(seen_titles.values())

    # Enrich with metadata / box arts / trailer preview / Wikipedia synopses (top 6)
    enriched = []
    for idx, item in enumerate(deduped_candidates[:16]):
        meta = await scrape_game_metadata(item["title"], platform, fetch_remote_synopsis=(idx < 6))
        enriched.append({
            "id": f"{platform.lower()}-{uuid.uuid4().hex[:6]}",
            "title": item["title"],
            "platform": platform,
            "platform_name": platform,
            "genre": item.get("genre") or meta["genre"],
            "release_year": (
                int(item["year"]) if item.get("year") and str(item["year"]).isdigit()
                else meta.get("release_year")
            ),
            "rating": meta["rating"],
            "rating_count": meta["rating_count"],
            "description": item.get("description") or meta["description"],
            "box_art_2d": meta["box_art_2d"],
            "box_art_3d": meta["box_art_3d"],
            "backdrop": meta["backdrop"],
            "trailer_url": meta["trailer_url"],
            "screenshots": meta["screenshots"],
            "direct_download_url": item.get("direct_download_url"),
            "magnet_uri": item.get("magnet_uri"),
            "torrent_url": item.get("torrent_url"),
            "file_size_mb": item.get("file_size_mb", 0.0),
            "seeders": item.get("seeders"),
            "leechers": item.get("leechers"),
            "rom_format": item.get("rom_format") or f".{platform.lower()}",
            "filename": item.get("filename"),
            "source_id": item.get("source_id"),
            "is_web_hoster": bool(item.get("is_web_hoster")),
            "requires_realdebrid": bool(item.get("requires_realdebrid")),
            "badge": item.get("badge"),
            "quality": item.get("quality"),
            "source": item.get("source", "Preservation Archive"),
        })

    return {"results": enriched, "byos_sources_queried": sources_queried}

@router.post("/import")
def import_game_to_vault(game: Dict[str, Any] = Body(...)):
    from ..services.url_validation import validate_url

    def _opt_url(val: Any, allow_magnet: bool = False) -> str:
        s = str(val or "").strip()
        if not s:
            return ""
        return validate_url(s, allow_magnet=allow_magnet, allow_loopback=False)

    try:
        direct_download_url = _opt_url(game.get("direct_download_url"), allow_magnet=False)
        magnet_uri = _opt_url(game.get("magnet_uri"), allow_magnet=True)
        box_art_2d = _opt_url(game.get("box_art_2d"), allow_magnet=False)
        box_art_3d = _opt_url(game.get("box_art_3d"), allow_magnet=False)
        backdrop = _opt_url(game.get("backdrop"), allow_magnet=False)
        trailer_url = _opt_url(game.get("trailer_url"), allow_magnet=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    conn = get_db_connection()
    cursor = conn.cursor()

    requested_id = str(game.get("id") or "").strip()
    if requested_id:
        cursor.execute("SELECT 1 FROM games WHERE id = ?", (requested_id,))
        if cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=409, detail=f"Game ID '{requested_id}' already exists in catalog.")
        game_id = requested_id
    else:
        game_id = f"{game.get('platform', 'SNES').lower()}-{uuid.uuid4().hex[:8]}"

    screenshots_json = json.dumps(game.get("screenshots", []))

    cursor.execute("""
    INSERT INTO games (
        id, title, slug, platform, platform_name, genre, release_year,
        developer, publisher, rating, rating_count, description,
        box_art_2d, box_art_3d, backdrop, trailer_url, screenshots,
        direct_download_url, magnet_uri, file_size_mb, rom_format, is_featured
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        game_id,
        game.get("title", "Untitled Game"),
        game_id,
        game.get("platform", "SNES"),
        game.get("platform_name", game.get("platform", "SNES")),
        game.get("genre", "Retro"),
        game.get("release_year") or None,
        game.get("developer", "Unknown"),
        game.get("publisher", "Unknown"),
        game.get("rating", 0.0) or 0.0,
        game.get("rating_count", 0) or 0,
        game.get("description", ""),
        box_art_2d,
        box_art_3d,
        backdrop,
        trailer_url,
        screenshots_json,
        direct_download_url,
        magnet_uri,
        game.get("file_size_mb", 0.0),
        game.get("rom_format", ""),
        0
    ))
    conn.commit()
    conn.close()
    from ..database import rebuild_fast_catalog_indexes
    from .games import invalidate_catalog_meta_cache
    rebuild_fast_catalog_indexes(force=True)
    invalidate_catalog_meta_cache()
    return {"status": "success", "game_id": game_id}

@router.post("/populate-all")
async def trigger_full_library_scrape(payload: Dict[str, Any] = Body(default={})):
    # Archive.org scraping permanently disabled per user instruction
    return {"status": "disabled", "message": "Archive.org scraper is permanently disabled. OmniVault uses verified CDN mirrors and local ROM collections.", "indexed": {}}


@router.post("/scan-local-collection")
async def scan_local_collection():
    """
    Scans the configured ROMs directory across all console & desktop folders (NES, SNES, N64, GB, GBC, GBA,
    NDS, 3DS, GameCube, Wii, Wii U, Switch, Switch 2, PSP, PS1, PS2, PS3, PS4, PS5, PSVita, Xbox, Xbox 360,
    Windows, macOS, etc.), scrapes full metadata (box art, genre, release year, description),
    and imports them into vault.db so your local ROM archive is indexed and searchable.
    """
    import os
    import re
    from pathlib import Path
    from ..scrapers.metadata_scraper import scrape_game_metadata

    from ..services.storage_service import get_roms_dir
    roms_dir = get_roms_dir()
    if not roms_dir.exists():
        raise HTTPException(status_code=404, detail=f"ROMs directory not found: {roms_dir}")

    valid_exts = {
        ".zip", ".7z", ".rar", ".sfc", ".smc", ".nes", ".z64", ".n64", ".v64",
        ".gba", ".gb", ".gbc", ".nds", ".dsi", ".iso", ".chd", ".rvz", ".cso", ".gcm",
        ".pce", ".sms", ".gg", ".a26", ".a78", ".md", ".gen", ".bin", ".cue", ".pbp",
        ".3ds", ".cia", ".vpk", ".pkg", ".nsp", ".xci", ".wux", ".wud", ".rpx", ".xbe", ".xex",
        ".dmg", ".exe", ".msi", ".toast", ".img"
    }

    conn = get_db_connection()
    cursor = conn.cursor()

    total_scanned = 0
    new_imported = 0
    platforms_found = set()

    for plat_folder in roms_dir.iterdir():
        if plat_folder.is_dir() and not plat_folder.name.startswith((".", "OmniVault", "Emulators", "SaveSnapshots", "Patches", "BIOS")):
            platform = plat_folder.name
            platforms_found.add(platform)

            for rom_file in plat_folder.iterdir():
                if rom_file.is_file() and rom_file.suffix.lower() in valid_exts and not rom_file.name.endswith(".part"):
                    if rom_file.suffix.lower() == ".bin" and rom_file.with_suffix(".cue").exists():
                        continue

                    total_scanned += 1
                    raw_stem = rom_file.stem
                    # Clean title: strip [!], (USA), (En,Fr), etc.
                    clean_title = re.sub(r"\[.*?\]|\(.*?\)", "", raw_stem).replace("_", " ").strip()
                    if not clean_title:
                        clean_title = raw_stem

                    game_id = f"local-{platform.lower()}-{raw_stem[:12].lower().replace(' ', '-')}"

                    # Check if already in games table
                    cursor.execute("SELECT id FROM games WHERE id = ?", (game_id,))
                    existing = cursor.fetchone()

                    if not existing:
                        meta = await scrape_game_metadata(clean_title, platform, fetch_remote_synopsis=(new_imported < 10))
                        size_mb = round(rom_file.stat().st_size / (1024 * 1024), 2)
                        screenshots_json = json.dumps(meta.get("screenshots", []))

                        cursor.execute("""
                        INSERT OR REPLACE INTO games (
                            id, title, slug, platform, platform_name, genre, release_year,
                            developer, publisher, rating, rating_count, description,
                            box_art_2d, box_art_3d, backdrop, trailer_url, screenshots,
                            direct_download_url, magnet_uri, file_size_mb, rom_format, is_featured
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            game_id, clean_title, raw_stem.lower().replace(" ", "-"),
                            platform, platform, meta.get("genre", "Classic"),
                            meta.get("release_year") or None, meta.get("developer"), meta.get("publisher"),
                            0.0, 0, meta.get("description", "Locally archived ROM file."),
                            meta.get("box_art_2d", ""), meta.get("box_art_3d", ""),
                            meta.get("backdrop", ""), meta.get("trailer_url", ""),
                            screenshots_json, "", "", size_mb, rom_file.suffix, 0
                        ))

                        # Also register in downloads as completed
                        cursor.execute("""
                        INSERT OR REPLACE INTO downloads (
                            id, game_id, game_title, platform, status, progress, speed,
                            filename, destination_path, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'completed', 100, '', ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                        """, (
                            f"dl-{game_id}", game_id, clean_title, platform,
                            rom_file.name, str(rom_file)
                        ))

                        new_imported += 1

    conn.commit()
    conn.close()
    if new_imported > 0:
        from ..database import rebuild_fast_catalog_indexes
        from .games import invalidate_catalog_meta_cache
        rebuild_fast_catalog_indexes(force=True)
        invalidate_catalog_meta_cache()

    return {
        "status": "success",
        "total_scanned": total_scanned,
        "new_imported": new_imported,
        "platforms_scanned": list(platforms_found),
        "message": f"Scanned {total_scanned} ROM files across {len(platforms_found)} platforms. Imported and scraped {new_imported} games into OmniVault."
    }

