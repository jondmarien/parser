#!/usr/bin/env python3
"""
Shared HTML parser for Google local search results (Path A).
Parses HTML from udm=1 / tbm=lcl pages and returns list of dicts for GBPListing.from_dict.
"""

import re
from typing import Any, Dict, List

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # type: ignore


def _unescape_jsl(s: str) -> str:
    """Unescape \\x3c -> < etc. in jsl.dh HTML fragments."""
    return s.encode("utf-8").decode("unicode_escape") if "\\x" in s else s


def _is_generic_map_link(href: str, link_text: str, place_id: str, cid: str) -> bool:
    """Exclude the main 'Maps' / 'View larger map' link that has no place_id/cid."""
    if place_id or cid:
        return False
    href_lower = href.lower()
    # Generic "open in Maps" / "View larger map" search link
    if "output=search" in href_lower and "source=lnms" in href_lower:
        return True
    if (link_text or "").strip().lower() == "maps" and ("maps.google" in href_lower or "google.com/maps" in href_lower):
        return True
    return False


def _extract_from_link(href: str, link_text: str) -> Dict[str, Any] | None:
    """Build a minimal listing dict from a single link href and text. Returns None if link is junk (e.g. generic Maps)."""
    place_id = ""
    cid = ""
    if "query_place_id=" in href:
        m = re.search(r"query_place_id=([^&]+)", href)
        if m:
            place_id = m.group(1).strip()
    if "place_id=" in href:
        m = re.search(r"place_id=([^&]+)", href)
        if m:
            place_id = m.group(1).strip()
    if "cid=" in href:
        m = re.search(r"cid=(\d+)", href)
        if m:
            cid = m.group(1)
    # Place ID in path: /place/Name/g/1xxxx or /maps/place/...
    if not place_id and "/g/" in href:
        m = re.search(r"/g/([^/?#&]+)", href)
        if m:
            place_id = "Ch" + m.group(1) if not m.group(1).startswith("Ch") else m.group(1)
    if not place_id and "/place/" in href:
        m = re.search(r"place_id=([^&]+)", href)
        if not m:
            m = re.search(r"/place/[^/]+/([^/?#]+)", href)
        if m:
            place_id = m.group(1).strip()

    if _is_generic_map_link(href, link_text, place_id, cid):
        return None

    gmaps = href.strip()
    if href.startswith("/"):
        gmaps = "https://www.google.com" + href
    elif not gmaps.startswith("http"):
        gmaps = ""

    name = (link_text or "").strip()
    if not name and place_id:
        name = f"Place {place_id[:20]}"

    return {
        "name": name or "",
        "place_id": place_id,
        "cid": cid,
        "google_maps_link": gmaps,
        "address": "",
    }


def _parse_links_soup(html: str) -> List[Dict[str, Any]]:
    """Use BeautifulSoup to find links to maps/place or with cid/place_id."""
    if not BeautifulSoup:
        return []
    soup = BeautifulSoup(html, "html.parser")
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if not href:
            continue
        if "maps.google" in href or "google.com/maps" in href or "query_place_id=" in href or "cid=" in href or "/place/" in href or "/g/" in href:
            text = (a.get_text() or "").strip()
            rec = _extract_from_link(href, text)
            if rec is None:
                continue
            key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
            if key and key not in seen:
                seen.add(key)
                out.append(rec)
    return out


def _parse_jsl_dh(html: str) -> List[Dict[str, Any]]:
    """Extract HTML from jsl.dh('id', \"...\") and parse for links."""
    # Match jsl.dh('...', "escaped html with \x3cdiv...")
    pattern = re.compile(r'jsl\.dh\s*\(\s*[^,]+,\s*["\']((?:[^"\'\\]|\\.)*)["\']\s*\)', re.DOTALL)
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for m in pattern.finditer(html):
        frag = m.group(1)
        frag = frag.replace("\\x3c", "<").replace("\\x3e", ">").replace("\\x22", '"').replace("\\x27", "'")
        # Find hrefs in fragment
        for href_m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', frag):
            href = href_m.group(1)
            if "maps" in href or "place" in href or "query_place_id=" in href or "cid=" in href:
                rec = _extract_from_link(href, "")
                if rec is None:
                    continue
                key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
                if key and key not in seen:
                    seen.add(key)
                    out.append(rec)
    return out


def _parse_hrefs_regex(html: str) -> List[Dict[str, Any]]:
    """Fallback: regex for href= with maps/place/cid."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html):
        href = m.group(1)
        if "google.com/maps" in href or "query_place_id=" in href or "cid=" in href or "/place/" in href or "/g/" in href:
            rec = _extract_from_link(href, "")
            if rec is None:
                continue
            key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
            if key and key not in seen:
                seen.add(key)
                out.append(rec)
    return out


def parse_local_results_html(html: str) -> List[Dict[str, Any]]:
    """
    Parse Google local search results HTML (udm=1 / tbm=lcl) into a list of
    dicts suitable for GBPListing.from_dict(..., query=...).

    Tries: (1) BeautifulSoup link extraction, (2) jsl.dh fragment parsing,
    (3) raw regex href extraction. Deduplicates by place_id/cid/href.
    """
    if not (html or "").strip():
        return []

    all_recs: List[Dict[str, Any]] = []
    seen_keys: set = set()

    for rec in _parse_links_soup(html):
        key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
        if key and key not in seen_keys:
            seen_keys.add(key)
            all_recs.append(rec)

    for rec in _parse_jsl_dh(html):
        key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
        if key and key not in seen_keys:
            seen_keys.add(key)
            all_recs.append(rec)

    for rec in _parse_hrefs_regex(html):
        key = rec.get("place_id") or rec.get("cid") or rec.get("google_maps_link", "")
        if key and key not in seen_keys:
            seen_keys.add(key)
            all_recs.append(rec)

    return all_recs
