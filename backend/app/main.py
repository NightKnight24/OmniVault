import os
import re
import secrets
from pathlib import Path
from contextlib import asynccontextmanager

# Ensure standard TLS CA bundle is configured on macOS & bundled environments
if not os.environ.get("SSL_CERT_FILE"):
    if Path("/etc/ssl/cert.pem").exists():
        os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    else:
        try:
            import certifi
            os.environ.setdefault("SSL_CERT_FILE", certifi.where())
        except Exception:
            pass
from fastapi import FastAPI, Request, Body, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from .database import init_db, get_db_connection, ensure_games_extended_columns, rebuild_fast_catalog_indexes, DB_PATH
from .scrapers.catalog_builder import populate_master_catalog
from .services.cloud_storage_service import _get_icloud_real_quota_gb
from .routers import games, scrape, downloads, providers, mirrors, compressor, storage, covers, emulators

API_SESSION_TOKEN = os.environ.get("OMNIVAULT_API_TOKEN") or secrets.token_urlsafe(32)
_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", re.IGNORECASE)
_AUTH_EXEMPT_PREFIXES = (
    "/api/health",
    "/api/covers/image",
    "/api/storage/cloud-oauth/callback",
    "/api/auth/bootstrap",
)

FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB schema
    init_db()
    # Populate comprehensive retro catalog across platforms and genres
    populate_master_catalog(DB_PATH)
    # Build composite SQLite indexes, normalized genre lookup, FTS5 search index & warm caches asynchronously
    ensure_games_extended_columns()
    rebuild_fast_catalog_indexes()
    _get_icloud_real_quota_gb(force_refresh=False)
    downloads._trigger_installed_refresh_bg()
    yield

app = FastAPI(
    title="OmniVault API",
    description="ROM Finder, Metadata Catalog & Download Manager",
    version="2.2.10",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:19842",
        "http://localhost:19842",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ],
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def api_security_and_cache_middleware(request: Request, call_next):
    path = request.url.path
    if request.method != "OPTIONS" and path.startswith("/api/"):
        if not any(path == ex or path.startswith(ex + "/") or path.startswith(ex + "?") for ex in _AUTH_EXEMPT_PREFIXES):
            token = request.headers.get("X-OmniVault-Token") or ""
            if not token:
                auth_hdr = request.headers.get("Authorization") or ""
                if auth_hdr.lower().startswith("bearer "):
                    token = auth_hdr[7:].strip()
            if not token or not secrets.compare_digest(token, API_SESSION_TOKEN):
                return JSONResponse({"detail": "Unauthorized: missing or invalid OmniVault session token"}, status_code=401)

    response = await call_next(request)
    if path.startswith("/api/") and not path.startswith("/api/covers/image"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


@app.get("/api/auth/bootstrap")
def bootstrap_auth(request: Request):
    origin = (request.headers.get("origin") or "").strip()
    if origin and not _LOOPBACK_ORIGIN_RE.match(origin):
        raise HTTPException(status_code=403, detail="Cross-origin token bootstrap denied")
    return {"token": API_SESSION_TOKEN}


@app.get("/api/settings/preferences")
def get_preferences():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings WHERE key IN ('ui_language', 'torrent_mode')")
    rows = {r["key"]: r["value"] for r in cursor.fetchall()}
    conn.close()
    return {
        "ui_language": rows.get("ui_language") or "auto",
        "torrent_mode": rows.get("torrent_mode") or "p2p",
    }


@app.post("/api/settings/preferences")
def update_preferences(payload: dict = Body(...)):
    conn = get_db_connection()
    cursor = conn.cursor()
    if "ui_language" in payload and payload["ui_language"] is not None:
        lang = str(payload["ui_language"]).strip().lower()[:12] or "auto"
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('ui_language', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (lang,),
        )
    if "torrent_mode" in payload and payload["torrent_mode"] is not None:
        from .services.torrent_policy import normalize_torrent_mode
        mode = normalize_torrent_mode(payload["torrent_mode"])
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('torrent_mode', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (mode,),
        )
    conn.commit()
    conn.close()
    return get_preferences()

app.include_router(games.router)
app.include_router(scrape.router)
app.include_router(downloads.router)
app.include_router(providers.router)
app.include_router(mirrors.router)
app.include_router(compressor.router)
app.include_router(storage.router)
app.include_router(covers.router)
app.include_router(emulators.router)


@app.get("/api/health")
def health_check():
    return {"status": "ok", "app": "OmniVault"}

_SECRET_SETTING_MARKERS = (
    "key",
    "token",
    "secret",
    "password",
    "oauth",
    "refresh",
    "rclone",
    "credential",
    "cloud_storage",
)


@app.get("/api/settings")
def get_settings():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings")
    rows = cursor.fetchall()
    conn.close()
    sanitized = {}
    for r in rows:
        k = str(r["key"])
        v = r["value"]
        k_low = k.lower()
        if any(marker in k_low for marker in _SECRET_SETTING_MARKERS):
            sanitized[k] = "***configured***" if str(v or "").strip() else ""
        else:
            sanitized[k] = v
    return sanitized

def _render_spa_index() -> HTMLResponse:
    html_text = (FRONTEND_DIST / "index.html").read_text(encoding="utf-8")
    meta_tag = f'<meta name="omnivault-token" content="{API_SESSION_TOKEN}" />'
    if "</head>" in html_text:
        html_text = html_text.replace("</head>", f"  {meta_tag}\n</head>", 1)
    else:
        html_text = meta_tag + html_text
    return HTMLResponse(
        content=html_text,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


# Mount frontend build if available for single-command desktop serving
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")
    
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith("api/") or full_path == "api":
            raise HTTPException(status_code=404, detail=f"API endpoint '/{full_path}' not found")
        if full_path:
            file_path = FRONTEND_DIST / full_path
            if file_path.exists() and file_path.is_file() and file_path.name != "index.html":
                return FileResponse(file_path)
        return _render_spa_index()
