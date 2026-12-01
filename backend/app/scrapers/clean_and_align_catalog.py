#!/usr/bin/env python3
import argparse
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PLATFORM_NAMES = {
    "Arcade": "Arcade Classics",
    "NES": "Nintendo Entertainment System",
    "SNES": "Super Nintendo",
    "N64": "Nintendo 64",
    "GameCube": "Nintendo GameCube",
    "Wii": "Nintendo Wii",
    "WiiU": "Nintendo Wii U",
    "Switch": "Nintendo Switch",
    "GB": "Game Boy",
    "GBC": "Game Boy Color",
    "GBA": "Game Boy Advance",
    "NDS": "Nintendo DS",
    "3DS": "Nintendo 3DS",
    "Genesis": "Sega Genesis",
    "MasterSystem": "Sega Master System",
    "GameGear": "Sega Game Gear",
    "Saturn": "Sega Saturn",
    "Dreamcast": "Sega Dreamcast",
    "SegaCD": "Sega CD",
    "PS1": "Sony PlayStation",
    "PS2": "Sony PlayStation 2",
    "PS3": "Sony PlayStation 3",
    "PS4": "Sony PlayStation 4",
    "PS5": "Sony PlayStation 5",
    "PSP": "PlayStation Portable",
    "PSVita": "PlayStation Vita",
    "Xbox": "Microsoft Xbox",
    "Xbox360": "Xbox 360",
    "Windows": "Windows (PC)",
    "macOS": "macOS",
    "Atari2600": "Atari 2600",
    "Atari5200": "Atari 5200",
    "Atari7800": "Atari 7800",
    "NeoGeo": "Neo Geo AES/MVS",
    "TG16": "TurboGrafx-16",
    "C64": "Commodore 64",
    "WonderSwan": "WonderSwan",
    "WonderSwanColor": "WonderSwan Color"
}

_JUNK_ARCADE_RE = re.compile(
    r"\b(?:bios|device|sample|hardware test|test rom|diagnostic|poker|mahjong|slot|cherry master|roulette|jukebox|laserdisc)\b",
    re.IGNORECASE,
)


