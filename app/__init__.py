import os
from flask import Flask, jsonify, request, Response
from dotenv import load_dotenv
from sqlalchemy.pool import NullPool

from app.extensions import db
from app.routes.main import main_bp
from app.routes.cafes import cafe_bp
from app.routes.gmaps import gmaps_bp

load_dotenv()

ALLOWED_CORS_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
ALLOWED_CORS_HEADERS = "Content-Type, Authorization, X-CafePulse-Pin"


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

    @app.before_request
    def handle_options():
        if request.method == "OPTIONS":
            res = Response()
            res.headers["Access-Control-Allow-Origin"] = "*"
            res.headers["Access-Control-Allow-Methods"] = ALLOWED_CORS_METHODS
            res.headers["Access-Control-Allow-Headers"] = ALLOWED_CORS_HEADERS
            return res

    @app.after_request
    def add_cors_headers(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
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
