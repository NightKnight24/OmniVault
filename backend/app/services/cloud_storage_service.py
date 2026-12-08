import asyncio
import base64
import configparser
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

import httpx

from ..database import get_db_connection

CLOUD_SETTINGS_KEY = "cloud_storage_config"


class CloudUploadFatalError(RuntimeError):
    """Non-retriable cloud destination error (e.g. quota exceeded) that should stop failover."""


class CloudStorageQuotaError(CloudUploadFatalError):
    """Raised when the destination cloud drive reports insufficient storage quota."""


_QUOTA_ERROR_MARKERS = (
    "storagequotaexceeded",
    "quotaexceeded",
    "insufficientstorage",
    "storage quota",
    "exceeded your drive storage",
    "quota has been exceeded",
)


def _parse_zip_tail_member_names(tail_bytes: bytes) -> List[str]:
    """Parses ZIP central directory filenames from the tail bytes of a remote ZIP stream."""
    if not tail_bytes or len(tail_bytes) < 22:
        return []
    eocd_sig = b"PK\x05\x06"
    cd_sig = b"PK\x01\x02"
    pos = tail_bytes.rfind(eocd_sig)
    names: List[str] = []

    if pos != -1 and pos + 22 <= len(tail_bytes):
        cd_offset = len(tail_bytes)
        cd_size, _ = struct.unpack_from("<II", tail_bytes, pos + 12)
        # If total archive fits in buffer or tail holds central directory, parse sequentially from CD start
        start = max(0, len(tail_bytes) - 22 - cd_size)
        if tail_bytes[start : start + 4] == cd_sig:
            cd_offset = start
        else:
            first_cd = tail_bytes.find(cd_sig)
            if first_cd != -1:
                cd_offset = first_cd
        idx = cd_offset
        while idx + 46 <= pos and len(names) < 200:
            if tail_bytes[idx : idx + 4] != cd_sig:
                nxt = tail_bytes.find(cd_sig, idx + 1, pos)
                if nxt == -1:
                    break
                idx = nxt
                continue
            fields = struct.unpack_from("<4sHHHHHHIIIHHHHHII", tail_bytes, idx)
            flags = fields[3]
            fn_len, extra_len, cmt_len = fields[10], fields[11], fields[12]
            name_start = idx + 46
            name_end = name_start + fn_len
            if name_end > len(tail_bytes):
                break
            raw_fn = tail_bytes[name_start:name_end]
            enc = "utf-8" if (flags & 0x800) else "cp437"
            name = raw_fn.decode(enc, errors="replace")
            if name and not name.endswith("/"):
                names.append(name)
            idx = name_end + extra_len + cmt_len
        if names:
            return names

    # Fallback scan for any central directory file records present in tail_bytes
    idx = 0
    while len(names) < 200:
        hit = tail_bytes.find(cd_sig, idx)
        if hit == -1 or hit + 46 > len(tail_bytes):
            break
        fields = struct.unpack_from("<4sHHHHHHIIIHHHHHII", tail_bytes, hit)
        flags = fields[3]
        fn_len, extra_len, cmt_len = fields[10], fields[11], fields[12]
        name_start = hit + 46
        name_end = name_start + fn_len
        if fn_len <= 0 or name_end > len(tail_bytes):
            idx = hit + 4
            continue
        raw_fn = tail_bytes[name_start:name_end]
        enc = "utf-8" if (flags & 0x800) else "cp437"
        name = raw_fn.decode(enc, errors="replace")
        if name and not name.endswith("/"):
            names.append(name)
        idx = name_end + extra_len + cmt_len
    return names


def _read_rar5_vint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf) and shift < 63:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated RAR5 vint")


def _parse_rar_head_member_names(head_bytes: bytes) -> List[str]:
    """Parses unencrypted RAR4 or RAR5 member filenames from the leading bytes of a RAR stream."""
    if not head_bytes or len(head_bytes) < 20:
        return []
    names: List[str] = []

    if head_bytes.startswith(b"Rar!\x1a\x07\x01\x00"):
        pos = 8
        while pos + 8 <= len(head_bytes) and len(names) < 100:
            try:
                pos += 4  # head_crc32
                head_size, pos = _read_rar5_vint(head_bytes, pos)
                blk_end = pos + head_size
                if head_size <= 0 or blk_end > len(head_bytes):
                    break
                head_type, cur = _read_rar5_vint(head_bytes, pos)
                head_flags, cur = _read_rar5_vint(head_bytes, cur)
                if head_flags & 0x0001:
                    _, cur = _read_rar5_vint(head_bytes, cur)  # extra_size
                data_size = 0
                if head_flags & 0x0002:
                    data_size, cur = _read_rar5_vint(head_bytes, cur)
                if head_type == 4:  # encrypted archive header
                    break
                if head_type == 2:  # file header
                    f_flags, cur = _read_rar5_vint(head_bytes, cur)
                    _, cur = _read_rar5_vint(head_bytes, cur)  # unpacked_size
                    _, cur = _read_rar5_vint(head_bytes, cur)  # attributes
                    if f_flags & 0x0002:
                        cur += 4  # mtime
                    if f_flags & 0x0004:
                        cur += 4  # data_crc32
                    _, cur = _read_rar5_vint(head_bytes, cur)  # compression_info
                    _, cur = _read_rar5_vint(head_bytes, cur)  # host_os
                    name_len, cur = _read_rar5_vint(head_bytes, cur)
                    if 0 < name_len <= 1024 and cur + name_len <= blk_end and not (f_flags & 0x0001):
                        fname = head_bytes[cur : cur + name_len].decode("utf-8", errors="replace").strip("\x00")
                        if fname:
                            names.append(fname)
                pos = blk_end + data_size
            except Exception:
                break
        return names

    if head_bytes.startswith(b"Rar!\x1a\x07\x00"):
        pos = 7
        while pos + 7 <= len(head_bytes) and len(names) < 100:
            _, h_type, h_flags, h_size = struct.unpack_from("<HBHH", head_bytes, pos)
            if h_size < 7:
                break
            if h_type == 0x74 and pos + 32 <= len(head_bytes):
                pack_size = struct.unpack_from("<I", head_bytes, pos + 7)[0]
                name_size = struct.unpack_from("<H", head_bytes, pos + 26)[0]
                fn_off = pos + (40 if (h_flags & 0x0100) else 32)
                if h_flags & 0x0100 and pos + 36 <= len(head_bytes):
                    high_pack = struct.unpack_from("<I", head_bytes, pos + 32)[0]
                    pack_size |= (high_pack << 32)
                if 0 < name_size <= 1024 and fn_off + name_size <= len(head_bytes):
                    raw_fn = head_bytes[fn_off : fn_off + name_size]
                    if b"\x00" in raw_fn and (h_flags & 0x0200):
                        raw_fn = raw_fn.split(b"\x00", 1)[0]
                    fname = raw_fn.decode("utf-8", errors="replace").strip("\x00")
                    if fname and not (h_flags & 0x20):
                        names.append(fname)
                add_len = pack_size if (h_flags & 0x8000) else 0
                pos += h_size + add_len
            else:
                pos += h_size
        return names

    return names


async def _peek_remote_archive_members(
    dl_client: httpx.AsyncClient,
    source_url: str,
    request_headers: Dict[str, str],
    filename: str,
    total_bytes: int,
) -> List[str]:
    """
    Uses a tiny HTTP byte-range read to inspect remote .zip central directory (tail <=64 KB)
    or .rar header (first 8 KB) before committing multi-GB cloud streaming transfers.
    """
    fn_low = (filename or "").lower()
    if total_bytes <= 64 or not fn_low.endswith((".zip", ".rar")):
        return []
    try:
        hdrs = dict(request_headers or {})
        if fn_low.endswith(".zip"):
            start = max(0, total_bytes - 65558)
            hdrs["Range"] = f"bytes={start}-{total_bytes - 1}"
            r = await dl_client.get(source_url, headers=hdrs, timeout=8.0)
            if r.status_code in (200, 206):
                return _parse_zip_tail_member_names(r.content)
        elif fn_low.endswith(".rar"):
            end = min(total_bytes - 1, 8191)
            hdrs["Range"] = f"bytes=0-{end}"
            r = await dl_client.get(source_url, headers=hdrs, timeout=8.0)
            if r.status_code in (200, 206):
                return _parse_rar_head_member_names(r.content)
    except Exception:
        pass
    return []


def _is_quota_error_text(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _QUOTA_ERROR_MARKERS)


_KNOWN_CLOUD_FILE_EXTS = {
    ".nsp", ".xci", ".nsz", ".xcz", ".nup", ".zip", ".7z", ".rar", ".iso", ".chd", ".rvz",
    ".pkg", ".cia", ".3ds", ".vpk", ".nds", ".dsi", ".gba", ".gbc", ".gb",
    ".sfc", ".smc", ".nes", ".z64", ".n64", ".v64", ".cso", ".pbp", ".wux", ".wud",
    ".rpx", ".xbe", ".xex", ".dmg", ".exe", ".msi", ".toast", ".bin", ".cue",
    ".img", ".gcm", ".md", ".gen", ".sms", ".gg", ".pce", ".a26", ".a78", ".rom",
}


def _sanitize_cloud_filename(name: str) -> str:
    clean = os.path.basename((name or "").strip())
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", clean).strip(" .")
    return clean


def _has_unbalanced_brackets(name: str) -> bool:
    return name.count("[") > name.count("]") or name.count("(") > name.count(")")


def resolve_safe_cloud_filename(
    fallback_filename: str,
    content_disposition: str = "",
    source_url: str = "",
    platform: str = "",
) -> str:
    """
    Resolves a safe destination filename without letting truncated 50-char upstream
    Content-Disposition headers strip .nsp/.zip extensions.
    """
    fb_name = _sanitize_cloud_filename(fallback_filename or "")
    fb_ext = Path(fb_name).suffix.lower() if fb_name else ""

    url_name = ""
    if source_url:
        try:
            url_name = _sanitize_cloud_filename(urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(source_url).path)))
        except Exception:
            url_name = ""
    url_ext = Path(url_name).suffix.lower() if url_name else ""

    cd = content_disposition or ""
    cd_raw = ""
    if cd:
        m_star = re.search(r"filename\*\s*=\s*(?:UTF-8'')?\"?([^\";\r\n]+)\"?", cd, re.I)
        if m_star:
            cd_raw = m_star.group(1)
        else:
            m_quoted = re.search(r'filename\s*=\s*"([^"\r\n]+)"', cd, re.I)
            m_plain = re.search(r"filename\s*=\s*([^;\r\n]+)", cd, re.I)
            if m_quoted:
                cd_raw = m_quoted.group(1)
            elif m_plain:
                cd_raw = m_plain.group(1)
    try:
        cd_name = _sanitize_cloud_filename(urllib.parse.unquote(cd_raw))
    except Exception:
        cd_name = _sanitize_cloud_filename(cd_raw)

    if cd_name:
        cd_ext = Path(cd_name).suffix.lower()
        truncated = (
            (cd_ext not in _KNOWN_CLOUD_FILE_EXTS)
            or (_has_unbalanced_brackets(cd_name) and fb_ext in _KNOWN_CLOUD_FILE_EXTS and len(fb_name) > len(cd_name))
        )
        if not truncated:
            return cd_name

        # Prefer complete non-generic fallback or URL filename when Content-Disposition was cut off
        if fb_name and fb_name.lower() != "rom_archive.zip" and fb_ext in _KNOWN_CLOUD_FILE_EXTS:
            return fb_name
        if url_name and url_ext in _KNOWN_CLOUD_FILE_EXTS:
            return url_name

        # Preserve truncated prefix after stripping partial broken extension and attach known extension
        plat_up = (platform or "").strip().upper()
        default_ext = ".nsp" if plat_up in ("SWITCH", "SWITCH2") else ".zip"
        has_real_fb_ext = fb_name.lower() != "rom_archive.zip" and fb_ext in _KNOWN_CLOUD_FILE_EXTS
        chosen_ext = (
            fb_ext if has_real_fb_ext
            else (url_ext if url_ext in _KNOWN_CLOUD_FILE_EXTS else default_ext)
        )
        base_stem = cd_name[:-len(cd_ext)] if (cd_ext and len(cd_ext) <= 5) else cd_name
        base_stem = base_stem.rstrip(" ._-[(") or "rom_archive"
        return f"{base_stem}{chosen_ext}"

    if fb_name:
        return fb_name
    if url_name:
        return url_name
    plat_up = (platform or "").strip().upper()
    return "rom_archive.nsp" if plat_up in ("SWITCH", "SWITCH2") else "rom_archive.zip"

CLOUD_PROVIDER_META: Dict[str, Dict[str, Any]] = {
    "icloud": {
        "id": "icloud",
        "name": "iCloud Drive",
        "short_name": "iCloud",
        "supports_api": False,
        "supports_oauth": False,
        "supports_webdav": False,
        "badge_color": "sky",
    },
    "gdrive": {
        "id": "gdrive",
        "name": "Google Drive",
        "short_name": "GDrive",
        "supports_api": True,
        "supports_oauth": True,
        "supports_webdav": False,
        "badge_color": "emerald",
    },
    "onedrive": {
        "id": "onedrive",
        "name": "OneDrive",
        "short_name": "OneDrive",
        "supports_api": True,
        "supports_oauth": True,
        "supports_webdav": False,
        "badge_color": "blue",
    },
    "webdav": {
        "id": "webdav",
        "name": "WebDAV Cloud / NAS",
        "short_name": "WebDAV",
        "supports_api": True,
        "supports_oauth": False,
        "supports_webdav": True,
        "badge_color": "violet",
    },
}

VALID_TARGET_IDS = ("local", "icloud", "gdrive", "onedrive", "webdav")
CLOUD_TARGET_IDS = ("icloud", "gdrive", "onedrive", "webdav")

