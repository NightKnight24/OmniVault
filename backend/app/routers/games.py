import math
import os
import re
import urllib.parse
from pathlib import Path
from fastapi import APIRouter, HTTPException, Query, Body
from typing import Optional, List, Dict, Any
from ..database import ensure_games_extended_columns, get_db_connection, row_to_game_dict
from ..scrapers.providers.manager import get_all_providers
from ..services.mirror_resolver import build_release_bundles, mirror_resolver, list_mirror_sources
from ..services.realdebrid_service import get_supported_hoster_domains, is_realdebrid_active
from ..services.thegamesdb_service import (
    TGDB_PLATFORM_DISPLAY_NAMES,
    enrich_game_by_id,
    is_thegamesdb_active,
    lookup_game_thegamesdb,
)
from ..services.video_service import resolve_game_videos

CONSOLE_FAMILIES = {
    "playstation": {
        "id": "playstation",
        "name": "PlayStation",
        "badge": "SONY",
        "platforms": ["PS5", "PS4", "PS3", "PS2", "PS1", "PSP", "PSVita"],
    },
    "nintendo_home": {
        "id": "nintendo_home",
        "name": "Nintendo Home",
        "badge": "NIN-HOME",
        "platforms": ["Switch2", "Switch", "WiiU", "Wii", "GameCube", "N64", "SNES", "NES", "FDS"],
    },
    "nintendo_handheld": {
        "id": "nintendo_handheld",
        "name": "Nintendo Handheld",
        "badge": "NIN-PORTABLE",
        "platforms": ["3DS", "NDS", "GBA", "GBC", "GB", "VirtualBoy", "GameAndWatch", "PokemonMini"],
    },
    "xbox": {
        "id": "xbox",
        "name": "Xbox",
        "badge": "MS",
        "platforms": ["XboxSeriesX", "XboxOne", "Xbox360", "Xbox"],
    },
    "pc_desktop": {
        "id": "pc_desktop",
        "name": "PC & Mac",
        "badge": "PC / MAC",
        "platforms": ["Windows", "macOS"],
    },
    "sega": {
        "id": "sega",
        "name": "Sega",
        "badge": "SEGA",
        "platforms": ["Dreamcast", "Saturn", "SegaCD", "Sega32X", "Genesis", "MasterSystem", "GameGear", "SG1000", "SegaPico"],
    },
    "arcade_retro": {
        "id": "arcade_retro",
        "name": "Arcade & Retro",
        "badge": "RETRO",
        "platforms": [
            "Arcade", "NeoGeo", "NeoGeoCD", "NGP", "NGPC",
            "TG16", "TGCD", "PCFX", "3DO",
            "Jaguar", "JaguarCD", "Lynx",
            "Atari2600", "Atari5200", "Atari7800",
            "ColecoVision", "Intellivision", "Vectrex", "CDi",
            "WonderSwan", "WonderSwanColor", "Playdate", "Evercade",
        ],
    },
    "computers_mobile": {
        "id": "computers_mobile",
        "name": "Computers & Mobile",
        "badge": "COMP / MOB",
        "platforms": [
            "C64", "Amiga", "AmigaCD32", "ZXSpectrum", "AmstradCPC",
            "MSX", "AtariST", "Atari800", "AppleII", "PC98", "PC88",
            "X68000", "FMTowns", "Android", "iOS", "OculusQuest",
        ],
    },
}

_STATIC_ASSIGNED_PLATFORMS = {
    p.lower()
    for fam_id, fam in CONSOLE_FAMILIES.items()
    if fam_id != "computers_mobile"
    for p in fam["platforms"]
}


def _resolve_family_platforms(cursor, fam_id: str) -> List[str]:
    fid = (fam_id or "").strip().lower()
    if fid not in CONSOLE_FAMILIES:
        return []
    if fid != "computers_mobile":
        return list(CONSOLE_FAMILIES[fid]["platforms"])
    base = list(CONSOLE_FAMILIES["computers_mobile"]["platforms"])
    seen = {p.lower() for p in base}
    cursor.execute("SELECT DISTINCT platform FROM games")
    for (plat,) in cursor.fetchall():
        if plat and plat.lower() not in _STATIC_ASSIGNED_PLATFORMS and plat.lower() not in seen:
            base.append(plat)
            seen.add(plat.lower())
    return base


router = APIRouter(prefix="/api/games", tags=["games"])

_META_CACHE: Dict[str, Any] = {}
_PLATFORM_CANONICAL_MAP: Dict[str, str] = {}
_GENRE_CANONICAL_MAP: Dict[str, str] = {}


def invalidate_catalog_meta_cache() -> None:
    _META_CACHE.clear()
    _PLATFORM_CANONICAL_MAP.clear()
    _GENRE_CANONICAL_MAP.clear()


def _resolve_canonical_platform(cursor, platform: str) -> str:
    clean = (platform or "").strip()
    if not clean:
        return clean
    if not _PLATFORM_CANONICAL_MAP:
        cursor.execute("SELECT DISTINCT platform FROM games")
        for (p,) in cursor.fetchall():
            if p:
                _PLATFORM_CANONICAL_MAP[p.lower()] = p
    return _PLATFORM_CANONICAL_MAP.get(clean.lower(), clean)


def _has_game_genres(cursor) -> bool:
    cached = _META_CACHE.get("_has_game_genres")
    if cached is not None:
        return bool(cached)
    try:
        cursor.execute("SELECT 1 FROM game_genres LIMIT 1")
        has_it = cursor.fetchone() is not None
    except Exception:
        has_it = False
    _META_CACHE["_has_game_genres"] = has_it
    return has_it


def _resolve_canonical_genre(cursor, genre_str: str) -> str:
    clean = (genre_str or "").strip()
    if not clean:
        return clean
    if not _GENRE_CANONICAL_MAP:
        try:
            cursor.execute("SELECT DISTINCT genre FROM game_genres")
            for (g,) in cursor.fetchall():
                if g:
                    _GENRE_CANONICAL_MAP[g.lower()] = g
        except Exception:
            pass
    return _GENRE_CANONICAL_MAP.get(clean.lower(), clean)


def _has_games_fts(cursor) -> bool:
    cached = _META_CACHE.get("_has_games_fts")
    if cached is not None:
        return bool(cached)
    try:
        cursor.execute("SELECT 1 FROM games_fts LIMIT 1")
        has_it = cursor.fetchone() is not None
    except Exception:
        has_it = False
    _META_CACHE["_has_games_fts"] = has_it
    return has_it


def _build_fts5_match_query(search_str: str) -> Optional[str]:
    tokens = re.findall(r"[^\W_]+", search_str or "", flags=re.UNICODE)
    if not tokens:
        return None
    return " ".join(f'"{t}"*' for t in tokens[:8])


