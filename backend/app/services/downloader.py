import asyncio
import sys
import shutil
import os
import time
import uuid
import re
import httpx
import subprocess
import urllib.parse
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from ..database import get_db_connection

ACTIVE_TASKS: Dict[str, asyncio.Task] = {}
DOWNLOAD_STATES: Dict[str, Dict[str, Any]] = {}
DOWNLOAD_QUEUE: List[Dict[str, Any]] = []
PART_GROUPS: Dict[str, Dict[str, Any]] = {}
CURRENT_DOWNLOAD_ID: Optional[str] = None
QUEUE_PAUSED: bool = False
QUEUE_EVENT: Optional[asyncio.Event] = None
QUEUE_WORKER_TASK: Optional[asyncio.Task] = None
MAX_FAILOVER_DEPTH = 3

_FAILED_MIRROR_URLS: Dict[str, float] = {}
_FAILED_URL_TTL = 1800.0


class ArchivePlatformMismatchError(ValueError):
    """Raised when an archive's inner contents belong to a different platform than requested."""


class DownloadIntegrityError(ValueError):
    """Raised when a downloaded file is truncated, HTML/error text, or fails container/archive integrity checks."""


def detect_html_or_error_payload(head_bytes: bytes) -> Optional[str]:
    """Detects disguised HTML webpages, XML error bodies, or plaintext CDN errors in downloaded bytes."""
    if not head_bytes:
        return None
    sample = head_bytes[:512].lstrip(b"\xef\xbb\xbf \t\r\n\x00").lower()
    if not sample:
        return None
    starts_markers = (
        (b"<!doctype html", "HTML doctype"),
        (b"<html", "HTML document"),
        (b"<?xml", "XML error document"),
        (b"<head", "HTML head"),
        (b"<body", "HTML body"),
        (b"<script", "HTML script"),
        (b'{"error', "JSON error payload"),
        (b'{"status":"error', "JSON error payload"),
        (b'{"status": "error', "JSON error payload"),
        (b"404 not found", "404 Not Found"),
        (b"403 forbidden", "403 Forbidden"),
        (b"502 bad gateway", "502 Bad Gateway"),
        (b"503 service unavailable", "503 Service Unavailable"),
        (b"access denied", "Access Denied"),
    )
    for prefix, label in starts_markers:
        if sample.startswith(prefix):
            return label
    if b"<html" in sample and (b"<body" in sample or b"<head" in sample or b"<title" in sample):
        return "HTML interstitial page"
    if b"just a moment..." in sample and b"cloudflare" in sample:
        return "Cloudflare challenge page"
    return None


def detect_archive_extension_from_magic(head_bytes: bytes) -> Optional[str]:
    """Identifies ZIP/RAR/7z archive magic bytes when a mirror serves an archive with the wrong extension."""
    if not head_bytes:
        return None
    if head_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return ".zip"
    if head_bytes.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return ".rar"
    if head_bytes.startswith(b"7z\xbc\xaf\x27\x1c"):
        return ".7z"
    return None


def validate_downloaded_file_integrity(
    file_path: Path,
    expected_size: int = 0,
    platform: str = "",
    is_multipart_volume: bool = False,
    expected_ext: Optional[str] = None,
) -> None:
    """
    Verifies byte completeness, rejects disguised HTML/error pages, and validates
    container/ROM magic headers before accepting a download as complete.
    """
    if not file_path.exists() or not file_path.is_file():
        raise DownloadIntegrityError("Downloaded file does not exist on disk")

    file_size = file_path.stat().st_size
    if expected_size > 0 and file_size != expected_size:
        raise DownloadIntegrityError(
            f"Incomplete download: received {file_size:,} of {expected_size:,} bytes"
        )

    ext = (expected_ext if expected_ext is not None else file_path.suffix).lower()
    if ext and not ext.startswith("."):
        ext = f".{ext}"

    is_disc = ext in (".pkg", ".iso", ".wux", ".rvz", ".chd", ".nsp", ".xci", ".nsz", ".nup", ".god")
    if is_disc and file_size < 1_000_000:
        raise DownloadIntegrityError(
            f"Downloaded disc/package file is only {file_size:,} bytes (incomplete or blocked)"
        )
    if file_size < 1024:
        raise DownloadIntegrityError(f"Downloaded file is suspiciously small ({file_size} bytes)")

    with open(file_path, "rb") as fh:
        head = fh.read(512)

    html_reason = detect_html_or_error_payload(head)
    if html_reason:
        raise DownloadIntegrityError(f"Mirror served webpage/error text instead of ROM binary ({html_reason})")

    if is_multipart_volume:
        return

    if ext == ".zip":
        if not head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            raise DownloadIntegrityError("Downloaded ZIP archive has an invalid header")
        import zipfile
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                zf.infolist()
        except Exception as exc:
            raise DownloadIntegrityError(f"Downloaded ZIP archive is corrupt or truncated: {exc}") from exc
    elif ext == ".rar":
        if not head.startswith(b"Rar!"):
            raise DownloadIntegrityError("Downloaded RAR archive has an invalid header")
    elif ext == ".7z":
        if not head.startswith(b"7z\xbc\xaf\x27\x1c"):
            raise DownloadIntegrityError("Downloaded 7z archive has an invalid header")
    elif ext in (".nsp", ".nsz"):
        if head[:4] != b"PFS0":
            raise DownloadIntegrityError(f"Downloaded {ext.upper()} file has invalid PFS0 header")
    elif ext == ".xci":
        if file_size < 0x104:
            raise DownloadIntegrityError("Downloaded XCI image is truncated")
        with open(file_path, "rb") as fh:
            fh.seek(0x100)
            sig = fh.read(4)
        if sig != b"HEAD":
            raise DownloadIntegrityError("Downloaded XCI image has invalid HEAD signature")
    elif ext == ".chd":
        if head[:8] != b"MComprHD":
            raise DownloadIntegrityError("Downloaded CHD image has invalid MComprHD header")
    elif ext == ".rvz":
        if head[:4] != b"RVZ\x01":
            raise DownloadIntegrityError("Downloaded RVZ image has invalid RVZ header")
    elif ext == ".pkg":
        if head[:4] not in (b"\x7fCNT", b"\x7fPKG"):
            raise DownloadIntegrityError("Downloaded PKG file has invalid header")


def mark_url_failed(url: str) -> None:
    clean = (url or "").strip()
    if clean:
        _FAILED_MIRROR_URLS[clean] = time.monotonic()