# Ephemeral PKCE state store (in-memory only, never persisted to git)
_PENDING_OAUTH_STATES: Dict[str, Dict[str, Any]] = {}
_ICLOUD_QUOTA_CACHE: Dict[str, Any] = {"ts": 0.0, "ttl": 0.0, "free_gb": None, "refreshing": False}
_RCLONE_REMOTES_CACHE: Dict[str, Any] = {"ts": 0.0, "ttl": 5.0, "data": None}
_RCLONE_AUTH_LOCK = threading.Lock()
_RCLONE_AUTH_STATE: Dict[str, Dict[str, Any]] = {}
_RCLONE_AUTH_PROCS: Dict[str, subprocess.Popen] = {}

RCLONE_BACKEND_BY_PROVIDER: Dict[str, str] = {
    "gdrive": "drive",
    "onedrive": "onedrive",
}


def _clean_subprocess_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DYLD_", "PYTHON"))}
    extra_bins = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")]
    cur_path = env.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin"
    parts = [p for p in cur_path.split(os.pathsep) if p]
    for b in reversed(extra_bins):
        if b not in parts:
            parts.insert(0, b)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _find_rclone_binary() -> Optional[str]:
    for candidate in (
        shutil.which("rclone"),
        "/opt/homebrew/bin/rclone",
        "/usr/local/bin/rclone",
        str(Path.home() / ".local" / "bin" / "rclone"),
    ):
        if candidate and Path(candidate).exists() and os.access(str(candidate), os.X_OK):
            return str(candidate)
    return None


def _invalidate_rclone_cache() -> None:
    _RCLONE_REMOTES_CACHE["ts"] = 0.0
    _RCLONE_REMOTES_CACHE["data"] = None


def detect_rclone_remotes(force: bool = False) -> Dict[str, List[str]]:
    """Detects configured rclone Google Drive (`drive`) and OneDrive (`onedrive`) remotes."""
    now = time.monotonic()
    cached = _RCLONE_REMOTES_CACHE.get("data")
    if not force and cached is not None and (now - _RCLONE_REMOTES_CACHE.get("ts", 0.0)) < _RCLONE_REMOTES_CACHE.get("ttl", 5.0):
        return cached

    result: Dict[str, List[str]] = {"drive": [], "onedrive": []}
    rclone_bin = _find_rclone_binary()
    if rclone_bin:
        try:
            res = subprocess.run(
                [rclone_bin, "listremotes", "--long"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                env=_clean_subprocess_env(),
            )
            if res.returncode == 0 and res.stdout:
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if ":" not in line:
                        continue
                    remote_part, rest = line.split(":", 1)
                    remote_name = remote_part.strip()
                    rtype = (rest.strip().split() or [""])[0].lower()
                    if rtype in result and remote_name:
                        result[rtype].append(remote_name)
        except Exception:
            pass

    _RCLONE_REMOTES_CACHE["ts"] = now
    _RCLONE_REMOTES_CACHE["data"] = result
    return result


def _get_active_rclone_remote(pid: str, pcfg: Dict[str, Any], remotes_map: Dict[str, List[str]]) -> str:
    rtype = RCLONE_BACKEND_BY_PROVIDER.get(pid)
    if not rtype:
        return ""
    available = remotes_map.get(rtype) or []
    configured = str(pcfg.get("rclone_remote") or "").strip().rstrip(":")
    if configured and configured in available:
        return configured
    default_remote = f"omnivault-{pid}"
    if default_remote in available:
        return default_remote
    return ""


def sanitize_console_folder_name(platform: str) -> str:
    """Returns a clean, dedicated console folder name (e.g. SNES, PS5, Switch2, GameCube)."""
    raw = (platform or "Retro").strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" ._")
    return cleaned or "Retro"


def _default_cloud_config() -> Dict[str, Any]:
    return {
        "default_target": "local",
        "providers": {
            "icloud": {
                "custom_path": "",
                "prefer_api": False,
                "delete_local_after_upload": False,
                "evict_local_after_sync": False,
            },
            "gdrive": {
                "custom_path": "",
                "prefer_api": False,
                "delete_local_after_upload": True,
                "evict_local_after_sync": False,
                "rclone_remote": "",
                "access_token": "",
                "refresh_token": "",
                "client_id": "",
                "client_secret": "",
                "connected_account": "",
            },
            "onedrive": {
                "custom_path": "",
                "prefer_api": False,
                "delete_local_after_upload": True,
                "evict_local_after_sync": False,
                "rclone_remote": "",
                "access_token": "",
                "refresh_token": "",
                "client_id": "",
                "client_secret": "",
                "connected_account": "",
            },
            "webdav": {
                "webdav_url": "",
                "username": "",
                "password": "",
                "base_path": "",
                "prefer_api": True,
                "delete_local_after_upload": True,
            },
        },
    }


def _load_raw_cloud_config() -> Dict[str, Any]:
    cfg = _default_cloud_config()
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT value FROM settings WHERE key = ?", (CLOUD_SETTINGS_KEY,))
        row = c.fetchone()
        conn.close()
        if row and row["value"]:
            parsed = json.loads(row["value"])
            if isinstance(parsed, dict):
                default_t = str(parsed.get("default_target") or "local").strip().lower()
                if default_t in VALID_TARGET_IDS:
                    cfg["default_target"] = default_t
                saved_provs = parsed.get("providers") or {}
                if isinstance(saved_provs, dict):
                    for pid in CLOUD_TARGET_IDS:
                        if isinstance(saved_provs.get(pid), dict):
                            cfg["providers"][pid].update(saved_provs[pid])
    except Exception as exc:
        print(f"[Cloud Config Load Note]: {exc}")
    return cfg


