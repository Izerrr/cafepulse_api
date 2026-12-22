import os
from flask import Blueprint, current_app, jsonify
from app.extensions import db
from app.models.cafe import Cafe

main_bp = Blueprint("main", __name__)


@main_bp.route("/", methods=["GET"])
def index():
    return jsonify({
        "status": "success",
        "name": "CafePulse REST API",
        "version": "1.1.0",
        "description": "Modular REST API for Cafe & Coworking Space Management with PostgreSQL Supabase & Google Maps Link Sync",
        "endpoints": {
            "health_check": "GET /",
            "db_check": "GET /db-check",
            "list_cafes": "GET /api/cafes",
            "cafe_detail": "GET /api/cafes/<id_or_slug>",
            "create_cafe": "POST /api/cafes",
            "import_gmaps": "POST /api/cafes/import-gmaps",
            "update_cafe": "PUT or PATCH /api/cafes/<int:cafe_id>",
            "delete_cafe": "DELETE /api/cafes/<int:cafe_id>",
            "list_reviews": "GET /api/cafes/<int:cafe_id>/reviews",
            "create_review": "POST /api/cafes/<int:cafe_id>/reviews",
            "parse_gmaps": "POST /api/gmaps/parse",
            "public_settings": "GET /api/public/settings",
            "create_suggestion": "POST /api/suggestions",
            "record_event": "POST /api/events",
            "admin_login": "POST /api/admin/auth/login",
            "admin_analytics": "GET /api/admin/analytics",
            "admin_audit_queue": "GET /api/admin/audit-queue",
            "admin_settings": "GET or PUT /api/admin/settings",
            "admin_health": "GET /api/admin/health",
        },
    }), 200


@main_bp.route("/db-check", methods=["GET"])
def db_check():
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        return jsonify({
            "status": "error",
            "message": "DATABASE_URL belum dikonfigurasi di Environment Variables.",
        }), 500

    try:
        db.session.execute(db.select(1))
        active_count = Cafe.query.filter_by(is_active=True).count()
        return jsonify({
            "status": "success",
            "database": "Terhubung ke Supabase PostgreSQL!",
            "schema": "cafepulse",
            "stats": {
                "active_cafes": active_count,
            },
        }), 200
    except Exception:
        current_app.logger.exception("Koneksi database gagal pada /db-check")
        return jsonify({
            "status": "error",
            "message": "Koneksi database gagal.",
        }), 500
