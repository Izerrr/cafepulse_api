import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import or_, text
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.cafe import Cafe, CafeAmenity, Review, User
from app.routes.gmaps import find_duplicate_cafe
from app.services.gmaps_service import (
    extract_district,
    infer_place_category,
    parse_google_maps_url,
)
from app.services.schema_compat import (
    fetch_cafe_extra_map,
    fetch_review_names_map,
    get_cafe_columns,
    has_reviewer_name_column,
    is_review_user_id_nullable,
    save_cafe_extra,
)

cafe_bp = Blueprint("cafes", __name__, url_prefix="/api/cafes")

VALID_CROWD = {"LOW", "MODERATE", "FULL"}
CROWD_ALIASES = {"HIGH": "FULL"}

VALID_WIFI_STABILITY = {"POOR", "FAIR", "EXCELLENT"}
WIFI_STABILITY_ALIASES = {"GOOD": "EXCELLENT"}

VALID_PLUG_SCORE = {"NONE", "LIMITED", "PLENTY"}
PLUG_SCORE_ALIASES = {"MODERATE": "LIMITED"}

VALID_NOISE_LEVEL = {"QUIET", "MODERATE", "NOISY"}
VALID_CATEGORIES = {"CAFE", "WARKOP", "RESTO"}


def _normalize_enum(raw_value, valid_set, aliases=None, field_name="field"):
    if raw_value is None:
        return None, None
    val = str(raw_value).strip().upper()
    if aliases and val in aliases:
        val = aliases[val]
    if val not in valid_set:
        allowed = ", ".join(sorted(valid_set))
        return None, f"Nilai '{raw_value}' tidak valid untuk '{field_name}'. Gunakan salah satu: {allowed}."
    return val, None


def _parse_decimal(raw_val, field_name, min_val, max_val):
    try:
        dec = Decimal(str(raw_val))
    except (InvalidOperation, TypeError, ValueError):
        return None, f"Nilai '{field_name}' harus berupa angka yang valid."
    if dec < Decimal(str(min_val)) or dec > Decimal(str(max_val)):
        return None, f"Nilai '{field_name}' harus berada di rentang {min_val} hingga {max_val}."
    return dec, None


def _check_write_auth(curator_only=False):
    """
    Optional write guard controlled by REQUIRE_WRITE_AUTH=true or API_WRITE_KEY.
    Allows seamless operation in open lab mode while enabling real enforcement in production.
    """
    require_auth = os.getenv("REQUIRE_WRITE_AUTH", "false").strip().lower() == "true"
    api_write_key = os.getenv("API_WRITE_KEY", "").strip()
    if not require_auth and not api_write_key:
        return None

    curator_pin = os.getenv("CURATOR_PIN", "cafepulse2026").strip()
    staff_pin = os.getenv("STAFF_PIN", "staffsolo2026").strip()

    provided_pin = (request.headers.get("X-CafePulse-Pin") or "").strip()
    auth_header = (request.headers.get("Authorization") or "").strip()
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    credential = provided_pin or bearer_token

    if not credential:
        return jsonify({
            "status": "error",
            "message": "Otorisasi diperlukan. Sertakan header X-CafePulse-Pin yang valid.",
        }), 401

    allowed_tokens = {t for t in (curator_pin, api_write_key) if t}
    if not curator_only and staff_pin:
        allowed_tokens.add(staff_pin)

    if credential not in allowed_tokens:
        return jsonify({
            "status": "error",
            "message": "PIN atau kredensial otorisasi tidak memiliki hak akses untuk operasi ini.",
        }), 403

    return None


def _build_cafe_dict(cafe: Cafe, include_reviews: bool = False):
    extra_map = fetch_cafe_extra_map([cafe.id])
    review_names = fetch_review_names_map([r.id for r in (cafe.reviews or [])]) if include_reviews else None
    return cafe.to_dict(
        include_reviews=include_reviews,
        extra_meta=extra_map.get(cafe.id),
        review_names=review_names,
    )