_STATIC_PLATFORM_PHRASES: Dict[str, str] = {
    "nintendo switch 2": "Switch2",
    "switch 2": "Switch2",
    "switch2": "Switch2",
    "nintendo switch": "Switch",
    "switch": "Switch",
    "nsw": "Switch",
    "playstation 5": "PS5",
    "ps5": "PS5",
    "playstation 4": "PS4",
    "ps4": "PS4",
    "playstation 3": "PS3",
    "ps3": "PS3",
    "playstation 2": "PS2",
    "ps2": "PS2",
    "playstation 1": "PS1",
    "playstation": "PS1",
    "ps1": "PS1",
    "psx": "PS1",
    "playstation portable": "PSP",
    "psp": "PSP",
    "playstation vita": "PSVita",
    "ps vita": "PSVita",
    "psvita": "PSVita",
    "xbox series x": "XboxSeriesX",
    "xbox series s": "XboxSeriesX",
    "xbox series": "XboxSeriesX",
    "series x": "XboxSeriesX",
    "xbox one": "XboxOne",
    "xbone": "XboxOne",
    "xbox 360": "Xbox360",
    "xbox360": "Xbox360",
    "xbox": "Xbox",
    "super nintendo": "SNES",
    "super famicom": "SNES",
    "snes": "SNES",
    "nintendo entertainment system": "NES",
    "famicom": "NES",
    "nes": "NES",
    "nintendo 64": "N64",
    "n64": "N64",
    "gamecube": "GameCube",
    "game cube": "GameCube",
    "gcn": "GameCube",
    "wii u": "WiiU",
    "wiiu": "WiiU",
    "wii": "Wii",
    "nintendo 3ds": "3DS",
    "3ds": "3DS",
    "nintendo ds": "NDS",
    "nds": "NDS",
    "game boy advance": "GBA",
    "gameboy advance": "GBA",
    "gba": "GBA",
    "game boy color": "GBC",
    "gameboy color": "GBC",
    "gbc": "GBC",
    "game boy": "GB",
    "gameboy": "GB",
    "sega dreamcast": "Dreamcast",
    "dreamcast": "Dreamcast",
    "sega saturn": "Saturn",
    "saturn": "Saturn",
    "sega genesis": "Genesis",
    "mega drive": "Genesis",
    "megadrive": "Genesis",
    "genesis": "Genesis",
    "master system": "MasterSystem",
    "sega cd": "SegaCD",
    "game gear": "GameGear",
    "arcade": "Arcade",
    "mame": "Arcade",
    "neo geo": "NeoGeo",
    "neogeo": "NeoGeo",
    "turbografx": "TG16",
    "pc engine": "TG16",
    "windows": "Windows",
    "pc": "Windows",
    "macos": "macOS",
    "mac": "macOS",
    "amiga": "Amiga",
    "atari 2600": "Atari2600",
    "atari 7800": "Atari7800",
    "c64": "C64",
    "commodore 64": "C64",
}

_STATIC_GENRE_PHRASES: Dict[str, str] = {
    "role playing": "RPG",
    "role-playing": "RPG",
    "jrpg": "RPG",
    "rpg": "RPG",
    "survival horror": "Survival Horror",
    "horror": "Horror",
    "platformer": "Platformer",
    "platform": "Platformer",
    "fps": "Shooter",
    "shmup": "Shooter",
    "shooter": "Shooter",
    "beat em up": "Fighting",
    "brawler": "Fighting",
    "fighting": "Fighting",
    "action adventure": "Action-Adventure",
    "action-adventure": "Action-Adventure",
    "hack and slash": "Action",
    "action": "Action",
    "adventure": "Adventure",
    "racing": "Racing",
    "race": "Racing",
    "sports": "Sports",
    "strategy": "Strategy",
    "flight simulator": "Flight Simulator",
    "flight sim": "Flight Simulator",
    "vehicle simulation": "Vehicle Simulation",
    "life simulation": "Life Simulation",
    "simulation": "Life Simulation",
    "sim": "Vehicle Simulation",
    "construction": "Construction & Management",
    "management": "Construction & Management",
    "puzzle": "Puzzle",
    "rhythm": "Music",
    "music": "Music",
    "stealth": "Stealth",
    "sandbox": "Sandbox",
    "mmo": "MMO",
    "family": "Family",
    "party": "Party",
    "board game": "Board",
    "board": "Board",
    "quiz": "Quiz",
    "arcade": "Arcade",
}


def _get_smart_search_dicts(cursor) -> tuple:
    cached = _META_CACHE.get("_smart_search_dicts")
    if cached is not None:
        return cached

    plat_map: Dict[str, str] = {}
    _resolve_canonical_platform(cursor, "Switch")
    for k, v in _STATIC_PLATFORM_PHRASES.items():
        canon_p = _resolve_canonical_platform(cursor, v)
        if canon_p.lower() in _PLATFORM_CANONICAL_MAP:
            plat_map[k] = canon_p
    for code, canon in _PLATFORM_CANONICAL_MAP.items():
        plat_map.setdefault(code, canon)
    for code, disp in TGDB_PLATFORM_DISPLAY_NAMES.items():
        canon = _resolve_canonical_platform(cursor, code)
        if disp and canon.lower() in _PLATFORM_CANONICAL_MAP:
            plat_map.setdefault(disp.strip().lower(), canon)

    genre_map: Dict[str, str] = {}
    _resolve_canonical_genre(cursor, "Action")
    for k, v in _STATIC_GENRE_PHRASES.items():
        canon_g = _resolve_canonical_genre(cursor, v)
        if canon_g.lower() in _GENRE_CANONICAL_MAP or k == "survival horror":
            genre_map[k] = "Survival Horror" if k == "survival horror" else canon_g
    for gl, gcanon in _GENRE_CANONICAL_MAP.items():
        genre_map.setdefault(gl, gcanon)

    plat_phrases = sorted(plat_map.keys(), key=len, reverse=True)
    genre_phrases = sorted(genre_map.keys(), key=len, reverse=True)
    res = (plat_map, plat_phrases, genre_map, genre_phrases)
    _META_CACHE["_smart_search_dicts"] = res
    return res


def _extract_first_phrase(text: str, phrases: List[str], mapping: Dict[str, str]) -> tuple:
    low = text.lower()
    for ph in phrases:
        m = re.search(rf"(?<![a-z0-9]){re.escape(ph)}(?![a-z0-9])", low)
        if m:
            matched_val = mapping[ph]
            remainder = (text[:m.start()] + " " + text[m.end():]).strip()
            remainder = " ".join(remainder.split())
            return matched_val, remainder
    return None, text


