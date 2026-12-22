import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import or_, text
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.cafe import Cafe, CafeAmenity, CrowdReport, Review, User
from app.routes.gmaps import find_duplicate_cafe
from app.services.auth_service import (
    enforce_write_auth,
    get_app_setting,
    get_current_actor_label,
    hash_client_ip,
    is_table_available,
    log_audit,
    slugify_cafe,
)
from app.services.gmaps_service import (
    extract_district,
    infer_place_category,
    parse_google_maps_url,
)
from app.services.schema_compat import (
    fetch_amenity_extra_map,
    fetch_cafe_extra_map,
    fetch_live_pulse_map,
    fetch_review_names_map,
    find_existing_cafe_id_by_slug,
    get_cafe_columns,
    has_reviewer_name_column,
    is_review_user_id_nullable,
    save_amenity_extra,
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
VALID_CLUSTERS = {"SPECIALTY_COFFEE", "WARKOP_WEDANGAN", "COFFEE_EATERY", "COWORKING_STUDY"}
VALID_MODERATION = {"pending", "audited", "rejected"}
VALID_WIFI_POLICIES = {"FREE", "VOUCHER", "TIME_LIMITED"}
VALID_SEATING_TYPES = {"SOFA", "WOODEN", "BAR", "OUTDOOR", "MIXED"}
VALID_PRICE_TIERS = {"BUDGET", "MID", "PREMIUM"}
VALID_SMOKING_AREAS = {"NONE", "OUTDOOR", "INDOOR_SEPARATED", "INDOOR_ALL"}
VALID_PARKING_INFO = {"MOTOR_ONLY", "CAR_LIMITED", "CAR_SPACIOUS"}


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
    return enforce_write_auth(curator_only=curator_only)


def _generate_unique_slug(name: str, district: str | None = None) -> str:
    base = slugify_cafe(name, district)
    candidate = base
    suffix = 2
    while find_existing_cafe_id_by_slug(candidate) is not None and suffix < 50:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _extract_amenity_extra(amenities_data: dict):
    extra = {}
    if amenities_data.get("wifi_policy"):
        wp, err = _normalize_enum(amenities_data["wifi_policy"], VALID_WIFI_POLICIES, field_name="wifi_policy")
        if err:
            return None, err
        extra["wifi_policy"] = wp
    if amenities_data.get("seating_type"):
        st, err = _normalize_enum(amenities_data["seating_type"], VALID_SEATING_TYPES, field_name="seating_type")
        if err:
            return None, err
        extra["seating_type"] = st
    if amenities_data.get("price_tier"):
        pt, err = _normalize_enum(amenities_data["price_tier"], VALID_PRICE_TIERS, field_name="price_tier")
        if err:
            return None, err
        extra["price_tier"] = pt
    if "has_wifi" in amenities_data:
        extra["has_wifi"] = bool(amenities_data["has_wifi"])
    if "has_live_music" in amenities_data:
        extra["has_live_music"] = bool(amenities_data["has_live_music"])
    if "live_music_schedule" in amenities_data:
        sched = str(amenities_data["live_music_schedule"] or "").strip()[:120]
        extra["live_music_schedule"] = sched or None
    if amenities_data.get("smoking_area"):
        sa, err = _normalize_enum(amenities_data["smoking_area"], VALID_SMOKING_AREAS, field_name="smoking_area")
        if err:
            return None, err
        extra["smoking_area"] = sa
    elif "smoking_area" in amenities_data and amenities_data["smoking_area"] is None:
        extra["smoking_area"] = None
    if amenities_data.get("parking_info"):
        pi, err = _normalize_enum(amenities_data["parking_info"], VALID_PARKING_INFO, field_name="parking_info")
        if err:
            return None, err
        extra["parking_info"] = pi
    elif "parking_info" in amenities_data and amenities_data["parking_info"] is None:
        extra["parking_info"] = None
    return extra, None


def _build_cafe_dict(cafe: Cafe, include_reviews: bool = False):
    extra_map = fetch_cafe_extra_map([cafe.id])
    amenity_extra_map = fetch_amenity_extra_map([cafe.id])
    pulse_map = fetch_live_pulse_map([cafe.id])
    review_names = fetch_review_names_map([r.id for r in (cafe.reviews or [])]) if include_reviews else None
    return cafe.to_dict(
        include_reviews=include_reviews,
        extra_meta=extra_map.get(cafe.id),
        amenity_extra=amenity_extra_map.get(cafe.id),
        review_names=review_names,
        live_pulse=pulse_map.get(cafe.id),
    )


# 1. READ ALL (GET /api/cafes)
@cafe_bp.route("", methods=["GET"])
def get_cafes():
    try:
        crowd = request.args.get("crowd_density")
        search = (request.args.get("q") or "").strip()
        category = (request.args.get("category") or "").strip()

        include_unverified = request.args.get("include_unverified") == "true"
        if include_unverified:
            auth_err = enforce_write_auth(curator_only=True, always_require=True)
            if auth_err:
                return auth_err

        query = Cafe.query.options(
            joinedload(Cafe.amenities),
            selectinload(Cafe.reviews),
        )
        if not include_unverified:
            query = query.filter(Cafe.is_active == True)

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

        cafe_cols = get_cafe_columns()

        if category and category.upper() != "ALL":
            norm_cat, err = _normalize_enum(category, VALID_CATEGORIES, field_name="category")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            if "category" in cafe_cols:
                query = query.filter(text("cafepulse.cafes.category = :cat")).params(cat=norm_cat)

        cluster = (request.args.get("cluster") or "").strip()
        if cluster and cluster.upper() != "ALL":
            norm_cluster, err = _normalize_enum(cluster, VALID_CLUSTERS, field_name="cluster")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            if "cluster" in cafe_cols:
                query = query.filter(text("cafepulse.cafes.cluster = :cluster")).params(cluster=norm_cluster)

        if "moderation_status" in cafe_cols and not include_unverified:
            query = query.filter(text("cafepulse.cafes.moderation_status = 'audited'"))

        raw_limit = request.args.get("limit")
        ordered = query.order_by(Cafe.id.asc())
        if raw_limit:
            try:
                limit_val = max(1, min(500, int(raw_limit)))
                ordered = ordered.limit(limit_val)
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": "Parameter 'limit' harus berupa angka bulat."}), 400

        cafes = ordered.all()
        ids = [c.id for c in cafes]
        extra_map = fetch_cafe_extra_map(ids)
        amenity_extra_map = fetch_amenity_extra_map(ids)
        pulse_map = fetch_live_pulse_map(ids)
        data = [
            c.to_dict(
                extra_meta=extra_map.get(c.id),
                amenity_extra=amenity_extra_map.get(c.id),
                live_pulse=pulse_map.get(c.id),
            )
            for c in cafes
        ]

        res = jsonify({
            "status": "success",
            "total": len(data),
            "data": data,
        })
        if include_unverified:
            res.headers["Cache-Control"] = "no-store"
        else:
            res.headers["Cache-Control"] = "public, s-maxage=30, stale-while-revalidate=120"
        return res, 200
    except Exception:
        current_app.logger.exception("Gagal mengambil daftar kafe")
        return jsonify({
            "status": "error",
            "message": "Terjadi kesalahan saat mengambil daftar kafe.",
        }), 500


# 2. READ ONE BY ID OR SLUG (GET /api/cafes/<cafe_ref>)
@cafe_bp.route("/<cafe_ref>", methods=["GET"])
def get_cafe(cafe_ref):
    try:
        cafe_id = None
        if str(cafe_ref).isdigit():
            cafe_id = int(cafe_ref)
        else:
            cafe_id = find_existing_cafe_id_by_slug(str(cafe_ref).strip().lower())

        if cafe_id is None:
            return jsonify({
                "status": "error",
                "message": f"Kafe '{cafe_ref}' tidak ditemukan",
            }), 404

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
                "message": f"Kafe '{cafe_ref}' tidak ditemukan",
            }), 404

        res = jsonify({
            "status": "success",
            "data": _build_cafe_dict(cafe, include_reviews=True),
        })
        res.headers["Cache-Control"] = "public, s-maxage=30, stale-while-revalidate=120"
        return res, 200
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
    if "slug" in get_cafe_columns():
        extra_payload["slug"] = (data.get("slug") or "").strip().lower() or _generate_unique_slug(name, district)
    if data.get("cluster"):
        cluster_val, cluster_err = _normalize_enum(data.get("cluster"), VALID_CLUSTERS, field_name="cluster")
        if cluster_err:
            return jsonify({"status": "error", "message": cluster_err}), 400
        extra_payload["cluster"] = cluster_val
    if data.get("moderation_status"):
        mod_val = str(data.get("moderation_status")).strip().lower()
        if mod_val not in VALID_MODERATION:
            return jsonify({"status": "error", "message": "moderation_status tidak valid."}), 400
        extra_payload["moderation_status"] = mod_val
        if mod_val == "audited":
            extra_payload["last_audited_at"] = datetime.now(timezone.utc)
    else:
        extra_payload["last_audited_at"] = datetime.now(timezone.utc)
    if data.get("google_rating") is not None:
        extra_payload["google_rating"] = data["google_rating"]
    if data.get("google_total_reviews") is not None:
        extra_payload["google_total_reviews"] = int(data["google_total_reviews"])
    save_cafe_extra(new_cafe.id, extra_payload)

    if amenities_data and isinstance(amenities_data, dict):
        amenity_extra, a_err = _extract_amenity_extra(amenities_data)
        if a_err:
            return jsonify({"status": "error", "message": a_err}), 400
        if amenity_extra:
            save_amenity_extra(new_cafe.id, amenity_extra)

    log_audit(get_current_actor_label(), "create_cafe", "cafe", new_cafe.id, f"Menambahkan '{name}'")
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
        if "cluster" in data and data["cluster"] is not None:
            cl, err = _normalize_enum(data["cluster"], VALID_CLUSTERS, field_name="cluster")
            if err:
                return jsonify({"status": "error", "message": err}), 400
            extra_updates["cluster"] = cl
        if "moderation_status" in data and data["moderation_status"] is not None:
            ms = str(data["moderation_status"]).strip().lower()
            if ms not in VALID_MODERATION:
                return jsonify({"status": "error", "message": "moderation_status tidak valid."}), 400
            extra_updates["moderation_status"] = ms
            if ms == "audited":
                extra_updates["last_audited_at"] = datetime.now(timezone.utc)
        save_cafe_extra(cafe.id, extra_updates)

        if amenities_data and isinstance(amenities_data, dict):
            amenity_extra, a_err = _extract_amenity_extra(amenities_data)
            if a_err:
                return jsonify({"status": "error", "message": a_err}), 400
            if amenity_extra:
                save_amenity_extra(cafe.id, amenity_extra)

        log_audit(get_current_actor_label(), "update_cafe", "cafe", cafe.id, f"Memperbarui '{cafe.name}'")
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
        log_audit(get_current_actor_label(), "delete_cafe", "cafe", cafe_id, f"Menghapus '{cafe_name}'")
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
        if get_app_setting("public_reviews_enabled", True) is False:
            return jsonify({
                "status": "error",
                "message": "Pengiriman ulasan sedang dinonaktifkan sementara oleh admin.",
            }), 403

        cafe = Cafe.query.options(joinedload(Cafe.amenities), selectinload(Cafe.reviews)).filter_by(
            id=cafe_id, is_active=True
        ).first()
        if not cafe:
            return jsonify({
                "status": "error",
                "message": f"Kafe dengan ID {cafe_id} tidak ditemukan",
            }), 404

        data = request.get_json(silent=True) or {}
        if str(data.get("website") or "").strip():
            return jsonify({"status": "success", "message": "Ulasan diterima."}), 201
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