# 1. READ ALL (GET /api/cafes)
@cafe_bp.route("", methods=["GET"])
def get_cafes():
    try:
        crowd = request.args.get("crowd_density")
        search = (request.args.get("q") or "").strip()
        category = (request.args.get("category") or "").strip()

        query = Cafe.query.options(
            joinedload(Cafe.amenities),
            selectinload(Cafe.reviews),
        ).filter(Cafe.is_active == True)

        if crowd and crowd.strip().upper() != "ALL":
            normalized_crowd, err = _normalize_enum(
                crowd, VALID_CROWD, CROWD_ALIASES, "crowd_density"
            )
            if err:
                return jsonify({"status": "error", "message": err}), 400
            query = query.filter(Cafe.crowd_density == normalized_crowd)

        if search:
            pattern = f"%{search}%"
            query = query.filter(or_(Cafe.name.ilike(pattern), Cafe.address.ilike(pattern)))

        if category and category.upper() != "ALL":
            norm_cat, err = _normalize_enum(category, VALID_CATEGORIES, field_name="category")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            if "category" in get_cafe_columns():
                query = query.filter(text("cafepulse.cafes.category = :cat")).params(cat=norm_cat)

        cafes = query.order_by(Cafe.id.asc()).all()
        extra_map = fetch_cafe_extra_map([c.id for c in cafes])
        data = [c.to_dict(extra_meta=extra_map.get(c.id)) for c in cafes]

        return jsonify({
            "status": "success",
            "total": len(data),
            "data": data,
        }), 200
    except Exception:
        current_app.logger.exception("Gagal mengambil daftar kafe")
        return jsonify({
            "status": "error",
            "message": "Terjadi kesalahan saat mengambil daftar kafe.",
        }), 500


# 2. READ ONE (GET /api/cafes/<int:cafe_id>)
@cafe_bp.route("/<int:cafe_id>", methods=["GET"])
def get_cafe(cafe_id):
    try:
        cafe = (
            Cafe.query.options(
                joinedload(Cafe.amenities),
                selectinload(Cafe.reviews),
            )
            .filter_by(id=cafe_id, is_active=True)
            .first()
        )
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        return jsonify({
            "status": "success",
            "data": _build_cafe_dict(cafe, include_reviews=True),
        }), 200
    except Exception:
        current_app.logger.exception("Gagal mengambil detail kafe")
        return jsonify({
            "status": "error",
            "message": "Terjadi kesalahan saat mengambil detail kafe.",
        }), 500