def _parse_smart_search(
    cursor,
    raw_search: Optional[str],
    active_platform: Optional[str],
    active_genre: Optional[str],
) -> tuple:
    """
    Detects console & genre tokens inside free-text search queries
    (e.g. 'switch 2 rpg', 'ps5 racing', 'snes jrpg final fantasy').
    """
    q = (raw_search or "").strip()
    if not q:
        return active_platform, active_genre, raw_search, None

    plat_map, plat_phrases, genre_map, genre_phrases = _get_smart_search_dicts(cursor)
    can_parse_plat = not active_platform or active_platform.strip().upper() == "ALL"
    can_parse_genre = not active_genre or active_genre.strip().upper() == "ALL"

    eff_platform = active_platform
    eff_genre = active_genre
    parsed_platform = None
    parsed_genre = None
    rem = q

    if can_parse_plat:
        found_p, rem = _extract_first_phrase(rem, plat_phrases, plat_map)
        if found_p:
            eff_platform = found_p
            parsed_platform = found_p

    if can_parse_genre and rem:
        found_g, rem_g = _extract_first_phrase(rem, genre_phrases, genre_map)
        if found_g:
            rem_g_clean = re.sub(r"\b(?:games?|roms?)\b", " ", rem_g, flags=re.I).strip()
            # Keep literal game titles like "Action 52" (genre word + bare digits only) intact when no platform was specified
            if parsed_platform or not rem_g_clean or re.search(r"[a-zA-Z]{2,}", rem_g_clean):
                eff_genre = found_g
                parsed_genre = found_g
                rem = rem_g

    if not parsed_platform and not parsed_genre:
        return active_platform, active_genre, raw_search, None

    rem_clean = re.sub(r"\b(?:games?|roms?)\b", " ", rem, flags=re.I)
    rem_clean = " ".join(rem_clean.split()).strip()
    parsed_info = {
        "platform": parsed_platform,
        "platform_label": TGDB_PLATFORM_DISPLAY_NAMES.get(parsed_platform, parsed_platform) if parsed_platform else None,
        "genre": parsed_genre,
        "remaining_search": rem_clean or None,
    }
    return eff_platform, eff_genre, rem_clean, parsed_info


@router.get("/meta/families")
def get_console_families():
    cached = _META_CACHE.get("families")
    if cached is not None:
        return cached
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT platform, COUNT(*) as game_count
    FROM games
    GROUP BY platform
    """)
    plat_counts = {r["platform"]: r["game_count"] for r in cursor.fetchall()}

    families_out = []
    for fam_id, fam in CONSOLE_FAMILIES.items():
        fam_plats = _resolve_family_platforms(cursor, fam_id)
        total_games = sum(plat_counts.get(p, 0) for p in fam_plats)
        families_out.append({
            "id": fam_id,
            "name": fam["name"],
            "badge": fam["badge"],
            "platforms": fam_plats,
            "total_games": total_games,
        })
    conn.close()
    _META_CACHE["families"] = families_out
    return families_out


@router.get("/meta/platforms")
def get_platforms():
    cached = _META_CACHE.get("platforms")
    if cached is not None:
        return cached
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT platform, MAX(platform_name) as platform_name, COUNT(*) as game_count
    FROM games
    GROUP BY platform
    ORDER BY game_count DESC
    """)
    rows = cursor.fetchall()
    conn.close()

    plat_to_fam = {}
    for fam_id, fam in CONSOLE_FAMILIES.items():
        for p in fam["platforms"]:
            plat_to_fam[p.lower()] = fam_id

    out = []
    for r in rows:
        code = r["platform"]
        if not code:
            continue
        _PLATFORM_CANONICAL_MAP[code.lower()] = code
        fam_id = plat_to_fam.get(code.lower(), "computers_mobile")
        out.append({
            "platform": code,
            "platform_name": TGDB_PLATFORM_DISPLAY_NAMES.get(code) or r["platform_name"] or code,
            "game_count": r["game_count"],
            "family": fam_id,
        })
    _META_CACHE["platforms"] = out
    return out


def _build_scope_where(cursor, platform: Optional[str], family: Optional[str], alias: str = "") -> tuple:
    prefix = f"{alias}." if alias else ""
    if platform and isinstance(platform, str) and platform.upper() != "ALL":
        canon = _resolve_canonical_platform(cursor, platform)
        return f" AND {prefix}platform = ?", [canon]
    if family and isinstance(family, str) and family.lower() in CONSOLE_FAMILIES:
        fam_plats = _resolve_family_platforms(cursor, family.lower())
        if fam_plats:
            placeholders = ",".join(["?"] * len(fam_plats))
            return f" AND {prefix}platform IN ({placeholders})", fam_plats
    return "", []


@router.get("/meta/genres")
def get_genres(platform: Optional[str] = Query(None), family: Optional[str] = Query(None)):
    cache_key = ("genres", (platform or "ALL").strip().lower(), (family or "ALL").strip().lower())
    cached = _META_CACHE.get(cache_key)
    if cached is not None:
        return cached

    ensure_games_extended_columns()
    conn = get_db_connection()
    cursor = conn.cursor()

    if _has_game_genres(cursor):
        scope_sql, scope_params = _build_scope_where(cursor, platform, family, alias="g")
        if scope_sql:
            cursor.execute(
                f"""
                SELECT gg.genre as name, COUNT(*) as count
                FROM game_genres gg
                INNER JOIN games g ON g.id = gg.game_id
                WHERE 1=1 {scope_sql}
                GROUP BY gg.genre
                ORDER BY count DESC, name ASC
                """,
                scope_params,
            )
        else:
            cursor.execute(
                """
                SELECT genre as name, COUNT(*) as count
                FROM game_genres
                GROUP BY genre
                ORDER BY count DESC, name ASC
                """
            )
        res = [{"name": r["name"], "count": int(r["count"] or 0)} for r in cursor.fetchall() if int(r["count"] or 0) > 0]
        conn.close()
        _META_CACHE[cache_key] = res
        return res

    scope_sql, scope_params = _build_scope_where(cursor, platform, family)
    cursor.execute(
        f"""
        SELECT genre, genres_list, COUNT(*) as cnt
        FROM games
        WHERE 1=1 {scope_sql}
        GROUP BY genre, genres_list
        """,
        scope_params,
    )
    counts: Dict[str, int] = {}
    for row in cursor.fetchall():
        c = int(row["cnt"] or 0)
        glist = str(row["genres_list"] or "").strip()
        if glist:
            tags = {t.strip() for t in glist.split("|") if t.strip()}
        elif row["genre"]:
            tags = {str(row["genre"]).strip()}
        else:
            tags = set()
        for t in tags:
            if t and t != "Uncategorized":
                counts[t] = counts.get(t, 0) + c
    conn.close()
    sorted_genres = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    res = [{"name": name, "count": cnt} for name, cnt in sorted_genres if cnt > 0]
    _META_CACHE[cache_key] = res
    return res


