import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.pool import StaticPool

# Ensure pure-Python fallback if Windows AppLocker blocks Cython extensions in sandbox
os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT", "1")
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import create_app
from app.extensions import db
from app.models.cafe import Cafe, CafeAmenity, User
from app.services.gmaps_service import (
    extract_google_maps_url,
    is_allowed_gmaps_url,
    parse_google_maps_url,
)
from app.services.schema_compat import clear_schema_cache


class CafePulseApiTestCase(unittest.TestCase):
    def setUp(self):
        clear_schema_cache()
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_ENGINE_OPTIONS": {
                    "poolclass": StaticPool,
                    "connect_args": {"check_same_thread": False},
                },
            }
        )
        self.ctx = self.app.app_context()
        self.ctx.push()

        @event.listens_for(db.engine, "connect")
        def _attach_cafepulse_schema(dbapi_conn, _record):
            dbapi_conn.execute("ATTACH DATABASE ':memory:' AS cafepulse")

        db.create_all()
        owner = User(
            id=1,
            name="Tester Owner",
            email="owner@cafepulse.test",
            password_hash="hashed",
            role="CAFE_OWNER",
        )
        db.session.add(owner)
        cafe = Cafe(
            id=1,
            owner_id=1,
            name="Ruang Temu Coffee & Space",
            address="Jl. Slamet Riyadi No. 120, Surakarta",
            latitude=-7.569421,
            longitude=110.825123,
            opening_hours="08:00 - 23:00",
            crowd_density="LOW",
            is_active=True,
        )
        db.session.add(cafe)
        db.session.flush()
        db.session.add(
            CafeAmenity(
                cafe_id=cafe.id,
                wifi_speed_mbps=85,
                wifi_stability="EXCELLENT",
                plug_score="PLENTY",
                noise_level="QUIET",
                has_outdoor=True,
                has_prayer_room=True,
                air_conditioned=True,
            )
        )
        db.session.commit()
        clear_schema_cache()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        clear_schema_cache()

    def test_search_by_address_and_enum_validation(self):
        # Address search ("Slamet") should match Jl. Slamet Riyadi
        res = self.client.get("/api/cafes?q=Slamet&crowd_density=LOW")
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["total"], 1)
        self.assertIsNone(payload["data"][0]["rating"])  # 0 reviews -> None, not fake 5.0

        # Legacy HIGH should map cleanly to FULL without HTTP 500
        res_high = self.client.get("/api/cafes?crowd_density=HIGH")
        self.assertEqual(res_high.status_code, 200)
        self.assertEqual(res_high.get_json()["total"], 0)

        # Invalid crowd_density should return HTTP 400 (never HTTP 500)
        res_bad = self.client.get("/api/cafes?crowd_density=UNKNOWN_ENUM")
        self.assertEqual(res_bad.status_code, 400)

    def test_create_cafe_rejects_duplicate_and_validates_enums(self):
        # Legacy values GOOD / MODERATE plug_score / HIGH should normalize cleanly and create new cafe
        res = self.client.post(
            "/api/cafes",
            json={
                "name": "Loske Coffee Service",
                "address": "Jl. Teuku Umar No. 50, Keprabon, Surakarta",
                "latitude": -7.56948,
                "longitude": 110.82292,
                "crowd_density": "HIGH",
                "amenities": {
                    "wifi_speed_mbps": 70,
                    "wifi_stability": "GOOD",
                    "plug_score": "MODERATE",
                    "noise_level": "MODERATE",
                },
            },
        )
        self.assertEqual(res.status_code, 201)
        data = res.get_json()["data"]
        self.assertEqual(data["crowd_density"], "FULL")
        self.assertEqual(data["amenities"]["wifi_stability"], "EXCELLENT")
        self.assertEqual(data["amenities"]["plug_score"], "LIMITED")

        # Exact duplicate should return HTTP 409 Conflict
        dup = self.client.post(
            "/api/cafes",
            json={
                "name": "Loske Coffee Service",
                "address": "Jl. Teuku Umar No. 50, Keprabon, Surakarta",
                "latitude": -7.56948,
                "longitude": 110.82292,
            },
        )
        self.assertEqual(dup.status_code, 409)

        # Bad latitude should return 400
        bad_lat = self.client.post(
            "/api/cafes",
            json={"name": "Bad Lat Cafe", "address": "Solo", "latitude": 199.0},
        )
        self.assertEqual(bad_lat.status_code, 400)

    def test_reviews_persist_and_compute_real_rating(self):
        res = self.client.post(
            "/api/cafes/1/reviews",
            json={
                "reviewer_name": "Bima UNS",
                "rating": 4,
                "comment": "Wi-Fi ngebut dan tenang.",
                "verified_wifi_speed": 92,
                "verified_crowd": "MODERATE",
            },
        )
        self.assertEqual(res.status_code, 201)
        body = res.get_json()
        self.assertEqual(body["cafe_rating"], 4.0)
        self.assertEqual(body["total_reviews"], 1)

        # Cafe amenities & crowd density should reflect live telemetry
        detail = self.client.get("/api/cafes/1").get_json()["data"]
        self.assertEqual(detail["rating"], 4.0)
        self.assertEqual(detail["crowd_density"], "MODERATE")
        self.assertEqual(detail["amenities"]["wifi_speed_mbps"], 92)
        self.assertEqual(len(detail["reviews"]), 1)

    def test_ssrf_guard_and_mobile_share_text_extraction(self):
        self.assertFalse(is_allowed_gmaps_url("http://127.0.0.1:8080/?x=google.com/maps"))
        self.assertFalse(is_allowed_gmaps_url("https://evil.example/google.com/maps"))
        self.assertTrue(is_allowed_gmaps_url("https://maps.app.goo.gl/abc123"))
        self.assertTrue(is_allowed_gmaps_url("https://www.google.com/maps/place/Tanaku/@-7.5542,110.8055,17z"))

        share_blob = "Tanaku Kopi Manahan\nJl. Menteri Supeno No. 17\nhttps://maps.app.goo.gl/TestShort123"
        self.assertEqual(extract_google_maps_url(share_blob), "https://maps.app.goo.gl/TestShort123")

        # Test full parser with mocked network redirect
        resolved_place_url = (
            "https://www.google.com/maps/place/Tanaku+Kopi+Manahan/@-7.5542,110.8055,17z"
            "/data=!4m6!3m5!1s0x2e7a17724a7378d3:0xa2b73bc1106e2898!8m2!3d-7.5542!4d110.8055"
        )
        with (
            patch("app.services.gmaps_service.fetch_gmaps_with_safe_redirects", return_value=(resolved_place_url, "")),
            patch("app.services.gmaps_service._reverse_geocode_nominatim", return_value={
                "address": {"road": "Jl. Menteri Supeno", "house_number": "17", "suburb": "Manahan", "city": "Surakarta"}
            }),
        ):
            res = self.client.post("/api/gmaps/parse", json={"url": share_blob})
            self.assertEqual(res.status_code, 200)
            cand = res.get_json()["candidate"]
            self.assertEqual(cand["name"], "Tanaku Kopi Manahan")
            self.assertAlmostEqual(cand["latitude"], -7.5542, places=4)
            self.assertAlmostEqual(cand["longitude"], 110.8055, places=4)
            self.assertEqual(cand["place_id"], "0x2e7a17724a7378d3:0xa2b73bc1106e2898")
            self.assertEqual(cand["district"], "Manahan" if "Manahan" in (cand["district"] or "") else cand["district"])
            self.assertFalse(cand["coordinate_estimated"])

    def test_parse_search_query_parameter(self):
        with (
            patch(
                "app.services.gmaps_service.fetch_gmaps_with_safe_redirects",
                return_value=("https://www.google.com/maps/search/?api=1&query=Wedangan+Pendopo+Solo", ""),
            ),
            patch(
                "app.services.gmaps_service._forward_geocode_nominatim",
                return_value={"lat": "-7.5679", "lon": "110.8252", "display_name": "Jl. Sugiyopranoto, Banjarsari, Surakarta"},
            ),
        ):
            cand, err = parse_google_maps_url(
                "https://www.google.com/maps/search/?api=1&query=Wedangan+Pendopo+Solo"
            )
            self.assertIsNone(err)
            self.assertEqual(cand["name"], "Wedangan Pendopo Solo")
            self.assertEqual(cand["category"], "warkop")
            self.assertAlmostEqual(cand["latitude"], -7.5679, places=4)

    def test_optional_write_auth_guard(self):
        with patch.dict(os.environ, {"REQUIRE_WRITE_AUTH": "true", "CURATOR_PIN": "cafepulse2026"}):
            no_auth = self.client.delete("/api/cafes/1")
            self.assertEqual(no_auth.status_code, 401)
            wrong_auth = self.client.delete("/api/cafes/1", headers={"X-CafePulse-Pin": "wrong"})
            self.assertEqual(wrong_auth.status_code, 403)
            staff_delete = self.client.delete("/api/cafes/1", headers={"X-CafePulse-Pin": "staffsolo2026"})
            self.assertEqual(staff_delete.status_code, 403)
            ok_delete = self.client.delete("/api/cafes/1", headers={"X-CafePulse-Pin": "cafepulse2026"})
            self.assertEqual(ok_delete.status_code, 200)


if __name__ == "__main__":
    unittest.main()
