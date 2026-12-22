import os
from flask import Flask, jsonify, request, Response
from dotenv import load_dotenv
from sqlalchemy.pool import NullPool

from app.extensions import db
from app.routes.main import main_bp
from app.routes.cafes import cafe_bp
from app.routes.gmaps import gmaps_bp
from app.routes.public import public_bp
from app.routes.admin import admin_bp

load_dotenv()

ALLOWED_CORS_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
ALLOWED_CORS_HEADERS = "Content-Type, Authorization, X-CafePulse-Pin"


def _resolve_cors_origin(method: str) -> str:
    raw_allowed = os.getenv("ALLOWED_ORIGINS", "").strip()
    if not raw_allowed:
        return "*"
    allowed = {o.strip().rstrip("/") for o in raw_allowed.split(",") if o.strip()}
    req_origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    if method == "GET" and "*" in allowed:
        return "*"
    if req_origin in allowed:
        return req_origin
    # For public GET requests without matching Origin, allow reading if no strict lock
    if method == "GET":
        return req_origin or "*"
    return next(iter(allowed)) if allowed else ""


def create_app(test_config=None):
    app = Flask(__name__)

    if test_config:
        app.config.update(test_config)
    else:
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            print("[WARNING] DATABASE_URL tidak diset! Menggunakan fallback in-memory database.")
            app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        else:
            app.config["SQLALCHEMY_DATABASE_URI"] = database_url
            is_serverless_or_pooler = bool(os.getenv("VERCEL")) or ":6543" in database_url
            if is_serverless_or_pooler:
                app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"poolclass": NullPool}
            else:
                app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                    "pool_pre_ping": True,
                    "pool_recycle": 300,
                }

    db.init_app(app)

    app.register_blueprint(main_bp)
    app.register_blueprint(cafe_bp)
    app.register_blueprint(gmaps_bp)
    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)

    @app.before_request
    def handle_options():
        if request.method == "OPTIONS":
            res = Response()
            allow_origin = _resolve_cors_origin(request.headers.get("Access-Control-Request-Method", "OPTIONS"))
            if allow_origin:
                res.headers["Access-Control-Allow-Origin"] = allow_origin
            res.headers["Vary"] = "Origin"
            res.headers["Access-Control-Allow-Methods"] = ALLOWED_CORS_METHODS
            res.headers["Access-Control-Allow-Headers"] = ALLOWED_CORS_HEADERS
            return res

    @app.after_request
    def add_cors_headers(response):
        allow_origin = _resolve_cors_origin(request.method)
        if allow_origin:
            response.headers["Access-Control-Allow-Origin"] = allow_origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = ALLOWED_CORS_METHODS
        response.headers["Access-Control-Allow-Headers"] = ALLOWED_CORS_HEADERS
        return response

    @app.errorhandler(404)
    def not_found(error):
        return jsonify({
            "status": "error",
            "message": "Resource atau endpoint tidak ditemukan",
        }), 404

    @app.errorhandler(405)
    def method_not_allowed(error):
        return jsonify({
            "status": "error",
            "message": "Metode HTTP tidak diizinkan untuk endpoint ini",
        }), 405

    @app.errorhandler(500)
    def internal_server_error(error):
        return jsonify({
            "status": "error",
            "message": "Terjadi kesalahan internal pada server",
        }), 500

    return app
