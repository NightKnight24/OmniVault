import hashlib
import httpx
import xml.etree.ElementTree as ET
import urllib.parse
from typing import List, Dict, Any, Optional
from .base import BaseSearchProvider
from ...services.mirror_resolver import (
    _has_positive_platform_evidence,
    _platform_conflicts,
    title_matches_game,
)

_TORZNAB_CAT_PLATFORM: Dict[str, str] = {
    "1010": "NDS",
    "1020": "PSP",
    "1030": "WII",
    "1040": "XBOX",
    "1050": "XBOX360",
    "1070": "XBOX360",
    "1080": "PS3",
    "1110": "3DS",
    "1120": "PSVITA",
    "1130": "WIIU",
    "1140": "XBOXONE",
    "1180": "PS4",
    "4050": "WINDOWS",
}


def _cats_conflict_and_match(cat_values: List[str], platform: str) -> tuple:
    p_up = (platform or "").strip().upper()
    if not p_up or p_up in ("ALL", "RETRO"):
        return False, True
    mapped = {_TORZNAB_CAT_PLATFORM[str(c).strip()] for c in cat_values if str(c).strip() in _TORZNAB_CAT_PLATFORM}
    if not mapped:
        return False, False
    if p_up in mapped:
        return False, True
    return True, False


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _stable_torznab_id(provider_id: str, title: str, url: Optional[str]) -> str:
    digest = hashlib.sha256(f"{provider_id}:{title}:{url or ''}".encode("utf-8")).hexdigest()[:12]
    return f"torznab-{digest}"