@router.get("/meta/filters")
def get_catalog_filters(platform: Optional[str] = Query(None), family: Optional[str] = Query(None)):
    """Returns rich TheGamesDB metadata filter facets (developers, publishers, ESRB ratings, decades, multiplayer)."""
    cache_key = ("filters", (platform or "ALL").strip().lower(), (family or "ALL").strip().lower())
    cached = _META_CACHE.get(cache_key)
    if cached is not None:
        return cached

    ensure_games_extended_columns()
    conn = get_db_connection()
    cursor = conn.cursor()
    scope_sql, scope_params = _build_scope_where(cursor, platform, family)

    cursor.execute(
        f"""
        SELECT developer, COUNT(*) as cnt
        FROM games
        WHERE developer IS NOT NULL AND TRIM(developer) != '' AND developer != 'Unknown' {scope_sql}
        GROUP BY developer
        ORDER BY cnt DESC, developer ASC
        LIMIT 120
        """,
        scope_params,
    )
    developers = [{"name": r["developer"], "count": r["cnt"]} for r in cursor.fetchall()]

    cursor.execute(
        f"""
        SELECT publisher, COUNT(*) as cnt
        FROM games
        WHERE publisher IS NOT NULL AND TRIM(publisher) != '' AND publisher != 'Unknown' {scope_sql}
        GROUP BY publisher
        ORDER BY cnt DESC, publisher ASC
        LIMIT 120
        """,
        scope_params,
    )
    publishers = [{"name": r["publisher"], "count": r["cnt"]} for r in cursor.fetchall()]

    cursor.execute(
        f"""
        SELECT esrb_rating, COUNT(*) as cnt
        FROM games
        WHERE esrb_rating IS NOT NULL AND TRIM(esrb_rating) != '' {scope_sql}
        GROUP BY esrb_rating
        ORDER BY cnt DESC
        """,
        scope_params,
    )
    esrb_ratings = [{"name": r["esrb_rating"], "count": r["cnt"]} for r in cursor.fetchall()]

    cursor.execute(
        f"""
        SELECT (release_year / 10) * 10 as decade, COUNT(*) as cnt
        FROM games
        WHERE release_year IS NOT NULL AND release_year >= 1970 AND release_year <= 2035 {scope_sql}
        GROUP BY decade
        ORDER BY decade DESC
        """,
        scope_params,
    )
    decades = [{"decade": int(r["decade"]), "label": f"{int(r['decade'])}s", "count": r["cnt"]} for r in cursor.fetchall() if r["decade"]]

    cursor.execute(
        f"SELECT COUNT(*) FROM games WHERE coop = 'Yes' {scope_sql}",
        scope_params,
    )
    coop_count = int(cursor.fetchone()[0] or 0)

    conn.close()
    res = {
        "developers": developers,
        "publishers": publishers,
        "esrb_ratings": esrb_ratings,
        "decades": decades,
        "coop_count": coop_count,
    }
    _META_CACHE[cache_key] = res
    return res


def _append_game_filters(
    cursor,
    platform: Optional[str],
    family: Optional[str],
    genre: Optional[str],
    developer: Optional[str],
    publisher: Optional[str],
    esrb: Optional[str],
    players: Optional[str],
    coop: Optional[bool],
    decade: Optional[int],
    year: Optional[int],
    search: Optional[str],
    featured_only: Optional[bool],
    favorites_only: Optional[bool],
    available_only: Optional[bool] = False,
) -> tuple:
    clauses: List[str] = []
    params: List[Any] = []

    scope_sql, scope_params = _build_scope_where(cursor, platform, family, alias="g")
    if scope_sql:
        clauses.append(scope_sql[5:])
        params.extend(scope_params)

    if genre and isinstance(genre, str) and genre.upper() != "ALL":
        g_clean = genre.strip()
        if _has_game_genres(cursor):
            if g_clean.lower() == "survival horror":
                clauses.append("EXISTS (SELECT 1 FROM game_genres gg WHERE gg.game_id = g.id AND gg.genre IN ('Survival Horror', 'Horror'))")
            else:
                canon_g = _resolve_canonical_genre(cursor, g_clean)
                clauses.append("EXISTS (SELECT 1 FROM game_genres gg WHERE gg.game_id = g.id AND gg.genre = ?)")
                params.append(canon_g)
        else:
            if g_clean.lower() == "survival horror":
                clauses.append("(g.genre IN ('Survival Horror', 'Horror') OR g.genres_list LIKE '%|Horror|%' OR g.genres_list LIKE '%|Survival Horror|%')")
            else:
                clauses.append("(LOWER(g.genre) = LOWER(?) OR LOWER(g.genres_list) LIKE LOWER(?))")
                params.extend([g_clean, f"%|{g_clean}|%"])

    if developer and isinstance(developer, str) and developer.upper() != "ALL":
        clauses.append("g.developer = ?")
        params.append(developer.strip())

    if publisher and isinstance(publisher, str) and publisher.upper() != "ALL":
        clauses.append("g.publisher = ?")
        params.append(publisher.strip())

    if esrb and isinstance(esrb, str) and esrb.upper() != "ALL":
        clauses.append("g.esrb_rating = ?")
        params.append(esrb.strip())

    if players and isinstance(players, str) and players.upper() != "ALL":
        pl = players.strip().lower()
        if pl == "1":
            clauses.append("g.players = 1")
        elif pl in ("2+", "multiplayer"):
            clauses.append("g.players >= 2")
        elif pl == "4+":
            clauses.append("g.players >= 4")
        elif pl == "coop":
            clauses.append("g.coop = 'Yes'")

    if isinstance(coop, bool) and coop:
        clauses.append("g.coop = 'Yes'")

    if isinstance(decade, int) and decade >= 1970:
        clauses.append("g.release_year >= ? AND g.release_year <= ?")
        params.extend([decade, decade + 9])

    if isinstance(year, int) and year >= 1970:
        clauses.append("g.release_year = ?")
        params.append(year)

    if search and isinstance(search, str) and search.strip():
        q = search.strip()
        fts_q = _build_fts5_match_query(q)
        if fts_q and _has_games_fts(cursor):
            clauses.append("g.id IN (SELECT game_id FROM games_fts WHERE games_fts MATCH ?)")
            params.append(fts_q)
        else:
            like_q = f"%{q}%"
            clauses.append("(g.title LIKE ? OR g.alternates LIKE ? OR g.developer LIKE ? OR g.publisher LIKE ?)")
            params.extend([like_q, like_q, like_q, like_q])

    if isinstance(featured_only, bool) and featured_only:
        clauses.append("g.is_featured = 1")

    if isinstance(favorites_only, bool) and favorites_only:
        clauses.append("f.game_id IS NOT NULL")

    if isinstance(available_only, bool) and available_only:
        clauses.append(
            "("
            "(g.direct_download_url IS NOT NULL AND TRIM(g.direct_download_url) != '') "
            "OR (g.magnet_uri IS NOT NULL AND TRIM(g.magnet_uri) != '') "
            "OR (g.mirror_status = 'available' AND COALESCE(g.mirror_count, 0) > 0)"
            ")"
        )

    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