def _create_cafe_from_payload(data: dict):
    if not data.get("name") or not data.get("address"):
        return jsonify({
            "status": "error",
            "message": "Field 'name' dan 'address' wajib diisi",
        }), 400

    name = str(data["name"]).strip()
    address = str(data["address"]).strip()

    try:
        owner_id = int(data.get("owner_id", 1))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Field 'owner_id' harus berupa integer."}), 400

    latitude, lat_err = _parse_decimal(data.get("latitude", -7.562), "latitude", -90, 90)
    if lat_err:
        return jsonify({"status": "error", "message": lat_err}), 400

    longitude, lng_err = _parse_decimal(data.get("longitude", 110.818), "longitude", -180, 180)
    if lng_err:
        return jsonify({"status": "error", "message": lng_err}), 400

    opening_hours = str(data.get("opening_hours") or "08:00 - 22:00").strip()
    crowd_density, crowd_err = _normalize_enum(
        data.get("crowd_density", "MODERATE"), VALID_CROWD, CROWD_ALIASES, "crowd_density"
    )
    if crowd_err:
        return jsonify({"status": "error", "message": crowd_err}), 400

    google_place_id = (data.get("google_place_id") or data.get("place_id") or "").strip() or None
    google_maps_url = (data.get("google_maps_url") or "").strip() or None

    raw_category = data.get("category")
    if raw_category:
        category, cat_err = _normalize_enum(raw_category, VALID_CATEGORIES, field_name="category")
        if cat_err:
            return jsonify({"status": "error", "message": cat_err}), 400
    else:
        category = infer_place_category(name)

    district = (data.get("district") or "").strip() or extract_district(address)

    if not data.get("allow_duplicate"):
        duplicate = find_duplicate_cafe(name, float(latitude), float(longitude), google_place_id)
        if duplicate:
            return jsonify({
                "status": "error",
                "message": f"Kafe '{duplicate.name}' sudah terdaftar di lokasi yang sama (ID: {duplicate.id}).",
                "existing_cafe": _build_cafe_dict(duplicate),
            }), 409

    amenities_data = data.get("amenities")
    parsed_amenity_fields = None
    if amenities_data is not None:
        if not isinstance(amenities_data, dict):
            return jsonify({"status": "error", "message": "Field 'amenities' harus berupa objek JSON."}), 400
        try:
            wifi_speed = int(amenities_data.get("wifi_speed_mbps", 50))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Nilai 'wifi_speed_mbps' harus berupa angka bulat."}), 400
        if wifi_speed < 0 or wifi_speed > 10000:
            return jsonify({"status": "error", "message": "Nilai 'wifi_speed_mbps' harus di antara 0 dan 10000."}), 400

        wifi_stability, err = _normalize_enum(
            amenities_data.get("wifi_stability", "EXCELLENT"),
            VALID_WIFI_STABILITY,
            WIFI_STABILITY_ALIASES,
            "wifi_stability",
        )
        if err:
            return jsonify({"status": "error", "message": err}), 400

        plug_score, err = _normalize_enum(
            amenities_data.get("plug_score", "PLENTY"),
            VALID_PLUG_SCORE,
            PLUG_SCORE_ALIASES,
            "plug_score",
        )
        if err:
            return jsonify({"status": "error", "message": err}), 400

        noise_level, err = _normalize_enum(
            amenities_data.get("noise_level", "QUIET"),
            VALID_NOISE_LEVEL,
            field_name="noise_level",
        )
        if err:
            return jsonify({"status": "error", "message": err}), 400

        parsed_amenity_fields = {
            "wifi_speed_mbps": wifi_speed,
            "wifi_stability": wifi_stability,
            "plug_score": plug_score,
            "noise_level": noise_level,
            "has_outdoor": bool(amenities_data.get("has_outdoor", False)),
            "has_prayer_room": bool(amenities_data.get("has_prayer_room", False)),
            "air_conditioned": bool(amenities_data.get("air_conditioned", True)),
        }

    new_cafe = Cafe(
        owner_id=owner_id,
        name=name,
        address=address,
        latitude=latitude,
        longitude=longitude,
        opening_hours=opening_hours,
        crowd_density=crowd_density,
        is_active=bool(data.get("is_active", True)),
    )
    db.session.add(new_cafe)
    db.session.flush()

    if parsed_amenity_fields:
        db.session.add(CafeAmenity(cafe_id=new_cafe.id, **parsed_amenity_fields))

    extra_payload = {
        "category": category,
        "district": district,
        "google_place_id": google_place_id,
        "google_maps_url": google_maps_url,
    }
    if data.get("google_rating") is not None:
        extra_payload["google_rating"] = data["google_rating"]
    if data.get("google_total_reviews") is not None:
        extra_payload["google_total_reviews"] = int(data["google_total_reviews"])
    save_cafe_extra(new_cafe.id, extra_payload)

    db.session.commit()
    return jsonify({
        "status": "success",
        "message": "Data kafe berhasil ditambahkan",
        "data": _build_cafe_dict(new_cafe),
    }), 201


# 3. CREATE (POST /api/cafes)
@cafe_bp.route("", methods=["POST"])
def create_cafe():
    auth_err = _check_write_auth(curator_only=False)
    if auth_err:
        return auth_err
    try:
        data = request.get_json(silent=True)
        if not data:
            return jsonify({
                "status": "error",
                "message": "Payload JSON tidak boleh kosong",
            }), 400
        return _create_cafe_from_payload(data)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal menambahkan data kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal menambahkan data kafe ke database.",
        }), 500


