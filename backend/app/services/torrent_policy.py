from typing import Tuple

from ..database import get_db_connection

VALID_TORRENT_MODES = ("off", "rd_only", "p2p")


def normalize_torrent_mode(mode: str) -> str:
    m = str(mode or "").strip().lower()
    if m not in VALID_TORRENT_MODES:
        raise ValueError(f"Unsupported torrent mode '{m}'. Allowed: {', '.join(VALID_TORRENT_MODES)}")
    return m


def get_torrent_mode() -> str:
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'torrent_mode'")
        row = cur.fetchone()
        conn.close()
        if row and row["value"]:
            m = str(row["value"]).strip().lower()
            if m in VALID_TORRENT_MODES:
                return m
    except Exception:
        pass
    return "p2p"


def set_torrent_mode(mode: str) -> str:
    clean = normalize_torrent_mode(mode)
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES ('torrent_mode', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (clean,),
    )
    conn.commit()
    conn.close()
    return clean


def check_torrent_download_allowed(rd_active: bool) -> Tuple[bool, str]:
    mode = get_torrent_mode()
    if mode == "off":
        return False, "Torrent downloads are disabled (Torrent Mode is set to Off in Settings)."
    if mode == "rd_only" and not rd_active:
        return False, "Torrent Mode is set to Real-Debrid Only. Connect a Real-Debrid token or switch Torrent Mode to P2P in Settings."
    return True, ""
