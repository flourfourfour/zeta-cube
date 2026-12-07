"""Searches open-access public domain image collections for card art.

Sources (all free, no API key needed):
- Openverse (api.openverse.org): public domain / CC0 images from Flickr Commons, museums and libraries.
  Anonymous use is limited to 20 searches a minute and 200 a day.
- Cleveland Museum of Art Open Access (openaccess-api.clevelandart.org): CC0 artworks.
- Art Institute of Chicago (api.artic.edu): public domain artworks, served through IIIF.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import requests

USER_AGENT = "zeta-cube-card-studio/1.0 (personal playtest proxy tool)"
# The Art Institute asks API users to identify themselves with AIC-User-Agent
HEADERS = {"User-Agent": USER_AGENT, "AIC-User-Agent": USER_AGENT}
TIMEOUT = 20
PAGE_SIZE = 20  # Openverse's maximum for anonymous use

OPENVERSE_URL = "https://api.openverse.org/v1/images/"
CLEVELAND_URL = "https://openaccess-api.clevelandart.org/api/artworks/"
AIC_URL = "https://api.artic.edu/api/v1/artworks/search"


class SearchError(Exception):
    """A search failed in a way worth showing the user (rate limit, outage)."""


@dataclass
class ArtResult:
    source: str
    title: str
    creator: str
    thumb_url: str
    full_url: str
    page_url: str
    license: str

    @property
    def credit(self) -> str:
        parts = [self.title or "Untitled"]
        if self.creator:
            parts.append(self.creator)
        parts.append(f"{self.source}, {self.license}")
        return " — ".join(parts) + (f" ({self.page_url})" if self.page_url else "")


def _small_version(url: str) -> str:
    """A thumbnail-sized URL for common image hosts, so previews don't download full images."""
    # Flickr: ..._b.jpg / ..._o.jpg / ....jpg -> ..._n.jpg (320px)
    m = re.match(r"^(https://live\.staticflickr\.com/\d+/\d+_[0-9a-f]+)(?:_[a-z0-9]+)?\.jpg$", url)
    if m:
        return f"{m.group(1)}_n.jpg"
    # Wikimedia Commons: .../commons/a/ab/File.jpg -> .../commons/thumb/a/ab/File.jpg/320px-File.jpg
    m = re.match(r"^(https://upload\.wikimedia\.org/wikipedia/commons)/([0-9a-f]/[0-9a-f]{2})/([^/]+)$", url)
    if m and not m.group(3).lower().endswith((".svg", ".tif", ".tiff")):
        return f"{m.group(1)}/thumb/{m.group(2)}/{m.group(3)}/320px-{m.group(3)}"
    return url


def search_openverse(query: str, page: int) -> list[ArtResult]:
    resp = requests.get(
        OPENVERSE_URL,
        params={"q": query, "license": "pdm,cc0", "page_size": PAGE_SIZE, "page": page},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    if resp.status_code == 429:
        raise SearchError("Openverse search limit reached (20 a minute, 200 a day). Try again later.")
    if resp.status_code == 400 and page > 1:
        return []  # past the last page anonymous users can reach
    resp.raise_for_status()

    results = []
    for r in resp.json().get("results", []):
        url = r.get("url")
        if not url:
            continue
        results.append(
            ArtResult(
                source="Openverse",
                title=r.get("title") or "",
                creator=r.get("creator") or "",
                thumb_url=_small_version(url),
                full_url=url,
                page_url=r.get("foreign_landing_url") or "",
                license="Public Domain" if r.get("license") == "pdm" else "CC0",
            )
        )
    return results


def search_cleveland(query: str, page: int) -> list[ArtResult]:
    resp = requests.get(
        CLEVELAND_URL,
        params={"q": query, "cc0": 1, "has_image": 1, "limit": PAGE_SIZE, "skip": (page - 1) * PAGE_SIZE},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()

    results = []
    for r in resp.json().get("data", []):
        images = r.get("images") or {}
        web = (images.get("web") or {}).get("url")
        if not web:
            continue
        creators = r.get("creators") or []
        results.append(
            ArtResult(
                source="Cleveland Museum of Art",
                title=r.get("title") or "",
                creator=(creators[0].get("description") or "") if creators else "",
                thumb_url=web,
                full_url=(images.get("print") or {}).get("url") or web,
                page_url=r.get("url") or "",
                license="CC0",
            )
        )
    return results


def search_aic(query: str, page: int) -> list[ArtResult]:
    resp = requests.post(
        AIC_URL,
        json={
            "q": query,
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"is_public_domain": True}},
                        {"exists": {"field": "image_id"}},
                    ]
                }
            },
            "fields": ["id", "title", "image_id", "artist_title"],
            "limit": PAGE_SIZE,
            "page": page,
        },
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    iiif = (payload.get("config") or {}).get("iiif_url", "https://www.artic.edu/iiif/2")

    results = []
    for r in payload.get("data", []):
        image_id = r.get("image_id")
        if not image_id:
            continue
        results.append(
            ArtResult(
                source="Art Institute of Chicago",
                title=r.get("title") or "",
                creator=r.get("artist_title") or "",
                thumb_url=f"{iiif}/{image_id}/full/200,/0/default.jpg",
                full_url=f"{iiif}/{image_id}/full/1686,/0/default.jpg",
                page_url=f"https://www.artic.edu/artworks/{r.get('id')}",
                license="Public Domain",
            )
        )
    return results


SOURCES = {
    "Openverse": search_openverse,
    "Cleveland Museum of Art": search_cleveland,
    "Art Institute of Chicago": search_aic,
}


def search(source: str, query: str, page: int = 1) -> list[ArtResult]:
    try:
        return SOURCES[source](query, page)
    except requests.RequestException as e:
        raise SearchError(f"{source}: {e}") from e


def download(url: str) -> bytes:
    resp = requests.get(url, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    return resp.content
