from datetime import datetime, timedelta, timezone
from flask import Blueprint, current_app, jsonify, request

from app.extensions import db
from app.models.cafe import Cafe, CafeSuggestion, Review, SiteEvent
from app.services.auth_service import get_app_setting, hash_client_ip, is_table_available
from app.services.gmaps_service import extract_google_maps_url, is_allowed_gmaps_url
from app.services.schema_compat import fetch_review_names_map

public_bp = Blueprint("public_extra", __name__, url_prefix="/api")

PUBLIC_SETTING_DEFAULTS = {
    "public_reviews_enabled": True,
    "public_map_scan_enabled": True,
    "maintenance_banner": "",
    "default_map_engine": "leaflet",
    "hero_announcement": "",
}

ALLOWED_EVENT_TYPES = {
    "view_map",
    "open_cafe_detail",
    "click_directions",
    "apply_filter",
    "search_query",
}

SUGGESTION_RATE_LIMIT = 5
SUGGESTION_RATE_WINDOW_MINUTES = 10


@public_bp.route("/public/settings", methods=["GET"])
def get_public_settings():
    settings = {
        key: get_app_setting(key, default)
        for key, default in PUBLIC_SETTING_DEFAULTS.items()
    }
    res = jsonify({"status": "success", "data": settings})
    res.headers["Cache-Control"] = "public, s-maxage=60, stale-while-revalidate=300"
    return res, 200


@public_bp.route("/reviews/recent", methods=["GET"])
def get_recent_reviews():
    try:
        raw_limit = request.args.get("limit", "2")
        try:
            limit = max(1, min(10, int(raw_limit)))
        except (TypeError, ValueError):
            limit = 2

        rows = (
            db.session.query(Review, Cafe.name)
            .join(Cafe, Review.cafe_id == Cafe.id)
            .filter(Cafe.is_active == True)
            .order_by(Review.created_at.desc())
            .limit(limit)
            .all()
        )
        names_map = fetch_review_names_map([r.id for r, _ in rows])
        data = []
        for rev, cafe_name in rows:
            item = rev.to_dict(reviewer_name=names_map.get(rev.id))
            item["cafe_name"] = cafe_name
            data.append(item)

        res = jsonify({"status": "success", "total": len(data), "data": data})
        res.headers["Cache-Control"] = "public, s-maxage=30, stale-while-revalidate=120"
        return res, 200
    except Exception:
        current_app.logger.exception("Gagal mengambil ulasan terbaru")
        return jsonify({"status": "error", "message": "Gagal mengambil ulasan terbaru."}), 500


@public_bp.route("/suggestions", methods=["POST"])
def create_suggestion():
    if not is_table_available("cafe_suggestions"):
        return jsonify({
            "status": "error",
            "message": "Fitur saran tempat belum aktif (migrasi 002 belum dijalankan).",
        }), 503

    data = request.get_json(silent=True) or {}

    # Honeypot trap for bots
    if str(data.get("website") or "").strip():
        return jsonify({
            "status": "success",
            "message": "Terima kasih, saranmu sudah masuk antrean kurasi.",
        }), 201

    raw_url = str(data.get("maps_url") or data.get("url") or "").strip()
    extracted = extract_google_maps_url(raw_url)
    if not extracted or not is_allowed_gmaps_url(extracted):
        return jsonify({
            "status": "error",
            "message": "Masukkan tautan resmi Google Maps yang valid (maps.app.goo.gl atau google.com/maps).",
        }), 400

    note = str(data.get("note") or "").strip()[:500] or None
    submitter_name = str(data.get("submitter_name") or "").strip()[:100] or None
    ip_hash = hash_client_ip(request.remote_addr)

    try:
        window_start = datetime.now(timezone.utc) - timedelta(minutes=SUGGESTION_RATE_WINDOW_MINUTES)
        recent_count = (
            CafeSuggestion.query.filter(
                CafeSuggestion.ip_hash == ip_hash,
                CafeSuggestion.created_at >= window_start,
            ).count()
        )
        if recent_count >= SUGGESTION_RATE_LIMIT:
            return jsonify({
                "status": "error",
                "message": "Terlalu banyak saran dikirim dalam waktu singkat. Coba lagi beberapa menit lagi.",
            }), 429

        suggestion = CafeSuggestion(
            maps_url=extracted,
            note=note,
            submitter_name=submitter_name,
            ip_hash=ip_hash,
            status="pending",
        )
        db.session.add(suggestion)
        db.session.commit()
        return jsonify({
            "status": "success",
            "message": "Terima kasih! Saranmu masuk antrean kurasi admin.",
            "data": suggestion.to_dict(),
        }), 201
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal menyimpan saran kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal menyimpan saran tempat.",
        }), 500


@public_bp.route("/events", methods=["POST"])
def record_site_event():
    if not is_table_available("site_events"):
        return jsonify({"status": "success", "recorded": False}), 202

    data = request.get_json(silent=True) or {}
    event_type = str(data.get("event_type") or "").strip().lower()
    if event_type not in ALLOWED_EVENT_TYPES:
        return jsonify({
            "status": "error",
            "message": f"event_type '{event_type}' tidak valid.",
        }), 400

    cafe_id = data.get("cafe_id")
    if cafe_id is not None:
        try:
            cafe_id = int(cafe_id)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "cafe_id harus berupa integer."}), 400

    raw_meta = data.get("metadata")
    safe_meta = raw_meta if isinstance(raw_meta, dict) else None

    try:
        ev = SiteEvent(
            event_type=event_type,
            cafe_id=cafe_id,
            ip_hash=hash_client_ip(request.remote_addr),
            event_metadata=safe_meta,
        )
        db.session.add(ev)
        db.session.commit()
        return jsonify({"status": "success", "recorded": True}), 201
    except Exception:
        db.session.rollback()
        current_app.logger.debug("Event analytics gagal direkam")
        return jsonify({"status": "success", "recorded": False}), 202