# 3B. ONE-SHOT IMPORT FROM GOOGLE MAPS URL (POST /api/cafes/import-gmaps)
@cafe_bp.route("/import-gmaps", methods=["POST"])
def import_from_gmaps():
    auth_err = _check_write_auth(curator_only=False)
    if auth_err:
        return auth_err
    try:
        data = request.get_json(silent=True) or {}
        raw_url = (data.get("url") or "").strip()
        if not raw_url:
            return jsonify({
                "status": "error",
                "message": "Field 'url' tautan Google Maps wajib diisi.",
            }), 400

        candidate, err = parse_google_maps_url(raw_url)
        if err or not candidate:
            return jsonify({
                "status": "error",
                "message": err or "Tautan Google Maps tidak dapat diurai.",
            }), 422

        merged_payload = {
            "name": data.get("name") or candidate["name"],
            "address": data.get("address") or candidate["address"],
            "latitude": data.get("latitude", candidate["latitude"]),
            "longitude": data.get("longitude", candidate["longitude"]),
            "opening_hours": data.get("opening_hours") or candidate.get("opening_hours") or "08:00 - 22:00",
            "crowd_density": data.get("crowd_density", "MODERATE"),
            "category": data.get("category") or candidate.get("category"),
            "district": data.get("district") or candidate.get("district"),
            "google_place_id": candidate.get("place_id"),
            "google_maps_url": candidate.get("google_maps_url"),
            "amenities": data.get("amenities"),
            "allow_duplicate": data.get("allow_duplicate", False),
        }
        return _create_cafe_from_payload(merged_payload)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal mengimpor kafe dari Google Maps")
        return jsonify({
            "status": "error",
            "message": "Gagal mengimpor kafe dari tautan Google Maps.",
        }), 500


