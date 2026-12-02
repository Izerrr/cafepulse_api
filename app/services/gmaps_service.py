import html as html_lib
import ipaddress
import json
import math
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

SOLO_CENTER_LAT = -7.562
SOLO_CENTER_LNG = 110.818

ALLOWED_GMAPS_HOSTS = {
    "maps.app.goo.gl",
    "goo.gl",
    "google.com",
    "www.google.com",
    "maps.google.com",
    "google.co.id",
    "www.google.co.id",
    "maps.google.co.id",
}

SOLO_DISTRICTS = (
    "Banjarsari",
    "Jebres",
    "Laweyan",
    "Pasar Kliwon",
    "Serengan",
    "Kartasura",
    "Colomadu",
    "Grogol",
    "Solo Baru",
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def calculate_distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters using the Haversine formula."""
    earth_radius = 6371000.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lon / 2) ** 2
    )
    return earth_radius * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def infer_place_category(name: str, extra: str = "") -> str:
    """Infer CafePulse backend category ('CAFE' | 'WARKOP' | 'RESTO') from place metadata."""
    lower = f"{name} {extra}".lower()
    if any(
        kw in lower
        for kw in ("warkop", "wedang", "hik", "angkringan", "warmindo", "kopi tarik")
    ):
        return "WARKOP"
    if any(
        kw in lower
        for kw in (
            "resto",
            "restoran",
            "rumah makan",
            "soto",
            "bakso",
            "bistik",
            "selat",
            "kitchen",
            "diner",
            "eatery",
            "warung makan",
        )
    ) and not any(kw in lower for kw in ("kopi", "coffee", "cafe", "kafe", "roastery")):
        return "RESTO"
    return "CAFE"


def extract_district(address: str) -> Optional[str]:
    """Extract Surakarta subdistrict name from a formatted address if present."""
    lower = address.lower()
    for district in SOLO_DISTRICTS:
        if district.lower() in lower:
            return district
    return None


def extract_google_maps_url(raw_text: str) -> Optional[str]:
    """Extract the first http(s) URL from a raw string or mobile Share clipboard text."""
    text = (raw_text or "").strip()
    if not text:
        return None
    match = re.search(r"https?://[^\s<>\"']+", text, re.IGNORECASE)
    return match.group(0).rstrip(".,);]") if match else None


def is_allowed_gmaps_url(raw_url: str) -> bool:
    """Strictly validate that the URL points to an official Google Maps / Maps shortener host."""
    try:
        parsed = urllib.parse.urlparse(raw_url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host not in ALLOWED_GMAPS_HOSTS:
        return False
    if host == "goo.gl" and not parsed.path.startswith("/maps"):
        return False
    if host in ("google.com", "www.google.com", "google.co.id", "www.google.co.id"):
        return parsed.path.startswith("/maps") or parsed.path.startswith("/url")
    return True


def _validate_public_host(hostname: str) -> None:
    """Block SSRF against loopback, private, link-local, and reserved IP ranges."""
    addr_info = socket.getaddrinfo(hostname, None)
    if not addr_info:
        raise ValueError("Host tidak dapat di-resolve.")
    for entry in addr_info:
        ip_str = entry[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("Host mengarah ke jaringan privat/lokal yang dilarang.")


def fetch_gmaps_with_safe_redirects(start_url: str, max_hops: int = 6) -> Tuple[str, str]:
    """Follow Google Maps redirects manually while validating every hop against SSRF."""
    current_url = start_url
    opener = urllib.request.build_opener(_NoRedirectHandler())

    for _ in range(max_hops):
        if not is_allowed_gmaps_url(current_url):
            raise ValueError("URL tujuan bukan domain Google Maps yang diizinkan.")
        parsed = urllib.parse.urlparse(current_url)
        if not parsed.hostname:
            raise ValueError("Hostname URL tidak valid.")
        _validate_public_host(parsed.hostname)

        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8",
            },
            method="GET",
        )
        try:
            with opener.open(req, timeout=8) as resp:
                status = getattr(resp, "status", 200)
                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        break
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue
                body = resp.read(350_000).decode("utf-8", errors="ignore")
                return current_url, body
        except urllib.error.HTTPError as err:
            if err.code in (301, 302, 303, 307, 308):
                location = err.headers.get("Location")
                if not location:
                    break
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            return current_url, ""

    return current_url, ""


def _fetch_json(url: str, timeout: int = 6) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "CafePulse-Solo/1.0 (https://cafepulse.izerworks.my.id)",
            "Accept-Language": "id",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _reverse_geocode_nominatim(lat: float, lng: float) -> Optional[Dict[str, Any]]:
    try:
        url = (
            "https://nominatim.openstreetmap.org/reverse"
            f"?format=json&lat={lat}&lon={lng}&zoom=18&addressdetails=1&namedetails=1"
        )
        return _fetch_json(url, timeout=6)
    except Exception:
        return None


def _forward_geocode_nominatim(place_name: str) -> Optional[Dict[str, Any]]:
    try:
        q = urllib.parse.quote(f"{place_name} Surakarta")
        url = f"https://nominatim.openstreetmap.org/search?format=json&q={q}&limit=1&addressdetails=1"
        results = _fetch_json(url, timeout=6)
        if isinstance(results, list) and results:
            return results[0]
    except Exception:
        return None
    return None


def _nearby_overpass_poi(lat: float, lng: float) -> Optional[Dict[str, Any]]:
    try:
        query = (
            f'[out:json][timeout:4];(node(around:45,{lat},{lng})["name"];'
            f'way(around:45,{lat},{lng})["name"];);out center 5;'
        )
        url = f"https://overpass-api.de/api/interpreter?data={urllib.parse.quote(query)}"
        data = _fetch_json(url, timeout=5)
        for el in data.get("elements", []):
            tags = el.get("tags") or {}
            if tags.get("name") and any(
                tags.get(k) for k in ("amenity", "shop", "cuisine", "tourism")
            ):
                return tags
    except Exception:
        return None
    return None


def _extract_meta_content(html: str, attr_name: str, attr_value: str) -> Optional[str]:
    patterns = [
        rf'<meta[^>]*{attr_name}=["\']{re.escape(attr_value)}["\'][^>]*content=["\']([^"\']+)["\']',
        rf'<meta[^>]*content=["\']([^"\']+)["\'][^>]*{attr_name}=["\']{re.escape(attr_value)}["\']',
    ]
    for pat in patterns:
        match = re.search(pat, html, re.IGNORECASE)
        if match:
            return html_lib.unescape(match.group(1)).strip()
    return None


def parse_google_maps_url(raw_input: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Parse a Google Maps link or mobile Share snippet into place metadata.
    Returns (candidate_dict, error_message).
    """
    extracted_url = extract_google_maps_url(raw_input)
    if not extracted_url:
        return None, "Tautan Google Maps harus berupa URL yang valid."

    if not is_allowed_gmaps_url(extracted_url):
        return (
            None,
            "Hanya tautan resmi Google Maps (maps.app.goo.gl, goo.gl/maps, google.com/maps) yang didukung.",
        )

    final_url = extracted_url
    html = ""
    try:
        final_url, html = fetch_gmaps_with_safe_redirects(extracted_url)
    except ValueError as err:
        return None, str(err)
    except Exception:
        # Keep raw extracted_url and try regex extraction if network fetch fails
        final_url = extracted_url

    parsed = urllib.parse.urlparse(final_url)
    qs = urllib.parse.parse_qs(parsed.query)

    lat: Optional[float] = None
    lng: Optional[float] = None
    coordinate_estimated = False
    place_id: Optional[str] = None

    # 1. Extract Google Place ID / Feature ID when present
    if "place_id" in qs and qs["place_id"]:
        place_id = qs["place_id"][0]
    else:
        ftid_match = re.search(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)", final_url)
        if ftid_match:
            place_id = ftid_match.group(1)
        elif "ftid" in qs and qs["ftid"]:
            place_id = qs["ftid"][0]
        elif "cid" in qs and qs["cid"]:
            place_id = f"cid:{qs['cid'][0]}"

    # 2. Extract Coordinates (highest accuracy first)
    exact_match = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", final_url)
    if exact_match:
        lat = float(exact_match.group(1))
        lng = float(exact_match.group(2))

    if lat is None:
        at_match = re.search(r"/@(-?\d+\.\d+),(-?\d+\.\d+)", final_url)
        if at_match:
            lat = float(at_match.group(1))
            lng = float(at_match.group(2))

    if lat is None:
        for key in ("q", "ll", "query", "center"):
            val = (qs.get(key) or [None])[0]
            if val:
                coord_match = re.match(r"^\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*$", val)
                if coord_match:
                    lat = float(coord_match.group(1))
                    lng = float(coord_match.group(2))
                    break

    # HTML staticmap / APP_INITIALIZATION_STATE fallback for ?cid= / ?ftid= URLs
    if lat is None and html:
        og_image = _extract_meta_content(html, "property", "og:image") or _extract_meta_content(
            html, "itemprop", "image"
        )
        if og_image and "staticmap" in og_image:
            sm_parsed = urllib.parse.urlparse(og_image)
            sm_qs = urllib.parse.parse_qs(sm_parsed.query)
            center_val = (sm_qs.get("center") or [""])[0]
            zoom_val = int((sm_qs.get("zoom") or ["0"])[0] or 0)
            c_match = re.match(r"^\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*$", center_val)
            # Only trust staticmap center if zoomed into an actual place/street (>= 13)
            if c_match and zoom_val >= 13:
                lat = float(c_match.group(1))
                lng = float(c_match.group(2))

    # 3. Extract Place Name
    place_name = ""
    place_path_match = re.search(r"/place/([^/@?]+)", parsed.path)
    if place_path_match:
        place_name = urllib.parse.unquote_plus(place_path_match.group(1))

    if not place_name:
        search_path_match = re.search(r"/search/([^/@?]+)", parsed.path)
        if search_path_match:
            place_name = urllib.parse.unquote_plus(search_path_match.group(1))

    if not place_name:
        for key in ("q", "query"):
            val = (qs.get(key) or [""])[0].strip()
            if (
                val
                and not re.match(r"^-?\d+\.\d+\s*,\s*-?\d+\.\d+$", val)
                and not val.startswith("place_id:")
            ):
                place_name = urllib.parse.unquote_plus(val)
                break

    if not place_name and html:
        og_title = _extract_meta_content(html, "property", "og:title") or _extract_meta_content(
            html, "itemprop", "name"
        )
        if og_title and og_title.lower() != "google maps":
            place_name = re.sub(r"\s*-\s*Google Maps$", "", og_title, flags=re.IGNORECASE).strip()

    place_name = re.sub(r"\s+", " ", place_name).strip()

    # Reject completely empty unresolved links (e.g. generic cid/ftid when no API key is present)
    if not place_name and lat is None:
        return (
            None,
            "Tautan tidak memuat nama tempat atau koordinat yang bisa dibaca (mis. tautan ?cid= tanpa nama tempat). Buka tempatnya di Google Maps lalu salin link lengkap (/maps/place/...).",
        )

    resolved_address = "Surakarta, Jawa Tengah"
    opening_hours: Optional[str] = None
    extra_category_hint = ""

    # 4. Complete missing fields via Overpass POI / Nominatim Geocoding
    if lat is not None and lng is not None and not place_name:
        poi_tags = _nearby_overpass_poi(lat, lng)
        if poi_tags and poi_tags.get("name"):
            place_name = poi_tags["name"]
            street = poi_tags.get("addr:street") or "Surakarta"
            house_no = f" No. {poi_tags['addr:housenumber']}" if poi_tags.get("addr:housenumber") else ""
            resolved_address = f"{street}{house_no}, Surakarta"
            opening_hours = poi_tags.get("opening_hours") or None
            extra_category_hint = f"{poi_tags.get('amenity', '')} {poi_tags.get('cuisine', '')}"
        else:
            rev = _reverse_geocode_nominatim(lat, lng)
            if rev:
                addr = rev.get("address") or {}
                place_name = (
                    rev.get("name")
                    or addr.get("cafe")
                    or addr.get("restaurant")
                    or addr.get("fast_food")
                    or addr.get("amenity")
                    or f"Titik Kafe di {addr.get('road') or addr.get('neighbourhood') or 'Surakarta'}"
                )
                resolved_address = rev.get("display_name") or resolved_address
            else:
                place_name = f"Titik Google Maps ({lat:.4f}, {lng:.4f})"
    elif lat is None and place_name:
        fwd = _forward_geocode_nominatim(place_name)
        if fwd and "lat" in fwd and "lon" in fwd:
            lat = float(fwd["lat"])
            lng = float(fwd["lon"])
            resolved_address = fwd.get("display_name") or f"{place_name}, Surakarta"
        else:
            lat = SOLO_CENTER_LAT
            lng = SOLO_CENTER_LNG
            resolved_address = f"{place_name}, Surakarta (periksa posisi pin)"
            coordinate_estimated = True
    elif lat is not None and lng is not None and place_name:
        rev = _reverse_geocode_nominatim(lat, lng)
        if rev:
            addr = rev.get("address") or {}
            road = addr.get("road") or addr.get("suburb") or addr.get("neighbourhood") or "Surakarta"
            house_no = f" No. {addr['house_number']}" if addr.get("house_number") else ""
            suburb = addr.get("suburb") or addr.get("village") or ""
            city = addr.get("city") or addr.get("county") or "Surakarta"
            parts = [p for p in (f"{road}{house_no}", suburb, city) if p]
            resolved_address = ", ".join(dict.fromkeys(parts))
        else:
            resolved_address = f"{place_name}, Surakarta, Jawa Tengah"

    final_lat = lat if lat is not None else SOLO_CENTER_LAT
    final_lng = lng if lng is not None else SOLO_CENTER_LNG
    category = infer_place_category(place_name, extra_category_hint)
    district = extract_district(resolved_address)

    return {
        "id": f"gmap-parsed-{place_id or abs(hash(final_url)) % 10**8}",
        "name": place_name,
        "address": resolved_address,
        "district": district,
        "latitude": final_lat,
        "longitude": final_lng,
        "opening_hours": opening_hours,
        "google_maps_url": extracted_url,
        "resolved_url": final_url,
        "place_id": place_id,
        "category": category.lower(),
        "coordinate_estimated": coordinate_estimated,
        "source": "google_maps_link",
    }, None
