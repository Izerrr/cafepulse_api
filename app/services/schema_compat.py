from typing import Any, Dict, Iterable, Optional, Set
from sqlalchemy import inspect, text
from app.extensions import db

_SCHEMA_CACHE: Dict[int, Dict[str, Set[str]]] = {}

GMAPS_EXTRA_FIELDS = (
    "category",
    "district",
    "google_place_id",
    "google_maps_url",
    "google_rating",
    "google_total_reviews",
    "slug",
    "moderation_status",
    "cluster",
    "last_audited_at",
)

AMENITY_EXTRA_FIELDS = (
    "wifi_policy",
    "seating_type",
    "price_tier",
    "has_wifi",
    "has_live_music",
    "live_music_schedule",
    "smoking_area",
    "parking_info",
)


def clear_schema_cache() -> None:
    _SCHEMA_CACHE.clear()


def _get_table_columns(table_name: str, schema: str = "cafepulse") -> Set[str]:
    engine_id = id(db.engine)
    cached_for_engine = _SCHEMA_CACHE.setdefault(engine_id, {})
    if table_name in cached_for_engine:
        return cached_for_engine[table_name]
    try:
        inspector = inspect(db.session.connection())
        cols = {col["name"] for col in inspector.get_columns(table_name, schema=schema)}
    except Exception:
        cols = set()
    cached_for_engine[table_name] = cols
    return cols


def get_cafe_columns() -> Set[str]:
    return _get_table_columns("cafes", "cafepulse")


def get_amenity_columns() -> Set[str]:
    return _get_table_columns("cafe_amenities", "cafepulse")


def get_review_columns() -> Set[str]:
    return _get_table_columns("reviews", "cafepulse")


def has_table(table_name: str, schema: str = "cafepulse") -> bool:
    return bool(_get_table_columns(table_name, schema=schema))


def has_cafe_gmaps_columns() -> bool:
    return "google_maps_url" in get_cafe_columns()


def has_reviewer_name_column() -> bool:
    return "reviewer_name" in get_review_columns()


def is_review_user_id_nullable() -> bool:
    try:
        inspector = inspect(db.session.connection())
        for col in inspector.get_columns("reviews", schema="cafepulse"):
            if col["name"] == "user_id":
                return bool(col.get("nullable", False))
    except Exception:
        pass
    return False