# 4. UPDATE (PUT / PATCH /api/cafes/<int:cafe_id>)
@cafe_bp.route("/<int:cafe_id>", methods=["PUT", "PATCH"])
def update_cafe(cafe_id):
    auth_err = _check_write_auth(curator_only=False)
    if auth_err:
        return auth_err
    try:
        cafe = Cafe.query.filter_by(id=cafe_id, is_active=True).first()
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        data = request.get_json(silent=True)
        if not data:
            return jsonify({
                "status": "error",
                "message": "Payload JSON tidak boleh kosong",
            }), 400

        if "name" in data:
            if not str(data["name"]).strip():
                return jsonify({"status": "error", "message": "Nama kafe tidak boleh kosong."}), 400
            cafe.name = str(data["name"]).strip()
        if "address" in data:
            if not str(data["address"]).strip():
                return jsonify({"status": "error", "message": "Alamat kafe tidak boleh kosong."}), 400
            cafe.address = str(data["address"]).strip()
        if "latitude" in data:
            lat, err = _parse_decimal(data["latitude"], "latitude", -90, 90)
            if err:
                return jsonify({"status": "error", "message": err}), 400
            cafe.latitude = lat
        if "longitude" in data:
            lng, err = _parse_decimal(data["longitude"], "longitude", -180, 180)
            if err:
                return jsonify({"status": "error", "message": err}), 400
            cafe.longitude = lng
        if "opening_hours" in data:
            cafe.opening_hours = str(data["opening_hours"]).strip()
        if "crowd_density" in data:
            cd, err = _normalize_enum(data["crowd_density"], VALID_CROWD, CROWD_ALIASES, "crowd_density")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            cafe.crowd_density = cd
        if "is_active" in data:
            cafe.is_active = bool(data["is_active"])

        cafe.updated_at = datetime.now(timezone.utc)

        amenities_data = data.get("amenities")
        if amenities_data is not None:
            if not isinstance(amenities_data, dict):
                return jsonify({"status": "error", "message": "Field 'amenities' harus berupa objek JSON."}), 400

            target_amenity = cafe.amenities or CafeAmenity(
                cafe_id=cafe.id,
                wifi_speed_mbps=50,
                wifi_stability="FAIR",
                plug_score="LIMITED",
                noise_level="MODERATE",
                has_outdoor=False,
                has_prayer_room=False,
                air_conditioned=True,
            )

            if "wifi_speed_mbps" in amenities_data:
                try:
                    ws = int(amenities_data["wifi_speed_mbps"])
                except (TypeError, ValueError):
                    return jsonify({"status": "error", "message": "Nilai 'wifi_speed_mbps' harus angka bulat."}), 400
                if ws < 0 or ws > 10000:
                    return jsonify({"status": "error", "message": "Nilai 'wifi_speed_mbps' harus di antara 0 dan 10000."}), 400
                target_amenity.wifi_speed_mbps = ws

            if "wifi_stability" in amenities_data:
                val, err = _normalize_enum(
                    amenities_data["wifi_stability"],
                    VALID_WIFI_STABILITY,
                    WIFI_STABILITY_ALIASES,
                    "wifi_stability",
                )
                if err:
                    return jsonify({"status": "error", "message": err}), 400
                target_amenity.wifi_stability = val

            if "plug_score" in amenities_data:
                val, err = _normalize_enum(
                    amenities_data["plug_score"],
                    VALID_PLUG_SCORE,
                    PLUG_SCORE_ALIASES,
                    "plug_score",
                )
                if err:
                    return jsonify({"status": "error", "message": err}), 400
                target_amenity.plug_score = val

            if "noise_level" in amenities_data:
                val, err = _normalize_enum(
                    amenities_data["noise_level"], VALID_NOISE_LEVEL, field_name="noise_level"
                )
                if err:
                    return jsonify({"status": "error", "message": err}), 400
                target_amenity.noise_level = val

            if "has_outdoor" in amenities_data:
                target_amenity.has_outdoor = bool(amenities_data["has_outdoor"])
            if "has_prayer_room" in amenities_data:
                target_amenity.has_prayer_room = bool(amenities_data["has_prayer_room"])
            if "air_conditioned" in amenities_data:
                target_amenity.air_conditioned = bool(amenities_data["air_conditioned"])

            target_amenity.updated_at = datetime.now(timezone.utc)
            if not cafe.amenities:
                db.session.add(target_amenity)

        extra_updates = {}
        if "category" in data:
            cat, err = _normalize_enum(data["category"], VALID_CATEGORIES, field_name="category")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            extra_updates["category"] = cat
        if "district" in data:
            extra_updates["district"] = data["district"]
        if "google_maps_url" in data:
            extra_updates["google_maps_url"] = data["google_maps_url"]
        if "google_place_id" in data or "place_id" in data:
            extra_updates["google_place_id"] = data.get("google_place_id") or data.get("place_id")
        save_cafe_extra(cafe.id, extra_updates)

        db.session.commit()
        return jsonify({
            "status": "success",
            "message": f"Data kafe dengan ID {cafe_id} berhasil diperbarui",
            "data": _build_cafe_dict(cafe),
        }), 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal memperbarui data kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal memperbarui data kafe.",
        }), 500


# 5. DELETE (DELETE /api/cafes/<int:cafe_id>)
@cafe_bp.route("/<int:cafe_id>", methods=["DELETE"])
def delete_cafe(cafe_id):
    auth_err = _check_write_auth(curator_only=True)
    if auth_err:
        return auth_err
    try:
        cafe = db.session.get(Cafe, cafe_id)
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        cafe_name = cafe.name
        db.session.delete(cafe)
        db.session.commit()
        return jsonify({
            "status": "success",
            "message": f"Kafe '{cafe_name}' (ID: {cafe_id}) berhasil dihapus",
        }), 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal menghapus data kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal menghapus data kafe.",
        }), 500


# 6. LIST REVIEWS (GET /api/cafes/<int:cafe_id>/reviews)
@cafe_bp.route("/<int:cafe_id>/reviews", methods=["GET"])
def get_cafe_reviews(cafe_id):
    try:
        cafe = Cafe.query.options(selectinload(Cafe.reviews)).filter_by(id=cafe_id, is_active=True).first()
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        revs = sorted(
            cafe.reviews or [],
            key=lambda x: x.created_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        names_map = fetch_review_names_map([r.id for r in revs])
        avg_rating = round(sum(r.rating for r in revs) / len(revs), 1) if revs else None

        return jsonify({
            "status": "success",
            "cafe_id": cafe.id,
            "rating": avg_rating,
            "total": len(revs),
            "data": [r.to_dict(reviewer_name=names_map.get(r.id)) for r in revs],
        }), 200
    except Exception:
        current_app.logger.exception("Gagal mengambil ulasan kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal mengambil ulasan kafe.",
        }), 500