@router.get("")
def list_games(
    platform: Optional[str] = None,
    family: Optional[str] = None,
    genre: Optional[str] = None,
    developer: Optional[str] = None,
    publisher: Optional[str] = None,
    esrb: Optional[str] = None,
    players: Optional[str] = None,
    coop: Optional[bool] = False,
    decade: Optional[int] = None,
    year: Optional[int] = None,
    search: Optional[str] = None,
    sort: Optional[str] = "rating_desc",
    featured_only: Optional[bool] = False,
    favorites_only: Optional[bool] = False,
    available_only: Optional[bool] = False,
    page: int = 1,
    page_size: int = 24,
):
    ensure_games_extended_columns()
    conn = get_db_connection()
    cursor = conn.cursor()

    eff_platform, eff_genre, eff_search, parsed_filters = _parse_smart_search(
        cursor=cursor,
        raw_search=search,
        active_platform=platform,
        active_genre=genre,
    )

    def _run_list_query(q_plat: Optional[str], q_gen: Optional[str], q_search: Optional[str]):
        where_sql, filter_params = _append_game_filters(
            cursor=cursor,
            platform=q_plat,
            family=family,
            genre=q_gen,
            developer=developer,
            publisher=publisher,
            esrb=esrb,
            players=players,
            coop=coop,
            decade=decade,
            year=year,
            search=q_search,
            featured_only=featured_only,
            favorites_only=favorites_only,
            available_only=available_only,
        )

        sql = f"""
        SELECT g.*,
               CASE WHEN f.game_id IS NOT NULL THEN 1 ELSE 0 END as is_favorite,
               ur.rating as user_rating
        FROM games g
        LEFT JOIN favorites f ON g.id = f.game_id
        LEFT JOIN user_ratings ur ON g.id = ur.game_id
        WHERE 1=1{where_sql}
        """
        q_params = list(filter_params)

        order_prefix = ""
        if q_search and isinstance(q_search, str) and q_search.strip():
            sq = q_search.strip()
            order_prefix = "CASE WHEN LOWER(g.title) = LOWER(?) THEN 0 WHEN LOWER(g.title) LIKE LOWER(?) THEN 1 ELSE 2 END ASC, "
            q_params.extend([sq, f"{sq}%"])

        if sort == "rating_desc":
            order_clause = "g.rating DESC, g.rating_count DESC, g.title ASC"
        elif sort == "popularity_desc":
            order_clause = "g.rating_count DESC, g.rating DESC, g.title ASC"
        elif sort == "title_asc":
            order_clause = "g.title ASC"
        elif sort == "title_desc":
            order_clause = "g.title DESC"
        elif sort == "developer_asc":
            order_clause = "CASE WHEN g.developer IS NULL OR g.developer = '' THEN 1 ELSE 0 END ASC, g.developer ASC, g.title ASC"
        elif sort == "size_desc":
            order_clause = "g.file_size_mb DESC, g.title ASC"
        elif sort == "size_asc":
            order_clause = "g.file_size_mb ASC, g.title ASC"
        elif sort == "year_desc":
            order_clause = "CASE WHEN g.release_year IS NULL OR g.release_year = 0 THEN 1 ELSE 0 END ASC, g.release_year DESC, g.title ASC"
        elif sort == "year_asc":
            order_clause = "CASE WHEN g.release_year IS NULL OR g.release_year = 0 THEN 1 ELSE 0 END ASC, g.release_year ASC, g.title ASC"
        else:
            order_clause = "g.id ASC"

        safe_page = max(1, int(page or 1))
        safe_size = max(1, min(120, int(page_size or 24)))
        offset = (safe_page - 1) * safe_size
        sql += f" ORDER BY {order_prefix}{order_clause} LIMIT ? OFFSET ?"
        q_params.extend([safe_size, offset])

        cursor.execute(sql, q_params)
        rows = cursor.fetchall()

        if isinstance(favorites_only, bool) and favorites_only:
            count_sql = f"""
            SELECT COUNT(*)
            FROM games g
            INNER JOIN favorites f ON g.id = f.game_id
            WHERE 1=1{where_sql}
            """
        else:
            count_sql = f"SELECT COUNT(*) FROM games g WHERE 1=1{where_sql}"
        cursor.execute(count_sql, filter_params)
        tot = cursor.fetchone()[0]
        return rows, tot, safe_page, safe_size

    rows, total_count, safe_page, safe_size = _run_list_query(eff_platform, eff_genre, eff_search)
    if parsed_filters and total_count == 0 and search:
        fb_rows, fb_total, fb_page, fb_size = _run_list_query(platform, genre, search)
        if fb_total > 0:
            rows, total_count, safe_page, safe_size = fb_rows, fb_total, fb_page, fb_size
            parsed_filters = None

    games = [row_to_game_dict(r) for r in rows]
    total_pages = max(1, math.ceil(total_count / safe_size))

    conn.close()
    return {
        "total": total_count,
        "page": safe_page,
        "page_size": safe_size,
        "total_pages": total_pages,
        "games": games,
        "parsed_filters": parsed_filters,
    }

@router.get("/meta/favorites-count")
def get_favorites_count():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM favorites")
    count = cursor.fetchone()[0]
    conn.close()
    return {"favorites_count": count}


