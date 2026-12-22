import base64
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from flask import current_app, jsonify, request
from sqlalchemy import text
from werkzeug.security import check_password_hash

from app.extensions import db


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _get_jwt_secret() -> str:
    return os.getenv("ADMIN_SECRET_KEY", "").strip()


def is_admin_auth_configured() -> bool:
    return bool(
        os.getenv("ADMIN_EMAIL", "").strip()
        and os.getenv("ADMIN_PASSWORD_HASH", "").strip()
        and _get_jwt_secret()
    )


def verify_admin_credentials(email: str, password: str) -> bool:
    expected_email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    password_hash = os.getenv("ADMIN_PASSWORD_HASH", "").strip()
    if not expected_email or not password_hash or not _get_jwt_secret():
        return False

    email_ok = hmac.compare_digest(email.strip().lower(), expected_email)
    if not email_ok or not password:
        return False
    try:
        return check_password_hash(password_hash, password)
    except Exception:
        return False


def create_admin_token(email: str, role: str = "ADMIN") -> Tuple[str, int]:
    secret = _get_jwt_secret()
    if not secret:
        raise RuntimeError("ADMIN_SECRET_KEY belum dikonfigurasi.")
    ttl_hours = int(os.getenv("ADMIN_TOKEN_TTL_HOURS", "12") or "12")
    now = int(time.time())
    exp = now + max(1, ttl_hours) * 3600

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": email.strip().lower(),
        "role": role,
        "iat": now,
        "exp": exp,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}", exp


def verify_admin_token(token: str) -> Optional[Dict[str, Any]]:
    secret = _get_jwt_secret()
    if not secret or not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = _b64url_encode(
        hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        return None
    try:
        header = json.loads(_b64url_decode(header_b64))
        if header.get("alg") != "HS256":
            return None
        payload = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return None

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time():
        return None
    return payload


def extract_auth_actor(curator_only: bool = False) -> Tuple[Optional[str], Optional[Tuple[Any, int]]]:
    """
    Validate request credentials and return (actor_label, error_response_tuple).
    If REQUIRE_WRITE_AUTH=false AND no API_WRITE_KEY AND not admin-only strict endpoint,
    callers may check explicitly via `enforce_write_auth`.
    """
    auth_header = (request.headers.get("Authorization") or "").strip()
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if bearer_token:
        jwt_payload = verify_admin_token(bearer_token)
        if jwt_payload:
            role = str(jwt_payload.get("role") or "").upper()
            if curator_only and role != "ADMIN":
                return None, (jsonify({
                    "status": "error",
                    "message": "Akses admin diperlukan untuk operasi ini.",
                }), 403)
            return str(jwt_payload.get("sub") or "admin"), None

    api_write_key = os.getenv("API_WRITE_KEY", "").strip()
    provided_pin = (request.headers.get("X-CafePulse-Pin") or "").strip()
    credential = provided_pin or bearer_token

    if api_write_key and credential and hmac.compare_digest(credential, api_write_key):
        return "api_key", None

    allow_legacy_pin = os.getenv("ALLOW_LEGACY_PIN", "false").strip().lower() == "true"
    if allow_legacy_pin and credential:
        curator_pin = os.getenv("CURATOR_PIN", "").strip()
        staff_pin = os.getenv("STAFF_PIN", "").strip()
        if curator_pin and hmac.compare_digest(credential, curator_pin):
            return "curator_pin", None
        if not curator_only and staff_pin and hmac.compare_digest(credential, staff_pin):
            return "staff_pin", None

    if not credential:
        return None, (jsonify({
            "status": "error",
            "message": "Otorisasi diperlukan. Login admin terlebih dahulu.",
        }), 401)

    return None, (jsonify({
        "status": "error",
        "message": "Token atau kredensial tidak valid atau sudah kedaluwarsa.",
    }), 403)


def enforce_write_auth(curator_only: bool = False, always_require: bool = False):
    """
    Return Flask error response tuple if unauthorized, else None.
    When `always_require=True` (used for /api/admin/*), auth is always mandatory.
    """
    if always_require:
        _, err = extract_auth_actor(curator_only=curator_only)
        return err

    require_auth = os.getenv("REQUIRE_WRITE_AUTH", "false").strip().lower() == "true"
    api_write_key = os.getenv("API_WRITE_KEY", "").strip()
    if not require_auth and not api_write_key:
        return None

    _, err = extract_auth_actor(curator_only=curator_only)
    return err


def get_current_actor_label() -> str:
    actor, err = extract_auth_actor(curator_only=False)
    return actor if (actor and not err) else "anonymous"


def hash_client_ip(remote_addr: Optional[str]) -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    ip_raw = forwarded or (remote_addr or "unknown")
    salt = _get_jwt_secret() or os.getenv("IP_HASH_SALT", "cafepulse-solo")
    digest = hashlib.sha256(f"{salt}:{ip_raw}".encode("utf-8")).hexdigest()
    return digest[:32]


def slugify_cafe(name: str, district: Optional[str] = None) -> str:
    parts = [name.strip()]
    if district:
        parts.append(district.strip())
    raw = " ".join(parts).lower()
    raw = re.sub(r"[^a-z0-9\s-]", "", raw)
    slug = re.sub(r"[\s_-]+", "-", raw).strip("-")
    return slug[:160] or f"cafe-{int(time.time())}"


def log_audit(
    actor: str,
    action: str,
    entity_type: str,
    entity_id: Any = None,
    summary: str = "",
) -> None:
    try:
        from app.models.cafe import AuditLog

        db.session.add(
            AuditLog(
                actor=str(actor)[:150],
                action=str(action)[:80],
                entity_type=str(entity_type)[:60],
                entity_id=str(entity_id)[:60] if entity_id is not None else None,
                summary=str(summary)[:500] if summary else None,
                created_at=datetime.now(timezone.utc),
            )
        )
    except Exception:
        current_app.logger.debug("Audit log dilewati (tabel mungkin belum dimigrasi).")


def is_table_available(table_name: str, schema: str = "cafepulse") -> bool:
    try:
        from app.services.schema_compat import has_table

        return has_table(table_name, schema=schema)
    except Exception:
        return False


def get_app_setting(key: str, default: Any = None) -> Any:
    try:
        if not is_table_available("app_settings"):
            return default
        row = db.session.execute(
            text("SELECT value FROM cafepulse.app_settings WHERE key = :k LIMIT 1"),
            {"k": key},
        ).first()
        if not row:
            return default
        val = row[0]
        if isinstance(val, str):
            try:
                return json.loads(val)
            except Exception:
                return val
        return val
    except Exception:
        return default
