import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_EMULATOR_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "ryubing",
        "name": "Ryubing (Ryujinx Fork)",
        "platforms": ["Switch", "Switch2"],
        "app_names": ["Ryujinx.app", "Ryubing.app"],
        "github_url": "https://github.com/Ryubing/Stable-Releases",
        "notes": "Native Apple Silicon Nintendo Switch emulator with active macOS releases.",
    },
    {
        "id": "eden",
        "name": "Eden",
        "platforms": ["Switch", "Switch2"],
        "app_names": ["Eden.app", "eden.app"],
        "github_url": "https://github.com/eden-emulator/Releases",
        "notes": "Modern Switch emulator with active Apple Silicon builds.",
    },
    {
        "id": "nxnative",
        "name": "nxnative (Switch Native macOS Builder)",
        "platforms": ["Switch", "Switch2"],
        "app_names": ["nxnative.app"],
        "github_url": "https://github.com/NightKnight24/OmniVault",
        "requires_nxnative": True,
        "notes": "Experimental Switch native macOS workflow (requires macOS 26.6+ & Xcode 27.2+).",
    },
    {
        "id": "shadps4",
        "name": "shadPS4",
        "platforms": ["PS4", "PS5"],
        "app_names": ["shadps4.app", "shadPS4.app"],
        "github_url": "https://github.com/shadps4-emu/shadPS4",
        "notes": "Open-source PlayStation 4 emulator for macOS Apple Silicon.",
    },
    {
        "id": "rpcs3",
        "name": "RPCS3",
        "platforms": ["PS3"],
        "app_names": ["RPCS3.app"],
        "github_url": "https://github.com/RPCS3/rpcs3",
        "notes": "PlayStation 3 emulator with native Apple Silicon builds.",
    },
    {
        "id": "pcsx2",
        "name": "PCSX2",
        "platforms": ["PS2"],
        "app_names": ["PCSX2.app", "PCSX2-qt.app"],
        "github_url": "https://github.com/PCSX2/pcsx2",
        "notes": "PlayStation 2 emulator for macOS (universal/arm64 Metal renderer).",
    },
    {
        "id": "duckstation",
        "name": "DuckStation",
        "platforms": ["PS1"],
        "app_names": ["DuckStation.app"],
        "github_url": "https://github.com/stenzek/duckstation",
        "notes": "High-accuracy PlayStation 1 emulator with Metal acceleration.",
    },
    {
        "id": "ppsspp",
        "name": "PPSSPP",
        "platforms": ["PSP"],
        "app_names": ["PPSSPP.app", "PPSSPPSDL.app"],
        "github_url": "https://github.com/hrydgard/ppsspp",
        "notes": "PlayStation Portable emulator for macOS.",
    },
    {
        "id": "vita3k",
        "name": "Vita3K",
        "platforms": ["PSVita"],
        "app_names": ["Vita3K.app"],
        "github_url": "https://github.com/Vita3K/Vita3K",
        "notes": "Experimental PlayStation Vita emulator for macOS.",
    },
    {
        "id": "dolphin",
        "name": "Dolphin",
        "platforms": ["GameCube", "Wii"],
        "app_names": ["Dolphin.app"],
        "github_url": "https://github.com/dolphin-emu/dolphin",
        "notes": "Universal native Apple Silicon GameCube & Wii emulator (.iso/.rvz).",
    },
    {
        "id": "cemu",
        "name": "Cemu",
        "platforms": ["WiiU"],
        "app_names": ["Cemu.app"],
        "github_url": "https://github.com/cemu-project/Cemu",
        "notes": "Open-source Wii U emulator for macOS.",
    },
    {
        "id": "azahar",
        "name": "Azahar",
        "platforms": ["3DS"],
        "app_names": ["Azahar.app", "azahar.app"],
        "github_url": "https://github.com/azahar-emu/azahar",
        "notes": "Open-source Nintendo 3DS emulator for macOS.",
    },
    {
        "id": "melonds",
        "name": "melonDS",
        "platforms": ["NDS"],
        "app_names": ["melonDS.app"],
        "github_url": "https://github.com/melonDS-emu/melonDS",
        "notes": "Fast Nintendo DS / DSi emulator for macOS.",
    },
    {
        "id": "xemu",
        "name": "xemu",
        "platforms": ["Xbox"],
        "app_names": ["xemu.app"],
        "github_url": "https://github.com/xemu-project/xemu",
        "notes": "Original Xbox emulator for macOS.",
    },
    {
        "id": "xenia",
        "name": "Xenia Canary",
        "platforms": ["Xbox360", "XboxOne", "XboxSeriesX"],
        "app_names": ["Xenia.app", "xenia_canary.app"],
        "github_url": "https://github.com/xenia-canary/xenia-canary",
        "notes": "Xbox 360 emulator (macOS via Crossover / Rosetta builds).",
    },
    {
        "id": "ares",
        "name": "ares",
        "platforms": ["NES", "SNES", "N64", "GB", "GBC", "GBA", "Genesis", "MasterSystem", "GameGear", "SegaCD", "Saturn", "TG16", "NeoGeo"],
        "app_names": ["ares.app"],
        "github_url": "https://github.com/ares-emulator/ares",
        "notes": "Cycle-accurate multi-system retro emulator.",
    },
    {
        "id": "retroarch",
        "name": "RetroArch (Metal)",
        "platforms": [
            "NES", "SNES", "N64", "GB", "GBC", "GBA", "NDS", "3DS", "Genesis",
            "MasterSystem", "GameGear", "Saturn", "Dreamcast", "SegaCD",
            "PS1", "PSP", "Arcade", "NeoGeo", "TG16", "Atari2600", "Atari5200", "Atari7800",
            "C64", "WonderSwan", "WonderSwanColor", "Amiga", "3DO",
        ],
        "app_names": ["RetroArch.app"],
        "github_url": "https://github.com/libretro/RetroArch",
        "notes": "Multi-system Metal frontend supporting cores for classic consoles & arcade.",
    },
    {
        "id": "openemu",
        "name": "OpenEmu",
        "platforms": [
            "NES", "SNES", "N64", "GB", "GBC", "GBA", "NDS", "Genesis",
            "MasterSystem", "GameGear", "SegaCD", "Saturn", "PSP", "PS1",
            "TG16", "Atari2600", "Atari5200", "Atari7800", "WonderSwan", "WonderSwanColor",
        ],
        "app_names": ["OpenEmu.app"],
        "github_url": "https://github.com/OpenEmu/OpenEmu",
        "notes": "Native macOS multi-console library launcher.",
    },
]