class TorznabSearchProvider(BaseSearchProvider):
    def __init__(self, provider_id: str, name: str, endpoint_url: str, api_key: str = "", is_enabled: bool = True):
        super().__init__(
            provider_id=provider_id,
            name=name,
            provider_type="torznab",
            is_enabled=is_enabled
        )
        self.endpoint_url = endpoint_url.strip()
        self.api_key = api_key.strip()

    def _build_url(self, params: Dict[str, str]) -> str:
        parsed = urllib.parse.urlparse(self.endpoint_url)
        existing_params = dict(urllib.parse.parse_qsl(parsed.query))
        existing_params.update(params)
        if self.api_key and "apikey" not in existing_params:
            existing_params["apikey"] = self.api_key
            
        new_query = urllib.parse.urlencode(existing_params)
        return urllib.parse.urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            new_query,
            parsed.fragment
        ))

    async def test_connection(self) -> Dict[str, Any]:
        """Tests caps or basic ping to verify endpoint and API key."""
        test_url = self._build_url({"t": "caps"})
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                resp = await client.get(test_url)
                if resp.status_code == 200:
                    return {"status": "ok", "message": "Successfully connected to Torznab endpoint"}
                # Try fallback search ping
                fallback_url = self._build_url({"t": "search", "q": "ping", "limit": "1"})
                resp2 = await client.get(fallback_url)
                if resp2.status_code == 200:
                    return {"status": "ok", "message": "Successfully connected to Torznab endpoint"}
                return {"status": "error", "message": f"Endpoint returned HTTP {resp.status_code}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def search(self, query: str, platform: str, limit: int = 15) -> List[Dict[str, Any]]:
        clean_query = query.strip()
        if not clean_query:
            return []

        p_up = (platform or "").strip().upper()
        is_specific_console = bool(p_up and p_up not in ("ALL", "RETRO", "WINDOWS"))
        q_plat_tag = "Switch 2" if p_up == "SWITCH2" else ("" if p_up in ("", "ALL", "RETRO") else platform.strip())
        search_query = f"{clean_query} {q_plat_tag}".strip()
        search_url = self._build_url({
            "t": "search",
            "q": search_query,
            "limit": str(limit)
        })

        results = []
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                headers = {"User-Agent": "OmniVault/1.0 Torznab Client"}
                resp = await client.get(search_url, headers=headers)
                if resp.status_code != 200:
                    return []

                content_type = resp.headers.get("content-type", "").lower()
                text = resp.text

                # Parse JSON if returned
                if "json" in content_type or text.strip().startswith("{"):
                    import json
                    try:
                        data = json.loads(text)
                        items = []
                        if isinstance(data, list):
                            items = data
                        elif isinstance(data, dict):
                            channel = data.get("channel", {})
                            items = channel.get("item", []) if isinstance(channel, dict) else data.get("items", [])

                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            try:
                                title = str(item.get("title") or "Unknown Title").strip()
                                raw_cat = item.get("category")
                                cat_vals = [str(c) for c in raw_cat] if isinstance(raw_cat, list) else ([str(raw_cat)] if raw_cat is not None else [])
                                cat_conflict, cat_match = _cats_conflict_and_match(cat_vals, platform)
                                if cat_conflict:
                                    continue
                                if _platform_conflicts(title, platform, query_title=query):
                                    continue
                                if is_specific_console and not cat_match and not _has_positive_platform_evidence(title, platform):
                                    continue
                                matched, m_score = title_matches_game(query, title, platform=platform, strict=True)
                                if not matched:
                                    continue
                                raw_link = str(item.get("link") or "").strip()
                                magnet = item.get("magneturl") or (raw_link if raw_link.startswith("magnet:") else None)
                                enc = item.get("enclosure") if isinstance(item.get("enclosure"), dict) else {}
                                torrent_url = (enc.get("@url") or raw_link or None) if not magnet else None
                                size_bytes = _safe_int(item.get("size"), 0)
                                size_mb = round(size_bytes / (1024 * 1024), 2) if size_bytes > 0 else 0.0
                                seeders = _safe_int(item.get("seeders"), 0)

                                results.append({
                                    "id": _stable_torznab_id(self.provider_id, title, magnet or torrent_url),
                                    "title": title,
                                    "platform": platform,
                                    "platform_name": platform,
                                    "source": f"{self.name} (Torznab)",
                                    "source_id": self.provider_id,
                                    "source_name": self.name,
                                    "direct_download_url": None,
                                    "magnet_uri": magnet,
                                    "torrent_url": torrent_url,
                                    "file_size_mb": size_mb,
                                    "seeders": seeders,
                                    "leechers": _safe_int(item.get("peers"), 0),
                                    "match_score": m_score,
                                    "description": f"Retrieved via custom Torznab feed ({self.name}).",
                                    "year": None,
                                })
                            except Exception:
                                continue
                        return results
                    except Exception:
                        pass

                # Parse Torznab XML RSS
                try:
                    root = ET.fromstring(text)
                    channel = root.find("channel")
                    if channel is not None:
                        for item in channel.findall("item"):
                            title_elem = item.find("title")
                            title = title_elem.text if title_elem is not None and title_elem.text else "Unknown"
                            cat_vals: List[str] = []
                            for cat_el in item.findall("category"):
                                if cat_el.text:
                                    cat_vals.append(cat_el.text.strip())
                            for attr in item.findall("{http://torznab.com/schemas/2015/feed}attr"):
                                if attr.get("name") == "category" and attr.get("value"):
                                    cat_vals.append(str(attr.get("value")).strip())
                            cat_conflict, cat_match = _cats_conflict_and_match(cat_vals, platform)
                            if cat_conflict:
                                continue
                            if _platform_conflicts(title, platform, query_title=query):
                                continue
                            if is_specific_console and not cat_match and not _has_positive_platform_evidence(title, platform):
                                continue
                            matched, m_score = title_matches_game(query, title, platform=platform, strict=True)
                            if not matched:
                                continue
                            
                            enclosure = item.find("enclosure")
                            torrent_url = enclosure.get("url") if enclosure is not None else None
                            size_bytes = int(enclosure.get("length", 0)) if enclosure is not None and enclosure.get("length") else 0
                            
                            # Check torznab attributes
                            magnet_uri = None
                            seeders = None
                            leechers = None
                            
                            for attr in item.findall("{http://torznab.com/schemas/2015/feed}attr"):
                                name = attr.get("name")
                                val = attr.get("value")
                                if name == "magneturl":
                                    magnet_uri = val
                                elif name == "seeders":
                                    seeders = _safe_int(val, 0)
                                elif name == "peers":
                                    leechers = _safe_int(val, 0)
                                elif name == "size" and not size_bytes:
                                    size_bytes = _safe_int(val, 0)

                            size_mb = round(size_bytes / (1024 * 1024), 2) if size_bytes > 0 else 0.0

                            results.append({
                                "id": _stable_torznab_id(self.provider_id, title, magnet_uri or torrent_url),
                                "title": title,
                                "platform": platform,
                                "platform_name": platform,
                                "source": f"{self.name} (Torznab)",
                                "source_id": self.provider_id,
                                "source_name": self.name,
                                "direct_download_url": None,
                                "magnet_uri": magnet_uri,
                                "torrent_url": torrent_url,
                                "file_size_mb": size_mb,
                                "seeders": seeders,
                                "leechers": leechers,
                                "match_score": m_score,
                                "description": f"Retrieved via user-configured Torznab feed ({self.name}).",
                                "year": None
                            })
                except Exception as xml_err:
                    print(f"[Torznab XML Parse Error]: {xml_err}")

        except Exception as e:
            print(f"[Torznab Provider '{self.name}' Error]: {e}")

        return results