def _save_raw_cloud_config(cfg: Dict[str, Any]) -> None:
    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        """
        INSERT INTO settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (CLOUD_SETTINGS_KEY, json.dumps(cfg)),
    )
    conn.commit()
    conn.close()


def _mask_secret(val: str) -> str:
    clean = (val or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "*" * len(clean)
    return f"{clean[:4]}...{clean[-4:]}"


def _derive_roms_subpath(root_path: Path) -> Path:
    name_low = root_path.name.lower()
    if name_low == "roms":
        return root_path
    if name_low == "omnivault":
        return root_path / "ROMs"
    return root_path / "OmniVault" / "ROMs"


def _safe_disk_free_gb(target: Path) -> float:
    probe = target
    while probe and not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        stat = shutil.disk_usage(str(probe if probe.exists() else Path.home()))
        return round(stat.free / (1024 ** 3), 1)
    except Exception:
        return 0.0


def _fetch_icloud_quota_sync() -> Optional[float]:
    free_gb: Optional[float] = None
    try:
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("DYLD_", "PYTHON"))}
        res = subprocess.run(
            ["/usr/bin/brctl", "quota"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            env=clean_env,
        )
        m = re.search(r"(\d+)\s+bytes\s+of\s+quota\s+remaining", res.stdout or "", re.I)
        if m:
            free_gb = round(int(m.group(1)) / (1024 ** 3), 2)
    except Exception:
        free_gb = None
    _ICLOUD_QUOTA_CACHE["ts"] = time.monotonic()
    _ICLOUD_QUOTA_CACHE["ttl"] = 60.0 if free_gb is not None else 10.0
    _ICLOUD_QUOTA_CACHE["free_gb"] = free_gb
    _ICLOUD_QUOTA_CACHE["refreshing"] = False
    return free_gb


def _get_icloud_real_quota_gb(force_refresh: bool = False) -> Optional[float]:
    """Queries actual remote iCloud remaining quota via macOS `/usr/bin/brctl quota` non-blockingly unless forced."""
    if sys.platform != "darwin" or not Path("/usr/bin/brctl").exists():
        return None
    if force_refresh:
        return _fetch_icloud_quota_sync()
    now = time.monotonic()
    if (now - _ICLOUD_QUOTA_CACHE["ts"]) < _ICLOUD_QUOTA_CACHE.get("ttl", 0.0):
        return _ICLOUD_QUOTA_CACHE["free_gb"]
    if not _ICLOUD_QUOTA_CACHE.get("refreshing"):
        _ICLOUD_QUOTA_CACHE["refreshing"] = True
        threading.Thread(target=_fetch_icloud_quota_sync, daemon=True).start()
    return _ICLOUD_QUOTA_CACHE["free_gb"]


def _pick_writable_subdir(base_dir: Path) -> Optional[Path]:
    try:
        if base_dir.exists() and os.access(str(base_dir), os.W_OK):
            return base_dir
        if not base_dir.exists():
            return None
        for child in sorted(base_dir.iterdir()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            if os.access(str(child), os.W_OK):
                return child
    except Exception:
        pass
    return None


def _resolve_oauth_client_id(pid: str, pcfg: Dict[str, Any]) -> str:
    saved = str(pcfg.get("client_id") or "").strip()
    if saved:
        return saved
    if pid == "gdrive":
        return (os.environ.get("OMNIVAULT_GDRIVE_CLIENT_ID") or "").strip()
    if pid == "onedrive":
        return (os.environ.get("OMNIVAULT_ONEDRIVE_CLIENT_ID") or "").strip()
    return ""


def _resolve_oauth_client_secret(pid: str, pcfg: Dict[str, Any]) -> str:
    saved = str(pcfg.get("client_secret") or "").strip()
    if saved:
        return saved
    if pid == "gdrive":
        return (os.environ.get("OMNIVAULT_GDRIVE_CLIENT_SECRET") or "").strip()
    if pid == "onedrive":
        return (os.environ.get("OMNIVAULT_ONEDRIVE_CLIENT_SECRET") or "").strip()
    return ""


def detect_native_cloud_mounts() -> Dict[str, Dict[str, Any]]:
    """
    Detects native local cloud-sync mount points for iCloud Drive, Google Drive, and OneDrive
    without storing any hardcoded user-specific identifiers.
    """
    detected: Dict[str, Dict[str, Any]] = {}
    home = Path.home()

    # 1. iCloud Drive
    icloud_candidates: List[Path] = []
    if sys.platform == "win32":
        icloud_candidates.append(home / "iCloudDrive")
    else:
        icloud_candidates.append(home / "Library" / "Mobile Documents" / "com~apple~CloudDocs")
    for p in icloud_candidates:
        if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
            roms_p = _derive_roms_subpath(p)
            detected["icloud"] = {
                "mount_path": str(p),
                "roms_path": str(roms_p),
                "account": "Apple ID (iCloud Sync)",
                "local_cache_free_gb": _safe_disk_free_gb(p),
                "free_gb": _get_icloud_real_quota_gb(),
            }
            break

    # 2. Google Drive
    gdrive_mount: Optional[Path] = None
    gdrive_account = ""
    if sys.platform == "win32":
        for p in (Path("G:/My Drive"), home / "Google Drive" / "My Drive", home / "Google Drive"):
            if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
                gdrive_mount = p
                break
    else:
        cloud_storage = home / "Library" / "CloudStorage"
        if cloud_storage.exists() and cloud_storage.is_dir():
            for entry in sorted(cloud_storage.iterdir()):
                if not entry.is_dir() or not entry.name.startswith("GoogleDrive-"):
                    continue
                acct = entry.name[len("GoogleDrive-"):].strip()
                my_drive = entry / "My Drive"
                writable = _pick_writable_subdir(my_drive) or _pick_writable_subdir(entry)
                if writable:
                    gdrive_mount = writable
                    gdrive_account = acct
                    break
        if gdrive_mount is None:
            for p in (Path("/Volumes/GoogleDrive/My Drive"), home / "Google Drive" / "My Drive", home / "Google Drive"):
                if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
                    gdrive_mount = p
                    break

    if gdrive_mount is not None:
        detected["gdrive"] = {
            "mount_path": str(gdrive_mount),
            "roms_path": str(_derive_roms_subpath(gdrive_mount)),
            "account": gdrive_account or "Google Drive Sync",
            "local_cache_free_gb": _safe_disk_free_gb(gdrive_mount),
            "free_gb": None,
        }

    # 3. Microsoft OneDrive
    onedrive_mount: Optional[Path] = None
    onedrive_account = ""
    if sys.platform == "win32":
        for env_key in ("OneDriveConsumer", "OneDriveCommercial", "OneDrive"):
            val = os.environ.get(env_key)
            if val:
                p = Path(val)
                if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
                    onedrive_mount = p
                    onedrive_account = p.name
                    break
        if onedrive_mount is None:
            p = home / "OneDrive"
            if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
                onedrive_mount = p
    else:
        cloud_storage = home / "Library" / "CloudStorage"
        if cloud_storage.exists() and cloud_storage.is_dir():
            for entry in sorted(cloud_storage.iterdir()):
                if not entry.is_dir() or not entry.name.startswith("OneDrive"):
                    continue
                writable = _pick_writable_subdir(entry)
                if writable:
                    onedrive_mount = writable
                    suffix = entry.name[len("OneDrive"):].lstrip("-_ ").strip()
                    onedrive_account = suffix or "Personal"
                    break
        if onedrive_mount is None:
            p = home / "OneDrive"
            if p.exists() and p.is_dir() and os.access(str(p), os.W_OK):
                onedrive_mount = p

    if onedrive_mount is not None:
        detected["onedrive"] = {
            "mount_path": str(onedrive_mount),
            "roms_path": str(_derive_roms_subpath(onedrive_mount)),
            "account": onedrive_account or "OneDrive Sync",
            "local_cache_free_gb": _safe_disk_free_gb(onedrive_mount),
            "free_gb": None,
        }

    return detected


def _desktop_app_installed(pid: str) -> bool:
    if sys.platform != "darwin":
        return False
    if pid == "icloud":
        return True
    if pid == "gdrive":
        return Path("/Applications/Google Drive.app").exists()
    if pid == "onedrive":
        return Path("/Applications/OneDrive.app").exists()
    return False


def _webdav_auth_and_base(pcfg: Dict[str, Any]) -> Tuple[str, Optional[httpx.BasicAuth]]:
    raw_url = str(pcfg.get("webdav_url") or "").strip().rstrip("/")
    base_sub = str(pcfg.get("base_path") or "").strip().strip("/")
    full_base = f"{raw_url}/{base_sub}" if (raw_url and base_sub) else raw_url
    user = str(pcfg.get("username") or "").strip()
    pwd = str(pcfg.get("password") or "").strip()
    auth = httpx.BasicAuth(user, pwd) if (user or pwd) else None
    return full_base, auth


def _build_target_entry(pid: str, cfg: Dict[str, Any], mounts: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    meta = CLOUD_PROVIDER_META[pid]
    pcfg = cfg.get("providers", {}).get(pid) or {}

    if pid == "webdav":
        wurl = str(pcfg.get("webdav_url") or "").strip()
        wuser = str(pcfg.get("username") or "").strip()
        wpwd = str(pcfg.get("password") or "").strip()
        wbase = str(pcfg.get("base_path") or "").strip().strip("/")
        parsed = urllib.parse.urlparse(wurl) if wurl else None
        is_valid = bool(parsed and parsed.scheme in ("http", "https") and parsed.netloc)
        host_label = parsed.netloc if parsed and parsed.netloc else ""
        account = f"{wuser}@{host_label}" if (wuser and host_label) else host_label
        base_seg = f"{wbase}/" if wbase else ""
        return {
            "id": "webdav",
            "name": meta["name"],
            "short_name": meta["short_name"],
            "available": is_valid,
            "mode": "api" if is_valid else "unconfigured",
            "zero_local_disk": is_valid,
            "console_subfolder_pattern": "OmniVault/ROMs/<Console>/",
            "mount_path": "",
            "roms_path": f"WebDAV:/{base_seg}OmniVault/ROMs/<Console>/" if is_valid else "",
            "custom_path": "",
            "webdav_url": wurl,
            "username": wuser,
            "base_path": wbase,
            "account": account,
            "free_gb": None,
            "local_cache_free_gb": None,
            "quota_label": "0 Local Disk Stream" if is_valid else "",
            "supports_api": True,
            "supports_oauth": False,
            "supports_webdav": True,
            "desktop_app_installed": False,
            "has_oauth_client_id": False,
            "client_id": "",
            "has_api_token": bool(is_valid and (wuser or wpwd)),
            "masked_token": _mask_secret(wpwd),
            "prefer_api": True,
            "delete_local_after_upload": True,
            "evict_local_after_sync": False,
            "auto_offload": False,
            "rclone_installed": bool(_find_rclone_binary()),
            "rclone_remote": "",
            "rclone_available_remotes": [],
            "stream_backend": "webdav" if is_valid else "unconfigured",
            "badge_color": meta["badge_color"],
        }

    native = mounts.get(pid)
    custom_path_str = str(pcfg.get("custom_path") or "").strip()
    custom_roms: Optional[Path] = None
    custom_valid = False
    if custom_path_str:
        cp = Path(custom_path_str).expanduser()
        if cp.exists() and cp.is_dir() and os.access(str(cp), os.W_OK):
            custom_valid = True
            custom_roms = _derive_roms_subpath(cp)
        elif cp.parent.exists() and os.access(str(cp.parent), os.W_OK):
            custom_valid = True
            custom_roms = _derive_roms_subpath(cp)

    token = str(pcfg.get("access_token") or "").strip()
    refresh = str(pcfg.get("refresh_token") or "").strip()
    eff_client_id = _resolve_oauth_client_id(pid, pcfg)
    eff_client_secret = _resolve_oauth_client_secret(pid, pcfg)
    has_api_token = bool(meta["supports_api"] and (token or (refresh and eff_client_id)))

    rclone_bin = _find_rclone_binary()
    rtype = RCLONE_BACKEND_BY_PROVIDER.get(pid)
    remotes_map = detect_rclone_remotes() if (meta["supports_api"] and rclone_bin and rtype) else {"drive": [], "onedrive": []}
    available_rclone_remotes = remotes_map.get(rtype, []) if rtype else []
    active_rclone = _get_active_rclone_remote(pid, pcfg, remotes_map)
    has_rclone = bool(rclone_bin and active_rclone)
    has_direct_stream = has_api_token or has_rclone

    prefer_api = bool(pcfg.get("prefer_api") and meta["supports_api"])
    connected_account = str(pcfg.get("connected_account") or "").strip()

    mount_path = ""
    roms_path = ""
    account = ""
    free_gb: Optional[float] = None
    local_cache_free_gb: Optional[float] = None
    quota_label = ""
    mode = "unconfigured"
    available = False
    zero_local_disk = False
    auto_offload = False
    stream_backend = "unconfigured"

    if has_direct_stream and (prefer_api or not (custom_valid or native)):
        mode = "api"
        available = True
        zero_local_disk = True
        auto_offload = False
        stream_backend = "rclone" if has_rclone else "oauth_api"
        quota_label = "0 Local Disk Stream (rclone)" if stream_backend == "rclone" else "0 Local Disk Stream"
        account = connected_account or (
            f"rclone ({active_rclone}:)" if stream_backend == "rclone" else "Signed In (Direct Cloud Stream)"
        )
        roms_path = f"{meta['name']}:/OmniVault/ROMs/<Console>/"
        if native:
            mount_path = native["mount_path"]
            local_cache_free_gb = native.get("local_cache_free_gb")
    elif custom_valid and custom_roms is not None:
        mount_path = custom_path_str
        roms_path = str(custom_roms)
        account = "Custom Sync Folder"
        local_cache_free_gb = _safe_disk_free_gb(custom_roms)
        if pid == "icloud":
            free_gb = _get_icloud_real_quota_gb()
            quota_label = f"{free_gb} GB iCloud Free" if free_gb is not None else "iCloud Sync Ready"
        else:
            quota_label = "Cloud Sync Ready"
        mode = "mount"
        available = True
        zero_local_disk = False
        auto_offload = bool(pcfg.get("evict_local_after_sync"))
        stream_backend = "mount"
    elif native:
        mount_path = native["mount_path"]
        roms_path = native["roms_path"]
        account = native["account"]
        free_gb = native.get("free_gb")
        local_cache_free_gb = native.get("local_cache_free_gb")
        if pid == "icloud":
            quota_label = f"{free_gb} GB iCloud Free" if free_gb is not None else "iCloud Sync Ready"
        else:
            quota_label = "Cloud Sync Ready"
        mode = "mount"
        available = True
        zero_local_disk = False
        auto_offload = bool(pcfg.get("evict_local_after_sync"))
        stream_backend = "mount"
    elif has_direct_stream:
        mode = "api"
        available = True
        zero_local_disk = True
        auto_offload = False
        stream_backend = "rclone" if has_rclone else "oauth_api"
        quota_label = "0 Local Disk Stream (rclone)" if stream_backend == "rclone" else "0 Local Disk Stream"
        account = connected_account or (
            f"rclone ({active_rclone}:)" if stream_backend == "rclone" else "Signed In (Direct Cloud Stream)"
        )
        roms_path = f"{meta['name']}:/OmniVault/ROMs/<Console>/"

    return {
        "id": pid,
        "name": meta["name"],
        "short_name": meta["short_name"],
        "available": available,
        "mode": mode,
        "zero_local_disk": zero_local_disk,
        "auto_offload": auto_offload,
        "console_subfolder_pattern": "OmniVault/ROMs/<Console>/",
        "mount_path": mount_path,
        "roms_path": roms_path,
        "custom_path": custom_path_str,
        "account": account,
        "free_gb": free_gb,
        "local_cache_free_gb": local_cache_free_gb,
        "quota_label": quota_label,
        "supports_api": bool(meta["supports_api"]),
        "supports_oauth": bool(meta["supports_oauth"]),
        "supports_webdav": False,
        "desktop_app_installed": _desktop_app_installed(pid),
        "rclone_installed": bool(rclone_bin),
        "rclone_remote": active_rclone,
        "rclone_available_remotes": available_rclone_remotes,
        "stream_backend": stream_backend,
        "has_oauth_client_id": bool(eff_client_id),
        "client_id": str(pcfg.get("client_id") or ""),
        "has_oauth_client_secret": bool(eff_client_secret),
        "masked_client_secret": _mask_secret(eff_client_secret),
        "has_api_token": has_api_token,
        "masked_token": _mask_secret(token or refresh),
        "prefer_api": prefer_api,
        "delete_local_after_upload": bool(pcfg.get("delete_local_after_upload", True if pid != "icloud" else False)),
        "evict_local_after_sync": bool(pcfg.get("evict_local_after_sync", False)),
        "badge_color": meta["badge_color"],
    }


def get_cloud_targets_status() -> Dict[str, Any]:
    cfg = _load_raw_cloud_config()
    mounts = detect_native_cloud_mounts()
    targets = [_build_target_entry(pid, cfg, mounts) for pid in CLOUD_TARGET_IDS]
    return {
        "default_target": cfg.get("default_target", "local"),
        "targets": targets,
    }


def save_cloud_targets_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = _load_raw_cloud_config()
    if "default_target" in payload and payload["default_target"] is not None:
        dt = str(payload["default_target"]).strip().lower()
        if dt not in VALID_TARGET_IDS:
            raise ValueError(f"Unsupported destination target '{dt}'")
        cfg["default_target"] = dt

    def _apply_provider_update(pid: str, upd: Dict[str, Any]) -> None:
        target_cfg = cfg["providers"].setdefault(pid, {})
        if pid == "webdav":
            if upd.get("clear_token"):
                target_cfg["webdav_url"] = ""
                target_cfg["username"] = ""
                target_cfg["password"] = ""
                target_cfg["base_path"] = ""
                if cfg.get("default_target") == "webdav":
                    cfg["default_target"] = "local"
                return
            if "webdav_url" in upd:
                target_cfg["webdav_url"] = str(upd.get("webdav_url") or "").strip().rstrip("/")
            if "username" in upd:
                target_cfg["username"] = str(upd.get("username") or "").strip()
            if "password" in upd and str(upd.get("password") or "").strip():
                target_cfg["password"] = str(upd.get("password") or "").strip()
            if "base_path" in upd:
                target_cfg["base_path"] = str(upd.get("base_path") or "").strip().strip("/")
            return

        if "custom_path" in upd:
            target_cfg["custom_path"] = str(upd.get("custom_path") or "").strip()
        if "prefer_api" in upd:
            target_cfg["prefer_api"] = bool(upd.get("prefer_api"))
        if "delete_local_after_upload" in upd:
            target_cfg["delete_local_after_upload"] = bool(upd.get("delete_local_after_upload"))
        if "evict_local_after_sync" in upd:
            target_cfg["evict_local_after_sync"] = bool(upd.get("evict_local_after_sync"))
        if "rclone_remote" in upd:
            new_remote = str(upd.get("rclone_remote") or "").strip().rstrip(":")
            target_cfg["rclone_remote"] = new_remote
            if new_remote and upd.get("prefer_api") is not False:
                target_cfg["prefer_api"] = True
        if "client_id" in upd:
            target_cfg["client_id"] = str(upd.get("client_id") or "").strip()
        if "client_secret" in upd and str(upd.get("client_secret") or "").strip():
            target_cfg["client_secret"] = str(upd.get("client_secret") or "").strip()
        if upd.get("clear_token"):
            target_cfg["access_token"] = ""
            target_cfg["refresh_token"] = ""
            target_cfg["connected_account"] = ""
            target_cfg["rclone_remote"] = ""
            target_cfg["prefer_api"] = False
            rclone_bin = _find_rclone_binary()
            managed_remote = f"omnivault-{pid}"
            if rclone_bin and pid in RCLONE_BACKEND_BY_PROVIDER:
                remotes_map = detect_rclone_remotes(force=True)
                if managed_remote in (remotes_map.get(RCLONE_BACKEND_BY_PROVIDER[pid]) or []):
                    try:
                        subprocess.run(
                            [rclone_bin, "config", "delete", managed_remote],
                            capture_output=True,
                            text=True,
                            timeout=6,
                            check=False,
                            env=_clean_subprocess_env(),
                        )
                    except Exception:
                        pass
            _invalidate_rclone_cache()
        else:
            for key in ("access_token", "refresh_token"):
                if key in upd and str(upd.get(key) or "").strip():
                    target_cfg[key] = str(upd[key]).strip()

    provs_payload = payload.get("providers")
    if isinstance(provs_payload, dict):
        for pid in CLOUD_TARGET_IDS:
            upd = provs_payload.get(pid)
            if isinstance(upd, dict):
                _apply_provider_update(pid, upd)

    single_pid = str(payload.get("provider_id") or "").strip().lower()
    if single_pid in CLOUD_TARGET_IDS:
        _apply_provider_update(single_pid, payload)

    _save_raw_cloud_config(cfg)
    return get_cloud_targets_status()


def resolve_download_destination(platform: str, requested_target: Optional[str] = None) -> Dict[str, Any]:
    """
    Resolves the console-organized destination and cloud streaming strategy for a queued download.
    Every download is organized under its own dedicated <Console> folder (e.g. OmniVault/ROMs/SNES/).
    When mode == 'api' (Google Drive OAuth, OneDrive OAuth, or WebDAV Cloud/NAS), HTTP & Real-Debrid
    downloads stream straight through RAM to the cloud with ZERO bytes written to the local drive.
    """
    from .storage_service import get_roms_dir

    cfg = _load_raw_cloud_config()
    eff_target = (requested_target or cfg.get("default_target") or "local").strip().lower()
    if eff_target not in VALID_TARGET_IDS:
        eff_target = "local"

    clean_plat = sanitize_console_folder_name(platform)

    if eff_target == "local":
        dest_dir = get_roms_dir() / clean_plat
        dest_dir.mkdir(parents=True, exist_ok=True)
        return {
            "target_id": "local",
            "target_label": "Local Drive",
            "mode": "local",
            "stream_direct": False,
            "dest_dir": dest_dir,
            "console_folder": clean_plat,
            "delete_local_after_upload": False,
            "evict_local_after_sync": False,
        }

    mounts = detect_native_cloud_mounts()
    entry = _build_target_entry(eff_target, cfg, mounts)
    if not entry["available"]:
        raise ValueError(
            f"{entry['name']} is not connected yet. "
            f"Sign in or connect {entry['name']} in Settings -> Storage & Downloads."
        )

    if (
        entry["mode"] == "mount"
        and entry["roms_path"]
        and not str(entry["roms_path"]).startswith(("Google Drive:", "OneDrive:", "WebDAV:"))
    ):
        dest_dir = Path(entry["roms_path"]) / clean_plat
        dest_dir.mkdir(parents=True, exist_ok=True)
        return {
            "target_id": eff_target,
            "target_label": entry["name"],
            "mode": "mount",
            "stream_direct": False,
            "dest_dir": dest_dir,
            "console_folder": clean_plat,
            "delete_local_after_upload": False,
            "evict_local_after_sync": bool(entry.get("evict_local_after_sync")),
        }

    lazy_staging_dir = Path(tempfile.gettempdir()) / "omnivault_cloud_tmp" / clean_plat
    return {
        "target_id": eff_target,
        "target_label": entry["name"],
        "mode": "api",
        "stream_direct": True,
        "dest_dir": lazy_staging_dir,
        "console_folder": clean_plat,
        "delete_local_after_upload": True,
        "evict_local_after_sync": False,
    }


def open_cloud_system_signin(provider_id: str) -> Dict[str, Any]:
    """
    Opens the native system or official desktop app sign-in window so users can sign in & allow
    iCloud Drive, Google Drive, or OneDrive without manual token setup.
    """
    pid = (provider_id or "").strip().lower()
    if pid not in ("icloud", "gdrive", "onedrive"):
        raise ValueError(f"System app sign-in is not applicable to '{provider_id}'")

    if pid == "icloud":
        if sys.platform == "darwin":
            subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preferences.AppleIDPrefPane"])
            return {
                "status": "opened",
                "provider_id": "icloud",
                "message": "Opened macOS Apple Account / iCloud Settings. Sign in and enable iCloud Drive — OmniVault will detect it automatically.",
            }
        webbrowser.open("https://support.apple.com/en-us/103232")
        return {"status": "opened", "provider_id": "icloud", "message": "Opened iCloud Drive setup page."}

    if pid == "gdrive":
        app_bundle = Path("/Applications/Google Drive.app")
        if sys.platform == "darwin" and app_bundle.exists():
            subprocess.Popen(["open", "-a", str(app_bundle)])
            return {
                "status": "opened",
                "provider_id": "gdrive",
                "message": "Launched Google Drive for macOS. Sign in with your Google account (choose 'Stream files' for zero local disk usage).",
            }
        url = "https://www.google.com/drive/download/"
        if sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            webbrowser.open(url)
        return {
            "status": "opened",
            "provider_id": "gdrive",
            "message": "Opened Google Drive official installer, or enter an OAuth Client ID below to sign in directly in your browser.",
        }

    app_bundle = Path("/Applications/OneDrive.app")
    if sys.platform == "darwin" and app_bundle.exists():
        subprocess.Popen(["open", "-a", str(app_bundle)])
        return {
            "status": "opened",
            "provider_id": "onedrive",
            "message": "Launched Microsoft OneDrive. Sign in with your Microsoft account (Files On-Demand keeps files in the cloud).",
        }
    url = "https://www.microsoft.com/microsoft-365/onedrive/download"
    if sys.platform == "darwin":
        subprocess.Popen(["open", url])
    else:
        webbrowser.open(url)
    return {
        "status": "opened",
        "provider_id": "onedrive",
        "message": "Opened Microsoft OneDrive official download page, or enter an OAuth Client ID below to sign in directly in your browser.",
    }


def start_cloud_oauth_flow(
    provider_id: str,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    redirect_base: str = "http://127.0.0.1:19842",
) -> Dict[str, Any]:
    """
    Initiates an OAuth 2.0 Loopback + PKCE (S256) 'Sign in & Allow' flow in the user's browser
    for Google Drive or Microsoft OneDrive. Zero secrets are hardcoded in the repository.
    """
    pid = (provider_id or "").strip().lower()
    if pid not in ("gdrive", "onedrive"):
        raise ValueError("Browser OAuth sign-in is supported for Google Drive and OneDrive.")

    cfg = _load_raw_cloud_config()
    pcfg = cfg["providers"].setdefault(pid, {})
    if client_id and client_id.strip():
        pcfg["client_id"] = client_id.strip()
    if client_secret and client_secret.strip():
        pcfg["client_secret"] = client_secret.strip()
    _save_raw_cloud_config(cfg)

    eff_client_id = _resolve_oauth_client_id(pid, pcfg)
    eff_client_secret = _resolve_oauth_client_secret(pid, pcfg)
    if pid == "gdrive" and (not eff_client_id or not eff_client_secret):
        raise ValueError(
            "Enter your free Google Cloud Desktop OAuth Client ID and Client Secret below to use Browser Sign-In "
            "(0-Disk Stream), or use your connected Google Drive Desktop App with zero keys."
        )
    if not eff_client_id:
        raise ValueError(
            f"Enter your free {CLOUD_PROVIDER_META[pid]['name']} OAuth Client ID below "
            f"(no secret needed with PKCE) to use Browser Sign-In, or click "
            f"'Connect {CLOUD_PROVIDER_META[pid]['short_name']} App' for instant 0-key sign-in."
        )

    now = time.time()
    for st_k in list(_PENDING_OAUTH_STATES.keys()):
        if now - _PENDING_OAUTH_STATES[st_k].get("created_at", 0) > 900:
            _PENDING_OAUTH_STATES.pop(st_k, None)

    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    redirect_uri = f"{redirect_base.rstrip('/')}/api/storage/cloud-oauth/callback"

    _PENDING_OAUTH_STATES[state] = {
        "provider_id": pid,
        "code_verifier": code_verifier,
        "client_id": eff_client_id,
        "client_secret": eff_client_secret,
        "redirect_uri": redirect_uri,
        "created_at": now,
    }

    if pid == "gdrive":
        params = {
            "client_id": eff_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "https://www.googleapis.com/auth/drive.file email profile",
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
    else:
        params = {
            "client_id": eff_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "response_mode": "query",
            "scope": "Files.ReadWrite offline_access User.Read",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        auth_url = f"https://login.microsoftonline.com/common/oauth2/v2.0/authorize?{urllib.parse.urlencode(params)}"

    if sys.platform == "darwin":
        subprocess.Popen(["open", auth_url])
    else:
        webbrowser.open(auth_url)

    return {
        "status": "opened",
        "provider_id": pid,
        "auth_url": auth_url,
        "redirect_uri": redirect_uri,
        "message": f"Opened {CLOUD_PROVIDER_META[pid]['name']} sign-in in your browser. Click 'Allow' to finish connecting.",
    }


def _render_oauth_html(success: bool, title: str, subtitle: str) -> str:
    accent = "#10b981" if success else "#f43f5e"
    safe_title = html.escape(title)
    safe_sub = html.escape(subtitle)
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>OmniVault Cloud Sign-In</title>
  <style>
    body {{
      margin: 0; height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #080c14; color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, sans-serif;
    }}
    .card {{
      max-width: 460px; padding: 32px; border-radius: 24px; background: #0f172a;
      border: 1px solid rgba(255,255,255,0.12); text-align: center; box-shadow: 0 25px 60px rgba(0,0,0,0.6);
    }}
    .badge {{
      display: inline-block; padding: 6px 14px; border-radius: 999px; font-size: 12px; font-weight: 800;
      background: {accent}22; color: {accent}; border: 1px solid {accent}66; margin-bottom: 16px;
    }}
    h1 {{ font-size: 20px; margin: 0 0 10px 0; }}
    p {{ font-size: 13px; color: #94a3b8; line-height: 1.6; margin: 0; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{'CONNECTED' if success else 'SIGN-IN ERROR'}</div>
    <h1>{safe_title}</h1>
    <p>{safe_sub}</p>
  </div>
  <script>
    if ({'true' if success else 'false'}) {{
      setTimeout(function() {{ try {{ window.close(); }} catch (e) {{}} }}, 2500);
    }}
  </script>
</body>
</html>"""