# 7. CREATE REVIEW & SYNC LIVE TELEMETRY (POST /api/cafes/<int:cafe_id>/reviews)
@cafe_bp.route("/<int:cafe_id>/reviews", methods=["POST"])
def create_cafe_review(cafe_id):
    try:
        cafe = Cafe.query.options(joinedload(Cafe.amenities), selectinload(Cafe.reviews)).filter_by(
            id=cafe_id, is_active=True
        ).first()
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        data = request.get_json(silent=True) or {}
        try:
            rating = int(data.get("rating", 0))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Field 'rating' harus bilangan bulat 1 hingga 5."}), 400
        if rating < 1 or rating > 5:
            return jsonify({"status": "error", "message": "Field 'rating' harus berada di rentang 1 hingga 5."}), 400

        comment = str(data.get("comment") or "").strip()
        if not comment:
            return jsonify({"status": "error", "message": "Field 'comment' wajib diisi."}), 400

        reviewer_name = str(data.get("reviewer_name") or "Pengunjung CafePulse").strip()[:100]

        verified_wifi_speed = None
        if data.get("verified_wifi_speed") is not None:
            try:
                verified_wifi_speed = int(data["verified_wifi_speed"])
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": "Nilai 'verified_wifi_speed' harus angka bulat."}), 400
            if verified_wifi_speed < 0 or verified_wifi_speed > 10000:
                return jsonify({"status": "error", "message": "Nilai 'verified_wifi_speed' tidak valid."}), 400

        verified_crowd = None
        if data.get("verified_crowd"):
            verified_crowd, err = _normalize_enum(
                data["verified_crowd"], VALID_CROWD, CROWD_ALIASES, "verified_crowd"
            )
            if err:
                return jsonify({"status": "error", "message": err}), 400

        user_id = data.get("user_id")
        if user_id is None and not is_review_user_id_nullable():
            # Pre-migration compatibility: fall back to cafe owner or first active user
            fallback_user = User.query.order_by(User.id.asc()).first()
            if fallback_user:
                user_id = fallback_user.id

        review = Review(
            user_id=user_id,
            cafe_id=cafe.id,
            rating=rating,
            comment=comment,
            verified_wifi_speed=verified_wifi_speed,
            verified_crowd=verified_crowd,
        )
        db.session.add(review)
        db.session.flush()

        if has_reviewer_name_column():
            db.session.execute(
                text("UPDATE cafepulse.reviews SET reviewer_name = :name WHERE id = :rid"),
                {"name": reviewer_name, "rid": review.id},
            )

        # Sync live telemetry from field speedtest/crowd report onto the cafe record
        if verified_crowd:
            cafe.crowd_density = verified_crowd
            cafe.updated_at = datetime.now(timezone.utc)
        if verified_wifi_speed is not None and verified_wifi_speed > 0:
            if cafe.amenities:
                cafe.amenities.wifi_speed_mbps = verified_wifi_speed
                cafe.amenities.updated_at = datetime.now(timezone.utc)
            else:
                db.session.add(
                    CafeAmenity(
                        cafe_id=cafe.id,
                        wifi_speed_mbps=verified_wifi_speed,
                        wifi_stability="FAIR",
                        plug_score="LIMITED",
                        noise_level="MODERATE",
                    )
                )

        db.session.commit()
        db.session.refresh(cafe)
        revs = cafe.reviews or []
        avg_rating = round(sum(r.rating for r in revs) / len(revs), 1) if revs else float(rating)

        return jsonify({
            "status": "success",
            "message": "Ulasan dan telemetri berhasil disimpan ke database",
            "review": review.to_dict(reviewer_name=reviewer_name),
            "cafe_rating": avg_rating,
            "total_reviews": len(revs),
        }), 201
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal menyimpan ulasan kafe")
        return jsonify({
            "status": "error",
            "message": "Gagal menyimpan ulasan ke database.",
        }), 500
