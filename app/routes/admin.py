import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.cafe import (
    AppSetting,
    AuditLog,
    Cafe,
    CafeSuggestion,
    Review,
    SiteEvent,
)
from app.services.auth_service import (
    create_admin_token,
    enforce_write_auth,
    extract_auth_actor,
    get_current_actor_label,
    is_admin_auth_configured,
    is_table_available,
    log_audit,
    verify_admin_credentials,
)
from app.services.schema_compat import (
    fetch_amenity_extra_map,
    fetch_cafe_extra_map,
    fetch_review_names_map,
    get_cafe_columns,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/api/admin")

VALID_MODERATION = {"pending", "audited", "rejected"}
VALID_SUGGESTION_STATUS = {"pending", "reviewed", "rejected"}
EDITABLE_SETTING_KEYS = {
    "public_reviews_enabled",
    "public_map_scan_enabled",
    "maintenance_banner",
    "default_map_engine",
    "hero_announcement",
}


def _require_admin():
    return enforce_write_auth(curator_only=True, always_require=True)


def _calc_completeness(cafe: Cafe, extra: dict, amenity_extra: dict) -> int:
    checks = [
        bool(cafe.name),
        bool(cafe.address),
        bool(cafe.opening_hours),
        bool(extra.get("cluster")),
        bool(extra.get("district")),
        bool(extra.get("google_place_id")),
        bool(extra.get("last_audited_at")),
        bool(cafe.amenities and cafe.amenities.wifi_speed_mbps is not None),
        bool(cafe.amenities and cafe.amenities.plug_score),
        bool(cafe.amenities and cafe.amenities.noise_level),
        bool(amenity_extra.get("wifi_policy")),
        bool(amenity_extra.get("seating_type")),
        bool(amenity_extra.get("price_tier")),
    ]
    return round((sum(1 for ok in checks if ok) / len(checks)) * 100)


@admin_bp.route("/auth/login", methods=["POST"])
def admin_login():
    if not is_admin_auth_configured():
        return jsonify({
            "status": "error",
            "message": "ADMIN_EMAIL, ADMIN_PASSWORD_HASH, atau ADMIN_SECRET_KEY belum dikonfigurasi di server.",
        }), 503

    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip()
    password = str(data.get("password") or "")
    if not email or not password:
        return jsonify({
            "status": "error",
            "message": "Email dan password admin wajib diisi.",
        }), 400

    if not verify_admin_credentials(email, password):
        return jsonify({
            "status": "error",
            "message": "Email atau password admin salah.",
        }), 401

    token, exp = create_admin_token(email, role="ADMIN")
    return jsonify({
        "status": "success",
        "token": token,
        "expires_at": datetime.fromtimestamp(exp, tz=timezone.utc).isoformat(),
        "admin": {
            "email": email.lower(),
            "role": "ADMIN",
        },
    }), 200


@admin_bp.route("/auth/me", methods=["GET"])
def admin_me():
    actor, err = extract_auth_actor(curator_only=True)
    if err:
        return err
    return jsonify({
        "status": "success",
        "admin": {
            "email": actor,
            "role": "ADMIN",
        },
    }), 200


@admin_bp.route("/analytics", methods=["GET"])
def admin_analytics():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    try:
        cafes = Cafe.query.options(joinedload(Cafe.amenities), selectinload(Cafe.reviews)).all()
        ids = [c.id for c in cafes]
        extra_map = fetch_cafe_extra_map(ids)
        amenity_extra_map = fetch_amenity_extra_map(ids)

        status_counts = Counter()
        cluster_counts = Counter()
        district_counts = Counter()
        wifi_speeds = []
        stale_count = 0
        completeness_scores = []
        now = datetime.now(timezone.utc)
        stale_cutoff = now - timedelta(days=90)

        for cafe in cafes:
            extra = extra_map.get(cafe.id, {})
            am_extra = amenity_extra_map.get(cafe.id, {})
            mod_status = extra.get("moderation_status") or "audited"
            status_counts[mod_status] += 1
            cluster_counts[extra.get("cluster") or "UNASSIGNED"] += 1
            district_counts[extra.get("district") or "Lainnya"] += 1

            if cafe.amenities and cafe.amenities.wifi_speed_mbps:
                wifi_speeds.append(cafe.amenities.wifi_speed_mbps)

            last_aud = extra.get("last_audited_at")
            if not last_aud:
                stale_count += 1
            else:
                try:
                    dt = datetime.fromisoformat(str(last_aud).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt < stale_cutoff:
                        stale_count += 1
                except Exception:
                    stale_count += 1

            completeness_scores.append(_calc_completeness(cafe, extra, am_extra))

        total_reviews = Review.query.count()
        pending_suggestions = (
            CafeSuggestion.query.filter_by(status="pending").count()
            if is_table_available("cafe_suggestions")
            else 0
        )

        events_summary = {}
        gmaps_parses_today = 0
        if is_table_available("site_events"):
            since_30d = now - timedelta(days=30)
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            recent_events = SiteEvent.query.filter(SiteEvent.created_at >= since_30d).all()
            ev_counter = Counter(e.event_type for e in recent_events)
            events_summary = dict(ev_counter)
            gmaps_parses_today = sum(
                1
                for e in recent_events
                if e.event_type == "gmaps_parse"
                and e.created_at
                and (e.created_at.replace(tzinfo=timezone.utc) if e.created_at.tzinfo is None else e.created_at)
                >= today_start
            )

        avg_comp = (
            round(sum(completeness_scores) / len(completeness_scores), 1)
            if completeness_scores
            else 0
        )
        low_completeness_count = sum(1 for s in completeness_scores if s < 70)

        return jsonify({
            "status": "success",
            "data": {
                "total_cafes": len(cafes),
                "by_moderation_status": dict(status_counts),
                "by_cluster": dict(cluster_counts),
                "by_district": dict(district_counts),
                "total_reviews": total_reviews,
                "pending_suggestions": pending_suggestions,
                "avg_wifi_mbps": round(sum(wifi_speeds) / len(wifi_speeds), 1) if wifi_speeds else None,
                "avg_completeness_pct": avg_comp,
                "low_completeness_count": low_completeness_count,
                "stale_cafes_over_90d": stale_count,
                "events_last_30d": events_summary,
                "gmaps_parses_today": gmaps_parses_today,
                "gmaps_daily_limit": int(os.getenv("GMAPS_DAILY_PARSE_LIMIT", "60") or "60"),
            },
        }), 200
    except Exception:
        current_app.logger.exception("Gagal menghitung analytics admin")
        return jsonify({"status": "error", "message": "Gagal memuat analytics."}), 500


@admin_bp.route("/audit-queue", methods=["GET"])
def admin_audit_queue():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    try:
        cafes = Cafe.query.options(joinedload(Cafe.amenities), selectinload(Cafe.reviews)).all()
        ids = [c.id for c in cafes]
        extra_map = fetch_cafe_extra_map(ids)
        amenity_extra_map = fetch_amenity_extra_map(ids)

        pending_cafes = []
        for cafe in cafes:
            extra = extra_map.get(cafe.id, {})
            if extra.get("moderation_status") in ("pending", "rejected"):
                am_extra = amenity_extra_map.get(cafe.id, {})
                item = cafe.to_dict(extra_meta=extra, amenity_extra=am_extra)
                item["completeness_pct"] = _calc_completeness(cafe, extra, am_extra)
                pending_cafes.append(item)

        suggestions = []
        if is_table_available("cafe_suggestions"):
            rows = (
                CafeSuggestion.query.filter_by(status="pending")
                .order_by(CafeSuggestion.created_at.desc())
                .limit(100)
                .all()
            )
            suggestions = [r.to_dict() for r in rows]

        return jsonify({
            "status": "success",
            "data": {
                "cafes": pending_cafes,
                "suggestions": suggestions,
            },
        }), 200
    except Exception:
        current_app.logger.exception("Gagal memuat antrean audit")
        return jsonify({"status": "error", "message": "Gagal memuat antrean audit."}), 500


@admin_bp.route("/suggestions/<int:suggestion_id>", methods=["PATCH"])
def update_suggestion_status(suggestion_id):
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    if not is_table_available("cafe_suggestions"):
        return jsonify({"status": "error", "message": "Tabel cafe_suggestions belum tersedia."}), 503

    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status") or "").strip().lower()
    if new_status not in VALID_SUGGESTION_STATUS:
        return jsonify({"status": "error", "message": "Status saran tidak valid."}), 400

    suggestion = db.session.get(CafeSuggestion, suggestion_id)
    if not suggestion:
        return jsonify({"status": "error", "message": "Saran tidak ditemukan."}), 404

    suggestion.status = new_status
    log_audit(
        get_current_actor_label(),
        "suggestion_status",
        "cafe_suggestion",
        suggestion.id,
        f"Status saran diubah menjadi {new_status}",
    )
    db.session.commit()
    return jsonify({"status": "success", "data": suggestion.to_dict()}), 200


@admin_bp.route("/cafes/<int:cafe_id>/moderate", methods=["PATCH"])
def moderate_cafe(cafe_id):
    auth_err = _require_admin()
    if auth_err:
        return auth_err

    data = request.get_json(silent=True) or {}
    new_status = str(data.get("moderation_status") or "").strip().lower()
    if new_status not in VALID_MODERATION:
        return jsonify({
            "status": "error",
            "message": "moderation_status harus salah satu: pending, audited, rejected.",
        }), 400

    cafe = db.session.get(Cafe, cafe_id)
    if not cafe:
        return jsonify({"status": "error", "message": "Kafe tidak ditemukan."}), 404

    cols = get_cafe_columns()
    if "moderation_status" in cols:
        params = {"cid": cafe.id, "st": new_status}
        if new_status == "audited" and "last_audited_at" in cols:
            db.session.execute(
                text(
                    "UPDATE cafepulse.cafes SET moderation_status = :st, "
                    "last_audited_at = :ts WHERE id = :cid"
                ),
                {**params, "ts": datetime.now(timezone.utc)},
            )
        else:
            db.session.execute(
                text("UPDATE cafepulse.cafes SET moderation_status = :st WHERE id = :cid"),
                params,
            )

    cafe.is_active = new_status == "audited"
    log_audit(
        get_current_actor_label(),
        "moderate_cafe",
        "cafe",
        cafe.id,
        f"Moderasi '{cafe.name}' -> {new_status}",
    )
    db.session.commit()
    return jsonify({
        "status": "success",
        "message": f"Status moderasi kafe diubah ke '{new_status}'.",
    }), 200


@admin_bp.route("/cafes/bulk-moderate", methods=["POST"])
def bulk_moderate_cafes():
    auth_err = _require_admin()
    if auth_err:
        return auth_err

    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    new_status = str(data.get("moderation_status") or "").strip().lower()
    if not isinstance(ids, list) or not ids:
        return jsonify({"status": "error", "message": "Field 'ids' wajib berupa list ID kafe."}), 400
    if new_status not in VALID_MODERATION:
        return jsonify({"status": "error", "message": "moderation_status tidak valid."}), 400

    cols = get_cafe_columns()
    updated = 0
    for raw_id in ids[:100]:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        cafe = db.session.get(Cafe, cid)
        if not cafe:
            continue
        if "moderation_status" in cols:
            if new_status == "audited" and "last_audited_at" in cols:
                db.session.execute(
                    text("UPDATE cafepulse.cafes SET moderation_status = :st, last_audited_at = :ts WHERE id = :cid"),
                    {"cid": cid, "st": new_status, "ts": datetime.now(timezone.utc)},
                )
            else:
                db.session.execute(
                    text("UPDATE cafepulse.cafes SET moderation_status = :st WHERE id = :cid"),
                    {"cid": cid, "st": new_status},
                )
        cafe.is_active = new_status == "audited"
        updated += 1

    log_audit(
        get_current_actor_label(),
        "bulk_moderate",
        "cafe",
        str(updated),
        f"Bulk moderasi {updated} kafe -> {new_status}",
    )
    db.session.commit()
    return jsonify({
        "status": "success",
        "updated": updated,
        "message": f"{updated} kafe diperbarui ke status '{new_status}'.",
    }), 200


@admin_bp.route("/reviews", methods=["GET"])
def admin_list_reviews():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    rows = (
        db.session.query(Review, Cafe.name)
        .outerjoin(Cafe, Review.cafe_id == Cafe.id)
        .order_by(Review.created_at.desc())
        .limit(150)
        .all()
    )
    names_map = fetch_review_names_map([r.id for r, _ in rows])
    data = []
    for r, cafe_name in rows:
        item = r.to_dict(reviewer_name=names_map.get(r.id))
        item["cafe_name"] = cafe_name or f"Kafe #{r.cafe_id}"
        data.append(item)
    return jsonify({
        "status": "success",
        "total": len(data),
        "data": data,
    }), 200


@admin_bp.route("/reviews/<int:review_id>", methods=["DELETE"])
def admin_delete_review(review_id):
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    review = db.session.get(Review, review_id)
    if not review:
        return jsonify({"status": "error", "message": "Ulasan tidak ditemukan."}), 404
    cafe_id = review.cafe_id
    db.session.delete(review)
    log_audit(
        get_current_actor_label(),
        "delete_review",
        "review",
        review_id,
        f"Menghapus ulasan ID {review_id} pada kafe ID {cafe_id}",
    )
    db.session.commit()
    return jsonify({"status": "success", "message": "Ulasan berhasil dihapus."}), 200


@admin_bp.route("/settings", methods=["GET"])
def admin_get_settings():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    if not is_table_available("app_settings"):
        return jsonify({"status": "success", "data": {}, "migrated": False}), 200
    rows = AppSetting.query.order_by(AppSetting.key.asc()).all()
    return jsonify({
        "status": "success",
        "migrated": True,
        "data": {r.key: r.to_dict() for r in rows},
    }), 200


@admin_bp.route("/settings", methods=["PUT"])
def admin_update_settings():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    if not is_table_available("app_settings"):
        return jsonify({"status": "error", "message": "Tabel app_settings belum tersedia."}), 503

    data = request.get_json(silent=True) or {}
    actor = get_current_actor_label()
    updated = {}
    for key, val in data.items():
        if key not in EDITABLE_SETTING_KEYS:
            continue
        row = db.session.get(AppSetting, key)
        if not row:
            row = AppSetting(key=key, value=val, updated_by=actor)
            db.session.add(row)
        else:
            row.value = val
            row.updated_by = actor
            row.updated_at = datetime.now(timezone.utc)
        updated[key] = val

    if not updated:
        return jsonify({"status": "error", "message": "Tidak ada setting valid untuk diperbarui."}), 400

    log_audit(
        actor,
        "update_settings",
        "app_settings",
        ",".join(sorted(updated.keys())),
        f"Memperbarui pengaturan: {', '.join(sorted(updated.keys()))}",
    )
    db.session.commit()
    return jsonify({"status": "success", "updated": updated}), 200


@admin_bp.route("/audit-logs", methods=["GET"])
def admin_audit_logs():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    if not is_table_available("audit_logs"):
        return jsonify({"status": "success", "data": []}), 200
    rows = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(100).all()
    return jsonify({"status": "success", "data": [r.to_dict() for r in rows]}), 200


@admin_bp.route("/health", methods=["GET"])
def admin_health():
    auth_err = _require_admin()
    if auth_err:
        return auth_err
    started = time.perf_counter()
    db_ok = True
    try:
        db.session.execute(db.select(1))
    except Exception:
        db_ok = False
    latency_ms = round((time.perf_counter() - started) * 1000, 1)

    return jsonify({
        "status": "success",
        "data": {
            "database_ok": db_ok,
            "db_latency_ms": latency_ms,
            "require_write_auth": os.getenv("REQUIRE_WRITE_AUTH", "false").strip().lower() == "true",
            "admin_auth_configured": is_admin_auth_configured(),
            "allow_legacy_pin": os.getenv("ALLOW_LEGACY_PIN", "false").strip().lower() == "true",
            "migration_002_tables": {
                "cafe_suggestions": is_table_available("cafe_suggestions"),
                "app_settings": is_table_available("app_settings"),
                "site_events": is_table_available("site_events"),
                "audit_logs": is_table_available("audit_logs"),
                "crowd_reports": is_table_available("crowd_reports"),
            },
            "cafe_columns_present": sorted(list(get_cafe_columns())),
        },
    }), 200