@router.post("/check-availability")
async def check_games_availability(payload: Dict[str, Any] = Body(...)):
    """
    Batch-checks download availability across a page of game IDs against BYOS mirrors & catalog URLs,
    persisting mirror_status ('available'/'unavailable') & mirror_count for instant card indicators.
    """
    import asyncio
    from ..services.mirror_resolver import _has_positive_platform_evidence, _platform_conflicts

    raw_ids = payload.get("game_ids") or []
    force = bool(payload.get("force", False))
    seen: set = set()
    game_ids: List[str] = []
    for raw_id in raw_ids:
        gid = str(raw_id or "").strip()
        if gid and gid not in seen:
            seen.add(gid)
            game_ids.append(gid)
        if len(game_ids) >= 24:
            break

    if not game_ids:
        return {"results": {}}

    ensure_games_extended_columns()
    conn = get_db_connection()
    cursor = conn.cursor()
    placeholders = ",".join("?" for _ in game_ids)
    cursor.execute(
        f"""
        SELECT id, title, platform, direct_download_url, magnet_uri, file_size_mb,
               mirror_status, mirror_count, mirrors_checked_at
        FROM games
        WHERE id IN ({placeholders})
        """,
        game_ids,
    )
    rows = cursor.fetchall()
    conn.close()

    results: Dict[str, Dict[str, Any]] = {}
    to_check = []
    for r in rows:
        gid = r["id"]
        plat = r["platform"]
        title = r["title"]
        cat_url = str(r["direct_download_url"] or "").strip()
        mag_url = str(r["magnet_uri"] or "").strip()
        existing_status = str(r["mirror_status"] or "").strip().lower()
        existing_count = int(r["mirror_count"] or 0)

        has_valid_cat = False
        for candidate_u in (cat_url, mag_url):
            if not candidate_u:
                continue
            p_up = (plat or "").strip().upper()
            conflicts = _platform_conflicts(urllib.parse.unquote(candidate_u), plat, query_title=title)
            if not conflicts and candidate_u.startswith("magnet:") and p_up and p_up not in ("ALL", "RETRO", "WINDOWS"):
                if not _has_positive_platform_evidence(urllib.parse.unquote(candidate_u), plat):
                    conflicts = True
            if not conflicts:
                has_valid_cat = True
                break

        if not force and existing_status in ("available", "unavailable") and r["mirrors_checked_at"]:
            dl_stat = "available" if (has_valid_cat or (existing_status == "available" and existing_count > 0)) else "unavailable"
            results[gid] = {
                "download_status": dl_stat,
                "mirror_status": existing_status,
                "mirror_count": existing_count,
                "file_size_mb": float(r["file_size_mb"] or 0.0),
            }
            continue

        to_check.append((r, has_valid_cat))

    if to_check:
        sem = asyncio.Semaphore(4)

        async def _probe_row(row_tuple):
            r, has_valid_cat = row_tuple
            gid = r["id"]
            title = r["title"]
            plat = r["platform"]
            existing_status = str(r["mirror_status"] or "").strip().lower()
            existing_count = int(r["mirror_count"] or 0)
            cur_sz = float(r["file_size_mb"] or 0.0)
            timed_out = False
            async with sem:
                try:
                    mirrors = await asyncio.wait_for(
                        mirror_resolver.get_rom_mirrors(title, plat),
                        timeout=24.0,
                    )
                except (asyncio.TimeoutError, Exception):
                    timed_out = True
                    mirrors = []

            if timed_out and not has_valid_cat:
                dl_stat = existing_status if existing_status in ("available", "unavailable") else "unverified"
                return gid, dl_stat, existing_status, existing_count, cur_sz, False

            count = len(mirrors) + (1 if (has_valid_cat and not mirrors) else 0)
            m_stat = "available" if count > 0 else "unavailable"
            best_sz = next(
                (float(m.get("file_size_mb") or 0.0) for m in mirrors if float(m.get("file_size_mb") or 0.0) > 0),
                0.0,
            )
            new_sz = best_sz if best_sz > 0 else (0.0 if (count == 0 and not has_valid_cat) else cur_sz)
            return gid, m_stat, m_stat, count, new_sz, True

        checked_items = await asyncio.gather(*[_probe_row(rt) for rt in to_check])
        conn = get_db_connection()
        cursor = conn.cursor()
        for gid, dl_stat, m_stat, count, new_sz, should_persist in checked_items:
            if should_persist:
                cursor.execute(
                    """
                    UPDATE games
                    SET mirror_status = ?, mirror_count = ?, file_size_mb = ?, mirrors_checked_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (m_stat, count, new_sz, gid),
                )
            results[gid] = {
                "download_status": dl_stat,
                "mirror_status": m_stat,
                "mirror_count": count,
                "file_size_mb": new_sz,
            }
        conn.commit()
        conn.close()

    return {"results": results}

@router.post("/{game_id}/favorite")
def toggle_favorite(game_id: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM favorites WHERE game_id = ?", (game_id,))
    exists = cursor.fetchone()
    if exists:
        cursor.execute("DELETE FROM favorites WHERE game_id = ?", (game_id,))
        is_fav = False
    else:
        cursor.execute("INSERT OR REPLACE INTO favorites (game_id) VALUES (?)", (game_id,))
        is_fav = True
    conn.commit()
    cursor.execute("SELECT COUNT(*) FROM favorites")
    total_favs = cursor.fetchone()[0]
    conn.close()
    return {"game_id": game_id, "is_favorite": is_fav, "total_favorites": total_favs}

@router.get("/{game_id}")
async def get_game(game_id: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT g.*, 
           CASE WHEN f.game_id IS NOT NULL THEN 1 ELSE 0 END as is_favorite,
           ur.rating as user_rating,
           ur.review as user_review
    FROM games g
    LEFT JOIN favorites f ON g.id = f.game_id
    LEFT JOIN user_ratings ur ON g.id = ur.game_id
    WHERE g.id = ?
    """, (game_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Game not found")

    game_dict = row_to_game_dict(row)
    desc = game_dict.get("description") or ""
    dev = game_dict.get("developer") or ""
    pub = game_dict.get("publisher") or ""
    placeholder_devs = {"Classic Studio", "Classic Publisher", "Original Developer", "Original Publisher", "", None}
    is_generic_desc = (
        not desc
        or "is an acclaimed classic" in desc
        or "Classic preservation release of" in desc
        or "preserved release with verified checksums" in desc
        or "Verified preservation ROM archive" in desc
        or "1G1R" in desc
        or "preservation archive" in desc
        or "preservation ROM" in desc
        or "Official verified" in desc
        or "Official 1G1R" in desc
        or "Authentic 1G1R" in desc
        or "NV2A" in desc
        or len(desc.strip()) < 85
    )

    updated_fields = False
    if is_generic_desc and is_thegamesdb_active():
        try:
            tgdb = await lookup_game_thegamesdb(
                game_dict.get("title", ""),
                game_dict.get("platform"),
            )
            if tgdb:
                if tgdb.get("description"):
                    game_dict["description"] = tgdb["description"]
                    is_generic_desc = False
                    updated_fields = True
                if tgdb.get("release_year") and (game_dict.get("release_year") is None or updated_fields):
                    game_dict["release_year"] = tgdb["release_year"]
                    updated_fields = True
                old_box = game_dict.get("box_art_2d") or ""
                if tgdb.get("box_art_2d") and (not old_box or "libretro-thumbnails" in old_box):
                    game_dict["box_art_2d"] = tgdb["box_art_2d"]
                    game_dict["box_art_3d"] = game_dict.get("box_art_3d") or tgdb["box_art_2d"]
                    game_dict["backdrop"] = game_dict.get("backdrop") or tgdb["box_art_2d"]
                    updated_fields = True
                old_trailer = game_dict.get("trailer_url") or ""
                if tgdb.get("trailer_url") and (not old_trailer or "listType=search" in old_trailer):
                    game_dict["trailer_url"] = tgdb["trailer_url"]
                    updated_fields = True
        except Exception:
            pass

    if (
        is_generic_desc
        or dev in placeholder_devs
        or pub in placeholder_devs
    ):
        from ..scrapers.metadata_scraper import fetch_wikipedia_game_synopsis_sync
        wiki = fetch_wikipedia_game_synopsis_sync(
            game_dict.get("title", ""),
            game_dict.get("platform_name") or game_dict.get("platform", "")
        )
        if wiki:
            if wiki.get("description") and is_generic_desc:
                game_dict["description"] = wiki["description"]
                updated_fields = True
            if wiki.get("release_year") and (game_dict.get("release_year") is None or is_generic_desc):
                game_dict["release_year"] = wiki["release_year"]
                updated_fields = True
            if wiki.get("developer") and (dev in placeholder_devs or not dev):
                game_dict["developer"] = wiki["developer"]
                updated_fields = True
            elif dev in placeholder_devs:
                game_dict["developer"] = None
            if wiki.get("publisher") and (pub in placeholder_devs or not pub):
                game_dict["publisher"] = wiki["publisher"]
                updated_fields = True
            elif pub in placeholder_devs:
                game_dict["publisher"] = None
        else:
            if dev in placeholder_devs:
                game_dict["developer"] = None
            if pub in placeholder_devs:
                game_dict["publisher"] = None

    if updated_fields:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE games
            SET description = ?, release_year = ?, developer = ?, publisher = ?,
                box_art_2d = ?, box_art_3d = ?, backdrop = ?, trailer_url = ?
            WHERE id = ?
            """,
            (
                game_dict.get("description"),
                game_dict.get("release_year"),
                game_dict.get("developer"),
                game_dict.get("publisher"),
                game_dict.get("box_art_2d"),
                game_dict.get("box_art_3d"),
                game_dict.get("backdrop"),
                game_dict.get("trailer_url"),
                game_id,
            ),
        )
        conn.commit()
        conn.close()

    plat_raw = game_dict.get("platform", "")
    plat_up = plat_raw.strip().upper()

    helpers: List[Dict[str, Any]] = []
    seen_ids = set()
    has_archive_org = False

    for src in list_mirror_sources(enabled_only=True):
        plats = [str(p).strip().upper() for p in (src.get("platforms") or [])]
        if plats and "ALL" not in plats and "ALL SYSTEMS" not in plats and plat_up not in plats:
            continue
        src_id = src["id"]
        adapter = (src.get("adapter") or "html_search").strip()
        if adapter == "archive_org" or src_id == "archive-org":
            has_archive_org = True
        if src_id in seen_ids:
            continue
        seen_ids.add(src_id)
        helpers.append({
            "source_id": src_id,
            "name": src["name"],
            "adapter": adapter,
            "can_scrape": adapter != "directory_link",
            "supports_direct_download": bool(src.get("supports_direct_download")),
            "url": src.get("url", ""),
            "description": src.get("description") or src.get("source_type") or "User-configured BYOS source",
        })

    if not has_archive_org:
        helpers.append({
            "source_id": "archive-org",
            "name": "Internet Archive (Archive.org)",
            "adapter": "archive_org",
            "can_scrape": True,
            "supports_direct_download": True,
            "url": "https://archive.org",
            "description": "Public archival collections on Archive.org",
        })

    try:
        for prov in get_all_providers():
            if not prov.get("is_enabled"):
                continue
            pid = prov["id"]
            if pid in seen_ids:
                continue
            if prov.get("type") in ("torznab", "torrent", "json_torrent_api", "rss_torrent_feed", "stremio_rd_addon"):
                seen_ids.add(pid)
                helpers.append({
                    "source_id": pid,
                    "name": prov["name"],
                    "adapter": prov["type"],
                    "can_scrape": True,
                    "supports_direct_download": False,
                    "url": prov.get("endpoint_url") or "",
                    "description": f"In-app P2P / {prov.get('type')} indexer",
                })
    except Exception as pe:
        print(f"[Helpers provider list note]: {pe}")

    game_dict["web_search_helpers"] = helpers

    return game_dict


@router.post("/{game_id}/enrich-tgdb")
async def enrich_game_thegamesdb(game_id: str):
    """On-demand metadata and cover enrichment via TheGamesDB."""
    result = await enrich_game_by_id(game_id)
    if result.get("status") == "error" and result.get("message") == "Game not found":
        raise HTTPException(status_code=404, detail="Game not found")
    return result

@router.post("/{game_id}/set-source")
def set_game_source(game_id: str, payload: Dict[str, Any] = Body(...)):
    """Allows user to manually attach a verified direct download URL or magnet link to a game."""
    direct_url = payload.get("direct_download_url", "").strip()
    magnet_uri = payload.get("magnet_uri", "").strip()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE games 
    SET direct_download_url = ?, magnet_uri = ?
    WHERE id = ?
    """, (direct_url or None, magnet_uri or None, game_id))
    conn.commit()
    conn.close()
    return {"status": "updated", "game_id": game_id, "direct_download_url": direct_url or None, "magnet_uri": magnet_uri or None}

@router.post("/{game_id}/rate")
def rate_game(game_id: str, payload: Dict[str, Any] = Body(...)):
    rating = payload.get("rating")
    review = payload.get("review", "")
    if rating is None:
        raise HTTPException(status_code=400, detail="Rating is required")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM games WHERE id = ?", (game_id,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail=f"Game '{game_id}' not found")

    cursor.execute("""
    INSERT OR REPLACE INTO user_ratings (game_id, rating, review, updated_at)
    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
    """, (game_id, float(rating), review.strip()))
    
    # Recalculate true user rating stats for this game
    cursor.execute("SELECT AVG(rating), COUNT(*) FROM user_ratings WHERE game_id = ?", (game_id,))
    avg_row = cursor.fetchone()
    avg_rating = round(float(avg_row[0]), 2) if avg_row and avg_row[0] is not None else 0.0
    cnt_rating = int(avg_row[1]) if avg_row else 0
    cursor.execute("UPDATE games SET rating = ?, rating_count = ? WHERE id = ?", (avg_rating, cnt_rating, game_id))
    conn.commit()
    conn.close()
    return {"status": "success", "game_id": game_id, "user_rating": float(rating), "user_review": review, "avg_rating": avg_rating, "rating_count": cnt_rating}

def init_reviews_table():
    conn = get_db_connection()
    c = conn.cursor()
    c.execute("""
    CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL,
        author TEXT NOT NULL,
        avatar TEXT,
        rating REAL NOT NULL,
        review_text TEXT NOT NULL,
        likes INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        verified_player BOOLEAN DEFAULT 1
    )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_reviews_game_id ON reviews(game_id)")
    conn.commit()
    conn.close()

init_reviews_table()

@router.get("/{game_id}/reviews")
def get_game_reviews(game_id: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM games WHERE id = ?", (game_id,))
    game = cursor.fetchone()
    if not game:
        conn.close()
        raise HTTPException(status_code=404, detail="Game not found")

    # Fetch user's personal review if exists
    cursor.execute("SELECT rating, review, updated_at FROM user_ratings WHERE game_id = ?", (game_id,))
    user_row = cursor.fetchone()
    user_review = None
    if user_row and (user_row["review"] or user_row["rating"]):
        user_review = {
            "author": "You",
            "avatar": "https://api.dicebear.com/7.x/bottts/svg?seed=localuser",
            "rating": float(user_row["rating"]) if user_row["rating"] else 5.0,
            "review_text": user_row["review"] or "Rated in OmniVault",
            "created_at": user_row["updated_at"],
            "likes": 1,
            "verified_player": True,
            "is_user": True
        }

    # Fetch user reviews
    cursor.execute("SELECT * FROM reviews WHERE game_id = ? ORDER BY created_at DESC", (game_id,))
    review_rows = cursor.fetchall()
    conn.close()

    reviews_list = []
    for r in review_rows:
        reviews_list.append({
            "id": r["id"],
            "author": r["author"],
            "avatar": r["avatar"] or f"https://api.dicebear.com/7.x/bottts/svg?seed={r['author']}",
            "rating": float(r["rating"]),
            "review_text": r["review_text"],
            "likes": int(r["likes"] or 0),
            "created_at": r["created_at"],
            "verified_player": bool(r["verified_player"]),
            "is_user": False
        })

    all_reviews = []
    if user_review:
        all_reviews.append(user_review)
    all_reviews.extend(reviews_list)

    avg_rating = float(game["rating"]) if game["rating"] else 4.8
    total_count = len(all_reviews)

    return {
        "game_id": game_id,
        "average_rating": avg_rating,
        "total_reviews": total_count,
        "user_review": user_review,
        "reviews": all_reviews
    }

@router.post("/{game_id}/reviews")
def post_game_review(game_id: str, payload: Dict[str, Any] = Body(...)):
    rating = payload.get("rating")
    review_text = payload.get("review_text") or payload.get("review", "")
    author = payload.get("author", "Local Player").strip() or "Local Player"
    
    if rating is None:
        raise HTTPException(status_code=400, detail="Rating is required")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM games WHERE id = ?", (game_id,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail=f"Game '{game_id}' not found")

    avatar = f"https://api.dicebear.com/7.x/bottts/svg?seed={author}"
    
    # Insert new review
    cursor.execute("""
    INSERT INTO reviews (game_id, author, avatar, rating, review_text, likes, verified_player)
    VALUES (?, ?, ?, ?, ?, 1, 1)
    """, (game_id, author, avatar, float(rating), review_text.strip()))
    
    # Sync personal user_ratings table
    cursor.execute("""
    INSERT OR REPLACE INTO user_ratings (game_id, rating, review, updated_at)
    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
    """, (game_id, float(rating), review_text.strip()))
    
    # Recalculate true rating stats
    cursor.execute("SELECT AVG(rating), COUNT(*) FROM reviews WHERE game_id = ?", (game_id,))
    avg_row = cursor.fetchone()
    avg_rating = round(float(avg_row[0]), 2) if avg_row and avg_row[0] is not None else float(rating)
    cnt_rating = int(avg_row[1]) if avg_row else 1
    cursor.execute("UPDATE games SET rating = ?, rating_count = ? WHERE id = ?", (avg_rating, cnt_rating, game_id))
    conn.commit()
    conn.close()
    
    return {
        "status": "success",
        "game_id": game_id,
        "review": {
            "author": author,
            "avatar": avatar,
            "rating": float(rating),
            "review_text": review_text.strip(),
            "likes": 1,
            "verified_player": True
        },
        "avg_rating": avg_rating,
        "rating_count": cnt_rating
    }

@router.get("/{game_id}/videos")
async def get_game_videos(game_id: str):
    """Resolves and caches inline YouTube trailer & gameplay videos for any catalog entry."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, title, platform, platform_name, trailer_url FROM games WHERE id = ?",
        (game_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Game not found")

    videos = await resolve_game_videos(
        game_id=row["id"],
        title=row["title"],
        platform=row["platform"],
        platform_name=row["platform_name"] or row["platform"],
        existing_trailer_url=row["trailer_url"],
    )
    return {
        "game_id": row["id"],
        "title": row["title"],
        "platform": row["platform"],
        **videos,
    }


@router.get("/{game_id}/mirrors")
@router.get("/{game_id}/streams")
async def get_game_mirrors(game_id: str, source_id: Optional[str] = Query(None)):
    """
    ROM Mirror & Torrent Resolution:
    Aggregates verified live mirrors from user-configured BYOS sources and indexers on-demand for any game,
    or scrapes a single specified source_id directly inside OmniVault.
    """
    ensure_games_extended_columns()
    conn = get_db_connection()
    cursor = conn.cursor()
    g_cols = {r[1] for r in cursor.execute("PRAGMA table_info(games)").fetchall()}
    if "mirror_status" not in g_cols:
        cursor.execute("ALTER TABLE games ADD COLUMN mirror_status TEXT DEFAULT ''")
    if "mirror_count" not in g_cols:
        cursor.execute("ALTER TABLE games ADD COLUMN mirror_count INTEGER DEFAULT 0")
    if "mirrors_checked_at" not in g_cols:
        cursor.execute("ALTER TABLE games ADD COLUMN mirrors_checked_at TIMESTAMP DEFAULT NULL")
    cursor.execute("""
        SELECT id, title, platform, direct_download_url, magnet_uri, file_size_mb, rom_format
        FROM games WHERE id = ?
    """, (game_id,))
    row = cursor.fetchone()
    conn.commit()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Game not found")

    title = row["title"]
    platform = row["platform"]
    mirrors = await mirror_resolver.get_rom_mirrors(title, platform, source_id=source_id)

    # If the catalog has a non-conflicting direct URL not already in mirrors, include as fallback
    from ..services.mirror_resolver import _has_positive_platform_evidence, _platform_conflicts
    cat_url = row["direct_download_url"]
    if cat_url and not source_id:
        cat_clean = str(cat_url).strip()
        p_up = (platform or "").strip().upper()
        cat_conflicts = _platform_conflicts(urllib.parse.unquote(cat_clean), platform, query_title=title)
        if not cat_conflicts and cat_clean.startswith("magnet:") and p_up and p_up not in ("ALL", "RETRO", "WINDOWS"):
            if not _has_positive_platform_evidence(urllib.parse.unquote(cat_clean), platform):
                cat_conflicts = True
        if not cat_conflicts and not any(s.get("direct_url") == cat_url for s in mirrors):
            mirrors.append({
                "id": f"mirror-{len(mirrors)+1}",
                "title": f"{title} (Catalog Direct)",
                "platform": platform,
                "filename": f"{title}.{row['rom_format'] or 'zip'}",
                "format": str(row["rom_format"] or "ROM").upper(),
                "direct_url": cat_url,
                "source_id": "catalog",
                "source_name": "💾 Local Preservation Archive",
                "quality": "Direct Download",
                "file_size_mb": float(row["file_size_mb"] or 0.0),
                "is_direct": True,
                "page_url": None,
                "badge": "💾 DIRECT",
                "badge_color": "slate",
                "rank": len(mirrors) + 1
            })

    # Update verified file_size_mb and persistent download availability status when un-scoped
    resolved_file_size_mb = float(row["file_size_mb"] or 0.0)
    best_mirror_sz = next((float(m.get("file_size_mb") or 0.0) for m in mirrors if float(m.get("file_size_mb") or 0.0) > 0), 0.0)
    mirror_count = len(mirrors)
    mirror_status = "available" if mirror_count > 0 else "unavailable"
    if not source_id:
        if best_mirror_sz > 0:
            resolved_file_size_mb = best_mirror_sz
        elif not mirrors and resolved_file_size_mb > 0:
            resolved_file_size_mb = 0.0
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE games
            SET file_size_mb = ?, mirror_status = ?, mirror_count = ?, mirrors_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (resolved_file_size_mb, mirror_status, mirror_count, game_id),
        )
        conn.commit()
        conn.close()
    elif best_mirror_sz > 0:
        resolved_file_size_mb = best_mirror_sz

    rd_active = is_realdebrid_active()
    rd_unlocked = sum(1 for m in mirrors if m.get("is_realdebrid"))
    bundles = build_release_bundles(mirrors, title, platform) if not source_id else []
    from ..services.torrent_policy import get_torrent_mode
    torrent_mode = get_torrent_mode()
    source_groups = {
        "direct": [m for m in mirrors if m.get("is_direct") and not m.get("is_realdebrid") and not m.get("is_torrent") and not m.get("is_web_hoster")],
        "rd_only": [m for m in mirrors if m.get("is_realdebrid") or m.get("requires_realdebrid")],
        "torrents": [m for m in mirrors if m.get("is_torrent")],
        "web_hosters": [m for m in mirrors if m.get("is_web_hoster")],
    }
    return {
        "game_id": game_id,
        "title": title,
        "platform": platform,
        "file_size_mb": resolved_file_size_mb,
        "mirror_status": mirror_status,
        "mirror_count": mirror_count,
        "download_status": mirror_status,
        "total_mirrors": mirror_count,
        "mirrors": mirrors,
        "total_streams": len(mirrors),
        "streams": mirrors,
        "bundles": bundles,
        "source_groups": source_groups,
        "torrent_mode": torrent_mode,
        "realdebrid_active": rd_active,
        "realdebrid_unlocked_count": rd_unlocked,
        "supported_hosts_count": len(get_supported_hoster_domains()),
    }
