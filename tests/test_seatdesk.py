"""Standard-library tests for SeatDesk API checkpoints using an isolated temp DB."""
import concurrent.futures
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
import unittest
from pathlib import Path

import jwt
from sqlalchemy import select

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR.name) / 'test_seatdesk.db'}"
os.environ.setdefault("JWT_SECRET", "seatdesk-dev-secret-key-at-least-32-chars")

from fastapi.testclient import TestClient

from algo import (
    cosine_similarity,
    duplicate_bookings,
    merge_sorted,
    pairs_for_budget_hashed,
    pairs_for_budget_nested,
    second_highest_fare,
)
import db as db_module
from load_seed import load
import main
from models import LedgerEntry
import security

main.NOTIFICATION_LOG = Path(_TMP_DIR.name) / "notifications.log"
load()
client = TestClient(main.app)


def tearDownModule() -> None:
    db_module.engine.dispose()
    _TMP_DIR.cleanup()


class TestSeatDesk(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        r = client.post("/auth/login", json={"email": "aarav@mail.test", "password": "SeatDesk@2026"})
        cls._token = r.json()["access_token"]
        r = client.post("/auth/login", json={"email": "conductor.one@seatdesk.test", "password": "SeatDesk@2026"})
        cls._conductor_token = r.json()["access_token"]

    def test_health(self):
        response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_removed_extra_health_route(self):
        response = client.get("/health/db")
        self.assertEqual(response.status_code, 404)

    def test_trips_total(self):
        response = client.get("/trips")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 40)

    def test_login_wrong_password(self):
        response = client.post(
            "/auth/login",
            json={"email": "aarav@mail.test", "password": "wrong"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "Wrong email or password")

    def test_advisory_search(self):
        response = client.get("/advisories/search?q=child+ticket")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["id"], 7)

    def test_login_long_password(self):
        response = client.post(
            "/auth/login",
            json={"email": "aarav@mail.test", "password": "a" * 73},
        )
        self.assertEqual(response.status_code, 401)

    def test_cosine_similarity_length_mismatch(self):
        with self.assertRaises(ValueError):
            cosine_similarity([1, 2], [1, 2, 3])

    def test_trips_filter(self):
        response = client.get("/trips?origin=Pune&destination=Goa")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 4)
        self.assertEqual([x["id"] for x in response.json()["items"]], [42, 43, 44, 45])

    def test_bookings_unknown_status_returns_empty(self):
        response = client.get("/bookings?status=unknown", headers={"Authorization": "Bearer " + self._token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 0)
        self.assertEqual(response.json()["items"], [])

    def test_cors_strict_origin(self):
        ok = client.options(
            "/bookings",
            headers={"Origin": "http://localhost:5500", "Access-Control-Request-Method": "POST"},
        )
        bad = client.options(
            "/bookings",
            headers={"Origin": "http://evil.test", "Access-Control-Request-Method": "POST"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers.get("access-control-allow-origin"), "http://localhost:5500")
        self.assertEqual(bad.status_code, 400)
        self.assertIsNone(bad.headers.get("access-control-allow-origin"))

    def test_timetable(self):
        response = client.get("/routes/1/timetable?operator_a=Coastline%20Express&operator_b=Highway%20Kings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([x["trip_id"] for x in response.json()], [2, 3, 4, 5])

    def test_ai_search(self):
        response = client.post("/ai/search", json={"query": "Pune to Goa under 800"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual([x["id"] for x in response.json()["trips"]], [42, 43])

    def test_booking_lifecycle(self):
        response = client.post("/bookings", json={"trip_id": 22, "seats": 1}, headers={"Authorization": "Bearer " + self._token})
        self.assertEqual(response.status_code, 201)
        booking_id = response.json()["id"]
        response = client.post(f"/bookings/{booking_id}/pay", headers={"Authorization": "Bearer " + self._token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "confirmed")
        response = client.patch(f"/bookings/{booking_id}/status", json={"status": "boarded"}, headers={"Authorization": "Bearer " + self._conductor_token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "boarded")

    def test_concurrent_pay_and_cancel_no_duplicate_ledger(self):
        headers = {"Authorization": "Bearer " + self._token}
        created = client.post("/bookings", json={"trip_id": 44, "seats": 1}, headers=headers)
        self.assertEqual(created.status_code, 201)
        bid = created.json()["id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            pay_codes = [f.result() for f in [pool.submit(lambda: TestClient(main.app).post(f"/bookings/{bid}/pay", headers=headers).status_code) for _ in range(4)]]
        self.assertEqual(sorted(pay_codes), [200, 400, 400, 400])

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            cancel_codes = [f.result() for f in [pool.submit(lambda: TestClient(main.app).post(f"/bookings/{bid}/cancel", headers=headers).status_code) for _ in range(4)]]
        self.assertEqual(sorted(cancel_codes), [200, 400, 400, 400])

        with db_module.SessionLocal() as session:
            entries = session.scalars(select(LedgerEntry).where(LedgerEntry.booking_id == bid)).all()
        self.assertEqual([e.entry_type for e in sorted(entries, key=lambda x: x.id)], ["charge", "refund"])

    def test_large_int_bounds_avoid_server_errors(self):
        headers = {"Authorization": "Bearer " + self._token}
        cond_headers = {"Authorization": "Bearer " + self._conductor_token}
        huge = 99_999_999_999_999_999_999
        huge_sub = jwt.encode(
            {"sub": str(huge), "role": "passenger", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
            security.JWT_SECRET,
            algorithm=security.JWT_ALGORITHM,
        )
        cases = [
            (client.get(f"/trips/{huge}"), 404),
            (client.post("/bookings", json={"trip_id": huge, "seats": 1}, headers=headers), 404),
            (client.post(f"/bookings/{huge}/pay", headers=headers), 404),
            (client.post(f"/bookings/{huge}/cancel", headers=headers), 404),
            (client.patch(f"/bookings/{huge}/status", json={"status": "boarded"}, headers=cond_headers), 404),
            (client.get(f"/routes/{huge}/timetable", params={"operator_a": "A", "operator_b": "B"}), 404),
            (client.get("/trips", params={"max_fare": huge}), 422),
            (client.get("/trips", params={"page": huge}), 422),
            (client.get("/bookings", params={"page": huge}, headers=headers), 422),
            (client.post("/ai/search", json={"query": f"Pune to Goa under {huge}"}), 200),
            (client.get("/auth/me", headers={"Authorization": f"Bearer {huge_sub}"}), 401),
        ]
        for resp, expected_status in cases:
            self.assertEqual(resp.status_code, expected_status, resp.text)

    def test_register_length_bounds_and_concurrent_duplicate(self):
        long_email = client.post(
            "/auth/register",
            json={"email": "a" * 256, "password": "Password123", "full_name": "Valid Name"},
        )
        long_name = client.post(
            "/auth/register",
            json={"email": "valid.len@mail.test", "password": "Password123", "full_name": "b" * 101},
        )
        self.assertEqual(long_email.status_code, 422)
        self.assertEqual(long_name.status_code, 422)

        payload = {"email": "concurrent.reg@mail.test", "password": "Password123", "full_name": "Race User"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            codes = [
                f.result()
                for f in [pool.submit(lambda: TestClient(main.app).post("/auth/register", json=payload).status_code) for _ in range(4)]
            ]
        self.assertEqual(sorted(codes), [201, 400, 400, 400])

    def test_edge_cases_and_non_positive_ids(self):
        headers = {"Authorization": "Bearer " + self._token}
        past_trip = client.get("/trips/1")
        self.assertEqual(past_trip.status_code, 200)
        self.assertEqual(client.get("/trips/0").status_code, 404)
        self.assertEqual(client.get("/trips/-1").status_code, 404)
        self.assertEqual(client.post("/bookings", json={"trip_id": 0, "seats": 1}, headers=headers).status_code, 404)

        adv_punct = client.get("/advisories/search?q=!!!")
        self.assertEqual(adv_punct.status_code, 200)
        self.assertEqual([(x["id"], x["score"]) for x in adv_punct.json()], [(1, 0.0), (2, 0.0), (3, 0.0)])
        self.assertEqual(client.get("/advisories/search?q=  a  ").status_code, 422)
        self.assertEqual(client.post("/ai/search", json={"query": "   "}).status_code, 502)

        blank_login = client.post("/auth/login", json={"email": "   ", "password": "x"})
        self.assertEqual(blank_login.status_code, 401)
        self.assertEqual(blank_login.json()["detail"], "Wrong email or password")

        bad_sub = jwt.encode(
            {"sub": "true", "role": "passenger", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
            security.JWT_SECRET,
            algorithm=security.JWT_ALGORITHM,
        )
        self.assertEqual(client.get("/auth/me", headers={"Authorization": f"Bearer {bad_sub}"}).status_code, 401)

    def test_algo_reference_checkpoints(self):
        self.assertEqual(merge_sorted([360, 540, 1320], [375, 540, 900]), [360, 375, 540, 540, 900, 1320])
        self.assertEqual(merge_sorted([], [5]), [5])
        self.assertEqual(
            merge_sorted([(1, "a"), (2, "a")], [(1, "b"), (2, "b")], key=lambda t: t[0]),
            [(1, "a"), (1, "b"), (2, "a"), (2, "b")],
        )
        self.assertEqual(second_highest_fare([920, 700, 920, 690, 700]), 700)
        self.assertIsNone(second_highest_fare([500, 500]))
        self.assertIsNone(second_highest_fare([]))
        self.assertEqual(
            duplicate_bookings(
                [
                    {"passenger_id": 1, "trip_id": 2},
                    {"passenger_id": 1, "trip_id": 2},
                    {"passenger_id": 1, "trip_id": 2},
                    {"passenger_id": 3, "trip_id": 2},
                ]
            ),
            [(1, 2)],
        )
        sample = [300, 700, 500, 500]
        p_nested, cmp_count = pairs_for_budget_nested(sample, 1000)
        p_hashed, lookup_count = pairs_for_budget_hashed(sample, 1000)
        self.assertEqual(p_nested, [(0, 1), (2, 3)])
        self.assertEqual(p_hashed, p_nested)
        self.assertEqual(cmp_count, 6)
        self.assertEqual(lookup_count, 4)
        self.assertAlmostEqual(cosine_similarity([1, 0], [1, 0]), 1.0, places=9)
        self.assertAlmostEqual(cosine_similarity([1, 0], [0, 1]), 0.0, places=9)
        self.assertAlmostEqual(cosine_similarity([0, 0], [1, 1]), 0.0, places=9)
        self.assertAlmostEqual(cosine_similarity([1, 2, 3], [2, 4, 6]), 1.0, places=9)
        self.assertAlmostEqual(cosine_similarity([1, 1, 0], [1, 0, 1]), 0.5, places=9)


if __name__ == "__main__":
    unittest.main()
