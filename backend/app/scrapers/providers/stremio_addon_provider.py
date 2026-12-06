import asyncio
import hashlib
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import httpx

from ...services.mirror_resolver import _platform_conflicts, title_matches_game
from ...services.url_validation import validate_url
from .base import BaseSearchProvider

_INFO_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$|^[A-Za-z2-7]{32}$")
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GB|GiB|MB|MiB|KB|KiB)", re.IGNORECASE)


def _extract_size_mb(text: str) -> float:
    m = _SIZE_RE.search(text or "")
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit.startswith("G"):
        return round(val * 1024.0, 2)
    if unit.startswith("K"):
        return round(val / 1024.0, 2)
    return round(val, 2)


class StremioAddonProvider(BaseSearchProvider):
    """
    Generic BYOS Stremio / Real-Debrid JSON addon & debrid-aggregator provider.
    Supports user-configured manifest/search endpoints returning Stremio `streams` JSON lists
    or flat JSON result lists (zero hardcoded aggregator domains).
    """

    def __init__(
        self,
        provider_id: str,
        name: str,
        endpoint_url: str,
        api_key: str = "",
        config: Optional[Dict[str, Any]] = None,
        is_enabled: bool = True,
    ):
        super().__init__(
            provider_id=provider_id,
            name=name,
            provider_type="stremio_rd_addon",
            is_enabled=is_enabled,
        )
        self.endpoint_url = (endpoint_url or "").strip()
        self.api_key = (api_key or "").strip()
        self.config = config or {}
        self.search_template = str(self.config.get("search_template") or "").strip()
        self.trackers = self.config.get("trackers") or [
            "udp://tracker.opentrackr.org:1337/announce",
            "udp://open.tracker.cl:1337/announce",
        ]

    def _build_url(self, search_term: str, platform: str) -> str:
        if self.search_template and "{query}" in self.search_template:
            q_enc = urllib.parse.quote(search_term)
            p_enc = urllib.parse.quote(platform or "")
            raw = self.search_template.replace("{query}", q_enc).replace("{platform}", p_enc)
            if raw.startswith(("http://", "https://")):
                return validate_url(raw, allow_loopback=False)
            return validate_url(urllib.parse.urljoin(self.endpoint_url.rstrip("/") + "/", raw.lstrip("/")), allow_loopback=False)

        base = self.endpoint_url.rstrip("/")
        if base.endswith("manifest.json"):
            base = base[:-len("manifest.json")].rstrip("/")
        parsed = urllib.parse.urlparse(base)
        params = dict(urllib.parse.parse_qsl(parsed.query))
        q_param = str(self.config.get("query_param") or "q")
        params[q_param] = f"{search_term} {platform}".strip()
        return validate_url(
            urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urllib.parse.urlencode(params), "")),
            allow_loopback=False,
        )

    async def test_connection(self) -> Dict[str, Any]:
        try:
            url = validate_url(self.endpoint_url, allow_loopback=False)
            headers = {"User-Agent": "OmniVault/2.2"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            async with httpx.AsyncClient(timeout=7.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    return {"status": "ok", "message": f"Connected to Stremio/Debrid addon ({self.name})"}
                return {"status": "error", "message": f"Endpoint returned HTTP {resp.status_code}"}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    async def search(self, query: str, platform: str, limit: int = 15) -> List[Dict[str, Any]]:
        clean_q = re.sub(r"[\(\[].*?[\)\]]", "", (query or "")).strip()
        if not clean_q:
            return []

        try:
            target_url = self._build_url(clean_q, platform)
        except ValueError:
            return []

        headers = {"User-Agent": "OmniVault/2.2"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        tr_encoded = "&".join(f"tr={urllib.parse.quote(tr)}" for tr in self.trackers)

        results: List[Dict[str, Any]] = []
        seen_urls = set()
        try:
            async with httpx.AsyncClient(timeout=7.5, follow_redirects=True) as client:
                resp = await client.get(target_url, headers=headers)
                if resp.status_code != 200:
                    return []
                payload = resp.json()
        except Exception:
            return []

        raw_streams = payload.get("streams") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        if not isinstance(raw_streams, list):
            return []

        for st in raw_streams:
            if not isinstance(st, dict):
                continue
            raw_title = str(st.get("title") or st.get("name") or (st.get("behaviorHints") or {}).get("filename") or "").strip()
            line_title = raw_title.splitlines()[0].strip() if raw_title else ""
            fname = str((st.get("behaviorHints") or {}).get("filename") or line_title).strip()
            if not line_title or _platform_conflicts(f"{line_title} {raw_title} {fname} {st.get('url') or ''}", platform, query_title=query):
                continue
            matched, m_score = title_matches_game(query, line_title, candidate_filename=fname, platform=platform, strict=True)
            if not matched:
                continue

            direct_url = None
            magnet_uri = None
            stream_url = str(st.get("url") or "").strip()
            info_hash = str(st.get("infoHash") or st.get("info_hash") or "").strip()

            if stream_url:
                try:
                    direct_url = validate_url(stream_url, allow_magnet=False, allow_loopback=False)
                except ValueError:
                    direct_url = None
            if info_hash and _INFO_HASH_RE.fullmatch(info_hash):
                magnet_uri = f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote(fname or line_title)}"
                if tr_encoded:
                    magnet_uri = f"{magnet_uri}&{tr_encoded}"

            key_url = direct_url or magnet_uri
            if not key_url or key_url in seen_urls:
                continue
            seen_urls.add(key_url)

            size_mb = float(st.get("file_size_mb") or 0.0) or _extract_size_mb(raw_title)
            digest = hashlib.sha256(f"{self.provider_id}:{key_url}".encode("utf-8")).hexdigest()[:12]
            results.append({
                "id": f"stremio-{digest}",
                "title": line_title,
                "filename": fname or line_title,
                "platform": platform,
                "platform_name": platform,
                "source": self.name,
                "source_name": self.name,
                "source_id": self.provider_id,
                "direct_download_url": direct_url,
                "direct_url": direct_url,
                "magnet_uri": magnet_uri,
                "torrent_url": None,
                "is_direct_downloadable": bool(direct_url),
                "requires_realdebrid": bool(magnet_uri and not direct_url),
                "file_size_mb": size_mb,
                "seeders": int(st.get("seeders") or 0),
                "leechers": int(st.get("leechers") or 0),
                "match_score": m_score,
                "badge": "⚡ DEBRID ADDON" if direct_url else "⚡ RD / MAGNET",
                "badge_color": "cyan",
                "description": f"{self.name} • Stremio/Debrid stream",
            })
            if len(results) >= limit:
                break

        return results