def clean_database(db_path: Path, apply_changes: bool = False):
    mode_label = "APPLY" if apply_changes else "DRY-RUN"
    print(f"=== Cleaning and Aligning OmniVault Catalog [{mode_label}] in {db_path} ===")
    if not db_path.exists():
        print(f"Error: {db_path} does not exist!")
        return

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute("SELECT count(*) FROM games")
    initial_count = cur.fetchone()[0]
    print(f"Initial game count: {initial_count:,}")

    # 1. Identify non-game MAME raw ROM codes, BIOS dumps, and gambling sets
    print("-> Identifying non-game MAME raw ROM codes, BIOS dumps, and slot sets...")
    cur.execute("SELECT id, title FROM games WHERE platform = 'Arcade'")
    arcade_rows = cur.fetchall()
    junk_arcade_ids = []

    for gid, title in arcade_rows:
        if len(title) <= 8 and " " not in title:
            junk_arcade_ids.append(gid)
            continue

        if _JUNK_ARCADE_RE.search(title):
            junk_arcade_ids.append(gid)
            continue

        letters = re.findall(r"[a-zA-Z]", title)
        if len(letters) < 3:
            junk_arcade_ids.append(gid)
            continue

        if re.match(r"^[0-9]+[A-Za-z0-9\s\-_]+$", title) and len(letters) <= 3:
            junk_arcade_ids.append(gid)
            continue

    print(f"-> Matched {len(junk_arcade_ids):,} MAME junk rows from Arcade catalog.")

    if not apply_changes:
        print("-> Dry-run mode active. Re-run with --apply to modify the database (creates timestamped backup first).")
        conn.close()
        return

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.with_name(f"{db_path.name}.bak.{stamp}")
    print(f"-> Creating timestamped backup at {backup_path}...")
    shutil.copy2(db_path, backup_path)

    if junk_arcade_ids:
        cur.executemany("DELETE FROM games WHERE id = ?", [(i,) for i in junk_arcade_ids])
        conn.commit()
        print(f"-> Purged {len(junk_arcade_ids):,} MAME junk rows from Arcade catalog.")

    # 2. Deduplicate titles within each platform
    print("-> Deduplicating multi-entries per platform (keeping best metadata)...")
    cur.execute("""
    DELETE FROM games WHERE id NOT IN (
        SELECT id FROM (
            SELECT id, ROW_NUMBER() OVER (
                PARTITION BY platform, LOWER(TRIM(title))
                ORDER BY
                    CASE WHEN direct_download_url IS NOT NULL AND direct_download_url NOT LIKE '%archive.org%' THEN 1 ELSE 2 END,
                    CASE WHEN box_art_2d IS NOT NULL THEN 1 ELSE 2 END,
                    CASE WHEN rating > 0 THEN 1 ELSE 2 END,
                    id ASC
            ) as row_num
            FROM games
        ) WHERE row_num = 1
    )
    """)
    deduped = cur.rowcount
    conn.commit()
    print(f"-> Removed {deduped:,} duplicate game rows.")

    # 3. Probe legacy Archive.org direct URLs with HTTP HEAD and clear only dead ones
    print("-> Auditing legacy Archive.org direct URLs (strict TLS HEAD check)...")
    cur.execute("SELECT DISTINCT direct_download_url FROM games WHERE direct_download_url LIKE '%archive.org%'")
    arch_urls = [r[0] for r in cur.fetchall() if r[0]]
    dead_arch_urls = []
    if arch_urls:
        import httpx
        with httpx.Client(timeout=5.0, follow_redirects=True) as client:
            for u in arch_urls:
                try:
                    resp = client.head(u)
                    if resp.status_code >= 400:
                        dead_arch_urls.append(u)
                except Exception:
                    dead_arch_urls.append(u)
        if dead_arch_urls:
            cur.executemany(
                "UPDATE games SET direct_download_url = NULL WHERE direct_download_url = ?",
                [(u,) for u in dead_arch_urls],
            )
            conn.commit()
    print(f"-> Checked {len(arch_urls):,} distinct Archive.org URLs; cleared {len(dead_arch_urls):,} dead links.")

    # 4. Standardize platform display names
    print("-> Standardizing platform display names across all consoles...")
    for plat_code, full_name in PLATFORM_NAMES.items():
        cur.execute("UPDATE games SET platform_name = ? WHERE platform = ?", (full_name, plat_code))
    conn.commit()

    # 5. Get final catalog stats
    cur.execute("SELECT count(*) FROM games")
    final_count = cur.fetchone()[0]
    print(f"\nFinal authentic game catalog count: {final_count:,} titles (Cleaned {initial_count - final_count:,} rows).")

    cur.execute("SELECT platform, platform_name, count(*) FROM games GROUP BY platform ORDER BY count(*) DESC LIMIT 15")
    print("\nTop 15 Authentic Consoles in OmniVault:")
    for row in cur.fetchall():
        print(f"  • {row[1]} ({row[0]}): {row[2]:,} games")

    print("\n-> Running VACUUM to optimize database pages and indexing...")
    conn.execute("VACUUM")
    conn.close()
    print("-> Database optimization complete!")


if __name__ == "__main__":
    default_db = Path(__file__).resolve().parents[2] / "data" / "vault.db"
    parser = argparse.ArgumentParser(description="Clean and align OmniVault catalog database.")
    parser.add_argument("db_path", nargs="?", default=str(default_db), help="Path to SQLite vault.db")
    parser.add_argument("--apply", action="store_true", help="Apply cleanup changes (defaults to dry-run)")
    args = parser.parse_args()
    clean_database(Path(args.db_path), apply_changes=args.apply)