# 8. 1-TAP LIVE CROWD PULSE CHECK-IN ("Rame Beneran Gak?")
@cafe_bp.route("/<int:cafe_id>/pulse", methods=["POST"])
def submit_crowd_pulse(cafe_id):
    if not is_table_available("crowd_reports"):
        return jsonify({
            "status": "error",
            "message": "Fitur laporan live keramaian belum aktif (migrasi 003 belum dijalankan).",
        }), 503

    cafe = db.session.get(Cafe, cafe_id)
    if not cafe or not cafe.is_active:
        return jsonify({
            "status": "error",
            "message": f"Kafe dengan ID {cafe_id} tidak ditemukan.",
        }), 404

    data = request.get_json(silent=True) or {}
    status_val, err = _normalize_enum(data.get("status"), VALID_CROWD, CROWD_ALIASES, "status")
    if err or not status_val:
        return jsonify({
            "status": "error",
            "message": err or "Field 'status' wajib diisi (LOW, MODERATE, FULL).",
        }), 400

    ip_hash = hash_client_ip(request.remote_addr)
    try:
        window_start = datetime.now(timezone.utc) - timedelta(minutes=30)
        recent = CrowdReport.query.filter(
            CrowdReport.cafe_id == cafe_id,
            CrowdReport.ip_hash == ip_hash,
            CrowdReport.created_at >= window_start,
        ).first()
        if recent:
            return jsonify({
                "status": "error",
                "message": "Kamu baru saja melapor keramaian tempat ini. Coba lagi 30 menit lagi.",
            }), 429

        report = CrowdReport(
            cafe_id=cafe_id,
            status=status_val,
            ip_hash=ip_hash,
        )
        db.session.add(report)
        db.session.commit()

        pulse_map = fetch_live_pulse_map([cafe_id])
        return jsonify({
            "status": "success",
            "message": "Laporan keramaian tercatat.",
            "live_pulse": pulse_map.get(cafe_id),
        }), 201
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Gagal menyimpan laporan keramaian")
        return jsonify({
            "status": "error",
            "message": "Gagal menyimpan laporan keramaian.",
        }), 500