def is_url_recently_failed(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    ts = _FAILED_MIRROR_URLS.get(clean)
    if ts is None:
        return False
    if (time.monotonic() - ts) < _FAILED_URL_TTL:
        return True
    _FAILED_MIRROR_URLS.pop(clean, None)
    return False

VALID_ROM_EXTS = {
    ".sfc", ".smc", ".nes", ".z64", ".n64", ".v64",
    ".gba", ".gb", ".gbc", ".nds", ".dsi", ".iso", ".chd", ".rvz", ".cso", ".gcm",
    ".pce", ".sms", ".gg", ".a26", ".a78", ".md", ".gen", ".bin", ".cue", ".pbp",
    ".3ds", ".cia", ".vpk", ".pkg", ".nsp", ".xci", ".nsz", ".xcz", ".nup", ".wux", ".wud", ".rpx", ".xbe", ".xex",
    ".dmg", ".exe", ".msi", ".toast", ".img",
}

def _ensure_downloads_cloud_columns() -> None:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cols = {r[1] for r in cursor.execute("PRAGMA table_info(downloads)").fetchall()}
        if "destination_target" not in cols:
            cursor.execute("ALTER TABLE downloads ADD COLUMN destination_target TEXT DEFAULT 'local'")
        if "destination_label" not in cols:
            cursor.execute("ALTER TABLE downloads ADD COLUMN destination_label TEXT DEFAULT 'Local Drive'")
        conn.commit()
        conn.close()
    except Exception as exc:
        print(f"[Downloads Column Migration Note]: {exc}")


def get_download_dir(platform: str = "SNES") -> Path:
    """
    Allocates downloads to the configured ROMs folder (e.g. /Volumes/ROMS or custom user directory).
    """
    from .storage_service import get_roms_dir
    p = get_roms_dir() / platform
    p.mkdir(parents=True, exist_ok=True)
    return p

def get_download_headers(url: str) -> Dict[str, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "*/*"
    }
    try:
        from .mirror_resolver import find_referer_for_url
        matched_referer = find_referer_for_url(url)
    except Exception:
        matched_referer = None

    if matched_referer:
        headers["Referer"] = matched_referer
    else:
        try:
            parsed = urllib.parse.urlparse(url)
            host_low = (parsed.netloc or "").lower()
            if parsed.scheme and parsed.netloc and not host_low.endswith("real-debrid.com"):
                headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
        except Exception:
            pass
    return headers

def _bundle_size(path: Path) -> int:
    """Computes total byte size of all files inside a directory or macOS .app bundle."""
    try:
        return sum(bf.stat().st_size for bf in path.rglob("*") if bf.is_file())
    except Exception:
        return 0


def is_multipart_archive_path(path: Path) -> Tuple[bool, Optional[int]]:
    """Detects split archive volume filenames (.partN.rar, .7z.001, .r00, etc.) and returns (is_multi, vol_number)."""
    name = (path.name if isinstance(path, Path) else str(path)).lower()
    m_part = re.search(r"\.part0*(\d+)\.(?:rar|zip|7z)$", name)
    if m_part:
        return (True, int(m_part.group(1)))
    m_num = re.search(r"\.(?:7z|zip)\.0*(\d{3})$", name)
    if m_num:
        return (True, int(m_num.group(1)))
    m_rar_old = re.search(r"\.r(\d{2})$", name)
    if m_rar_old:
        return (True, int(m_rar_old.group(1)) + 2)
    return (False, None)


def _has_sibling_archive_parts(archive_path: Path) -> bool:
    """Checks whether Volume 2+ of a split archive exists in the same folder before extracting Volume 1."""
    parent = archive_path.parent
    name_low = archive_path.name.lower()
    if re.search(r"\.part0*1\.(?:rar|zip|7z)$", name_low):
        prefix = re.sub(r"\.part0*1\.(?:rar|zip|7z)$", "", name_low)
        ext = Path(name_low).suffix
        for cand in (f"{prefix}.part2{ext}", f"{prefix}.part02{ext}", f"{prefix}.part002{ext}"):
            if (parent / cand).exists():
                return True
        try:
            for p in parent.iterdir():
                pl = p.name.lower()
                if pl.startswith(f"{prefix}.part") and pl.endswith(ext) and pl != name_low:
                    return True
        except Exception:
            pass
        return False

    m_num = re.search(r"(\.(?:7z|zip))\.0*1$", name_low)
    if m_num:
        base_arc = name_low[: -len(m_num.group(0))] + m_num.group(1)
        if (parent / f"{base_arc}.002").exists() or (parent / f"{base_arc}.0002").exists():
            return True
        return False

    if name_low.endswith(".rar"):
        stem = archive_path.stem
        if (parent / f"{stem}.r00").exists() or (parent / f"{stem}.r01").exists():
            return True
    return False


def _is_auto_extract_enabled() -> bool:
    """Reads user's auto_extract preference from SQLite (defaults to True)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'auto_extract'")
        row = cur.fetchone()
        conn.close()
        if row and row["value"] is not None:
            return str(row["value"]).strip().lower() not in ("0", "false", "no", "off")
    except Exception:
        pass
    return True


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


def _abort_part_group(
    part_group_id: str,
    failed_download_id: str,
    failed_part_index: Optional[int],
    reason: str,
) -> int:
    """
    When any part of a multi-part Base Game / DLC / Update set fails, aborts all remaining
    queued siblings in that group and cleans up partial already-downloaded local volume files.
    """
    if not part_group_id:
        return 0
    grp = PART_GROUPS.setdefault(part_group_id, {})
    grp["failed"] = True

    aborted_ids: List[str] = []
    remaining_jobs: List[Dict[str, Any]] = []
    for job in DOWNLOAD_QUEUE:
        if job.get("part_group_id") == part_group_id and job.get("download_id") != failed_download_id:
            aborted_ids.append(job["download_id"])
        else:
            remaining_jobs.append(job)
    DOWNLOAD_QUEUE[:] = remaining_jobs

    short_reason = re.sub(r"\s+", " ", str(reason or "Download failed")).strip()[:120]
    err_msg = (
        f"Skipped automatically: Part {failed_part_index or '?'} failed ({short_reason}). "
        "Incomplete multi-part set prevented."
    )
    for aid in aborted_ids:
        abort_state = {
            "status": "error",
            "speed": "0 MB/s",
            "eta": "Aborted (incomplete parts)",
            "error_message": err_msg,
        }
        if aid in DOWNLOAD_STATES:
            DOWNLOAD_STATES[aid].update(abort_state)
        try:
            update_db_download(aid, abort_state)
        except Exception:
            pass

    for raw_p in list(grp.get("completed_paths") or []):
        try:
            p = Path(raw_p)
            if p.exists() and p.is_file():
                p.unlink(missing_ok=True)
            part_f = p.with_suffix(p.suffix + ".part")
            if part_f.exists():
                part_f.unlink(missing_ok=True)
        except Exception:
            pass

    _sync_queue_positions()
    return len(aborted_ids)


def _safe_extract_zip(
    zip_path: Path,
    extract_dir: Path,
    platform: str = "",
    game_title: str = "",
) -> List[str]:
    """Extracts ZIP members safely with Zip-Slip protection, inner-platform guard, disk-space precheck, and 1 MB streaming."""
    import stat
    import zipfile

    base = extract_dir.resolve()
    base.mkdir(parents=True, exist_ok=True)
    extracted: List[str] = []
    written_files: List[Path] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            safe_members = []
            total_uncompressed = 0
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ValueError(f"Unsafe symlink entry in archive: {info.filename}")
                member_name = info.filename
                if not member_name or member_name.startswith(("/", "\\")) or ".." in Path(member_name).parts:
                    raise ValueError(f"Unsafe traversal path in archive: {member_name}")
                target_path = (base / member_name).resolve()
                if target_path != base and not target_path.is_relative_to(base):
                    raise ValueError(f"Archive entry escapes target directory: {member_name}")
                safe_members.append((info, target_path))
                if not info.is_dir():
                    total_uncompressed += max(0, int(info.file_size or 0))

            if platform:
                from .mirror_resolver import validate_archive_member_names
                ok_plat, plat_reason = validate_archive_member_names(
                    [info.filename for info, _ in safe_members if not info.is_dir()],
                    platform,
                    game_title,
                )
                if not ok_plat:
                    raise ArchivePlatformMismatchError(plat_reason or f"Archive contents conflict with {platform}")

            free_bytes = shutil.disk_usage(str(base)).free
            if free_bytes < total_uncompressed + (256 * 1024 * 1024):
                raise RuntimeError("Insufficient disk space to auto-extract archive")

            for info, target_path in safe_members:
                if info.is_dir():
                    target_path.mkdir(parents=True, exist_ok=True)
                else:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_fh, open(target_path, "wb") as dst_fh:
                        shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                    written_files.append(target_path)
                extracted.append(info.filename)
    except Exception:
        for wf in written_files:
            try:
                if wf.exists() and wf.is_file():
                    wf.unlink(missing_ok=True)
            except Exception:
                pass
        raise
    return extracted


def _resolve_7z_binary() -> str:
    if sys.platform == "win32":
        win_7z = [
            r"C:\OmniVault\bin\7z.exe",
            r"C:\Windows\System32\7z.exe",
            r"C:\Program Files\Python312-arm64\Scripts\7z.exe",
        ]
        return next((c for c in win_7z if os.path.exists(c)), shutil.which("7z.exe") or shutil.which("7z") or "7z")
    return "/opt/homebrew/bin/7z" if os.path.exists("/opt/homebrew/bin/7z") else (shutil.which("7z") or shutil.which("7za") or "7z")


def _list_7z_members(archive_path: Path, resolved_bin: str) -> Tuple[List[str], int]:
    clean_env = _clean_subprocess_env()
    list_res = subprocess.run(
        [resolved_bin, "l", "-slt", "-p", str(archive_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=clean_env,
    )
    if list_res.returncode != 0:
        raise RuntimeError(f"Archive listing failed: {(list_res.stderr or list_res.stdout or '').strip()[:200]}")

    listed_paths: List[str] = []
    total_uncompressed = 0
    for line in list_res.stdout.splitlines():
        if line.startswith("Path = "):
            entry = line[7:].strip()
            if entry == str(archive_path):
                continue
            listed_paths.append(entry)
        elif line.startswith("Size = "):
            sz_raw = line[7:].strip()
            if sz_raw.isdigit():
                total_uncompressed += int(sz_raw)
    return listed_paths, total_uncompressed


def _inspect_archive_members_readonly(archive_path: Path) -> List[str]:
    """Reads member filenames from a local .zip/.7z/.rar archive without extracting it."""
    ext = archive_path.suffix.lower()
    try:
        if ext == ".zip":
            import zipfile
            with zipfile.ZipFile(archive_path, "r") as zf:
                return [i.filename for i in zf.infolist() if not i.is_dir()]
        if ext in (".7z", ".rar"):
            bin_cmd = _resolve_7z_binary()
            resolved_bin = bin_cmd if (bin_cmd and os.path.exists(bin_cmd)) else (shutil.which(bin_cmd or "") or "")
            if not resolved_bin:
                return []
            listed, _ = _list_7z_members(archive_path, resolved_bin)
            return listed
    except Exception:
        pass
    return []


def _safe_extract_7z(
    archive_path: Path,
    extract_dir: Path,
    bin_cmd: str,
    platform: str = "",
    game_title: str = "",
) -> List[str]:
    """Inspects 7z/RAR archive members before non-interactive streaming extraction with platform & disk-space guards."""
    resolved_bin = bin_cmd if (bin_cmd and os.path.exists(bin_cmd)) else (shutil.which(bin_cmd or "") or "")
    if not resolved_bin:
        raise RuntimeError("7z binary not installed")

    base = extract_dir.resolve()
    base.mkdir(parents=True, exist_ok=True)
    clean_env = _clean_subprocess_env()
    raw_listed, total_uncompressed = _list_7z_members(archive_path, resolved_bin)

    listed_paths: List[str] = []
    for entry in raw_listed:
        if entry.startswith(("/", "\\")) or ".." in Path(entry).parts:
            raise ValueError(f"Unsafe traversal path in archive: {entry}")
        target = (base / entry).resolve()
        if target != base and not target.is_relative_to(base):
            raise ValueError(f"Archive entry escapes target directory: {entry}")
        listed_paths.append(entry)

    if platform:
        from .mirror_resolver import validate_archive_member_names
        ok_plat, plat_reason = validate_archive_member_names(listed_paths, platform, game_title)
        if not ok_plat:
            raise ArchivePlatformMismatchError(plat_reason or f"Archive contents conflict with {platform}")

    free_bytes = shutil.disk_usage(str(base)).free
    if free_bytes < total_uncompressed + (256 * 1024 * 1024):
        raise RuntimeError("Insufficient disk space to auto-extract archive")

    pre_existing = {entry for entry in listed_paths if (base / entry).exists()}
    ext_res = subprocess.run(
        [resolved_bin, "x", "-y", "-bd", "-p", f"-o{base}", str(archive_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env=clean_env,
    )
    if ext_res.returncode != 0:
        for entry in listed_paths:
            if entry in pre_existing:
                continue
            cand = (base / entry).resolve()
            if cand != base and cand.is_relative_to(base) and cand.exists() and cand.is_file():
                try:
                    cand.unlink(missing_ok=True)
                except Exception:
                    pass
        raise RuntimeError(f"Extraction failed: {(ext_res.stderr or ext_res.stdout or '').strip()[:200]}")
    return listed_paths


def _cleanup_rejected_archive_volumes(
    archive_path: Path,
    extra_cleanup_volumes: Optional[List[Path]] = None,
    extract_dir: Optional[Path] = None,
) -> None:
    for vol in [archive_path] + list(extra_cleanup_volumes or []):
        try:
            if vol and Path(vol).exists() and Path(vol).is_file():
                Path(vol).unlink(missing_ok=True)
        except Exception:
            pass
    if extract_dir and extract_dir != archive_path.parent:
        try:
            if extract_dir.exists() and extract_dir.is_dir() and not any(extract_dir.iterdir()):
                extract_dir.rmdir()
        except Exception:
            pass


def extract_and_resolve_rom_files(
    archive_path: Path,
    game_title: str = "",
    platform: str = "",
    extra_cleanup_volumes: Optional[List[Path]] = None,
    raise_on_corrupt: bool = False,
) -> List[Path]:
    """
    Safely validates and extracts .zip, .7z, or .rar archives (honoring auto_extract & multi-part readiness)
    and returns ALL extracted playable ROM files or bundles, cleaning up redundant archive volumes.
    """
    try:
        from .mirror_resolver import _platform_conflicts, _stream_part_rank, validate_archive_member_names

        if not archive_path.exists():
            return [archive_path]

        ext = archive_path.suffix.lower()
        if ext not in (".zip", ".7z", ".rar"):
            return [archive_path]

        is_multi, vol_num = is_multipart_archive_path(archive_path)
        if is_multi:
            if vol_num is None or vol_num > 1:
                return [archive_path]
            if not _has_sibling_archive_parts(archive_path):
                return [archive_path]

        if not _is_auto_extract_enabled():
            if platform:
                members = _inspect_archive_members_readonly(archive_path)
                ok_plat, plat_reason = validate_archive_member_names(members, platform, game_title)
                if not ok_plat:
                    _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes)
                    raise ArchivePlatformMismatchError(plat_reason or f"Archive contents conflict with {platform}")
            return [archive_path]

        dest_dir = archive_path.parent
        plat_up = (platform or dest_dir.name or "").upper()
        is_folder_platform = plat_up in ("WINDOWS", "MACOS", "PS5")

        extract_dir = dest_dir / archive_path.stem if is_folder_platform else dest_dir
        if extract_dir != dest_dir:
            extract_dir.mkdir(parents=True, exist_ok=True)

        extracted_successfully = False
        extracted_rel_paths: List[str] = []
        if ext == ".zip":
            try:
                extracted_rel_paths = _safe_extract_zip(archive_path, extract_dir, platform=platform, game_title=game_title)
                extracted_successfully = True
            except ArchivePlatformMismatchError:
                _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes, extract_dir)
                raise
            except Exception as ze:
                import zipfile
                import zlib
                ze_low = str(ze).lower()
                is_zip_corrupt = isinstance(ze, (zipfile.BadZipFile, zlib.error, EOFError)) or any(
                    tok in ze_low for tok in ("bad crc", "corrupt", "not a zip", "truncated", "unexpected end")
                )
                print(f"[AutoExtract Zip Error] {ze}")
                if raise_on_corrupt and is_zip_corrupt:
                    _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes, extract_dir)
                    raise DownloadIntegrityError(f"Corrupt or incomplete ZIP archive: {ze}") from ze
        elif ext in (".7z", ".rar"):
            try:
                cmd = _resolve_7z_binary()
                extracted_rel_paths = _safe_extract_7z(archive_path, extract_dir, cmd, platform=platform, game_title=game_title)
                extracted_successfully = True
            except ArchivePlatformMismatchError:
                _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes, extract_dir)
                raise
            except Exception as se:
                se_low = str(se).lower()
                non_corrupt_markers = ("7z binary not installed", "insufficient disk space", "wrong password", "password", "encrypted")
                print(f"[AutoExtract 7z/rar Error] {se}")
                if raise_on_corrupt and not any(tok in se_low for tok in non_corrupt_markers):
                    _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes, extract_dir)
                    raise DownloadIntegrityError(f"Corrupt or incomplete archive extraction: {se}") from se

        if not extracted_successfully:
            return [archive_path]

        candidates: List[Tuple[Path, int]] = []
        seen_resolved: set = set()
        scan_root = extract_dir if is_folder_platform else dest_dir

        for rel in extracted_rel_paths:
            p = (extract_dir / rel).resolve()
            if not p.exists():
                continue
            if p.is_file() and p.suffix.lower() in VALID_ROM_EXTS and not p.name.endswith(".part"):
                if platform and _platform_conflicts(p.name, platform, query_title=game_title):
                    continue
                if str(p) not in seen_resolved:
                    seen_resolved.add(str(p))
                    candidates.append((p, p.stat().st_size))

        if not candidates:
            now = time.time()
            try:
                for f in scan_root.rglob("*"):
                    if any(parent.suffix.lower() == ".app" for parent in f.parents):
                        continue
                    if plat_up == "MACOS" and f.is_dir() and f.suffix.lower() == ".app":
                        if f.stat().st_mtime > now - 600:
                            candidates.append((f, _bundle_size(f)))
                    elif f.is_file() and f.suffix.lower() in VALID_ROM_EXTS and not f.name.endswith(".part"):
                        if f.stat().st_mtime > now - 600 and f != archive_path:
                            if platform and _platform_conflicts(f.name, platform, query_title=game_title):
                                continue
                            candidates.append((f, f.stat().st_size))
            except Exception as e:
                print(f"[Scan Extracted ROM Error]: {e}")

        if candidates:
            candidates.sort(key=lambda c: (_stream_part_rank(c[0].name, "", c[0].name), -c[1], c[0].name.lower()))
            resolved_paths = [c[0] for c in candidates]
            if all(p != archive_path and p.suffix.lower() not in (".zip", ".7z", ".rar") for p in resolved_paths):
                _cleanup_rejected_archive_volumes(archive_path, extra_cleanup_volumes)
            return resolved_paths

        if is_folder_platform:
            try:
                if any(f.is_file() for f in extract_dir.rglob("*")):
                    return [extract_dir]
            except Exception:
                pass
    except (ArchivePlatformMismatchError, DownloadIntegrityError):
        raise
    except Exception as exc:
        print(f"[AutoExtract Fatal Guard]: {exc}")

    return [archive_path]


def extract_and_resolve_rom_file(archive_path: Path, game_title: str = "", platform: str = "") -> Path:
    """Compatibility wrapper returning the primary playable ROM/game file from extract_and_resolve_rom_files."""
    files = extract_and_resolve_rom_files(archive_path, game_title, platform)
    return files[0] if files else archive_path

async def _finalize_cloud_api_uploads_if_needed(
    download_id: str,
    rom_paths: List[Path],
    platform: str,
    dest_meta: Optional[Dict[str, Any]],
    staging_cleanup_dirs: Optional[List[Path]] = None,
) -> Tuple[str, str]:
    """
    If the queued destination is a Cloud REST API target (Google Drive / OneDrive / WebDAV),
    uploads ALL resolved ROM/Update/DLC files sequentially and cleans up staging files.
    Returns (primary_remote_path, display_filename).
    """
    valid_paths = [p for p in rom_paths if p is not None and p.exists()]
    if not valid_paths:
        return ("", "")

    display_name = (
        valid_paths[0].name
        if len(valid_paths) == 1
        else f"{valid_paths[0].name} (+{len(valid_paths) - 1} files)"
    )

    if not dest_meta or dest_meta.get("mode") != "api":
        return (str(valid_paths[0]), display_name)

    target_id = dest_meta.get("target_id", "")
    target_label = dest_meta.get("target_label") or "Cloud Drive"
    from .cloud_storage_service import upload_file_to_cloud_api

    remote_paths: List[str] = []
    total_files = len(valid_paths)

    for idx, rom_path in enumerate(valid_paths, start=1):
        last_emit = 0.0
        file_prefix = f"[{idx}/{total_files}] " if total_files > 1 else ""

        def on_upload_progress(sent: int, total: int, speed_mbps: float) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if now - last_emit < 0.4 and sent < total:
                return
            last_emit = now
            pct = min(99.9, round((sent / max(total, 1)) * 100.0, 1))
            st = {
                "status": "downloading",
                "progress": pct,
                "downloaded_bytes": sent,
                "total_bytes": total,
                "speed": f"☁️ {speed_mbps:.1f} MB/s",
                "eta": f"Uploading {file_prefix}{rom_path.name} → {target_label}...",
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(st)
            update_db_download(download_id, st)

        init_up = {
            "status": "downloading",
            "progress": 0.0,
            "speed": f"☁️ Connecting {target_label}...",
            "eta": f"Uploading {file_prefix}{rom_path.name} → {target_label}...",
        }
        if download_id in DOWNLOAD_STATES:
            DOWNLOAD_STATES[download_id].update(init_up)
        update_db_download(download_id, init_up)

        upload_res = await upload_file_to_cloud_api(
            provider_id=target_id,
            local_path=rom_path,
            platform=platform,
            progress_cb=on_upload_progress,
        )
        remote_paths.append(upload_res.get("remote_path") or f"{target_label}/{platform}/{rom_path.name}")

        if dest_meta.get("delete_local_after_upload") and rom_path.exists():
            try:
                if rom_path.is_dir():
                    shutil.rmtree(rom_path, ignore_errors=True)
                else:
                    rom_path.unlink(missing_ok=True)
            except Exception as exc:
                print(f"[Cloud Staging Cleanup Note]: {exc}")

    if dest_meta.get("delete_local_after_upload") and staging_cleanup_dirs:
        for clean_dir in staging_cleanup_dirs:
            try:
                if clean_dir.exists() and clean_dir.is_dir():
                    shutil.rmtree(clean_dir, ignore_errors=True)
            except Exception:
                pass

    return (remote_paths[0], display_name)


async def _finalize_cloud_api_upload_if_needed(
    download_id: str,
    final_rom_path: Path,
    platform: str,
    dest_meta: Optional[Dict[str, Any]],
) -> str:
    remote_path, _ = await _finalize_cloud_api_uploads_if_needed(
        download_id=download_id,
        rom_paths=[final_rom_path],
        platform=platform,
        dest_meta=dest_meta,
    )
    return remote_path or str(final_rom_path)


def _is_valid_failover_candidate(
    mirror: Dict[str, Any],
    platform: str,
    game_title: str,
    expected_role: str,
    seen_urls: set,
) -> bool:
    """
    Strictly validates failover candidates so a failing Base Game never falls back
    to Update-only/DLC patches or wrong-platform PC/console archives.
    """
    cand_url = str(mirror.get("direct_url") or "").strip()
    if not cand_url or cand_url in seen_urls or is_url_recently_failed(cand_url):
        return False
    if "filecrypt.cc" in cand_url.lower():
        return False

    from .mirror_resolver import _infer_release_role, _platform_conflicts

    combined_meta = " ".join(
        str(x or "")
        for x in (
            mirror.get("title"),
            mirror.get("filename"),
            mirror.get("source_name"),
            mirror.get("page_url"),
            cand_url,
        )
    )
    if _platform_conflicts(combined_meta, platform, query_title=game_title):
        return False

    cand_role = str(
        mirror.get("release_role")
        or _infer_release_role(
            str(mirror.get("title") or ""),
            str(mirror.get("source_name") or ""),
            str(mirror.get("filename") or ""),
        )
    ).strip().lower()
    eff_expected = (expected_role or "base").strip().lower()
    if cand_role != eff_expected:
        return False
    return True


async def download_torrent_worker(
    download_id: str,
    magnet_or_torrent: str,
    dest_dir: Path,
    game_title: str = "",
    platform: str = "",
    dest_meta: Optional[Dict[str, Any]] = None,
    tried_urls: Optional[set] = None,
    failover_depth: int = 0,
    game_id: str = "",
    expected_role: Optional[str] = None,
    allow_failover: bool = True,
    part_group_id: Optional[str] = None,
    part_index: Optional[int] = None,
    part_total: Optional[int] = None,
):
    """
    Native BitTorrent Downloader using aria2c with automatic public DHT, trackers,
    progress parsing, auto-extraction, multi-file Real-Debrid & P2P support, and strict failover.
    """
    proc = None
    seen_urls = set(tried_urls or ())
    if magnet_or_torrent:
        seen_urls.add(magnet_or_torrent)
    try:
        from .cloud_storage_service import CloudUploadFatalError, resolve_safe_cloud_filename
        from .mirror_resolver import _infer_release_role, _platform_conflicts, _stream_part_rank
        from .realdebrid_service import is_realdebrid_active, resolve_magnet_files
        from .torrent_policy import check_torrent_download_allowed, get_torrent_mode

        eff_role = expected_role or _infer_release_role(game_title, "", magnet_or_torrent)
        rd_active = is_realdebrid_active()
        ok_tor, deny_msg = check_torrent_download_allowed(rd_active)
        if not ok_tor:
            raise ValueError(deny_msg)

        if rd_active and magnet_or_torrent.startswith("magnet:"):
            rd_state = {
                "status": "downloading",
                "progress": 0.0,
                "speed": "Checking Real-Debrid cache...",
                "eta": "Resolving...",
                "downloaded_bytes": 0,
                "total_bytes": 0,
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(rd_state)
            update_db_download(download_id, rd_state)
            rd_files = await resolve_magnet_files(magnet_or_torrent)
            if rd_files:
                filtered_rd = [
                    fe for fe in rd_files
                    if not _platform_conflicts(
                        f"{fe.get('original_path') or ''} {fe.get('filename') or ''}",
                        platform,
                        query_title=game_title,
                    )
                ]
                if not filtered_rd:
                    raise ValueError(f"Magnet contents conflict with target platform {platform}")
                rd_files = filtered_rd
                target_id = dest_meta.get("target_id") if dest_meta else None
                base_clean_title = re.sub(r"\s*\[(Base|Update|DLC|Backport)(?:\s+Part\s+\d+)?\]$", "", game_title or "").strip() or (game_title or "ROM")

                # Assign atomic part_group_id when a Real-Debrid magnet contains split archive parts in the same role
                role_part_groups: Dict[str, List[int]] = {}
                for f_idx, f_entry in enumerate(rd_files):
                    f_name = os.path.basename(f_entry.get("original_path") or f_entry.get("filename") or "")
                    is_mp, _ = is_multipart_archive_path(Path(f_name))
                    if is_mp:
                        f_role = str(f_entry.get("release_role") or "base").lower()
                        role_part_groups.setdefault(f_role, []).append(f_idx)
                rd_group_meta: Dict[int, Tuple[str, int, int]] = {}
                for f_role, idxs in role_part_groups.items():
                    if len(idxs) > 1:
                        gid_pg = f"pg-{uuid.uuid4().hex[:8]}-{f_role}"
                        PART_GROUPS[gid_pg] = {"failed": False, "completed_paths": [], "total": len(idxs)}
                        for p_i, orig_i in enumerate(idxs, start=1):
                            rd_group_meta[orig_i] = (gid_pg, p_i, len(idxs))

                for extra_idx, extra_file in enumerate(rd_files[1:]):
                    extra_url = str(extra_file.get("download") or "").strip()
                    if not extra_url or extra_url in seen_urls:
                        continue
                    extra_role = str(extra_file.get("release_role") or "base").lower()
                    role_tag = (
                        "Update" if extra_role == "update"
                        else ("DLC" if extra_role == "dlc"
                        else ("Backport" if extra_role == "backport" else f"Part {extra_idx + 2}"))
                    )
                    orig_extra_name = os.path.basename(extra_file.get("original_path") or "") or f"{base_clean_title}_{role_tag}.nsp"
                    rd_extra_name = str(extra_file.get("filename") or "").strip()
                    safe_extra_name = resolve_safe_cloud_filename(
                        orig_extra_name,
                        f'filename="{rd_extra_name}"' if rd_extra_name else "",
                        extra_url,
                        platform,
                    )
                    pg_meta = rd_group_meta.get(extra_idx + 1)
                    queue_download(
                        game_id=game_id or "",
                        game_title=f"{base_clean_title} [{role_tag}]",
                        platform=platform,
                        url=extra_url,
                        filename=safe_extra_name,
                        download_type="direct",
                        destination_target=target_id,
                        insert_at_index=extra_idx,
                        expected_role=extra_role,
                        allow_failover=False,
                        part_group_id=pg_meta[0] if pg_meta else None,
                        part_index=pg_meta[1] if pg_meta else None,
                        part_total=pg_meta[2] if pg_meta else None,
                    )

                primary_file = rd_files[0]
                rd_dl = primary_file["download"]
                if rd_dl not in seen_urls and failover_depth < MAX_FAILOVER_DEPTH:
                    orig_rd_name = os.path.basename(primary_file.get("original_path") or "") or (f"{game_title}.zip" if game_title else "rom_archive.zip")
                    rd_api_name = str(primary_file.get("filename") or "").strip()
                    rd_name = resolve_safe_cloud_filename(
                        orig_rd_name,
                        f'filename="{rd_api_name}"' if rd_api_name else "",
                        rd_dl,
                        platform,
                    )
                    rd_dest = dest_dir / rd_name
                    seen_urls.add(rd_dl)
                    prim_pg = rd_group_meta.get(0)
                    print(f"[Real-Debrid] Resolved cached magnet ({len(rd_files)} file(s)) -> {rd_name}")
                    return await download_file_worker(
                        download_id,
                        rd_dl,
                        rd_dest,
                        game_title=game_title,
                        platform=platform,
                        dest_meta=dest_meta,
                        tried_urls=seen_urls,
                        failover_depth=failover_depth + 1,
                        expected_role=primary_file.get("release_role") or eff_role,
                        allow_failover=False if prim_pg else allow_failover,
                        part_group_id=prim_pg[0] if prim_pg else part_group_id,
                        part_index=prim_pg[1] if prim_pg else part_index,
                        part_total=prim_pg[2] if prim_pg else part_total,
                    )
        if get_torrent_mode() == "rd_only":
            raise ValueError("Torrent Mode is set to Real-Debrid Only and this magnet is not cached on Real-Debrid — P2P download blocked.")

        if sys.platform == "win32":
            win_candidates = [
                r"C:\OmniVault\bin\aria2c.exe",
                r"C:\Windows\System32\aria2c.exe",
                r"C:\Program Files\Python312-arm64\Scripts\aria2c.exe"
            ]
            aria2_bin = next((c for c in win_candidates if os.path.exists(c)), shutil.which("aria2c.exe") or shutil.which("aria2c") or "aria2c")
        else:
            aria2_bin = "/opt/homebrew/bin/aria2c" if os.path.exists("/opt/homebrew/bin/aria2c") else "aria2c"
        
        state = {
            "status": "downloading",
            "progress": 0.0,
            "speed": "Connecting to peers...",
            "eta": "Connecting...",
            "downloaded_bytes": 0,
            "total_bytes": 0
        }
        DOWNLOAD_STATES[download_id].update(state)
        update_db_download(download_id, state)
        
        dest_dir.mkdir(parents=True, exist_ok=True)
        
        trackers = [
            "udp://tracker.opentrackr.org:1337/announce",
            "udp://open.tracker.cl:1337/announce",
            "udp://tracker.openbittorrent.com:6969/announce",
            "udp://opentracker.i2p.rocks:6969/announce",
            "udp://tracker.torrent.eu.org:451/announce",
            "udp://open.stealth.si:80/announce",
            "udp://explodie.org:6969/announce"
        ]
        tracker_arg = f"--bt-tracker={','.join(trackers)}"

        cmd = [
            aria2_bin,
            f"--dir={dest_dir}",
            "--seed-time=0",
            "--bt-stop-timeout=60",
            "--file-allocation=none",
            "--summary-interval=1",
            "--max-connection-per-server=16",
            "--enable-dht=true",
            "--dht-entry-point=dht.transmissionbt.com:6881",
            "--dht-entry-point6=dht.transmissionbt.com:6881",
            "--bt-enable-lpd=true",
            "--follow-torrent=mem",
            "--check-integrity=true",
            tracker_arg,
            magnet_or_torrent
        ]
        
        existing_files = set()
        try:
            existing_files = set(dest_dir.rglob("*"))
        except Exception:
            pass

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
        )
        
        last_update = time.time()
        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", errors="replace")
            
            # Check if paused or cancelled
            if download_id in DOWNLOAD_STATES and DOWNLOAD_STATES[download_id].get("status") == "paused":
                proc.terminate()
                return
                
            m_pct = re.search(r"\((\d+)%\)", line)
            m_spd = re.search(r"DL:([^\s\]]+)", line)
            m_eta = re.search(r"ETA:([^\s\]]+)", line)
            m_peers = re.search(r"CN:(\d+)", line)
            
            now = time.time()
            if now - last_update >= 0.5:
                prog = float(m_pct.group(1)) if m_pct else DOWNLOAD_STATES[download_id].get("progress", 0.0)
                speed_str = m_spd.group(1) if m_spd else ("Connecting to peers..." if not m_pct else "Downloading")
                eta_str = m_eta.group(1) if m_eta else ""
                
                if m_peers and not m_pct:
                    speed_str = f"Connecting (Peers: {m_peers.group(1)})"
                
                cur_state = {
                    "status": "downloading",
                    "progress": prog,
                    "speed": f"{speed_str}/s" if (speed_str.endswith("B") or speed_str.endswith("b")) else speed_str,
                    "eta": eta_str
                }
                DOWNLOAD_STATES[download_id].update(cur_state)
                update_db_download(download_id, cur_state)
                last_update = now
                
        await proc.wait()
        if proc.returncode == 0:
            # Identify ALL downloaded/extracted ROM files (e.g., Base + Update + DLC in a Switch folder)
            resolved_files: List[Path] = []
            cleanup_subdirs: List[Path] = []
            try:
                now = time.time()
                plat_up = (platform or dest_dir.name or "").upper()
                resolved_from_archives: List[Path] = []
                # 1. First extract any new archive files (.zip, .7z, .rar)
                new_archives = [
                    f for f in dest_dir.rglob("*")
                    if f.is_file()
                    and f.suffix.lower() in (".zip", ".7z", ".rar")
                    and not Path(str(f) + ".aria2").exists()
                    and (f not in existing_files or f.stat().st_mtime > now - 600)
                ]
                if new_archives:
                    ext_state = {"status": "downloading", "speed": "0 MB/s", "eta": "Extracting archive..."}
                    if download_id in DOWNLOAD_STATES:
                        DOWNLOAD_STATES[download_id].update(ext_state)
                    update_db_download(download_id, ext_state)
                for arc in new_archives:
                    sibling_vols = [a for a in new_archives if a != arc and a.parent == arc.parent and is_multipart_archive_path(a)[0]]
                    resolved_from_archives.extend(
                        await asyncio.to_thread(
                            extract_and_resolve_rom_files, arc, game_title, platform, sibling_vols or None, True
                        )
                    )

                # 2. Collect ALL newly downloaded/extracted playable ROM files or .app bundles
                candidates = []
                seen_cand_paths: set = set()
                for f in dest_dir.rglob("*"):
                    if f.is_dir() and f not in existing_files:
                        cleanup_subdirs.append(f)
                    if any(parent.suffix.lower() == ".app" for parent in f.parents):
                        continue
                    is_new = f not in existing_files or f.stat().st_mtime > now - 600
                    if not is_new:
                        continue
                    if f.is_file() and Path(str(f) + ".aria2").exists():
                        continue
                    if plat_up == "MACOS" and f.is_dir() and f.suffix.lower() == ".app":
                        seen_cand_paths.add(str(f))
                        candidates.append((f, _bundle_size(f)))
                    elif f.is_file() and f.suffix.lower() in VALID_ROM_EXTS and not f.name.endswith(".part"):
                        seen_cand_paths.add(str(f))
                        candidates.append((f, f.stat().st_size))

                for rp in resolved_from_archives:
                    if rp.exists() and str(rp) not in seen_cand_paths:
                        seen_cand_paths.add(str(rp))
                        sz = _bundle_size(rp) if rp.is_dir() else rp.stat().st_size
                        candidates.append((rp, sz))

                if candidates:
                    candidates.sort(key=lambda c: (_stream_part_rank(c[0].name, "", c[0].name), -c[1], c[0].name.lower()))
                    resolved_files = [c[0] for c in candidates]
                elif any(f.is_file() and f.name.endswith(".aria2") and f not in existing_files for f in dest_dir.rglob("*")):
                    raise DownloadIntegrityError("BitTorrent transfer incomplete (.aria2 control files remain)")
            except (ArchivePlatformMismatchError, DownloadIntegrityError):
                raise
            except Exception as se:
                print(f"[Torrent Scan Error]: {se}")

            upload_targets = resolved_files if resolved_files else [dest_dir]
            final_dest, display_fname = await _finalize_cloud_api_uploads_if_needed(
                download_id,
                upload_targets,
                platform,
                dest_meta,
                staging_cleanup_dirs=cleanup_subdirs,
            )
            final_fname = display_fname or (f"{game_title}.zip" if game_title else "ROM Archive")
            final_dest = final_dest or str(dest_dir)
            eta_label = (
                f"Saved to {dest_meta['target_label']}"
                if (dest_meta and dest_meta.get("target_id") != "local")
                else "Complete"
            )

            final_state = {
                "status": "completed",
                "progress": 100.0,
                "speed": "0 MB/s",
                "eta": eta_label,
                "filename": final_fname,
                "destination_path": final_dest
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(final_state)
            update_db_download(download_id, final_state)
            try:
                from ..routers.downloads import invalidate_installed_cache
                invalidate_installed_cache()
            except Exception:
                pass
            return
        else:
            raise Exception(f"aria2c exited with code {proc.returncode}")
            
    except asyncio.CancelledError:
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        if download_id in DOWNLOAD_STATES:
            state = {"status": "paused", "speed": "0 MB/s"}
            DOWNLOAD_STATES[download_id].update(state)
            update_db_download(download_id, state)
        return
    except Exception as e:
        print(f"[Torrent Downloader Error]: {e}")
        mark_url_failed(magnet_or_torrent)
        from .cloud_storage_service import CloudUploadFatalError
        from .mirror_resolver import _infer_release_role, _stream_part_rank

        eff_role = expected_role or _infer_release_role(game_title, "", magnet_or_torrent)
        if allow_failover and not isinstance(e, CloudUploadFatalError) and failover_depth < MAX_FAILOVER_DEPTH and game_title and platform:
            try:
                from .mirror_resolver import mirror_resolver
                mirrors = await mirror_resolver.get_rom_mirrors(game_title, platform)
                direct_candidates = [
                    m for m in mirrors
                    if m.get("is_direct")
                    and not str(m.get("direct_url") or "").startswith("magnet:")
                    and _is_valid_failover_candidate(m, platform, game_title, eff_role, seen_urls)
                ]
                direct_candidates.sort(
                    key=lambda m: (
                        _stream_part_rank(m.get("title", ""), m.get("source_name", ""), m.get("filename", "")),
                        not bool(m.get("speed_verified")),
                        int(m.get("rank") or 999),
                    )
                )
                if direct_candidates:
                    cand = direct_candidates[0]
                    working_url = cand["direct_url"]
                    raw_fn = os.path.basename(str(cand.get("filename") or "")) or f"{game_title}.zip"
                    safe_fn = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw_fn).strip(" .") or "rom_archive.zip"
                    dest_path = dest_dir / safe_fn
                    seen_urls.add(working_url)
                    print(f"[Torrent Failover] Falling back to direct CDN ({eff_role}): {working_url}")
                    return await download_file_worker(
                        download_id,
                        working_url,
                        dest_path,
                        game_title=game_title,
                        platform=platform,
                        dest_meta=dest_meta,
                        tried_urls=seen_urls,
                        failover_depth=failover_depth + 1,
                        expected_role=eff_role,
                        allow_failover=allow_failover,
                    )
            except Exception as fe:
                print(f"[Torrent Failover Error]: {fe}")

        if part_group_id:
            _abort_part_group(part_group_id, download_id, part_index, str(e))

        error_state = {
            "status": "error",
            "error_message": str(e) if isinstance(e, CloudUploadFatalError) else f"Torrent download failed: {str(e)}",
            "speed": "0 MB/s"
        }
        if download_id in DOWNLOAD_STATES:
            DOWNLOAD_STATES[download_id].update(error_state)
        update_db_download(download_id, error_state)

async def download_file_worker(
    download_id: str,
    url: str,
    dest_path: Path,
    game_title: str = "",
    platform: str = "",
    dest_meta: Optional[Dict[str, Any]] = None,
    tried_urls: Optional[set] = None,
    failover_depth: int = 0,
    expected_role: Optional[str] = None,
    allow_failover: bool = True,
    part_group_id: Optional[str] = None,
    part_index: Optional[int] = None,
    part_total: Optional[int] = None,
):
    temp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    downloaded = 0
    total_size = 0
    seen_urls = set(tried_urls or ())
    orig_url = url
    if orig_url:
        seen_urls.add(orig_url)
    
    try:
        if not url:
            raise ValueError("No primary URL configured — resolving live mirror")

        from .cloud_storage_service import resolve_safe_cloud_filename
        from .realdebrid_service import is_realdebrid_active, is_hoster_url, unrestrict_link
        if is_realdebrid_active() and is_hoster_url(url):
            rd_state = {
                "status": "downloading",
                "progress": 0.0,
                "speed": "Unrestricting via Real-Debrid...",
                "eta": "Resolving...",
                "downloaded_bytes": downloaded,
                "total_bytes": 0,
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(rd_state)
            update_db_download(download_id, rd_state)
            rd_res = await unrestrict_link(url)
            if rd_res and rd_res.get("download"):
                from .mirror_resolver import _platform_conflicts
                rd_real_name = str(rd_res.get("filename") or "").strip()
                if rd_real_name and _platform_conflicts(rd_real_name, platform, query_title=game_title):
                    raise ValueError(f"Real-Debrid returned wrong-platform file '{rd_real_name}' for {platform}")
                url = rd_res["download"]
                seen_urls.add(url)
                if rd_real_name:
                    safe_name = resolve_safe_cloud_filename(
                        dest_path.name,
                        f'filename="{rd_real_name}"',
                        url,
                        platform,
                    )
                    if safe_name:
                        dest_path = dest_path.parent / safe_name
                        temp_path = dest_path.with_suffix(dest_path.suffix + ".part")
                print(f"[Real-Debrid] Unrestricted hoster link -> {dest_path.name}")

        # ZERO-LOCAL-DISK DIRECT RAM-TO-CLOUD STREAMING (Google Drive / OneDrive API Mode)
        if dest_meta and dest_meta.get("mode") == "api":
            from .cloud_storage_service import stream_url_to_cloud_api

            target_label = dest_meta.get("target_label") or "Cloud Drive"
            last_emit = 0.0

            def _on_stream_progress(sent: int, total: int, speed_mbps: float) -> None:
                nonlocal last_emit
                now_m = time.monotonic()
                if now_m - last_emit < 0.35 and (total <= 0 or sent < total):
                    return
                last_emit = now_m
                pct = 0.0 if total <= 0 else min(99.9, round((sent / total) * 100.0, 1))
                if total > 0 and speed_mbps > 0:
                    rem_b = max(0, total - sent)
                    eta_s = int(rem_b / max(speed_mbps * 1024 * 1024, 1))
                    eta_txt = f"{eta_s}s" if eta_s < 60 else f"{eta_s // 60}m {eta_s % 60}s"
                    eta_disp = f"Direct → {target_label} ({eta_txt})"
                else:
                    eta_disp = f"Direct → {target_label} (Streaming...)"
                st = {
                    "status": "downloading",
                    "progress": pct,
                    "downloaded_bytes": sent,
                    "total_bytes": total,
                    "speed": f"☁️ {speed_mbps:.1f} MB/s",
                    "eta": eta_disp,
                }
                if download_id in DOWNLOAD_STATES:
                    DOWNLOAD_STATES[download_id].update(st)
                update_db_download(download_id, st)

            init_cloud = {
                "status": "downloading",
                "progress": 0.0,
                "speed": f"☁️ Streaming → {target_label}...",
                "eta": "0 Local Disk...",
                "downloaded_bytes": 0,
                "total_bytes": 0,
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(init_cloud)
            update_db_download(download_id, init_cloud)

            stream_res = await stream_url_to_cloud_api(
                provider_id=dest_meta["target_id"],
                source_url=url,
                request_headers=get_download_headers(url),
                fallback_filename=dest_path.name,
                platform=platform,
                game_title=game_title,
                progress_cb=_on_stream_progress,
                is_paused_cb=lambda: bool(download_id in DOWNLOAD_STATES and DOWNLOAD_STATES[download_id].get("status") == "paused"),
            )
            if stream_res.get("status") == "paused":
                return

            done_state = {
                "status": "completed",
                "progress": 100.0,
                "downloaded_bytes": stream_res.get("total_bytes", 0),
                "total_bytes": stream_res.get("total_bytes", 0),
                "speed": "0 MB/s",
                "eta": f"Streamed to {target_label} (0 Local Disk)",
                "filename": stream_res.get("filename") or dest_path.name,
                "destination_path": stream_res.get("remote_path") or f"{target_label}:/OmniVault/ROMs/{platform}/{dest_path.name}",
            }
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(done_state)
            update_db_download(download_id, done_state)
            return

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Never resume Mirror 2 on top of Mirror 1's partial file during failover
        if failover_depth > 0 and temp_path.exists():
            temp_path.unlink(missing_ok=True)

        state = {
            "status": "downloading",
            "progress": 0.0,
            "speed": "Connecting to mirror...",
            "eta": "Starting...",
            "downloaded_bytes": downloaded,
            "total_bytes": 0
        }
        DOWNLOAD_STATES[download_id].update(state)
        update_db_download(download_id, state)

        # Check existing bytes if resuming
        if temp_path.exists():
            downloaded = temp_path.stat().st_size

        dl_timeout = httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=30.0)
        max_reconnects = 6
        reconnects = 0
        adopted_cd = False

        async with httpx.AsyncClient(timeout=dl_timeout, follow_redirects=True) as client:
            while True:
                headers = get_download_headers(url)
                if downloaded > 0:
                    headers["Range"] = f"bytes={downloaded}-"

                try:
                    async with client.stream("GET", url, headers=headers) as response:
                        if response.status_code == 416 and downloaded > 0:
                            temp_path.unlink(missing_ok=True)
                            downloaded = 0
                            total_size = 0
                            if reconnects >= max_reconnects:
                                raise RuntimeError("HTTP 416 Range Not Satisfiable")
                            reconnects += 1
                            continue

                        if response.status_code not in (200, 206):
                            raise RuntimeError(f"HTTP {response.status_code}")

                        c_type = response.headers.get("Content-Type", "").lower()
                        if any(h in c_type for h in ("text/html", "text/xml", "application/xhtml+xml")):
                            raise ValueError(f"Target mirror returned HTML webpage ({c_type}) instead of binary ROM stream")

                        if not adopted_cd and downloaded == 0:
                            adopted_cd = True
                            cd = response.headers.get("Content-Disposition") or ""
                            if cd:
                                safe_cd_name = resolve_safe_cloud_filename(dest_path.name, cd, url, platform)
                                if safe_cd_name and safe_cd_name != dest_path.name:
                                    from .mirror_resolver import _platform_conflicts
                                    if _platform_conflicts(safe_cd_name, platform, query_title=game_title):
                                        raise ValueError(f"Mirror returned wrong-platform file '{safe_cd_name}' for {platform}")
                                    old_temp = temp_path
                                    dest_path = dest_path.parent / safe_cd_name
                                    temp_path = dest_path.with_suffix(dest_path.suffix + ".part")
                                    if old_temp != temp_path and old_temp.exists():
                                        old_temp.unlink(missing_ok=True)

                        raw_cl = response.headers.get("Content-Length") or ""
                        resp_cl = int(raw_cl) if raw_cl.isdigit() else 0

                        if response.status_code == 200:
                            # Server ignored Range and sent from byte 0 — overwrite cleanly instead of appending
                            downloaded = 0
                            mode = "wb"
                            if resp_cl > 0:
                                total_size = resp_cl
                        else:
                            c_range = response.headers.get("Content-Range") or ""
                            m_cr = re.search(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", c_range, re.IGNORECASE)
                            if m_cr:
                                range_start = int(m_cr.group(1))
                                if downloaded > 0 and range_start != downloaded:
                                    temp_path.unlink(missing_ok=True)
                                    downloaded = 0
                                    total_size = 0
                                    reconnects += 1
                                    if reconnects > max_reconnects:
                                        raise DownloadIntegrityError("Mirror returned mismatched Content-Range offset")
                                    continue
                                if m_cr.group(3).isdigit():
                                    total_size = int(m_cr.group(3))
                                elif resp_cl > 0:
                                    total_size = downloaded + resp_cl
                            elif resp_cl > 0 and total_size <= 0:
                                total_size = downloaded + resp_cl
                            mode = "ab" if downloaded > 0 else "wb"

                        wrote_first_chunk = downloaded > 0
                        with open(temp_path, mode) as f:
                            last_update = time.time()
                            bytes_since_update = 0

                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                if download_id in DOWNLOAD_STATES and DOWNLOAD_STATES[download_id].get("status") == "paused":
                                    return
                                if not chunk:
                                    continue
                                if not wrote_first_chunk:
                                    wrote_first_chunk = True
                                    html_reason = detect_html_or_error_payload(chunk)
                                    if html_reason:
                                        f.close()
                                        temp_path.unlink(missing_ok=True)
                                        raise DownloadIntegrityError(
                                            f"Mirror served webpage/error text instead of ROM binary ({html_reason})"
                                        )

                                f.write(chunk)
                                downloaded += len(chunk)
                                bytes_since_update += len(chunk)

                                now = time.time()
                                if now - last_update >= 0.5:
                                    elapsed = now - last_update
                                    speed_bps = bytes_since_update / elapsed
                                    speed_mb = speed_bps / (1024 * 1024)
                                    progress = min(99.9, round((downloaded / total_size) * 100, 1)) if total_size > 0 else 0.0

                                    remaining_bytes = max(0, total_size - downloaded) if total_size > 0 else 0
                                    eta_secs = int(remaining_bytes / speed_bps) if (speed_bps > 0 and total_size > 0) else 0
                                    eta_str = f"{eta_secs}s" if eta_secs < 60 else f"{eta_secs//60}m {eta_secs%60}s"

                                    state = {
                                        "status": "downloading",
                                        "progress": progress,
                                        "downloaded_bytes": downloaded,
                                        "total_bytes": total_size,
                                        "speed": f"{speed_mb:.1f} MB/s",
                                        "eta": eta_str
                                    }
                                    DOWNLOAD_STATES[download_id].update(state)
                                    update_db_download(download_id, state)

                                    last_update = now
                                    bytes_since_update = 0

                        downloaded = temp_path.stat().st_size if temp_path.exists() else downloaded
                        if total_size > 0 and downloaded < total_size:
                            if downloaded > 0 and reconnects < max_reconnects:
                                reconnects += 1
                                rec_state = {
                                    "status": "downloading",
                                    "progress": min(99.9, round((downloaded / total_size) * 100, 1)),
                                    "downloaded_bytes": downloaded,
                                    "total_bytes": total_size,
                                    "speed": "0 MB/s",
                                    "eta": f"Reconnecting ({reconnects}/{max_reconnects})...",
                                }
                                DOWNLOAD_STATES[download_id].update(rec_state)
                                update_db_download(download_id, rec_state)
                                await asyncio.sleep(min(8.0, float(2 ** (reconnects - 1))))
                                continue
                            raise DownloadIntegrityError(
                                f"Download truncated at {downloaded:,} of {total_size:,} bytes"
                            )
                        break
                except (httpx.HTTPError, httpx.TimeoutException) as net_exc:
                    if download_id in DOWNLOAD_STATES and DOWNLOAD_STATES[download_id].get("status") == "paused":
                        return
                    downloaded = temp_path.stat().st_size if temp_path.exists() else downloaded
                    if downloaded > 0 and reconnects < max_reconnects and (total_size <= 0 or downloaded < total_size):
                        reconnects += 1
                        rec_state = {
                            "status": "downloading",
                            "progress": min(99.9, round((downloaded / total_size) * 100, 1)) if total_size > 0 else 0.0,
                            "downloaded_bytes": downloaded,
                            "total_bytes": total_size,
                            "speed": "0 MB/s",
                            "eta": f"Resuming after drop ({reconnects}/{max_reconnects})...",
                        }
                        DOWNLOAD_STATES[download_id].update(rec_state)
                        update_db_download(download_id, rec_state)
                        await asyncio.sleep(min(8.0, float(2 ** (reconnects - 1))))
                        continue
                    raise net_exc

        # Auto-detect misnamed archives & strictly validate byte/container integrity before promotion
        if temp_path.exists():
            with open(temp_path, "rb") as mfh:
                magic16 = mfh.read(16)
            magic_arc_ext = detect_archive_extension_from_magic(magic16)
            is_mp_dest, mp_vol_num = is_multipart_archive_path(dest_path)
            if (
                magic_arc_ext
                and dest_path.suffix.lower() not in (".zip", ".rar", ".7z", ".vpk", ".apk", ".jar")
                and not is_mp_dest
            ):
                dest_path = dest_path.with_suffix(magic_arc_ext)
            is_mp_vol = bool(is_mp_dest and (mp_vol_num is None or mp_vol_num > 1))
            validate_downloaded_file_integrity(
                temp_path,
                expected_size=total_size,
                platform=platform,
                is_multipart_volume=is_mp_vol,
                expected_ext=dest_path.suffix.lower(),
            )
            temp_path.replace(dest_path)
        elif not dest_path.exists():
            raise DownloadIntegrityError("Download produced no output file on disk")

        # Defer multi-part extraction until the final part arrives; extract off the event loop
        is_waiting_part = bool(part_group_id and part_index is not None and part_total is not None and part_index < part_total)
        if part_group_id:
            grp = PART_GROUPS.setdefault(part_group_id, {"failed": False, "completed_paths": []})
            grp.setdefault("completed_paths", []).append(str(dest_path))

        if is_waiting_part:
            resolved_rom_paths = [dest_path]
        else:
            ext_state = {"status": "downloading", "speed": "0 MB/s", "eta": "Extracting archive..."}
            if download_id in DOWNLOAD_STATES:
                DOWNLOAD_STATES[download_id].update(ext_state)
            update_db_download(download_id, ext_state)

            extract_target = dest_path
            extra_vols: List[Path] = []
            if part_group_id and not PART_GROUPS.get(part_group_id, {}).get("failed"):
                group_paths = [Path(p) for p in PART_GROUPS.get(part_group_id, {}).get("completed_paths", []) if Path(p).exists()]
                mp_vols = []
                for gp in group_paths:
                    is_mp, vnum = is_multipart_archive_path(gp)
                    if is_mp:
                        mp_vols.append((vnum if vnum is not None else 999, gp))
                if len(mp_vols) > 1:
                    mp_vols.sort(key=lambda it: it[0])
                    extract_target = mp_vols[0][1]
                    extra_vols = [it[1] for it in mp_vols[1:]]

            resolved_rom_paths = await asyncio.to_thread(
                extract_and_resolve_rom_files,
                extract_target,
                game_title,
                platform,
                extra_vols or None,
                True,
            )
        final_rom_path = resolved_rom_paths[0]
        stored_dest, display_fname = await _finalize_cloud_api_uploads_if_needed(
            download_id, resolved_rom_paths, platform, dest_meta
        )
        if dest_meta and dest_meta.get("mode") == "mount" and dest_meta.get("evict_local_after_sync"):
            from .cloud_storage_service import schedule_cloud_mount_eviction
            for rp in resolved_rom_paths:
                schedule_cloud_mount_eviction(rp)
        if is_waiting_part and (not dest_meta or dest_meta.get("target_id") == "local"):
            eta_label = f"Part {part_index}/{part_total} ready (awaiting remaining parts)"
        else:
            eta_label = (
                f"Saved to {dest_meta['target_label']}"
                if (dest_meta and dest_meta.get("target_id") != "local")
                else "Complete"
            )

        actual_bytes = (
            final_rom_path.stat().st_size
            if (final_rom_path.exists() and final_rom_path.is_file())
            else (total_size or downloaded)
        )
        final_state = {
            "status": "completed",
            "progress": 100.0,
            "downloaded_bytes": actual_bytes,
            "total_bytes": actual_bytes,
            "speed": "0 MB/s",
            "eta": eta_label,
            "filename": display_fname or final_rom_path.name,
            "destination_path": stored_dest
        }
        if download_id in DOWNLOAD_STATES:
            DOWNLOAD_STATES[download_id].update(final_state)
        update_db_download(download_id, final_state)
        try:
            from ..routers.downloads import invalidate_installed_cache
            invalidate_installed_cache()
        except Exception:
            pass
        return
    except asyncio.CancelledError:
        if download_id in DOWNLOAD_STATES:
            state = {"status": "paused", "speed": "0 MB/s"}
            DOWNLOAD_STATES[download_id].update(state)
            update_db_download(download_id, state)
        return
    except Exception as e:
        temp_path.unlink(missing_ok=True)
        print(f"[Downloader Error] {orig_url} -> {e}")
        mark_url_failed(orig_url)
        if url and url != orig_url:
            mark_url_failed(url)
        from .cloud_storage_service import CloudUploadFatalError, resolve_safe_cloud_filename
        from .mirror_resolver import _infer_release_role, _stream_part_rank

        eff_role = expected_role or _infer_release_role(game_title, "", dest_path.name)
        # AUTOMATIC MIRROR / TORRENT FAILOVER (bounded, role-locked & platform-strict; skipped on Cloud quota/fatal errors)
        if allow_failover and not isinstance(e, CloudUploadFatalError) and failover_depth < MAX_FAILOVER_DEPTH and game_title and platform:
            try:
                state = {
                    "status": "resolving_mirror",
                    "speed": "0 MB/s",
                    "eta": "Trying next mirror..."
                }
                if download_id in DOWNLOAD_STATES:
                    DOWNLOAD_STATES[download_id].update(state)
                update_db_download(download_id, state)

                from .mirror_resolver import mirror_resolver
                mirrors = await mirror_resolver.get_rom_mirrors(game_title, platform)
                if mirrors:
                    # 1. Try alternative verified direct mirror matching role & platform
                    direct_candidates = [
                        m for m in mirrors
                        if m.get("is_direct")
                        and not str(m.get("direct_url") or "").startswith("magnet:")
                        and _is_valid_failover_candidate(m, platform, game_title, eff_role, seen_urls)
                    ]
                    direct_candidates.sort(
                        key=lambda m: (
                            _stream_part_rank(m.get("title", ""), m.get("source_name", ""), m.get("filename", "")),
                            not bool(m.get("speed_verified")),
                            int(m.get("rank") or 999),
                        )
                    )
                    if direct_candidates:
                        cand = direct_candidates[0]
                        working_url = cand["direct_url"]
                        cand_fname = resolve_safe_cloud_filename(
                            cand.get("filename") or dest_path.name,
                            "",
                            working_url,
                            platform,
                        )
                        new_dest_path = dest_path.parent / cand_fname
                        return await download_file_worker(
                            download_id,
                            working_url,
                            new_dest_path,
                            game_title=game_title,
                            platform=platform,
                            dest_meta=dest_meta,
                            tried_urls=seen_urls,
                            failover_depth=failover_depth + 1,
                            expected_role=eff_role,
                            allow_failover=allow_failover,
                        )
                    # 2. Try BitTorrent magnet mirror matching role & platform (if allowed by torrent policy)
                    from .realdebrid_service import is_realdebrid_active
                    from .torrent_policy import check_torrent_download_allowed
                    ok_tor_failover, _ = check_torrent_download_allowed(is_realdebrid_active())
                    torrent_candidates = [
                        m for m in mirrors
                        if ok_tor_failover
                        and (str(m.get("direct_url") or "").startswith("magnet:") or str(m.get("direct_url") or "").endswith(".torrent"))
                        and _is_valid_failover_candidate(m, platform, game_title, eff_role, seen_urls)
                    ]
                    if torrent_candidates:
                        working_magnet = torrent_candidates[0]["direct_url"]
                        seen_urls.add(working_magnet)
                        return await download_torrent_worker(
                            download_id,
                            working_magnet,
                            dest_path.parent,
                            game_title=game_title,
                            platform=platform,
                            dest_meta=dest_meta,
                            tried_urls=seen_urls,
                            failover_depth=failover_depth + 1,
                            expected_role=eff_role,
                            allow_failover=allow_failover,
                        )
            except Exception as fe:
                print(f"[Downloader Failover Error]: {fe}")

        if part_group_id:
            _abort_part_group(part_group_id, download_id, part_index, str(e))

        error_msg = f"{str(e)}"
        if not isinstance(e, CloudUploadFatalError) and "Primary & Mirror" not in error_msg:
            error_msg = f"{error_msg} — Hoster/CDN unavailable right now; pick another mirror in Download Sources."
            
        error_state = {
            "status": "error",
            "eta": "Mirror unavailable",
            "error_message": error_msg,
            "speed": "0 MB/s"
        }
        if download_id in DOWNLOAD_STATES:
            DOWNLOAD_STATES[download_id].update(error_state)
        update_db_download(download_id, error_state)

def update_db_download(download_id: str, fields: Dict[str, Any]):
    if not fields:
        return
    conn = get_db_connection()
    cursor = conn.cursor()
    set_clause = ", ".join([f"{k} = ?" for k in fields.keys()])
    values = list(fields.values()) + [download_id]
    cursor.execute(f"UPDATE downloads SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", values)
    conn.commit()
    conn.close()


def _get_queue_event() -> asyncio.Event:
    global QUEUE_EVENT
    if QUEUE_EVENT is None:
        QUEUE_EVENT = asyncio.Event()
    return QUEUE_EVENT


def _sync_queue_positions() -> None:
    if CURRENT_DOWNLOAD_ID and CURRENT_DOWNLOAD_ID in DOWNLOAD_STATES:
        DOWNLOAD_STATES[CURRENT_DOWNLOAD_ID]["queue_position"] = 0
    for idx, job in enumerate(DOWNLOAD_QUEUE, start=1):
        qid = job["download_id"]
        if qid in DOWNLOAD_STATES:
            DOWNLOAD_STATES[qid]["queue_position"] = idx
            if DOWNLOAD_STATES[qid].get("status") == "queued":
                DOWNLOAD_STATES[qid]["eta"] = (
                    "Queue Paused" if QUEUE_PAUSED else f"Queued (#{idx} in line)"
                )


def get_queue_status() -> Dict[str, Any]:
    return {
        "active_id": CURRENT_DOWNLOAD_ID,
        "queued_count": len(DOWNLOAD_QUEUE),
        "paused": QUEUE_PAUSED,
        "max_concurrent": 1,
    }


async def _queue_worker_loop() -> None:
    """Strictly executes 1 download job at a time from DOWNLOAD_QUEUE in order."""
    global CURRENT_DOWNLOAD_ID
    evt = _get_queue_event()
    while True:
        if QUEUE_PAUSED or not DOWNLOAD_QUEUE:
            evt.clear()
            if QUEUE_PAUSED or not DOWNLOAD_QUEUE:
                await evt.wait()
            continue

        job = DOWNLOAD_QUEUE.pop(0)
        download_id = job["download_id"]
        if download_id not in DOWNLOAD_STATES:
            _sync_queue_positions()
            continue

        CURRENT_DOWNLOAD_ID = download_id
        _sync_queue_positions()

        if job["is_torrent"]:
            coro = download_torrent_worker(
                download_id,
                job["url"],
                job["dest_dir"],
                game_title=job["game_title"],
                platform=job["platform"],
                dest_meta=job.get("dest_meta"),
                game_id=job.get("game_id") or "",
                expected_role=job.get("expected_role"),
                allow_failover=job.get("allow_failover", True),
                part_group_id=job.get("part_group_id"),
                part_index=job.get("part_index"),
                part_total=job.get("part_total"),
            )
        else:
            coro = download_file_worker(
                download_id,
                job["url"],
                job["dest_path"],
                game_title=job["game_title"],
                platform=job["platform"],
                dest_meta=job.get("dest_meta"),
                expected_role=job.get("expected_role"),
                allow_failover=job.get("allow_failover", True),
                part_group_id=job.get("part_group_id"),
                part_index=job.get("part_index"),
                part_total=job.get("part_total"),
            )

        task = asyncio.create_task(coro)
        ACTIVE_TASKS[download_id] = task
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[Queue Worker Error for {download_id}]: {exc}")
        finally:
            if ACTIVE_TASKS.get(download_id) is task:
                ACTIVE_TASKS.pop(download_id, None)
            if CURRENT_DOWNLOAD_ID == download_id:
                CURRENT_DOWNLOAD_ID = None
            _sync_queue_positions()


def _ensure_queue_worker() -> None:
    global QUEUE_WORKER_TASK
    if QUEUE_WORKER_TASK is None or QUEUE_WORKER_TASK.done():
        QUEUE_WORKER_TASK = asyncio.create_task(_queue_worker_loop())


def move_queued_download(download_id: str, direction: str) -> bool:
    """Moves a waiting download in DOWNLOAD_QUEUE ('up', 'down', or 'top')."""
    idx = next((i for i, j in enumerate(DOWNLOAD_QUEUE) if j["download_id"] == download_id), None)
    if idx is None:
        return False
    dir_clean = (direction or "").strip().lower()
    if dir_clean == "top":
        job = DOWNLOAD_QUEUE.pop(idx)
        DOWNLOAD_QUEUE.insert(0, job)
    elif dir_clean == "up" and idx > 0:
        DOWNLOAD_QUEUE[idx - 1], DOWNLOAD_QUEUE[idx] = DOWNLOAD_QUEUE[idx], DOWNLOAD_QUEUE[idx - 1]
    elif dir_clean == "down" and idx < len(DOWNLOAD_QUEUE) - 1:
        DOWNLOAD_QUEUE[idx + 1], DOWNLOAD_QUEUE[idx] = DOWNLOAD_QUEUE[idx], DOWNLOAD_QUEUE[idx + 1]
    _sync_queue_positions()
    return True


def cancel_or_remove_download(download_id: str) -> None:
    """Removes a queued item or cancels the currently active item so the next queued job starts immediately."""
    DOWNLOAD_QUEUE[:] = [j for j in DOWNLOAD_QUEUE if j["download_id"] != download_id]
    task = ACTIVE_TASKS.pop(download_id, None)
    DOWNLOAD_STATES.pop(download_id, None)
    if task and not task.done():
        task.cancel()

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
    conn.commit()
    conn.close()
    _sync_queue_positions()


def set_queue_paused(paused: bool) -> Dict[str, Any]:
    global QUEUE_PAUSED
    QUEUE_PAUSED = bool(paused)
    if not QUEUE_PAUSED:
        _ensure_queue_worker()
        _get_queue_event().set()
    _sync_queue_positions()
    return get_queue_status()


def clear_finished_downloads() -> int:
    """Removes completed, errored, and paused history records without touching active or queued downloads."""
    finished_ids = [
        did for did, st in list(DOWNLOAD_STATES.items())
        if st.get("status") in ("completed", "error", "paused")
    ]
    for did in finished_ids:
        DOWNLOAD_STATES.pop(did, None)

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM downloads WHERE status IN ('completed', 'error', 'paused')")
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return max(deleted, len(finished_ids))


def queue_download(
    game_id: str,
    game_title: str,
    platform: str,
    url: str,
    filename: str,
    download_type: str = "direct",
    destination_target: Optional[str] = None,
    insert_at_index: Optional[int] = None,
    expected_role: Optional[str] = None,
    allow_failover: bool = True,
    part_group_id: Optional[str] = None,
    part_index: Optional[int] = None,
    part_total: Optional[int] = None,
) -> Dict[str, Any]:
    _ensure_downloads_cloud_columns()
    from .cloud_storage_service import resolve_download_destination
    from .mirror_resolver import _infer_release_role

    dest_meta = resolve_download_destination(platform, destination_target)
    download_id = str(uuid.uuid4())[:8]
    dest_dir = Path(dest_meta["dest_dir"])
    safe_filename = os.path.basename(filename or "") or f"{game_title}.zip"
    dest_path = dest_dir / safe_filename
    dest_target_id = str(dest_meta["target_id"])
    dest_target_label = str(dest_meta["target_label"])
    eff_role = expected_role or _infer_release_role(game_title, "", safe_filename)

    is_torrent = url.startswith("magnet:") or url.endswith(".torrent") or download_type in ("magnet", "torrent")
    effective_type = "torrent" if is_torrent else "direct"
    queue_pos = len(DOWNLOAD_QUEUE) + 1
    initial_eta = "Starting..." if (CURRENT_DOWNLOAD_ID is None and not QUEUE_PAUSED and queue_pos == 1) else f"Queued (#{queue_pos} in line)"

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
    INSERT INTO downloads (
        id, game_id, game_title, platform, filename, download_type,
        source_url, status, progress, eta, destination_path,
        destination_target, destination_label
    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0.0, ?, ?, ?, ?)
    """, (
        download_id, game_id, game_title, platform, safe_filename, effective_type,
        url, initial_eta, str(dest_path), dest_target_id, dest_target_label
    ))
    conn.commit()
    conn.close()

    DOWNLOAD_STATES[download_id] = {
        "id": download_id,
        "game_id": game_id,
        "game_title": game_title,
        "platform": platform,
        "filename": safe_filename,
        "download_type": effective_type,
        "status": "queued",
        "progress": 0.0,
        "speed": "0 MB/s",
        "eta": initial_eta,
        "queue_position": queue_pos,
        "destination_path": str(dest_path),
        "destination_target": dest_target_id,
        "destination_label": dest_target_label,
    }

    job_entry = {
        "download_id": download_id,
        "game_id": game_id,
        "game_title": game_title,
        "platform": platform,
        "url": url,
        "dest_dir": dest_dir,
        "dest_path": dest_path,
        "dest_meta": dest_meta,
        "is_torrent": is_torrent,
        "expected_role": eff_role,
        "allow_failover": allow_failover,
        "part_group_id": part_group_id,
        "part_index": part_index,
        "part_total": part_total,
    }
    if insert_at_index is not None:
        clamped = max(0, min(insert_at_index, len(DOWNLOAD_QUEUE)))
        DOWNLOAD_QUEUE.insert(clamped, job_entry)
    else:
        DOWNLOAD_QUEUE.append(job_entry)
    _sync_queue_positions()
    _ensure_queue_worker()
    _get_queue_event().set()
    return DOWNLOAD_STATES[download_id]

def recover_stalled_downloads():
    """
    On backend initialization, scans the downloads database.
    Fixes orphaned 'queued' or 'downloading' tasks left behind by previous sessions.
    """
    try:
        _ensure_downloads_cloud_columns()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM downloads WHERE status IN ('downloading', 'queued')")
        rows = cursor.fetchall()
        for r in rows:
            cursor.execute(
                """
                UPDATE downloads
                SET status = 'error',
                    error_message = 'Session interrupted. Click to restart download.',
                    speed = '0 MB/s'
                WHERE id = ?
                """,
                (r["id"],),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Recover Stalled Downloads Error]: {e}")

# Run recovery on module load
recover_stalled_downloads()
