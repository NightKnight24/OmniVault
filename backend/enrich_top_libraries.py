#!/usr/bin/env python3
"""
OmniVault Top Retro Library Lore Enrichment Utility.
Fetches authentic Wikipedia synopsis, release year, developer, and publisher metadata
for classic titles (Strictly metadata-only; zero hardcoded ROM/mirror URLs).
"""

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from app.scrapers.metadata_scraper import fetch_wikipedia_game_synopsis_sync

TOP_CLASSICS: List[Tuple[str, str]] = [
    # --- SNES ---
    ("SNES", "Super Mario World"),
    ("SNES", "Chrono Trigger"),
    ("SNES", "Legend of Zelda, The - A Link to the Past"),
    ("SNES", "Super Metroid"),
    ("SNES", "Donkey Kong Country"),
    ("SNES", "Donkey Kong Country 2"),
    ("SNES", "Super Mario RPG"),
    ("SNES", "EarthBound"),
    ("SNES", "Mega Man X"),
    ("SNES", "Final Fantasy III"),
    ("SNES", "Secret of Mana"),
    ("SNES", "Super Castlevania IV"),
    ("SNES", "Street Fighter II Turbo"),
    ("SNES", "Super Mario Kart"),
    ("SNES", "Super Mario World 2 - Yoshi's Island"),
    # --- NES ---
    ("NES", "Super Mario Bros."),
    ("NES", "Super Mario Bros. 2"),
    ("NES", "Super Mario Bros. 3"),
    ("NES", "Legend of Zelda, The"),
    ("NES", "Metroid"),
    ("NES", "Castlevania"),
    ("NES", "Castlevania III"),
    ("NES", "Contra"),
    ("NES", "Mega Man 2"),
    ("NES", "Mega Man 3"),
    ("NES", "Mike Tyson's Punch-Out!!"),
    ("NES", "Kirby's Adventure"),
    ("NES", "DuckTales"),
    # --- GBA ---
    ("GBA", "Pokemon - Emerald Version"),
    ("GBA", "Pokemon - FireRed Version"),
    ("GBA", "Pokemon - LeafGreen Version"),
    ("GBA", "Legend of Zelda, The - The Minish Cap"),
    ("GBA", "Metroid Fusion"),
    ("GBA", "Metroid - Zero Mission"),
    ("GBA", "Castlevania - Aria of Sorrow"),
    ("GBA", "Golden Sun"),
    ("GBA", "Advance Wars"),
    # --- GENESIS ---
    ("Genesis", "Sonic The Hedgehog"),
    ("Genesis", "Sonic The Hedgehog 2"),
    ("Genesis", "Streets of Rage 2"),
    ("Genesis", "Gunstar Heroes"),
    ("Genesis", "Castlevania - Bloodlines"),
    ("Genesis", "Shinobi III - Return of the Ninja Master"),
    ("Genesis", "Phantasy Star IV"),
    # --- N64 ---
    ("N64", "Super Mario 64"),
    ("N64", "Mario Kart 64"),
    ("N64", "Legend of Zelda, The - Ocarina of Time"),
    ("N64", "GoldenEye 007"),
    ("N64", "Super Smash Bros."),
    ("N64", "Star Fox 64"),
    ("N64", "Legend of Zelda, The - Majora's Mask"),
    ("N64", "Banjo-Kazooie"),
    ("N64", "Banjo-Tooie"),
    ("N64", "Diddy Kong Racing"),
    ("N64", "Donkey Kong 64"),
    ("N64", "Perfect Dark"),
    ("N64", "Paper Mario"),
    # --- PS1 ---
    ("PS1", "Final Fantasy VII"),
    ("PS1", "Final Fantasy VIII"),
    ("PS1", "Final Fantasy IX"),
    ("PS1", "Metal Gear Solid"),
    ("PS1", "Castlevania - Symphony of the Night"),
    ("PS1", "Crash Bandicoot 3 - Warped"),
    ("PS1", "Spyro the Dragon"),
    ("PS1", "Tekken 3"),
    ("PS1", "Silent Hill"),
    ("PS1", "Resident Evil 2"),
    # --- PS2 ---
    ("PS2", "Shadow of the Colossus"),
    ("PS2", "Final Fantasy X"),
    ("PS2", "God of War"),
    ("PS2", "God of War II"),
    ("PS2", "Kingdom Hearts"),
    ("PS2", "Grand Theft Auto - San Andreas"),
]


def enrich_databases(db_path: Path) -> None:
    if not db_path.exists():
        print(f"[-] Skipping {db_path} (does not exist)")
        return

    print(f"[+] Processing database lore metadata: {db_path}")
    wiki_cache = {}
    conn = sqlite3.connect(db_path)
    c = conn.cursor()

    lore_enriched_count = 0
    for platform, title_match in TOP_CLASSICS:
        c.execute(
            """
            SELECT id, title, description, developer, publisher, release_year
            FROM games
            WHERE platform = ? AND (title LIKE ? OR title = ?)
            ORDER BY length(title) ASC
            LIMIT 1
            """,
            (platform, f"%{title_match}%", title_match),
        )
        row = c.fetchone()
        if not row:
            continue

        gid, gtitle, gdesc, gdev, gpub, gyear = row
        has_boilerplate = not gdesc or "Verified 1G1R" in gdesc or len(gdesc) < 60
        new_desc = gdesc
        new_dev = gdev
        new_pub = gpub
        new_year = gyear

        if has_boilerplate:
            cache_key = f"{platform}:{title_match}"
            if cache_key not in wiki_cache:
                try:
                    wiki_cache[cache_key] = fetch_wikipedia_game_synopsis_sync(title_match, platform)
                except Exception:
                    wiki_cache[cache_key] = None
            wiki_data = wiki_cache.get(cache_key)
            if wiki_data and wiki_data.get("description"):
                new_desc = wiki_data["description"]
                new_dev = wiki_data.get("developer") or gdev
                new_pub = wiki_data.get("publisher") or gpub
                new_year = wiki_data.get("release_year") or gyear
                lore_enriched_count += 1

        c.execute(
            """
            UPDATE games
            SET description = ?,
                developer = ?,
                publisher = ?,
                release_year = ?,
                is_featured = 1
            WHERE id = ?
            """,
            (new_desc, new_dev, new_pub, new_year, gid),
        )

    conn.commit()
    conn.close()
    print(f"[✓] {db_path.name}: {lore_enriched_count} lore descriptions enriched.")


if __name__ == "__main__":
    default_db = SCRIPT_DIR / "data" / "vault.db"
    parser = argparse.ArgumentParser(description="Enrich top retro classics with Wikipedia lore metadata.")
    parser.add_argument("db_path", nargs="?", default=str(default_db), help="Path to SQLite vault.db")
    args = parser.parse_args()
    enrich_databases(Path(args.db_path))
