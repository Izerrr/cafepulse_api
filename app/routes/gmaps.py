import os
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request
from app.extensions import db
from app.models.cafe import Cafe, SiteEvent
from app.services.auth_service import enforce_write_auth, is_table_available
from app.services.gmaps_service import calculate_distance_meters, parse_google_maps_url
from app.services.schema_compat import find_existing_cafe_id_by_place_id

gmaps_bp = Blueprint("gmaps", __name__, url_prefix="/api/gmaps")


def find_duplicate_cafe(name: str, lat: float, lng: float, google_place_id: str | None = None):
    """Find whether a cafe already exists by place_id, name equality, or <15m pin / <60m similar name."""
    if google_place_id:
        matched_id = find_existing_cafe_id_by_place_id(google_place_id)
        if matched_id:
            cafe = Cafe.query.filter_by(id=matched_id, is_active=True).first()
            if cafe:
                return cafe

    norm_name = name.strip().lower()
    active_cafes = Cafe.query.filter_by(is_active=True).all()
    for cafe in active_cafes:
        existing_norm = cafe.name.strip().lower()
        dist = None
        if cafe.latitude is not None and cafe.longitude is not None:
            dist = calculate_distance_meters(
                lat, lng, float(cafe.latitude), float(cafe.longitude)
            )
        if existing_norm == norm_name and (dist is None or dist < 250):
            return cafe
        if dist is not None:
            if dist < 15:
                return cafe
            if dist < 60 and len(min(existing_norm, norm_name, key=len)) >= 5 and (
                existing_norm in norm_name or norm_name in existing_norm
            ):
                return cafe
    return None


@gmaps_bp.route("/parse", methods=["POST"])
def parse_gmaps_link():
    auth_err = enforce_write_auth(curator_only=True)
    if auth_err:
        return auth_err
    try:
        # Optional daily parse quota guard when site_events table is available
        daily_limit = int(os.getenv("GMAPS_DAILY_PARSE_LIMIT", "60") or "60")
        if daily_limit > 0 and is_table_available("site_events"):
            today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            used_today = SiteEvent.query.filter(
                SiteEvent.event_type == "gmaps_parse",
                SiteEvent.created_at >= today_start,
            ).count()
            if used_today >= daily_limit:
                return jsonify({
                    "status": "error",
                    "message": f"Batas harian parser Google Maps ({daily_limit}/hari) tercapai.",
                }), 429

        data = request.get_json(silent=True) or {}
        raw_url = (data.get("url") or "").strip()
        if not raw_url:
            return jsonify({
                "status": "error",
                "message": "Tautan Google Maps wajib diisi pada field 'url'.",
                "error": "Tautan Google Maps harus diisi.",
            }), 400

        candidate, err = parse_google_maps_url(raw_url)
        if err or not candidate:
            return jsonify({
                "status": "error",
                "message": err or "Tautan Google Maps tidak dapat diurai.",
                "error": err or "Tautan Google Maps tidak dapat diurai.",
            }), 422

        if is_table_available("site_events"):
            try:
                db.session.add(SiteEvent(event_type="gmaps_parse", event_metadata={"source": "admin"}))
                db.session.commit()
            except Exception:
                db.session.rollback()

        existing = find_duplicate_cafe(
            candidate["name"],
            candidate["latitude"],
            candidate["longitude"],
            candidate.get("place_id"),
        )

        return jsonify({
            "status": "success",
            "success": True,
            "already_synced": existing is not None,
            "existing_cafe": existing.to_dict() if existing else None,
            "candidate": candidate,
        }), 200
    except Exception:
        current_app.logger.exception("Error saat parsing tautan Google Maps")
        return jsonify({
            "status": "error",
            "message": "Gagal memproses tautan Google Maps.",
            "error": "Gagal memproses tautan Google Maps.",
        }), 500
