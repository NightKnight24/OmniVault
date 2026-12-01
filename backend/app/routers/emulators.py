from typing import Any, Dict
from fastapi import APIRouter, Body, HTTPException

from ..services.emulator_registry import (
    get_all_emulators_summary,
    get_emulators_for_platform,
    launch_rom_in_emulator,
)

router = APIRouter(prefix="/api/emulators", tags=["emulators"])


@router.get("/all")
def list_all_emulators():
    return get_all_emulators_summary()


@router.get("/platform/{platform}")
def list_platform_emulators(platform: str):
    return get_emulators_for_platform(platform)


@router.post("/launch")
def launch_in_emulator(payload: Dict[str, Any] = Body(...)):
    rom_path = str(payload.get("rom_path") or "").strip()
    app_path = str(payload.get("app_path") or "").strip()
    if not rom_path or not app_path:
        raise HTTPException(status_code=400, detail="rom_path and app_path are required")
    try:
        return launch_rom_in_emulator(rom_path, app_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