def fetch_cafe_extra_map(cafe_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    ids = [int(cid) for cid in cafe_ids]
    if not ids:
        return {}
    cols = get_cafe_columns()
    available = [c for c in GMAPS_EXTRA_FIELDS if c in cols]
    if not available:
        return {}

    select_cols = ", ".join(available)
    placeholders = ", ".join(f":id_{idx}" for idx in range(len(ids)))
    params = {f"id_{idx}": cid for idx, cid in enumerate(ids)}
    sql = text(
        f"SELECT id, {select_cols} FROM cafepulse.cafes WHERE id IN ({placeholders})"
    )
    rows = db.session.execute(sql, params).mappings().all()
    result: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        item: Dict[str, Any] = {}
        for col in available:
            val = row.get(col)
            if col == "google_rating" and val is not None:
                val = float(val)
            elif col == "last_audited_at" and hasattr(val, "isoformat"):
                val = val.isoformat()
            item[col] = val
        result[int(row["id"])] = item
    return result


def fetch_amenity_extra_map(cafe_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    ids = [int(cid) for cid in cafe_ids]
    if not ids:
        return {}
    cols = get_amenity_columns()
    available = [c for c in AMENITY_EXTRA_FIELDS if c in cols]
    if not available:
        return {}

    select_cols = ", ".join(available)
    placeholders = ", ".join(f":id_{idx}" for idx in range(len(ids)))
    params = {f"id_{idx}": cid for idx, cid in enumerate(ids)}
    sql = text(
        f"SELECT cafe_id, {select_cols} FROM cafepulse.cafe_amenities WHERE cafe_id IN ({placeholders})"
    )
    rows = db.session.execute(sql, params).mappings().all()
    return {
        int(row["cafe_id"]): {col: row.get(col) for col in available}
        for row in rows
    }


def save_amenity_extra(cafe_id: int, extra: Dict[str, Any]) -> None:
    cols = get_amenity_columns()
    updates = {k: extra[k] for k in AMENITY_EXTRA_FIELDS if k in cols and k in extra}
    if not updates:
        return

    assignments = ", ".join(f"{col} = :{col}" for col in updates)
    updates["cafe_id"] = int(cafe_id)
    db.session.execute(
        text(f"UPDATE cafepulse.cafe_amenities SET {assignments} WHERE cafe_id = :cafe_id"),
        updates,
    )


def find_existing_cafe_id_by_slug(slug: str) -> Optional[int]:
    if not slug or "slug" not in get_cafe_columns():
        return None
    row = db.session.execute(
        text(
            "SELECT id FROM cafepulse.cafes "
            "WHERE slug = :slug AND is_active = true LIMIT 1"
        ),
        {"slug": slug},
    ).first()
    return int(row[0]) if row else None


def save_cafe_extra(cafe_id: int, extra: Dict[str, Any]) -> None:
    cols = get_cafe_columns()
    updates = {}
    for key in GMAPS_EXTRA_FIELDS:
        if key in cols and key in extra:
            updates[key] = extra[key]
    if not updates:
        return

    assignments = ", ".join(f"{col} = :{col}" for col in updates)
    updates["cafe_id"] = int(cafe_id)
    db.session.execute(
        text(f"UPDATE cafepulse.cafes SET {assignments} WHERE id = :cafe_id"),
        updates,
    )


def find_existing_cafe_id_by_place_id(google_place_id: str) -> Optional[int]:
    if not google_place_id or "google_place_id" not in get_cafe_columns():
        return None
    row = db.session.execute(
        text(
            "SELECT id FROM cafepulse.cafes "
            "WHERE google_place_id = :pid AND is_active = true LIMIT 1"
        ),
        {"pid": google_place_id},
    ).first()
    return int(row[0]) if row else None


def fetch_review_names_map(review_ids: Iterable[int]) -> Dict[int, Optional[str]]:
    ids = [int(rid) for rid in review_ids]
    if not ids or not has_reviewer_name_column():
        return {}
    placeholders = ", ".join(f":id_{idx}" for idx in range(len(ids)))
    params = {f"id_{idx}": rid for idx, rid in enumerate(ids)}
    rows = db.session.execute(
        text(
            f"SELECT id, reviewer_name FROM cafepulse.reviews WHERE id IN ({placeholders})"
        ),
        params,
    ).mappings().all()
    return {
        int(r["id"]): r.get("reviewer_name") for r in rows
    }


def fetch_live_pulse_map(cafe_ids: Iterable[int], window_hours: int = 3) -> Dict[int, Dict[str, Any]]:
    """Aggregate real crowd check-ins within the last `window_hours` per cafe."""
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    ids = [int(cid) for cid in cafe_ids]
    if not ids or not has_table("crowd_reports"):
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    placeholders = ", ".join(f":id_{idx}" for idx in range(len(ids)))
    params: Dict[str, Any] = {f"id_{idx}": cid for idx, cid in enumerate(ids)}
    params["cutoff"] = cutoff

    rows = db.session.execute(
        text(
            f"SELECT cafe_id, status, created_at FROM cafepulse.crowd_reports "
            f"WHERE cafe_id IN ({placeholders}) AND created_at >= :cutoff "
            f"ORDER BY created_at DESC"
        ),
        params,
    ).mappings().all()

    grouped: Dict[int, list] = {}
    for row in rows:
        grouped.setdefault(int(row["cafe_id"]), []).append(row)

    result: Dict[int, Dict[str, Any]] = {}
    for cid, items in grouped.items():
        counts = Counter(str(r["status"]).upper() for r in items)
        majority_status, _ = counts.most_common(1)[0]
        latest = items[0]["created_at"]
        latest_iso = latest.isoformat() if hasattr(latest, "isoformat") else str(latest)
        result[cid] = {
            "consensus": majority_status,
            "total_reports": len(items),
            "counts": {
                "LOW": counts.get("LOW", 0),
                "MODERATE": counts.get("MODERATE", 0),
                "FULL": counts.get("FULL", 0),
            },
            "last_reported_at": latest_iso,
            "window_hours": window_hours,
        }
    return result