async def complete_cloud_oauth_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    error_description: Optional[str] = None,
) -> str:
    """Completes the OAuth 2.0 PKCE code exchange and saves tokens locally."""
    if error:
        return _render_oauth_html(False, "Cloud Sign-In Cancelled", error_description or error)

    pending = _PENDING_OAUTH_STATES.pop(state or "", None)
    if not pending or not code:
        return _render_oauth_html(
            False,
            "Invalid or Expired Sign-In Session",
            "Please return to OmniVault Settings and click Sign In again.",
        )

    pid = pending["provider_id"]
    token_url = (
        "https://oauth2.googleapis.com/token"
        if pid == "gdrive"
        else "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    )
    form_data = {
        "client_id": pending["client_id"],
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": pending["redirect_uri"],
        "code_verifier": pending["code_verifier"],
    }
    if pending.get("client_secret"):
        form_data["client_secret"] = pending["client_secret"]

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(token_url, data=form_data)
            if resp.status_code != 200:
                detail = resp.text[:220]
                return _render_oauth_html(False, "Token Exchange Failed", f"Provider returned HTTP {resp.status_code}: {detail}")

            tok_json = resp.json()
            access_token = str(tok_json.get("access_token") or "").strip()
            refresh_token = str(tok_json.get("refresh_token") or "").strip()
            if not access_token:
                return _render_oauth_html(False, "No Access Token Returned", "Provider response did not include an access_token.")

            account_label = ""
            if pid == "gdrive":
                about = await client.get(
                    "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress,displayName)",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if about.status_code == 200:
                    u = about.json().get("user") or {}
                    account_label = u.get("emailAddress") or u.get("displayName") or ""
            else:
                drv = await client.get(
                    "https://graph.microsoft.com/v1.0/me/drive",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if drv.status_code == 200:
                    u = (drv.json().get("owner") or {}).get("user") or {}
                    account_label = u.get("email") or u.get("displayName") or ""

        cfg = _load_raw_cloud_config()
        pcfg = cfg["providers"].setdefault(pid, {})
        pcfg["access_token"] = access_token
        if refresh_token:
            pcfg["refresh_token"] = refresh_token
        pcfg["client_id"] = pending["client_id"]
        if pending.get("client_secret"):
            pcfg["client_secret"] = pending["client_secret"]
        if account_label:
            pcfg["connected_account"] = account_label
        pcfg["prefer_api"] = True
        pcfg["delete_local_after_upload"] = True
        _save_raw_cloud_config(cfg)

        pname = CLOUD_PROVIDER_META[pid]["name"]
        acct_note = f" ({account_label})" if account_label else ""
        return _render_oauth_html(
            True,
            f"{pname} Connected{acct_note}!",
            f"Direct zero-local-disk cloud streaming is active under {pname}/OmniVault/ROMs/<Console>/. You can return to OmniVault now.",
        )
    except Exception as exc:
        return _render_oauth_html(False, "Cloud Sign-In Error", str(exc))


def _extract_rclone_authorize_token(stdout_text: str) -> Optional[str]:
    """Extracts the JSON token payload from `rclone authorize` stdout without logging secrets."""
    if not stdout_text:
        return None
    marker_match = re.search(r"--->\s*(\{.*?\})\s*<---End paste", stdout_text, re.S)
    candidates = [marker_match.group(1)] if marker_match else []
    if not candidates:
        for m in re.finditer(r"\{[^{}]*\"access_token\"[^{}]*\}", stdout_text, re.S):
            candidates.append(m.group(0))
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict) and parsed.get("access_token"):
                return json.dumps(parsed, separators=(",", ":"))
        except Exception:
            continue
    return None


def _resolve_rclone_conf_path(rclone_bin: str, env: Dict[str, str]) -> Path:
    """Resolves active rclone config file path without touching CLI token secrets."""
    try:
        res = subprocess.run(
            [rclone_bin, "config", "file"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=env,
        )
        if res.returncode == 0 and res.stdout:
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            for ln in reversed(lines):
                if not ln.startswith("Configuration file") and (ln.endswith(".conf") or os.sep in ln):
                    return Path(ln).expanduser()
    except Exception:
        pass
    return Path.home() / ".config" / "rclone" / "rclone.conf"


def _save_rclone_remote_config(
    rclone_bin: str,
    pid: str,
    remote_name: str,
    token_json: str,
    drive_id: str = "",
    drive_type: str = "",
) -> None:
    """Writes an authenticated rclone remote directly to mode-0600 rclone.conf without exposing tokens in argv."""
    env = _clean_subprocess_env()
    rtype = RCLONE_BACKEND_BY_PROVIDER[pid]
    conf_path = _resolve_rclone_conf_path(rclone_bin, env)
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(conf_path.parent, 0o700)
    except OSError:
        pass

    cfg = configparser.RawConfigParser(interpolation=None)
    cfg.optionxform = str
    if conf_path.exists():
        cfg.read(conf_path, encoding="utf-8")

    if not cfg.has_section(remote_name):
        cfg.add_section(remote_name)

    cfg.set(remote_name, "type", rtype)
    cfg.set(remote_name, "token", token_json)
    if rtype == "drive":
        cfg.set(remote_name, "scope", "drive")
    else:
        cfg.set(remote_name, "drive_type", drive_type or "personal")
        if drive_id:
            cfg.set(remote_name, "drive_id", drive_id)

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".rclone_", suffix=".tmp", dir=str(conf_path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            cfg.write(fh)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, conf_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    remotes_map = detect_rclone_remotes(force=True)
    if remote_name not in (remotes_map.get(rtype) or []):
        raise RuntimeError(f"rclone remote '{remote_name}' was not saved cleanly")


def start_cloud_rclone_signin(provider_id: str) -> Dict[str, Any]:
    """
    Starts 1-click browser sign-in via `rclone authorize` (no developer console, no credit card,
    no bundled OAuth secrets) and saves the local remote for 0-Local-Disk RAM-pipe streaming.
    """
    pid = (provider_id or "").strip().lower()
    if pid not in RCLONE_BACKEND_BY_PROVIDER:
        raise ValueError("1-click rclone sign-in is supported for Google Drive and OneDrive.")

    rclone_bin = _find_rclone_binary()
    if not rclone_bin:
        raise ValueError(
            "rclone is not installed yet. Install it once via Terminal: `brew install rclone` — "
            "then click 1-Click 0-Disk Sign-In again."
        )

    rtype = RCLONE_BACKEND_BY_PROVIDER[pid]
    remote_name = f"omnivault-{pid}"
    env = _clean_subprocess_env()

    with _RCLONE_AUTH_LOCK:
        for old_pid, old_proc in list(_RCLONE_AUTH_PROCS.items()):
            try:
                if old_proc.poll() is None:
                    old_proc.terminate()
                    old_proc.wait(timeout=2)
            except Exception:
                try:
                    old_proc.kill()
                except Exception:
                    pass
            _RCLONE_AUTH_PROCS.pop(old_pid, None)

        proc = subprocess.Popen(
            [rclone_bin, "authorize", rtype],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        _RCLONE_AUTH_PROCS[pid] = proc
        _RCLONE_AUTH_STATE[pid] = {
            "status": "waiting",
            "provider_id": pid,
            "remote_name": remote_name,
            "message": f"Chrome / default browser opened for {CLOUD_PROVIDER_META[pid]['name']} sign-in — click Allow to connect.",
            "updated_at": time.time(),
        }

    def _await_rclone_auth() -> None:
        try:
            stdout_data, stderr_data = proc.communicate(timeout=300)
            if proc.returncode != 0:
                err_msg = (stderr_data or stdout_data or "").strip().splitlines()[-1:] or ["Sign-in was cancelled or timed out."]
                with _RCLONE_AUTH_LOCK:
                    _RCLONE_AUTH_STATE[pid] = {
                        "status": "error",
                        "provider_id": pid,
                        "message": f"rclone sign-in failed: {err_msg[0][:220]}",
                        "updated_at": time.time(),
                    }
                return

            token_json = _extract_rclone_authorize_token(stdout_data or "")
            if not token_json:
                with _RCLONE_AUTH_LOCK:
                    _RCLONE_AUTH_STATE[pid] = {
                        "status": "error",
                        "provider_id": pid,
                        "message": "rclone authorize completed without returning a token.",
                        "updated_at": time.time(),
                    }
                return

            tok_obj = json.loads(token_json)
            access_tok = str(tok_obj.get("access_token") or "").strip()
            account_label = ""
            od_drive_id = ""
            od_drive_type = "personal"
            if access_tok:
                try:
                    with httpx.Client(timeout=10.0) as client:
                        if pid == "gdrive":
                            about = client.get(
                                "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress,displayName)",
                                headers={"Authorization": f"Bearer {access_tok}"},
                            )
                            if about.status_code == 200:
                                u = about.json().get("user") or {}
                                account_label = u.get("emailAddress") or u.get("displayName") or ""
                        else:
                            drv = client.get(
                                "https://graph.microsoft.com/v1.0/me/drive",
                                headers={"Authorization": f"Bearer {access_tok}"},
                            )
                            if drv.status_code == 200:
                                dj = drv.json()
                                od_drive_id = str(dj.get("id") or "").strip()
                                od_drive_type = str(dj.get("driveType") or "personal").strip()
                                u = (dj.get("owner") or {}).get("user") or {}
                                account_label = u.get("email") or u.get("displayName") or ""
                except Exception:
                    pass

            _save_rclone_remote_config(
                rclone_bin=rclone_bin,
                pid=pid,
                remote_name=remote_name,
                token_json=token_json,
                drive_id=od_drive_id,
                drive_type=od_drive_type,
            )

            cfg = _load_raw_cloud_config()
            pcfg = cfg["providers"].setdefault(pid, {})
            pcfg["rclone_remote"] = remote_name
            pcfg["prefer_api"] = True
            pcfg["delete_local_after_upload"] = True
            if account_label:
                pcfg["connected_account"] = f"{account_label} (rclone)"
            else:
                pcfg["connected_account"] = f"rclone ({remote_name}:)"
            _save_raw_cloud_config(cfg)
            _invalidate_rclone_cache()

            with _RCLONE_AUTH_LOCK:
                _RCLONE_AUTH_STATE[pid] = {
                    "status": "completed",
                    "provider_id": pid,
                    "remote_name": remote_name,
                    "account": pcfg["connected_account"],
                    "message": (
                        f"{CLOUD_PROVIDER_META[pid]['name']} connected via rclone"
                        + (f" ({account_label})" if account_label else "")
                        + " — 0-Local-Disk RAM-pipe streaming is ready!"
                    ),
                    "updated_at": time.time(),
                }
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            with _RCLONE_AUTH_LOCK:
                _RCLONE_AUTH_STATE[pid] = {
                    "status": "error",
                    "provider_id": pid,
                    "message": "Sign-in timed out after 5 minutes. Click 1-Click 0-Disk Sign-In to try again.",
                    "updated_at": time.time(),
                }
        except Exception as exc:
            with _RCLONE_AUTH_LOCK:
                _RCLONE_AUTH_STATE[pid] = {
                    "status": "error",
                    "provider_id": pid,
                    "message": str(exc),
                    "updated_at": time.time(),
                }
        finally:
            with _RCLONE_AUTH_LOCK:
                if _RCLONE_AUTH_PROCS.get(pid) is proc:
                    _RCLONE_AUTH_PROCS.pop(pid, None)

    threading.Thread(target=_await_rclone_auth, daemon=True).start()
    return {
        "status": "opened",
        "provider_id": pid,
        "remote_name": remote_name,
        "message": f"Opened {CLOUD_PROVIDER_META[pid]['name']} 1-click Allow page in your browser (via rclone).",
    }


def get_cloud_rclone_auth_status(provider_id: str) -> Dict[str, Any]:
    pid = (provider_id or "").strip().lower()
    with _RCLONE_AUTH_LOCK:
        st = dict(_RCLONE_AUTH_STATE.get(pid) or {"status": "idle", "provider_id": pid})
    return st


async def _refresh_oauth_token(provider_id: str, pcfg: Dict[str, Any]) -> str:
    access_token = str(pcfg.get("access_token") or "").strip()
    refresh_token = str(pcfg.get("refresh_token") or "").strip()
    client_id = _resolve_oauth_client_id(provider_id, pcfg)
    client_secret = _resolve_oauth_client_secret(provider_id, pcfg)

    if not refresh_token or not client_id:
        return access_token

    if provider_id == "gdrive":
        token_url = "https://oauth2.googleapis.com/token"
    elif provider_id == "onedrive":
        token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    else:
        return access_token

    data: Dict[str, str] = {
        "client_id": client_id,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    if client_secret:
        data["client_secret"] = client_secret

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(token_url, data=data)
            if resp.status_code == 200:
                body = resp.json()
                new_tok = str(body.get("access_token") or "").strip()
                new_ref = str(body.get("refresh_token") or "").strip()
                if new_tok:
                    cfg = _load_raw_cloud_config()
                    if provider_id in cfg["providers"]:
                        cfg["providers"][provider_id]["access_token"] = new_tok
                        if new_ref:
                            cfg["providers"][provider_id]["refresh_token"] = new_ref
                        _save_raw_cloud_config(cfg)
                    return new_tok
    except Exception as exc:
        print(f"[{provider_id} token refresh note]: {exc}")

    return access_token


async def _ensure_webdav_folders(
    client: httpx.AsyncClient,
    base_url: str,
    auth: Optional[httpx.BasicAuth],
    segments: List[str],
) -> str:
    """Recursively creates WebDAV collection directories (`OmniVault/ROMs/<Console>`) using MKCOL."""
    current = base_url.rstrip("/")
    for seg in segments:
        encoded = urllib.parse.quote(seg)
        current = f"{current}/{encoded}"
        resp = await client.request("MKCOL", current + "/", auth=auth)
        if resp.status_code in (200, 201, 204, 301, 302, 405):
            continue
        if resp.status_code in (401, 403):
            raise RuntimeError(f"WebDAV authentication failed (HTTP {resp.status_code})")
        # Some WebDAV servers ignore MKCOL without trailing slash or return 409 if already present on rewrite
        resp2 = await client.request("MKCOL", current, auth=auth)
        if resp2.status_code not in (200, 201, 204, 301, 302, 405, 409):
            raise RuntimeError(f"WebDAV MKCOL failed for '{seg}': HTTP {resp2.status_code}")
    return current


async def test_cloud_target(provider_id: str, override_payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    pid = (provider_id or "").strip().lower()
    if pid not in CLOUD_TARGET_IDS:
        return {"status": "error", "message": f"Unknown cloud provider '{provider_id}'"}

    cfg = _load_raw_cloud_config()
    if isinstance(override_payload, dict):
        pcfg = dict(cfg["providers"].get(pid) or {})
        for k in (
            "custom_path", "prefer_api", "delete_local_after_upload", "evict_local_after_sync",
            "rclone_remote",
            "access_token", "refresh_token", "client_id", "client_secret",
            "webdav_url", "username", "password", "base_path",
        ):
            if k in override_payload and override_payload.get(k) is not None and str(override_payload.get(k)).strip() != "":
                pcfg[k] = override_payload[k]
        cfg["providers"][pid] = pcfg

    mounts = detect_native_cloud_mounts()
    entry = _build_target_entry(pid, cfg, mounts)

    if not entry["available"]:
        return {
            "status": "error",
            "provider_id": pid,
            "message": f"{entry['name']} is not configured or signed in yet.",
        }

    # WebDAV / NAS test
    if pid == "webdav":
        pcfg = cfg["providers"]["webdav"]
        base_url, auth = _webdav_auth_and_base(pcfg)
        prop_xml = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<D:propfind xmlns:D="DAV:"><D:prop><D:quota-available-bytes/></D:prop></D:propfind>'
        )
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                resp = await client.request(
                    "PROPFIND",
                    base_url + "/",
                    content=prop_xml,
                    headers={"Depth": "0", "Content-Type": "application/xml"},
                    auth=auth,
                )
                if resp.status_code in (401, 403):
                    return {"status": "error", "provider_id": "webdav", "mode": "api", "message": f"WebDAV login failed (HTTP {resp.status_code})"}
                if resp.status_code in (405, 501):
                    resp = await client.request("OPTIONS", base_url + "/", auth=auth)
                if resp.status_code in (200, 204, 207):
                    free_gb: Optional[float] = None
                    qm = re.search(r"<[^>]*quota-available-bytes[^>]*>\s*(\d+)\s*</", resp.text or "", re.I)
                    if qm:
                        free_gb = round(int(qm.group(1)) / (1024 ** 3), 1)
                    quota_txt = f" • {free_gb} GB free" if free_gb is not None else ""
                    return {
                        "status": "ok",
                        "provider_id": "webdav",
                        "mode": "api",
                        "message": f"WebDAV verified ({entry['account']}) • 0 Local Disk Stream • OmniVault/ROMs/<Console>/{quota_txt}",
                        "free_gb": free_gb,
                    }
                return {"status": "error", "provider_id": "webdav", "mode": "api", "message": f"WebDAV server returned HTTP {resp.status_code}"}
        except Exception as exc:
            return {"status": "error", "provider_id": "webdav", "mode": "api", "message": f"WebDAV connection error: {exc}"}

    if (
        entry["mode"] == "mount"
        and entry["roms_path"]
        and not str(entry["roms_path"]).startswith(("Google Drive:", "OneDrive:", "WebDAV:"))
    ):
        try:
            roms_dir = Path(entry["roms_path"])
            roms_dir.mkdir(parents=True, exist_ok=True)
            probe = roms_dir / ".omnivault_cloud_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            if pid == "icloud":
                real_gb = _get_icloud_real_quota_gb(force_refresh=True)
                quota_note = f" • {real_gb} GB iCloud quota remaining" if real_gb is not None else ""
                return {
                    "status": "ok",
                    "provider_id": pid,
                    "mode": "mount",
                    "message": f"iCloud Drive ready — organizes per console under {roms_dir}/<Console>/{quota_note}",
                    "roms_path": str(roms_dir),
                    "free_gb": real_gb,
                }
            return {
                "status": "ok",
                "provider_id": pid,
                "mode": "mount",
                "message": f"{entry['name']} sync ready — organizes per console under {roms_dir}/<Console>/",
                "roms_path": str(roms_dir),
                "free_gb": None,
            }
        except Exception as exc:
            return {
                "status": "error",
                "provider_id": pid,
                "mode": "mount",
                "message": f"{entry['name']} folder not writable: {exc}",
            }

    if entry.get("stream_backend") == "rclone" and entry.get("rclone_remote"):
        rclone_bin = _find_rclone_binary()
        active_remote = entry["rclone_remote"]
        if not rclone_bin:
            return {"status": "error", "provider_id": pid, "mode": "api", "message": "rclone binary not found on PATH."}
        env = _clean_subprocess_env()
        try:
            proc = await asyncio.create_subprocess_exec(
                rclone_bin,
                "about",
                f"{active_remote}:",
                "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=12.0)
            if proc.returncode == 0 and stdout_b:
                about_data = json.loads(stdout_b.decode("utf-8", errors="ignore"))
                free_b = about_data.get("free")
                free_gb = round(int(free_b) / (1024 ** 3), 1) if free_b is not None else None
                quota_note = f" • {free_gb} GB free" if free_gb is not None else ""
                return {
                    "status": "ok",
                    "provider_id": pid,
                    "mode": "api",
                    "message": f"{entry['name']} rclone Direct Stream verified ({active_remote}:) • 0 Local Disk • OmniVault/ROMs/<Console>/{quota_note}",
                    "free_gb": free_gb,
                }
            # Fallback to `rclone lsd` if backend doesn't support `about`
            proc2 = await asyncio.create_subprocess_exec(
                rclone_bin,
                "lsd",
                f"{active_remote}:",
                "--max-depth",
                "1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, err2 = await asyncio.wait_for(proc2.communicate(), timeout=12.0)
            if proc2.returncode == 0:
                return {
                    "status": "ok",
                    "provider_id": pid,
                    "mode": "api",
                    "message": f"{entry['name']} rclone Direct Stream verified ({active_remote}:) • 0 Local Disk • OmniVault/ROMs/<Console>/",
                    "free_gb": None,
                }
            err_txt = (err2 or stderr_b or b"").decode("utf-8", errors="ignore").strip()[:200]
            return {"status": "error", "provider_id": pid, "mode": "api", "message": f"rclone check failed: {err_txt or 'Unknown error'}"}
        except Exception as exc:
            return {"status": "error", "provider_id": pid, "mode": "api", "message": f"rclone check error: {exc}"}

    pcfg = cfg["providers"][pid]
    token = str(pcfg.get("access_token") or "").strip()
    if not token and pcfg.get("refresh_token") and _resolve_oauth_client_id(pid, pcfg):
        token = await _refresh_oauth_token(pid, pcfg)

    if not token:
        return {"status": "error", "provider_id": pid, "mode": "api", "message": "Access token missing — click Browser Sign-In to connect."}

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            if pid == "gdrive":
                url = "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress,displayName),storageQuota"
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 401 and pcfg.get("refresh_token"):
                    token = await _refresh_oauth_token(pid, pcfg)
                    resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 200:
                    data = resp.json()
                    email = data.get("user", {}).get("emailAddress") or data.get("user", {}).get("displayName") or "Connected"
                    q = data.get("storageQuota") or {}
                    limit_b = int(q.get("limit") or 0)
                    usage_b = int(q.get("usage") or 0)
                    free_gb = round(max(0, limit_b - usage_b) / (1024 ** 3), 1) if limit_b > 0 else 0.0
                    return {
                        "status": "ok",
                        "provider_id": pid,
                        "mode": "api",
                        "message": f"Google Drive Direct Stream verified ({email}) • 0 Local Disk • OmniVault/ROMs/<Console>/"
                        + (f" • {free_gb} GB free" if free_gb > 0 else ""),
                        "free_gb": free_gb,
                    }
                return {"status": "error", "provider_id": pid, "mode": "api", "message": f"Google Drive returned HTTP {resp.status_code}"}

            if pid == "onedrive":
                url = "https://graph.microsoft.com/v1.0/me/drive"
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 401 and pcfg.get("refresh_token"):
                    token = await _refresh_oauth_token(pid, pcfg)
                    resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 200:
                    data = resp.json()
                    owner = data.get("owner", {}).get("user", {}).get("displayName") or "OneDrive Connected"
                    quota = data.get("quota") or {}
                    rem_b = int(quota.get("remaining") or 0)
                    free_gb = round(rem_b / (1024 ** 3), 1) if rem_b > 0 else 0.0
                    return {
                        "status": "ok",
                        "provider_id": pid,
                        "mode": "api",
                        "message": f"OneDrive Direct Stream verified ({owner}) • 0 Local Disk • OmniVault/ROMs/<Console>/"
                        + (f" • {free_gb} GB free" if free_gb > 0 else ""),
                        "free_gb": free_gb,
                    }
                return {"status": "error", "provider_id": pid, "mode": "api", "message": f"OneDrive returned HTTP {resp.status_code}"}
    except Exception as exc:
        return {"status": "error", "provider_id": pid, "mode": "api", "message": str(exc)}

    return {"status": "error", "provider_id": pid, "message": "Unsupported API test"}


def schedule_cloud_mount_eviction(file_path: Path, delay_secs: float = 15.0) -> None:
    """
    On macOS, optionally evicts local cache blocks after iCloud (`/usr/bin/brctl evict`)
    or FileProvider (`/usr/bin/fileproviderctl evict` for Google Drive / OneDrive Desktop mounts)
    finishes syncing so the ROM stays cloud-only without occupying local SSD blocks.
    """
    if sys.platform != "darwin":
        return
    try:
        resolved = file_path.resolve()
        home_lib = (Path.home() / "Library").resolve()
        icloud_root = home_lib / "Mobile Documents"
        cloudstorage_root = home_lib / "CloudStorage"
    except (OSError, ValueError):
        return

    cmd: Optional[List[str]] = None
    if resolved.is_relative_to(icloud_root) and Path("/usr/bin/brctl").exists():
        cmd = ["/usr/bin/brctl", "evict", str(resolved)]
    elif resolved.is_relative_to(cloudstorage_root) and Path("/usr/bin/fileproviderctl").exists():
        cmd = ["/usr/bin/fileproviderctl", "evict", str(resolved)]
    if not cmd:
        return

    clean_env = _clean_subprocess_env()

    async def _evict_later() -> None:
        await asyncio.sleep(delay_secs)
        try:
            if file_path.exists():
                await asyncio.to_thread(
                    subprocess.run,
                    cmd,
                    capture_output=True,
                    check=False,
                    env=clean_env,
                )
        except Exception:
            pass

    try:
        asyncio.get_running_loop().create_task(_evict_later())
    except RuntimeError:
        pass


def _zip_directory_sync(src_dir: Path, dest_zip: Path) -> Path:
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for item in src_dir.rglob("*"):
            if item.is_file():
                rel = item.relative_to(src_dir.parent) if src_dir.suffix.lower() == ".app" else item.relative_to(src_dir)
                zf.write(item, rel)
    return dest_zip


async def _ensure_gdrive_folder(client: httpx.AsyncClient, token: str, name: str, parent_id: Optional[str] = None) -> str:
    safe_name = name.replace("'", "\\'")
    q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    else:
        q += " and 'root' in parents"

    list_resp = await client.get(
        "https://www.googleapis.com/drive/v3/files",
        params={"q": q, "fields": "files(id,name)", "pageSize": 1},
        headers={"Authorization": f"Bearer {token}"},
    )
    if list_resp.status_code == 200:
        files = list_resp.json().get("files") or []
        if files:
            return files[0]["id"]

    meta: Dict[str, Any] = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if parent_id:
        meta["parents"] = [parent_id]
    create_resp = await client.post(
        "https://www.googleapis.com/drive/v3/files",
        json=meta,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    if create_resp.status_code not in (200, 201):
        raise RuntimeError(f"Failed creating Google Drive folder '{name}': HTTP {create_resp.status_code}")
    return create_resp.json()["id"]


async def _open_cloud_upload_session(
    client: httpx.AsyncClient,
    pid: str,
    pcfg: Dict[str, Any],
    token_box: Dict[str, str],
    clean_plat: str,
    filename: str,
    total_bytes: int,
) -> Tuple[str, int, str]:
    """Creates a resumable upload session inside OmniVault/ROMs/<Console>/<filename> and returns (session_url, chunk_size, remote_path)."""
    if pid == "gdrive":
        omni_id = await _ensure_gdrive_folder(client, token_box["token"], "OmniVault")
        roms_id = await _ensure_gdrive_folder(client, token_box["token"], "ROMs", parent_id=omni_id)
        plat_id = await _ensure_gdrive_folder(client, token_box["token"], clean_plat, parent_id=roms_id)

        def _make_headers() -> Dict[str, str]:
            hdrs = {
                "Authorization": f"Bearer {token_box['token']}",
                "Content-Type": "application/json; charset=UTF-8",
            }
            if total_bytes > 0:
                hdrs["X-Upload-Content-Length"] = str(total_bytes)
            return hdrs

        init_resp = await client.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
            json={"name": filename, "parents": [plat_id]},
            headers=_make_headers(),
        )
        if init_resp.status_code == 401 and pcfg.get("refresh_token"):
            token_box["token"] = await _refresh_oauth_token(pid, pcfg)
            init_resp = await client.post(
                "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
                json={"name": filename, "parents": [plat_id]},
                headers=_make_headers(),
            )
        if init_resp.status_code == 403 and _is_quota_error_text(init_resp.text):
            raise CloudStorageQuotaError("Google Drive storage quota exceeded — free up space or upgrade storage.")
        if init_resp.status_code not in (200, 201) or not init_resp.headers.get("Location"):
            raise RuntimeError(f"Google Drive upload session init failed: HTTP {init_resp.status_code}")
        return (
            init_resp.headers["Location"],
            16 * 1024 * 1024,
            f"Google Drive:/OmniVault/ROMs/{clean_plat}/{filename}",
        )

    if pid == "onedrive":
        encoded_plat = urllib.parse.quote(clean_plat)
        encoded_name = urllib.parse.quote(filename)
        session_url = f"https://graph.microsoft.com/v1.0/me/drive/root:/OmniVault/ROMs/{encoded_plat}/{encoded_name}:/createUploadSession"
        init_resp = await client.post(
            session_url,
            json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
            headers={"Authorization": f"Bearer {token_box['token']}", "Content-Type": "application/json"},
        )
        if init_resp.status_code == 401 and pcfg.get("refresh_token"):
            token_box["token"] = await _refresh_oauth_token(pid, pcfg)
            init_resp = await client.post(
                session_url,
                json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
                headers={"Authorization": f"Bearer {token_box['token']}", "Content-Type": "application/json"},
            )
        if init_resp.status_code == 403 and _is_quota_error_text(init_resp.text):
            raise CloudStorageQuotaError("OneDrive storage quota exceeded — free up space or upgrade storage.")
        if init_resp.status_code not in (200, 201):
            raise RuntimeError(f"OneDrive upload session init failed: HTTP {init_resp.status_code}")
        upload_url = init_resp.json().get("uploadUrl")
        if not upload_url:
            raise RuntimeError("OneDrive did not return uploadUrl")
        return (
            upload_url,
            10 * 1024 * 1024,
            f"OneDrive:/OmniVault/ROMs/{clean_plat}/{filename}",
        )

    raise ValueError(f"Direct cloud streaming not supported for '{pid}'")


async def _put_cloud_chunk_with_retry(
    upload_client: httpx.AsyncClient,
    pid: str,
    pcfg: Dict[str, Any],
    token_box: Dict[str, str],
    session_uri: str,
    buf_bytes: bytes,
    sent: int,
    total_bytes: int,
    is_final: bool,
    max_retries: int = 5,
) -> int:
    """Uploads one chunk to a resumable Google Drive / OneDrive session with backoff, token refresh, and 308 offset recovery."""
    if not buf_bytes:
        return sent

    allowed_codes = (200, 201, 308) if pid == "gdrive" else (200, 201, 202)
    target_end = sent + len(buf_bytes)
    cur_sent = sent
    remaining = buf_bytes
    last_err: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        end = cur_sent + len(remaining) - 1
        total_hdr = str(total_bytes) if total_bytes > 0 else ("*" if not is_final else str(target_end))
        headers = {
            "Content-Length": str(len(remaining)),
            "Content-Range": f"bytes {cur_sent}-{end}/{total_hdr}",
        }
        if token_box.get("token"):
            headers["Authorization"] = f"Bearer {token_box['token']}"

        try:
            put_resp = await upload_client.put(session_uri, content=remaining, headers=headers)
            if put_resp.status_code in allowed_codes:
                return target_end

            resp_txt = put_resp.text[:300] if getattr(put_resp, "text", None) else ""
            if put_resp.status_code == 403 and _is_quota_error_text(resp_txt):
                raise CloudStorageQuotaError(f"{CLOUD_PROVIDER_META.get(pid, {}).get('name', pid)} storage quota exceeded.")
            if put_resp.status_code == 401 and pcfg.get("refresh_token") and attempt < max_retries:
                token_box["token"] = await _refresh_oauth_token(pid, pcfg)
                continue
            if put_resp.status_code in (404, 410):
                raise RuntimeError(f"Resumable upload session expired (HTTP {put_resp.status_code})")

            if put_resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                retry_after = put_resp.headers.get("Retry-After")
                try:
                    delay = min(32.0, float(retry_after)) if retry_after else min(32.0, float(2 ** attempt))
                except ValueError:
                    delay = min(32.0, float(2 ** attempt))
                last_err = RuntimeError(f"Cloud chunk upload failed: HTTP {put_resp.status_code}")
                await asyncio.sleep(delay)
            else:
                raise RuntimeError(f"Cloud chunk upload failed: HTTP {put_resp.status_code}")
        except CloudUploadFatalError:
            raise
        except (httpx.HTTPError, httpx.TimeoutException, RuntimeError) as exc:
            last_err = exc
            if attempt >= max_retries or "session expired" in str(exc).lower():
                raise
            await asyncio.sleep(min(32.0, float(2 ** attempt)))

        # Probe committed byte offset on Google Drive so we never re-send acknowledged bytes or skip uncommitted ones
        if pid == "gdrive":
            probe_total = str(total_bytes) if total_bytes > 0 else "*"
            probe_headers = {
                "Content-Length": "0",
                "Content-Range": f"bytes */{probe_total}",
            }
            if token_box.get("token"):
                probe_headers["Authorization"] = f"Bearer {token_box['token']}"
            try:
                probe_resp = await upload_client.put(session_uri, content=b"", headers=probe_headers)
                if probe_resp.status_code in (200, 201):
                    return target_end
                if probe_resp.status_code in (404, 410):
                    raise RuntimeError(f"Google Drive resumable upload session expired (HTTP {probe_resp.status_code})")
                if probe_resp.status_code == 308:
                    rng = probe_resp.headers.get("Range") or ""
                    m_rng = re.search(r"bytes=0-(\d+)", rng)
                    if m_rng:
                        confirmed = int(m_rng.group(1)) + 1
                        if confirmed >= target_end:
                            return target_end
                        if cur_sent < confirmed < target_end:
                            advance = confirmed - cur_sent
                            remaining = remaining[advance:]
                            cur_sent = confirmed
            except CloudUploadFatalError:
                raise
            except (httpx.HTTPError, httpx.TimeoutException):
                pass

    raise RuntimeError(str(last_err) if last_err else "Cloud chunk upload failed after retries")


async def _iter_source_chunks_resumable(
    dl_client: httpx.AsyncClient,
    source_url: str,
    request_headers: Dict[str, str],
    initial_response: httpx.Response,
    total_bytes: int,
    is_paused_cb: Optional[Callable[[], bool]] = None,
    chunk_size: int = 131072,
    max_reconnects: int = 5,
) -> AsyncIterator[bytes]:
    """Streams upstream chunks and transparently reconnects via HTTP Range on network drops or premature EOF."""
    from .downloader import detect_html_or_error_payload

    sent = 0
    resp_ctx = None
    cur_resp = initial_response
    reconnects = 0

    async def _reconnect_at(offset: int):
        nonlocal resp_ctx, cur_resp
        if resp_ctx is not None:
            await resp_ctx.__aexit__(None, None, None)
            resp_ctx = None
        range_headers = dict(request_headers)
        range_headers["Range"] = f"bytes={offset}-"
        resp_ctx = dl_client.stream("GET", source_url, headers=range_headers)
        cur_resp = await resp_ctx.__aenter__()
        if cur_resp.status_code != 206:
            raise RuntimeError(f"Mirror failed Range resume at byte {offset}: HTTP {cur_resp.status_code}")
        c_range = cur_resp.headers.get("Content-Range") or ""
        m_cr = re.search(r"bytes\s+(\d+)-", c_range, re.IGNORECASE)
        if m_cr and int(m_cr.group(1)) != offset:
            raise RuntimeError(
                f"Mirror returned mismatched Content-Range start {m_cr.group(1)} (expected {offset})"
            )

    try:
        while True:
            try:
                async for piece in cur_resp.aiter_bytes(chunk_size=chunk_size):
                    if is_paused_cb and is_paused_cb():
                        return
                    if not piece:
                        continue
                    if sent == 0:
                        html_reason = detect_html_or_error_payload(piece)
                        if html_reason:
                            raise ValueError(
                                f"Mirror served webpage/error text instead of ROM binary ({html_reason})"
                            )
                    sent += len(piece)
                    yield piece

                if total_bytes > 0 and sent < total_bytes:
                    if sent > 0 and reconnects < max_reconnects:
                        reconnects += 1
                        await asyncio.sleep(min(8.0, float(2 ** (reconnects - 1))))
                        await _reconnect_at(sent)
                        continue
                    raise RuntimeError(f"Upstream stream truncated at {sent:,}/{total_bytes:,} bytes")
                return
            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                if is_paused_cb and is_paused_cb():
                    return
                if sent <= 0 or reconnects >= max_reconnects or (total_bytes > 0 and sent >= total_bytes):
                    raise exc
                reconnects += 1
                await asyncio.sleep(min(8.0, float(2 ** (reconnects - 1))))
                await _reconnect_at(sent)
    finally:
        if resp_ctx is not None:
            await resp_ctx.__aexit__(None, None, None)


def _build_rclone_rcat_cmd(
    rclone_bin: str,
    pid: str,
    remote_name: str,
    clean_plat: str,
    filename: str,
    total_bytes: int = 0,
) -> Tuple[List[str], str]:
    remote_rel = f"OmniVault/ROMs/{clean_plat}/{filename}"
    remote_target = f"{remote_name}:{remote_rel}"
    cmd = [
        rclone_bin,
        "rcat",
        remote_target,
        "--stats",
        "0",
        "--retries",
        "10",
        "--low-level-retries",
        "20",
        "--timeout",
        "5m",
        "--contimeout",
        "30s",
    ]
    if pid == "gdrive":
        cmd.extend(["--drive-chunk-size", "32M"])
    if total_bytes > 0:
        cmd.extend(["--size", str(total_bytes)])
    return cmd, f"{CLOUD_PROVIDER_META[pid]['name']}:/{remote_rel}"


async def _terminate_async_proc(proc: Optional[asyncio.subprocess.Process]) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass


async def _stream_response_to_rclone_rcat(
    rclone_bin: str,
    pid: str,
    remote_name: str,
    clean_plat: str,
    filename: str,
    dl_client: httpx.AsyncClient,
    source_url: str,
    request_headers: Dict[str, str],
    response: httpx.Response,
    total_bytes: int,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
    is_paused_cb: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Pipes an async HTTP response through RAM directly into `rclone rcat` with 0 bytes written to local disk."""
    cmd, remote_path = _build_rclone_rcat_cmd(rclone_bin, pid, remote_name, clean_plat, filename, total_bytes)
    proc: Optional[asyncio.subprocess.Process] = None
    sent = 0
    t_start = time.monotonic()
    last_t = t_start
    bytes_since = 0

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_subprocess_env(),
        )
        assert proc.stdin is not None
        async for net_chunk in _iter_source_chunks_resumable(
            dl_client=dl_client,
            source_url=source_url,
            request_headers=request_headers,
            initial_response=response,
            total_bytes=total_bytes,
            is_paused_cb=is_paused_cb,
            chunk_size=131072,
        ):
            if is_paused_cb and is_paused_cb():
                await _terminate_async_proc(proc)
                return {"status": "paused"}
            proc.stdin.write(net_chunk)
            await proc.stdin.drain()
            n = len(net_chunk)
            sent += n
            bytes_since += n
            now = time.monotonic()
            if progress_cb and (now - last_t >= 0.35):
                elapsed = max(now - last_t, 0.01)
                speed_mbps = (bytes_since / (1024 * 1024)) / elapsed
                progress_cb(sent, total_bytes, speed_mbps)
                last_t = now
                bytes_since = 0

        if is_paused_cb and is_paused_cb():
            await _terminate_async_proc(proc)
            return {"status": "paused"}
        if total_bytes > 0 and sent != total_bytes:
            await _terminate_async_proc(proc)
            raise RuntimeError(f"Cloud stream truncated at {sent:,}/{total_bytes:,} bytes — upload aborted")

        proc.stdin.close()
        if hasattr(proc.stdin, "wait_closed"):
            await proc.stdin.wait_closed()
        _, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            err_msg = (stderr_b or b"").decode("utf-8", errors="ignore").strip()[-240:]
            if _is_quota_error_text(err_msg):
                raise CloudStorageQuotaError(f"Google Drive storage quota exceeded: {err_msg}")
            raise RuntimeError(f"rclone rcat failed (exit {proc.returncode}): {err_msg or 'Upload error'}")
        if sent < 1024:
            raise ValueError(f"Streamed file is suspiciously small ({sent} bytes)")
        if progress_cb:
            total_elapsed = max(time.monotonic() - t_start, 0.01)
            progress_cb(sent, total_bytes or sent, (sent / (1024 * 1024)) / total_elapsed)

        return {
            "status": "completed",
            "provider": CLOUD_PROVIDER_META[pid]["name"],
            "remote_path": remote_path,
            "filename": filename,
            "total_bytes": total_bytes or sent,
            "zero_local_disk": True,
        }
    except asyncio.CancelledError:
        await _terminate_async_proc(proc)
        raise
    except Exception:
        await _terminate_async_proc(proc)
        raise


async def _upload_file_via_rclone_rcat(
    rclone_bin: str,
    pid: str,
    remote_name: str,
    clean_plat: str,
    upload_path: Path,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
) -> Dict[str, Any]:
    total_bytes = upload_path.stat().st_size
    cmd, remote_path = _build_rclone_rcat_cmd(rclone_bin, pid, remote_name, clean_plat, upload_path.name, total_bytes)
    proc: Optional[asyncio.subprocess.Process] = None
    sent = 0
    t_start = time.monotonic()
    last_t = t_start
    bytes_since = 0

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_subprocess_env(),
        )
        assert proc.stdin is not None
        with open(upload_path, "rb") as fh:
            while True:
                chunk = await asyncio.to_thread(fh.read, 1024 * 1024)
                if not chunk:
                    break
                proc.stdin.write(chunk)
                await proc.stdin.drain()
                n = len(chunk)
                sent += n
                bytes_since += n
                now = time.monotonic()
                if progress_cb and (now - last_t >= 0.35 or sent >= total_bytes):
                    elapsed = max(now - last_t, 0.01)
                    progress_cb(sent, total_bytes, (bytes_since / (1024 * 1024)) / elapsed)
                    last_t = now
                    bytes_since = 0

        proc.stdin.close()
        if hasattr(proc.stdin, "wait_closed"):
            await proc.stdin.wait_closed()
        _, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            err_msg = (stderr_b or b"").decode("utf-8", errors="ignore").strip()[-240:]
            if _is_quota_error_text(err_msg):
                raise CloudStorageQuotaError(f"Google Drive storage quota exceeded: {err_msg}")
            raise RuntimeError(f"rclone upload failed (exit {proc.returncode}): {err_msg or 'Upload error'}")
        return {
            "provider": CLOUD_PROVIDER_META[pid]["name"],
            "remote_path": remote_path,
            "filename": upload_path.name,
        }
    except Exception:
        await _terminate_async_proc(proc)
        raise


async def stream_url_to_cloud_api(
    provider_id: str,
    source_url: str,
    request_headers: Dict[str, str],
    fallback_filename: str,
    platform: str,
    game_title: str = "",
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
    is_paused_cb: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    ZERO-LOCAL-DISK CLOUD STREAMER:
    Streams a ROM/game HTTP download directly through a RAM buffer into Google Drive,
    OneDrive, or WebDAV Cloud / NAS under `OmniVault/ROMs/<Console>/<filename>`
    without ever saving the file onto the local SSD or hard drive.
    """
    pid = (provider_id or "").strip().lower()
    cfg = _load_raw_cloud_config()
    pcfg = cfg.get("providers", {}).get(pid) or {}
    clean_plat = sanitize_console_folder_name(platform)
    filename = resolve_safe_cloud_filename(fallback_filename, "", source_url, platform)

    rclone_bin = _find_rclone_binary()
    remotes_map = detect_rclone_remotes() if (pid in RCLONE_BACKEND_BY_PROVIDER and rclone_bin) else {"drive": [], "onedrive": []}
    active_rclone = _get_active_rclone_remote(pid, pcfg, remotes_map)
    use_rclone = bool(pid in RCLONE_BACKEND_BY_PROVIDER and rclone_bin and active_rclone)

    token = ""
    webdav_base = ""
    webdav_auth: Optional[httpx.BasicAuth] = None
    if pid == "webdav":
        webdav_base, webdav_auth = _webdav_auth_and_base(pcfg)
        if not webdav_base:
            raise ValueError("WebDAV Cloud / NAS URL is not configured")
    elif not use_rclone:
        token = str(pcfg.get("access_token") or "").strip()
        if not token and pcfg.get("refresh_token") and _resolve_oauth_client_id(pid, pcfg):
            token = await _refresh_oauth_token(pid, pcfg)
        if not token:
            raise ValueError(f"Not signed in to {CLOUD_PROVIDER_META.get(pid, {}).get('name', pid)}")

    dl_timeout = httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=30.0)
    up_timeout = httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0)
    token_box = {"token": token}
    spill_file_path: Optional[Path] = None

    try:
        async with httpx.AsyncClient(timeout=dl_timeout, follow_redirects=True) as dl_client:
            async with dl_client.stream("GET", source_url, headers=request_headers) as response:
                if response.status_code not in (200, 206):
                    raise RuntimeError(f"Mirror returned HTTP {response.status_code}")

                c_type = response.headers.get("Content-Type", "").lower()
                if any(h in c_type for h in ("text/html", "text/xml", "application/xhtml+xml")):
                    raise ValueError(f"Target mirror returned HTML webpage ({c_type}) instead of binary ROM stream")

                cd = response.headers.get("Content-Disposition") or ""
                filename = resolve_safe_cloud_filename(fallback_filename, cd, source_url, platform)

                from .mirror_resolver import _platform_conflicts, validate_archive_member_names
                if _platform_conflicts(filename, platform, query_title=game_title):
                    raise ValueError(f"Mirror returned wrong-platform file '{filename}' for {platform}")

                total_bytes = int(response.headers.get("Content-Length") or 0)
                if total_bytes <= 0:
                    c_range = response.headers.get("Content-Range") or ""
                    m_rng = re.search(r"/(\d+)$", c_range)
                    if m_rng:
                        total_bytes = int(m_rng.group(1))

                if filename.lower().endswith((".zip", ".rar")) and total_bytes > 0:
                    peeked_members = await _peek_remote_archive_members(
                        dl_client, source_url, request_headers, filename, total_bytes
                    )
                    if peeked_members:
                        ok_plat, plat_reason = validate_archive_member_names(peeked_members, platform, game_title)
                        if not ok_plat:
                            raise ValueError(plat_reason or f"Remote archive contents conflict with {platform}")

                if use_rclone and rclone_bin:
                    return await _stream_response_to_rclone_rcat(
                        rclone_bin=rclone_bin,
                        pid=pid,
                        remote_name=active_rclone,
                        clean_plat=clean_plat,
                        filename=filename,
                        dl_client=dl_client,
                        source_url=source_url,
                        request_headers=request_headers,
                        response=response,
                        total_bytes=total_bytes,
                        progress_cb=progress_cb,
                        is_paused_cb=is_paused_cb,
                    )

                async with httpx.AsyncClient(timeout=up_timeout, follow_redirects=True) as up_client:
                    # WebDAV PUT streams directly through an async generator (~128 KB RAM buffer, 0 local disk)
                    if pid == "webdav":
                        folder_url = await _ensure_webdav_folders(up_client, webdav_base, webdav_auth, ["OmniVault", "ROMs", clean_plat])
                        target_url = f"{folder_url}/{urllib.parse.quote(filename)}"
                        base_sub = str(pcfg.get("base_path") or "").strip().strip("/")
                        remote_path = f"WebDAV:/{base_sub + '/' if base_sub else ''}OmniVault/ROMs/{clean_plat}/{filename}"
                        sent = 0
                        t_start = time.monotonic()

                        async def _webdav_ram_stream() -> AsyncIterator[bytes]:
                            nonlocal sent
                            async for net_chunk in _iter_source_chunks_resumable(
                                dl_client, source_url, request_headers, response, total_bytes, is_paused_cb, chunk_size=131072
                            ):
                                sent += len(net_chunk)
                                if progress_cb:
                                    elapsed = max(time.monotonic() - t_start, 0.01)
                                    progress_cb(sent, total_bytes or sent, (sent / (1024 * 1024)) / elapsed)
                                yield net_chunk

                        put_headers: Dict[str, str] = {"Content-Type": "application/octet-stream"}
                        if total_bytes > 0:
                            put_headers["Content-Length"] = str(total_bytes)

                        try:
                            put_resp = await up_client.put(target_url, content=_webdav_ram_stream(), headers=put_headers, auth=webdav_auth)
                        except asyncio.CancelledError:
                            return {"status": "paused"}
                        if is_paused_cb and is_paused_cb():
                            return {"status": "paused"}
                        if put_resp.status_code not in (200, 201, 204):
                            raise RuntimeError(f"WebDAV PUT upload failed: HTTP {put_resp.status_code}")
                        if total_bytes > 0 and sent != total_bytes:
                            raise RuntimeError(f"WebDAV stream truncated at {sent:,}/{total_bytes:,} bytes")

                        return {
                            "status": "completed",
                            "provider": CLOUD_PROVIDER_META["webdav"]["name"],
                            "remote_path": remote_path,
                            "filename": filename,
                            "total_bytes": total_bytes or sent,
                            "zero_local_disk": True,
                        }

                    # OneDrive requires exact Content-Length upfront; try HEAD first, then RAM <=128MB or temp spill
                    if pid == "onedrive" and total_bytes <= 0:
                        try:
                            head_resp = await dl_client.head(source_url, headers=request_headers)
                            if head_resp.status_code < 400 and (head_resp.headers.get("Content-Length") or "").isdigit():
                                total_bytes = int(head_resp.headers["Content-Length"])
                        except Exception:
                            pass

                    if pid == "onedrive" and total_bytes <= 0:
                        ram_acc = bytearray()
                        max_ram = 128 * 1024 * 1024
                        spill_fh = None
                        try:
                            async for piece in _iter_source_chunks_resumable(
                                dl_client, source_url, request_headers, response, 0, is_paused_cb, chunk_size=65536
                            ):
                                if is_paused_cb and is_paused_cb():
                                    return {"status": "paused"}
                                if spill_fh is not None:
                                    spill_fh.write(piece)
                                else:
                                    ram_acc.extend(piece)
                                    if len(ram_acc) > max_ram:
                                        tmp_fd, tmp_name = tempfile.mkstemp(prefix="omnivault_od_", suffix=".bin")
                                        spill_file_path = Path(tmp_name)
                                        spill_fh = os.fdopen(tmp_fd, "wb")
                                        spill_fh.write(ram_acc)
                                        ram_acc.clear()
                        finally:
                            if spill_fh is not None:
                                spill_fh.close()

                        if is_paused_cb and is_paused_cb():
                            return {"status": "paused"}

                        if spill_file_path is not None and spill_file_path.exists():
                            total_bytes = spill_file_path.stat().st_size
                            if total_bytes < 1024:
                                raise ValueError(f"Streamed file is suspiciously small ({total_bytes} bytes)")
                            session_uri, chunk_size, remote_path = await _open_cloud_upload_session(
                                up_client, pid, pcfg, token_box, clean_plat, filename, total_bytes
                            )
                            sent = 0
                            with open(spill_file_path, "rb") as sfh:
                                while sent < total_bytes:
                                    if is_paused_cb and is_paused_cb():
                                        return {"status": "paused"}
                                    slice_bytes = sfh.read(chunk_size)
                                    if not slice_bytes:
                                        break
                                    t0 = time.monotonic()
                                    is_last = (sent + len(slice_bytes)) >= total_bytes
                                    sent = await _put_cloud_chunk_with_retry(
                                        up_client, pid, pcfg, token_box, session_uri,
                                        slice_bytes, sent, total_bytes, is_final=is_last,
                                    )
                                    if progress_cb:
                                        elapsed = max(time.monotonic() - t0, 0.01)
                                        progress_cb(sent, total_bytes, (len(slice_bytes) / (1024 * 1024)) / elapsed)
                            return {
                                "status": "completed",
                                "provider": CLOUD_PROVIDER_META[pid]["name"],
                                "remote_path": remote_path,
                                "filename": filename,
                                "total_bytes": total_bytes,
                                "zero_local_disk": False,
                            }

                        buffered_all = bytes(ram_acc)
                        total_bytes = len(buffered_all)
                        if total_bytes < 1024:
                            raise ValueError(f"Streamed file is suspiciously small ({total_bytes} bytes)")
                        session_uri, chunk_size, remote_path = await _open_cloud_upload_session(
                            up_client, pid, pcfg, token_box, clean_plat, filename, total_bytes
                        )
                        sent = 0
                        for offset in range(0, total_bytes, chunk_size):
                            if is_paused_cb and is_paused_cb():
                                return {"status": "paused"}
                            slice_bytes = buffered_all[offset : offset + chunk_size]
                            t0 = time.monotonic()
                            is_last = (offset + len(slice_bytes)) >= total_bytes
                            sent = await _put_cloud_chunk_with_retry(
                                up_client, pid, pcfg, token_box, session_uri,
                                slice_bytes, sent, total_bytes, is_final=is_last,
                            )
                            if progress_cb:
                                elapsed = max(time.monotonic() - t0, 0.01)
                                progress_cb(sent, total_bytes, (len(slice_bytes) / (1024 * 1024)) / elapsed)
                        return {
                            "status": "completed",
                            "provider": CLOUD_PROVIDER_META[pid]["name"],
                            "remote_path": remote_path,
                            "filename": filename,
                            "total_bytes": total_bytes,
                            "zero_local_disk": True,
                        }

                    if total_bytes > 0 and total_bytes < 1024:
                        raise ValueError(f"Streamed file is suspiciously small ({total_bytes} bytes)")

                    # Google Drive (known OR unknown Content-Length) & OneDrive (known Content-Length)
                    session_uri, chunk_size, remote_path = await _open_cloud_upload_session(
                        up_client, pid, pcfg, token_box, clean_plat, filename, total_bytes
                    )

                    sent = 0
                    ram_buf = bytearray()
                    async for net_chunk in _iter_source_chunks_resumable(
                        dl_client, source_url, request_headers, response, total_bytes, is_paused_cb, chunk_size=131072
                    ):
                        if is_paused_cb and is_paused_cb():
                            return {"status": "paused"}
                        ram_buf.extend(net_chunk)
                        # Keeping > chunk_size (at least 1 byte remaining) ensures only EOF sends total_bytes on unknown-length streams
                        while len(ram_buf) > chunk_size:
                            slice_bytes = bytes(ram_buf[:chunk_size])
                            del ram_buf[:chunk_size]
                            t0 = time.monotonic()
                            sent = await _put_cloud_chunk_with_retry(
                                up_client, pid, pcfg, token_box, session_uri,
                                slice_bytes, sent, total_bytes, is_final=False,
                            )
                            if progress_cb:
                                elapsed = max(time.monotonic() - t0, 0.01)
                                progress_cb(sent, total_bytes or sent, (len(slice_bytes) / (1024 * 1024)) / elapsed)

                    if is_paused_cb and is_paused_cb():
                        return {"status": "paused"}

                    if total_bytes > 0 and (sent + len(ram_buf)) != total_bytes:
                        raise RuntimeError(
                            f"Upstream stream truncated at {sent + len(ram_buf):,}/{total_bytes:,} bytes — cloud upload aborted"
                        )
                    final_total = total_bytes if total_bytes > 0 else (sent + len(ram_buf))
                    if final_total < 1024:
                        raise ValueError(f"Streamed file is suspiciously small ({final_total} bytes)")
                    if ram_buf:
                        slice_bytes = bytes(ram_buf)
                        ram_buf.clear()
                        t0 = time.monotonic()
                        sent = await _put_cloud_chunk_with_retry(
                            up_client, pid, pcfg, token_box, session_uri,
                            slice_bytes, sent, final_total, is_final=True,
                        )
                        if progress_cb:
                            elapsed = max(time.monotonic() - t0, 0.01)
                            progress_cb(sent, final_total, (len(slice_bytes) / (1024 * 1024)) / elapsed)
                    if total_bytes > 0 and sent != total_bytes:
                        raise RuntimeError(f"Cloud upload incomplete: sent {sent:,}/{total_bytes:,} bytes")
                    total_bytes = final_total

        return {
            "status": "completed",
            "provider": CLOUD_PROVIDER_META[pid]["name"],
            "remote_path": remote_path,
            "filename": filename,
            "total_bytes": total_bytes,
            "zero_local_disk": True,
        }
    finally:
        if spill_file_path and spill_file_path.exists():
            try:
                spill_file_path.unlink()
            except Exception:
                pass


async def upload_file_to_cloud_api(
    provider_id: str,
    local_path: Path,
    platform: str,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
) -> Dict[str, Any]:
    """
    Uploads an assembled local file (e.g. from P2P BitTorrent piece assembly) into
    Google Drive, OneDrive, or WebDAV Cloud / NAS under `OmniVault/ROMs/<Console>/<filename>`.
    """
    pid = (provider_id or "").strip().lower()
    cfg = _load_raw_cloud_config()
    pcfg = cfg.get("providers", {}).get(pid) or {}

    cleanup_temp_zip: Optional[Path] = None
    upload_path = local_path
    if local_path.is_dir():
        zip_target = local_path.parent / f"{local_path.stem}.zip"
        upload_path = await asyncio.to_thread(_zip_directory_sync, local_path, zip_target)
        cleanup_temp_zip = upload_path

    total_bytes = upload_path.stat().st_size
    clean_plat = sanitize_console_folder_name(platform)

    try:
        rclone_bin = _find_rclone_binary()
        remotes_map = detect_rclone_remotes() if (pid in RCLONE_BACKEND_BY_PROVIDER and rclone_bin) else {"drive": [], "onedrive": []}
        active_rclone = _get_active_rclone_remote(pid, pcfg, remotes_map)
        if pid in RCLONE_BACKEND_BY_PROVIDER and rclone_bin and active_rclone:
            return await _upload_file_via_rclone_rcat(
                rclone_bin=rclone_bin,
                pid=pid,
                remote_name=active_rclone,
                clean_plat=clean_plat,
                upload_path=upload_path,
                progress_cb=progress_cb,
            )

        up_timeout = httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0)
        async with httpx.AsyncClient(timeout=up_timeout, follow_redirects=True) as client:
            if pid == "webdav":
                webdav_base, webdav_auth = _webdav_auth_and_base(pcfg)
                if not webdav_base:
                    raise ValueError("WebDAV Cloud / NAS URL is not configured")
                folder_url = await _ensure_webdav_folders(client, webdav_base, webdav_auth, ["OmniVault", "ROMs", clean_plat])
                target_url = f"{folder_url}/{urllib.parse.quote(upload_path.name)}"
                base_sub = str(pcfg.get("base_path") or "").strip().strip("/")
                remote_path = f"WebDAV:/{base_sub + '/' if base_sub else ''}OmniVault/ROMs/{clean_plat}/{upload_path.name}"
                sent = 0
                t_start = time.monotonic()

                async def _file_chunks() -> AsyncIterator[bytes]:
                    nonlocal sent
                    with open(upload_path, "rb") as fh:
                        while True:
                            chunk = fh.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            sent += len(chunk)
                            if progress_cb:
                                elapsed = max(time.monotonic() - t_start, 0.01)
                                progress_cb(sent, total_bytes, (sent / (1024 * 1024)) / elapsed)
                            yield chunk

                put_resp = await client.put(
                    target_url,
                    content=_file_chunks(),
                    headers={"Content-Length": str(total_bytes), "Content-Type": "application/octet-stream"},
                    auth=webdav_auth,
                )
                if put_resp.status_code not in (200, 201, 204):
                    raise RuntimeError(f"WebDAV PUT failed: HTTP {put_resp.status_code}")
                return {
                    "provider": CLOUD_PROVIDER_META["webdav"]["name"],
                    "remote_path": remote_path,
                    "filename": upload_path.name,
                }

            token = str(pcfg.get("access_token") or "").strip()
            if not token and pcfg.get("refresh_token") and _resolve_oauth_client_id(pid, pcfg):
                token = await _refresh_oauth_token(pid, pcfg)
            if not token:
                raise ValueError(f"No API access token configured for {pid}")

            token_box = {"token": token}
            session_uri, chunk_size, remote_path = await _open_cloud_upload_session(
                client, pid, pcfg, token_box, clean_plat, upload_path.name, total_bytes
            )
            sent = 0
            with open(upload_path, "rb") as f:
                while sent < total_bytes:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    t0 = time.monotonic()
                    is_last = (sent + len(chunk)) >= total_bytes
                    sent = await _put_cloud_chunk_with_retry(
                        client, pid, pcfg, token_box, session_uri,
                        chunk, sent, total_bytes, is_final=is_last,
                    )
                    if progress_cb:
                        elapsed = max(time.monotonic() - t0, 0.01)
                        progress_cb(sent, total_bytes, (len(chunk) / (1024 * 1024)) / elapsed)
            if total_bytes > 0 and sent != total_bytes:
                raise RuntimeError(f"Cloud file upload incomplete: sent {sent:,}/{total_bytes:,} bytes")

        return {
            "provider": CLOUD_PROVIDER_META[pid]["name"],
            "remote_path": remote_path,
            "filename": upload_path.name,
        }
    finally:
        if cleanup_temp_zip and cleanup_temp_zip.exists():
            try:
                cleanup_temp_zip.unlink()
            except Exception:
                pass