def _parse_version_tuple(raw: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", raw or "")]
    return tuple(nums)


def _version_gte(current: str, minimum: Tuple[int, ...]) -> bool:
    cur = _parse_version_tuple(current)
    if not cur:
        return False
    padded_cur = cur + (0,) * max(0, len(minimum) - len(cur))
    return padded_cur[: len(minimum)] >= minimum


def check_nxnative_requirements() -> Dict[str, Any]:
    """
    Checks whether local macOS & Xcode versions meet nxnative Switch-native build prerequisites
    (macOS 26.6+ and Xcode 27.2+). Safe read-only check on older macOS systems.
    """
    macos_ver = ""
    xcode_ver = ""
    if sys.platform == "darwin":
        try:
            r_os = subprocess.run(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True, timeout=3, check=False)
            if r_os.returncode == 0:
                macos_ver = (r_os.stdout or "").strip()
        except Exception:
            pass
        try:
            r_xc = subprocess.run(["/usr/bin/xcodebuild", "-version"], capture_output=True, text=True, timeout=4, check=False)
            if r_xc.returncode == 0:
                m = re.search(r"Xcode\s+([\d.]+)", r_xc.stdout or "")
                if m:
                    xcode_ver = m.group(1)
        except Exception:
            pass

    macos_ok = _version_gte(macos_ver, (26, 6))
    xcode_ok = _version_gte(xcode_ver, (27, 2))
    return {
        "supported": bool(macos_ok and xcode_ok),
        "required_macos": "26.6+",
        "required_xcode": "27.2+",
        "detected_macos": macos_ver or sys.platform,
        "detected_xcode": xcode_ver or "not installed",
        "macos_ok": macos_ok,
        "xcode_ok": xcode_ok,
        "message": (
            "nxnative native Switch toolchain requirements met."
            if (macos_ok and xcode_ok)
            else "Requires macOS 26.6+ and Xcode 27.2+ — use Ryubing or Eden in the meantime."
        ),
    }


def _find_installed_app(app_names: List[str]) -> Optional[str]:
    search_roots = [Path("/Applications"), Path.home() / "Applications"]
    for root in search_roots:
        if not root.exists():
            continue
        for name in app_names:
            cand = root / name
            if cand.exists() and cand.is_dir():
                return str(cand)
    return None


def get_emulators_for_platform(platform: str) -> Dict[str, Any]:
    p_clean = (platform or "").strip()
    p_low = p_clean.lower()
    items: List[Dict[str, Any]] = []
    for emu in _EMULATOR_CATALOG:
        if any(pl.lower() == p_low for pl in emu["platforms"]):
            installed_path = _find_installed_app(emu["app_names"])
            items.append({
                "id": emu["id"],
                "name": emu["name"],
                "github_url": emu["github_url"],
                "notes": emu["notes"],
                "installed": bool(installed_path),
                "app_path": installed_path,
                "requires_nxnative": bool(emu.get("requires_nxnative")),
            })
    nxnative_status = check_nxnative_requirements() if p_low in ("switch", "switch2") else None
    return {
        "platform": p_clean,
        "emulators": items,
        "nxnative": nxnative_status,
    }


def get_all_emulators_summary() -> Dict[str, Any]:
    summary: List[Dict[str, Any]] = []
    for emu in _EMULATOR_CATALOG:
        installed_path = _find_installed_app(emu["app_names"])
        summary.append({
            "id": emu["id"],
            "name": emu["name"],
            "platforms": list(emu["platforms"]),
            "github_url": emu["github_url"],
            "notes": emu["notes"],
            "installed": bool(installed_path),
            "app_path": installed_path,
        })
    return {
        "emulators": summary,
        "installed_count": sum(1 for e in summary if e["installed"]),
        "nxnative": check_nxnative_requirements(),
    }


def launch_rom_in_emulator(rom_path: str, emulator_app_path: str) -> Dict[str, Any]:
    """Safely opens an existing downloaded ROM with an installed `.app` under /Applications or ~/Applications."""
    rom = Path(rom_path or "").expanduser().resolve()
    emu = Path(emulator_app_path or "").expanduser().resolve()

    if not rom.exists():
        raise ValueError("Downloaded ROM file was not found on disk.")
    if not emu.exists() or emu.suffix.lower() != ".app":
        raise ValueError("Selected emulator bundle was not found.")

    allowed_roots = [Path("/Applications").resolve(), (Path.home() / "Applications").resolve()]
    if not any(emu.is_relative_to(r) for r in allowed_roots):
        raise ValueError("Emulator bundle must reside in /Applications or ~/Applications.")

    if sys.platform != "darwin":
        raise ValueError("Direct .app bundle launching is only supported on macOS.")

    subprocess.Popen(["/usr/bin/open", "-a", str(emu), str(rom)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {
        "status": "launched",
        "emulator": emu.name,
        "rom": rom.name,
    }
