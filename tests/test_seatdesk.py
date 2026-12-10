"""Standard-library tests for SeatDesk API checkpoints using an isolated temp DB."""
import concurrent.futures
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from pathlib import Path

import jwt
from sqlalchemy import delete, func, select

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR.name) / 'test_seatdesk.db'}"
os.environ["JWT_SECRET"] = "seatdesk-dev-secret-key-at-least-32-chars"
os.environ["JWT_EXPIRE_MINUTES"] = "60"
os.environ["LLM_MODE"] = "mock"
os.environ["GEMINI_API_KEY"] = ""
os.environ["SEATDESK_ENV"] = "test"
os.environ["APP_ENV"] = ""
os.environ["ENVIRONMENT"] = ""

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
from llm_client import LLMParseError, extract_trip_query
from load_seed import load
import main
from models import Booking, LedgerEntry, Trip
import security
import seed_data

main.NOTIFICATION_LOG = Path(_TMP_DIR.name) / "notifications.log"
load()
client = TestClient(main.app)


def tearDownModule() -> None:
    client.close()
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

        with patch("main.verify_password", wraps=main.verify_password) as verify_spy:
            missing = client.post(
                "/auth/login",
                json={"email": "missing.user@mail.test", "password": "wrong"},
            )
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.json()["detail"], "Wrong email or password")
        verify_spy.assert_called_once_with("wrong", security.DUMMY_PASSWORD_HASH)

    def test_advisory_search(self):
        with db_module.SessionLocal() as db:
            bookings_before = int(db.scalar(select(func.count()).select_from(Booking)) or 0)
            ledger_before = int(db.scalar(select(func.count()).select_from(LedgerEntry)) or 0)

        response = client.get("/advisories/search?q=child+ticket")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["id"], 7)

        with db_module.SessionLocal() as db:
            bookings_after = int(db.scalar(select(func.count()).select_from(Booking)) or 0)
            ledger_after = int(db.scalar(select(func.count()).select_from(LedgerEntry)) or 0)
        self.assertEqual(bookings_after, bookings_before)
        self.assertEqual(ledger_after, ledger_before)

    def test_login_long_password(self):
        response = client.post(
            "/auth/login",
            json={"email": "aarav@mail.test", "password": "a" * 73},
        )
        self.assertEqual(response.status_code, 401)
        long_email = client.post(
            "/auth/login",
            json={"email": "a" * 256, "password": "Password123"},
        )
        long_password = client.post(
            "/auth/login",
            json={"email": "aarav@mail.test", "password": "a" * 4097},
        )
        self.assertEqual(long_email.status_code, 422)
        self.assertEqual(long_password.status_code, 401)
        self.assertEqual(long_password.json()["detail"], "Wrong email or password")
        self.assertFalse(security.verify_password("a" * 100_000, security.DUMMY_PASSWORD_HASH))
        self.assertFalse(security.verify_password("\ud800", security.DUMMY_PASSWORD_HASH))
        for email_addr in ("aarav@mail.test", "missing.user@mail.test"):
            bad_pw = client.post(
                "/auth/login",
                content=f'{{"email":"{email_addr}","password":"\\ud800"}}'.encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(bad_pw.status_code, 401)
            self.assertEqual(bad_pw.json()["detail"], "Wrong email or password")
        bad_email = client.post(
            "/auth/login",
            content=b'{"email":"\\ud800@mail.test","password":"secret"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(bad_email.status_code, 422)
        nul_login = client.post(
            "/auth/login",
            json={"email": "nul\x00@mail.test", "password": "secret"},
        )
        self.assertEqual(nul_login.status_code, 422)

    def test_non_finite_json_inputs_return_422(self):
        auth_headers = {"Authorization": "Bearer " + self._token}

        def _reject_constant(token: str) -> None:
            raise ValueError(f"Non-standard JSON constant: {token}")

        cases = [
            ("/auth/login", {}, b'{"email": NaN, "password": "x"}'),
            ("/auth/login", {}, b'{"email": "a@mail.test", "password": 1e400}'),
            ("/auth/login", {}, b'{"email": "\\ud800", "password": NaN}'),
            ("/auth/register", {}, b'{"email": "a@mail.test", "password": "Password123", "full_name": -Infinity}'),
            ("/ai/search", {}, b'{"query": NaN}'),
            ("/bookings", auth_headers, b'{"trip_id": 22, "seats": NaN}'),
            ("/bookings", auth_headers, b'{"trip_id": 22, "seats": Infinity}'),
        ]
        for path, extra_headers, raw_body in cases:
            resp = client.post(
                path,
                content=raw_body,
                headers={"Content-Type": "application/json", **extra_headers},
            )
            self.assertEqual(resp.status_code, 422, f"{path}: {resp.text}")
            parsed = json.loads(resp.text, parse_constant=_reject_constant)
            self.assertIsInstance(parsed.get("detail"), list)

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

    def test_cors_origin_configuration(self):
        self.assertEqual(main._resolve_cors_origins(None), ["http://localhost:5500"])
        self.assertEqual(main._resolve_cors_origins(""), ["http://localhost:5500"])
        self.assertEqual(main._resolve_cors_origins(" , "), ["http://localhost:5500"])
        self.assertEqual(
            main._resolve_cors_origins(" https://desk.example, https://admin.example/ "),
            ["https://desk.example", "https://admin.example"],
        )
        for value in ("*", "http://localhost:5500, *"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                main._resolve_cors_origins(value)

    def test_timetable(self):
        response = client.get("/routes/1/timetable?operator_a=Coastline%20Express&operator_b=Highway%20Kings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([x["trip_id"] for x in response.json()], [2, 3, 4, 5])

    def test_ai_search(self):
        response = client.post("/ai/search", json={"query": "Pune to Goa under 800"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual([x["id"] for x in response.json()["trips"]], [42, 43])

    def test_ai_search_follows_mock_llm_behavior(self):
        for query in ("hello there", "Delhi to Jaipur under 500"):
            with self.subTest(query=query):
                response = client.post("/ai/search", json={"query": query})
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["detail"], "Could not understand trip search query")

        for query, expected_bus_type, expected_origin, expected_dest in (
            ("cheap bus to Bengaluru within 600 rupees", None, None, "Bengaluru"),
            ("sleeper to Goa", "AC Sleeper", None, "Goa"),
            ("express to Goa", None, None, "Goa"),
            ("in Chennai to visit", None, "Chennai", None),
            ("Pune to Delhi", None, "Pune", None),
            ("AC sleeper to Bengaluru", "AC Sleeper", None, "Bengaluru"),
            ("AC seater to Pune", "AC Seater", None, "Pune"),
            ("ac to Pune", "AC Seater", None, "Pune"),
            ("non-ac to Pune", "Non-AC Seater", None, "Pune"),
        ):
            with self.subTest(query=query):
                ok_resp = client.post("/ai/search", json={"query": query})
                self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
                self.assertEqual(ok_resp.json()["parsed"]["bus_type"], expected_bus_type)
                self.assertEqual(ok_resp.json()["parsed"]["origin"], expected_origin)
                self.assertEqual(ok_resp.json()["parsed"]["destination"], expected_dest)

    def test_jwt_expiry_configuration_bounds(self):
        self.assertEqual(security._parse_jwt_expire_minutes(None), 60)
        self.assertEqual(security._parse_jwt_expire_minutes("1"), 1)
        self.assertEqual(
            security._parse_jwt_expire_minutes(str(security.MAX_JWT_EXPIRE_MINUTES)),
            security.MAX_JWT_EXPIRE_MINUTES,
        )
        for value in ("invalid", "0", "-1", str(security.MAX_JWT_EXPIRE_MINUTES + 1)):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                security._parse_jwt_expire_minutes(value)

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

    def test_notification_write_failure_does_not_fail_booking(self):
        with db_module.SessionLocal() as db:
            last_booking_id = int(db.scalar(select(func.max(Booking.id))) or 0)
        trips = client.get("/trips?limit=50").json()["items"]
        trip_id = next(item["id"] for item in trips if item["seats_left"] > 0)

        try:
            with patch(
                "main.append_booking_notification",
                side_effect=OSError("simulated notification write failure"),
            ):
                with self.assertLogs(main.logger, level="ERROR") as captured:
                    response = client.post(
                        "/bookings",
                        json={"trip_id": trip_id, "seats": 1},
                        headers={"Authorization": "Bearer " + self._token},
                    )

            self.assertEqual(response.status_code, 201)
            self.assertIn("Could not write notification for booking", captured.output[0])
            with db_module.SessionLocal() as db:
                self.assertIsNotNone(db.get(Booking, response.json()["id"]))
        finally:
            with db_module.SessionLocal() as db:
                db.execute(delete(Booking).where(Booking.id > last_booking_id))
                db.commit()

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
            (client.post("/ai/search", json={"query": f"Pune to Goa under {huge}"}), 200),
            (client.get("/auth/me", headers={"Authorization": f"Bearer {huge_sub}"}), 401),
        ]
        for resp, expected_status in cases:
            self.assertEqual(resp.status_code, expected_status, resp.text)

        trips_huge_fare = client.get("/trips", params={"max_fare": huge})
        self.assertEqual(trips_huge_fare.status_code, 200)
        self.assertEqual(trips_huge_fare.json()["total"], 40)
        self.assertEqual(len(trips_huge_fare.json()["items"]), 10)

        trips_huge_page = client.get("/trips", params={"page": huge})
        self.assertEqual(trips_huge_page.status_code, 200)
        self.assertEqual(trips_huge_page.json()["total"], 40)
        self.assertEqual(trips_huge_page.json()["items"], [])
        self.assertEqual(trips_huge_page.json()["page"], huge)

        bookings_huge_page = client.get("/bookings", params={"page": huge}, headers=headers)
        self.assertEqual(bookings_huge_page.status_code, 200)
        self.assertEqual(bookings_huge_page.json()["items"], [])
        self.assertEqual(bookings_huge_page.json()["page"], huge)
        self.assertGreaterEqual(bookings_huge_page.json()["total"], 10)

    def test_register_length_bounds_and_concurrent_duplicate(self):
        long_email = client.post(
            "/auth/register",
            json={"email": "a" * 256, "password": "Password123", "full_name": "Valid Name"},
        )
        long_name = client.post(
            "/auth/register",
            json={"email": "valid.len@mail.test", "password": "Password123", "full_name": "b" * 101},
        )
        long_password = client.post(
            "/auth/register",
            json={"email": "long.pw@mail.test", "password": "a" * 73, "full_name": "Valid Name"},
        )
        short_pw = client.post(
            "/auth/register",
            json={"email": "short.pw@mail.test", "password": "short", "full_name": "Valid Name"},
        )
        nul_email = client.post(
            "/auth/register",
            json={"email": "nul\x00@mail.test", "password": "Password123", "full_name": "Valid Name"},
        )
        nul_name = client.post(
            "/auth/register",
            json={"email": "valid.nul@mail.test", "password": "Password123", "full_name": "Bad\x00Name"},
        )
        bad_pw_uni = client.post(
            "/auth/register",
            content=b'{"email":"uni@mail.test","password":"\\ud8001234567","full_name":"Uni User"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(long_email.status_code, 422)
        self.assertEqual(long_name.status_code, 422)
        self.assertEqual(long_password.status_code, 422)
        self.assertEqual(short_pw.status_code, 422)
        self.assertEqual(nul_email.status_code, 422)
        self.assertEqual(nul_name.status_code, 422)
        self.assertEqual(bad_pw_uni.status_code, 422)

        payload = {"email": "concurrent.reg@mail.test", "password": "Password123", "full_name": "Race User"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            codes = [
                f.result()
                for f in [pool.submit(lambda: TestClient(main.app).post("/auth/register", json=payload).status_code) for _ in range(4)]
            ]
        self.assertEqual(sorted(codes), [201, 400, 400, 400])

        fresh_reg = client.post(
            "/auth/register",
            json={"email": "Fresh.Passenger@mail.test", "password": "Password123", "full_name": "Fresh Passenger"},
        )
        self.assertEqual(fresh_reg.status_code, 201, fresh_reg.text)
        reg_token = fresh_reg.json()["access_token"]
        reg_headers = {"Authorization": f"Bearer {reg_token}"}
        me_resp = client.get("/auth/me", headers=reg_headers)
        self.assertEqual(me_resp.status_code, 200)
        self.assertEqual(me_resp.json()["email"], "fresh.passenger@mail.test")
        self.assertEqual(me_resp.json()["role"], "passenger")
        book_resp = client.post("/bookings", json={"trip_id": 22, "seats": 1}, headers=reg_headers)
        self.assertEqual(book_resp.status_code, 201, book_resp.text)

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

        future_exp = datetime.now(timezone.utc) + timedelta(minutes=5)
        for bad_claims in (
            {"sub": "true", "role": "passenger", "exp": future_exp},
            {"sub": "+5", "role": "passenger", "exp": future_exp},
            {"sub": "05", "role": "passenger", "exp": future_exp},
            {"sub": " 5 ", "role": "passenger", "exp": future_exp},
            {"sub": "0", "role": "passenger", "exp": future_exp},
            {"sub": "1" + "0" * len(str(security.DB_INT_MAX)), "role": "passenger", "exp": future_exp},
            {"sub": "1" + "0" * 5000, "role": "passenger", "exp": future_exp},
            {"sub": "5", "role": "passenger"},
            {"role": "passenger", "exp": future_exp},
        ):
            bad_tok = jwt.encode(bad_claims, security.JWT_SECRET, algorithm=security.JWT_ALGORITHM)
            self.assertEqual(client.get("/auth/me", headers={"Authorization": f"Bearer {bad_tok}"}).status_code, 401)

        for bool_body in ({"trip_id": 22, "seats": True}, {"trip_id": True, "seats": 1}):
            self.assertEqual(client.post("/bookings", json=bool_body, headers=headers).status_code, 422)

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

    def test_frontend_part_d_contract(self):
        class _IndexInspector(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.ids: set[str] = set()
                self.aria_labels: dict[str, str] = {}
                self.stylesheets: list[str] = []
                self.scripts: list[str] = []
                self.inline_attrs: list[tuple[str, str]] = []
                self.open_elements: list[str] = []
                self.nesting_errors: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                attr_map = {k.lower(): (v or "") for k, v in attrs}
                if tag not in {
                    "area", "base", "br", "col", "embed", "hr", "img", "input",
                    "link", "meta", "param", "source", "track", "wbr",
                }:
                    self.open_elements.append(tag)
                for key in attr_map:
                    if key == "style" or key.startswith("on"):
                        self.inline_attrs.append((tag, key))
                if attr_map.get("id"):
                    self.ids.add(attr_map["id"])
                    if attr_map.get("aria-label"):
                        self.aria_labels[attr_map["id"]] = attr_map["aria-label"]
                if tag == "link" and attr_map.get("rel") == "stylesheet":
                    self.stylesheets.append(attr_map.get("href", ""))
                if tag == "script" and "src" in attr_map:
                    self.scripts.append(attr_map["src"])

            def handle_endtag(self, tag: str) -> None:
                if not self.open_elements or self.open_elements[-1] != tag:
                    self.nesting_errors.append(f"Unexpected closing tag: </{tag}>")
                    return
                self.open_elements.pop()

        web_dir = ROOT_DIR / "web"
        index_html = (web_dir / "index.html").read_text(encoding="utf-8")
        parser = _IndexInspector()
        parser.feed(index_html)
        self.assertEqual(parser.nesting_errors, [])
        self.assertEqual(parser.open_elements, [])

        self.assertIn("Informational guidance only", index_html)
        self.assertIn('name="seatdesk-api-base"', index_html)
        self.assertIn("Mock search recognizes Bengaluru, Chennai, Hyderabad, Pune, Mumbai, and Goa", index_html)
        self.assertIn("<title>SeatDesk | Intercity Bus Trip Search &amp; Booking Demo</title>", index_html)
        self.assertIn('name="description"', index_html)
        self.assertIn('rel="canonical"', index_html)
        self.assertIn('<link rel="icon" type="image/svg+xml" href="favicon.svg">', index_html)
        self.assertTrue((web_dir / "favicon.svg").is_file())
        schema_match = re.search(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            index_html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(schema_match)
        schema = json.loads(schema_match.group(1))
        self.assertEqual(schema["@type"], "WebApplication")
        self.assertEqual(schema["name"], "SeatDesk")
        self.assertIn("demo intercity bus application", schema["description"])
        self.assertIn('<header class="auth-card-header">', index_html)
        self.assertIn('<nav class="primary-nav" aria-label="Primary navigation">', index_html)
        self.assertIn('<a href="#search-panel" aria-current="location">Trips</a>', index_html)
        self.assertIn('<details id="demo-help" class="demo-help-mobile">', index_html)
        self.assertIn("<summary>Demo sign-in credentials</summary>", index_html)
        for credential in ("diya@mail.test", "ops.manager@seatdesk.test", "conductor.one@seatdesk.test", "SeatDesk@2026"):
            self.assertIn(credential, index_html)
        self.assertIn('id="auth-error" class="auth-error is-hidden" role="alert"', index_html)
        self.assertLess(index_html.index('id="auth-heading"'), index_html.index('id="auth-error"'))
        self.assertIn('<header class="studio-header">', index_html)
        self.assertIn('<section id="pane-ai"', index_html)
        self.assertIn('<h2 id="trips-heading" class="visually-hidden">Available trips</h2>', index_html)
        self.assertIn('aria-label="Available trips"', index_html)
        self.assertIn('aria-labelledby="trips-heading"', index_html)
        self.assertIn('aria-label="Trip search"', index_html)
        self.assertIn(">Please sign in</button>", index_html)
        required_ids = {
            "auth-tab-login",
            "auth-tab-register",
            "login-form",
            "email",
            "password",
            "register-form",
            "register-name",
            "register-email",
            "register-password",
            "role-nav-link",
            "search-form",
            "origin",
            "destination",
            "max-fare",
            "message",
            "trip-list",
            "trip-pagination",
        }
        self.assertTrue(required_ids.issubset(parser.ids), required_ids - parser.ids)
        self.assertTrue(parser.aria_labels.get("ai-query"))
        self.assertTrue(parser.aria_labels.get("advisory-query"))
        self.assertEqual(parser.inline_attrs, [])
        self.assertIn("css/style.css", parser.stylesheets)
        self.assertEqual(parser.scripts, ["js/api.js", "js/app.js"])

        register_html = index_html.split('id="register-form"', 1)[1].split("</form>", 1)[0].lower()
        self.assertNotIn("<select", register_html)
        self.assertNotIn("role", register_html)

        css_text = (web_dir / "css" / "style.css").read_text(encoding="utf-8")
        self.assertIn("display: flex;", css_text)
        self.assertIn("justify-content: space-between;", css_text)
        self.assertIn("display: grid;", css_text)
        self.assertIn(".studio-btn.is-loading::before", css_text)
        self.assertIn("@keyframes buttonSpin", css_text)
        self.assertIn(".primary-nav a.role-destination:not([hidden])", css_text)
        self.assertIn(".primary-nav a.is-current", css_text)
        self.assertIn(".demo-help-mobile:not([hidden])", css_text)
        self.assertIn("repeat(auto-fit, minmax(220px, 1fr))", css_text)
        self.assertIn("#047857", css_text)
        self.assertNotIn("#059669", css_text)
        eyebrow_block = css_text.split(".studio-eyebrow {", 1)[1].split("}", 1)[0]
        self.assertIn("#047857", eyebrow_block)
        self.assertNotIn("#10b981", eyebrow_block)

        api_js = (web_dir / "js" / "api.js").read_text(encoding="utf-8")
        app_js = (web_dir / "js" / "app.js").read_text(encoding="utf-8")
        css_text = (web_dir / "css" / "style.css").read_text(encoding="utf-8")
        combined_js = f"{api_js}\n{app_js}"
        self.assertNotIn("innerHTML", combined_js)
        self.assertNotIn("Cosine similarity", combined_js)
        self.assertNotIn("score-meter", combined_js)
        self.assertNotIn("score-meter", css_text)
        self.assertIn("Top match", app_js)
        self.assertIn("Match ${index + 1}", app_js)
        self.assertIn("http://127.0.0.1:8000", api_js)
        self.assertIn('meta[name="seatdesk-api-base"]', api_js)
        self.assertIn("page=", api_js)
        self.assertIn("/auth/register", api_js)
        self.assertIn("registerRequest", api_js)
        self.assertIn("encodeURIComponent", combined_js)
        self.assertIn("seatdesk_token", app_js)
        self.assertIn("function enableTabKeyboardNavigation", app_js)
        self.assertIn("function setPrimaryNavigationCurrent", app_js)
        self.assertIn('setAttribute("aria-current", "location")', app_js)
        self.assertIn("loadRoleDesk(false, 1, true, null, res.data)", app_js)
        self.assertIn("verifiedUser = null", app_js)
        self.assertIn('"ArrowRight"', app_js)
        self.assertIn('"ArrowLeft"', app_js)
        self.assertIn('"Home"', app_js)
        self.assertIn('"End"', app_js)
        self.assertIn('tabindex="0"', index_html)
        self.assertIn('tabindex="-1"', index_html)
        self.assertEqual(len(re.findall(r'\btripListEl\.addEventListener\(\s*"click"', app_js)), 1)
        for dom_api in ("document.createElement", "appendChild", "textContent", "data-trip-id", "data-trip-page", "book-btn"):
            self.assertIn(dom_api, app_js)
        reg_handler = app_js.split("registerForm.addEventListener", 1)[1].split("logoutBtn.addEventListener", 1)[0]
        self.assertLess(reg_handler.index("clearStoredSession(submitBtn);"), reg_handler.index("localStorage.setItem(TOKEN_KEY"))
        self.assertLess(reg_handler.index("result.status === 201"), reg_handler.index("localStorage.setItem(TOKEN_KEY"))
        fetch_trips_fn = api_js.split("function fetchTrips", 1)[1].split("}", 1)[0]
        self.assertRegex(
            fetch_trips_fn,
            r"fetch\(\s*buildTripsUrl\([^)]*\)\s*\)\s*\.then\(\s*res\s*=>\s*res\.json\(\)\s*\)",
        )
        load_trips_fn = app_js.split("function loadTrips", 1)[1].split("searchForm.addEventListener", 1)[0]
        fare_guard_idx = load_trips_fn.index('setMessage("Max fare must be a positive whole number");')
        fare_return_idx = load_trips_fn.index("return;", fare_guard_idx)
        trip_fetch_idx = load_trips_fn.index("fetchTrips(origin, destination, maxFare, pageToLoad)")
        self.assertLess(fare_return_idx, trip_fetch_idx)
        self.assertIn("++tripSearchSeq", load_trips_fn)
        self.assertEqual(load_trips_fn.count("requestSeq !== tripSearchSeq"), 2)
        self.assertNotIn("fetch(", app_js)
        pager_handler = app_js.split("tripPaginationEl.addEventListener", 1)[1].split("function setAuthMode", 1)[0]
        self.assertIn('tripListEl.hasAttribute("aria-busy")', pager_handler)

    def test_readme_browser_walkthrough_element_ids_exist(self):
        readme = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        walkthrough = readme.split("### Part D - Browser client verification", 1)
        if len(walkthrough) == 1:
            walkthrough = readme.split("### Part D — Browser client verification", 1)
        self.assertEqual(len(walkthrough), 2)

        index_html = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
        html_ids = set(re.findall(r'\bid="([^"]+)"', index_html))
        documented_ids = set(re.findall(r"`#([A-Za-z][A-Za-z0-9_-]*)`", walkthrough[1]))

        missing_ids = documented_ids - html_ids
        self.assertFalse(missing_ids, f"README browser walkthrough references missing element IDs: {sorted(missing_ids)}")

    def test_frontend_runtime_reliability(self):
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is required for frontend runtime tests")

        runtime_script = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const webDir = path.join(process.cwd(), "web", "js");
const apiCode = fs.readFileSync(path.join(webDir, "api.js"), "utf8");
const appCode = fs.readFileSync(path.join(webDir, "app.js"), "utf8");

function Element() {}
const elementsById = {};
let focusedElement = null;

function makeEl(tagName, id = "") {
  const el = Object.create(Element.prototype);
  const attrs = {};
  const classes = new Set();
  const listeners = {};
  el.tagName = String(tagName || "DIV").toUpperCase();
  el.id = id;
  el.type = "";
  el.value = "";
  el.textContent = "";
  el.disabled = false;
  el.hidden = false;
  el.required = false;
  el.min = "";
  el.max = 1;
  el.placeholder = "";
  el.parentNode = null;
  el.children = [];
  el.offsetWidth = 0;
  el.focus = () => { focusedElement = el; };
  el.click = () => {
    if (el.parentNode) {
      el.parentNode.dispatch("click", { target: el });
    }
  };
  let cls = "";
  Object.defineProperty(el, "className", {
    get() { return cls; },
    set(val) {
      cls = String(val || "");
      classes.clear();
      for (const part of cls.split(/\s+/).filter(Boolean)) {
        classes.add(part);
      }
    },
  });
  el.classList = {
    add: c => classes.add(c),
    remove: c => classes.delete(c),
    toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
    contains: c => classes.has(c),
  };
  el.setAttribute = (k, v) => { attrs[k] = String(v); };
  el.getAttribute = k => (k in attrs ? attrs[k] : null);
  el.hasAttribute = k => k in attrs;
  el.removeAttribute = k => { delete attrs[k]; };
  el.addEventListener = (ev, fn) => {
    (listeners[ev] = listeners[ev] || []).push(fn);
  };
  el.dispatch = (ev, eventObj = {}) => {
    eventObj.preventDefault = eventObj.preventDefault || (() => {});
    for (const fn of listeners[ev] || []) {
      fn(eventObj);
    }
  };
  el.appendChild = child => {
    child.parentNode = el;
    el.children.push(child);
    if (child.id) {
      elementsById[child.id] = child;
    }
    return child;
  };
  el.replaceChildren = (...nodes) => {
    el.children = [];
    for (const node of nodes) {
      el.appendChild(node);
    }
  };
  el.reset = () => {
    for (const child of el.children) {
      if ("value" in child) {
        child.value = "";
      }
    }
  };
  el.querySelector = sel => {
    if (sel === 'button[type="submit"]') {
      return el._submitBtn || null;
    }
    return null;
  };
  el.querySelectorAll = sel => el.children.filter(child =>
    ((sel === ".auth-tab" || sel === ".auth-tab[data-auth-mode]") &&
      child.classList.contains("auth-tab") &&
      (sel !== ".auth-tab[data-auth-mode]" || child.hasAttribute("data-auth-mode"))) ||
    (sel === ".studio-tab" && child.classList.contains("studio-tab"))
  );
  el.closest = sel => {
    let cur = el;
    while (cur) {
      if (sel === "button" && cur.tagName === "BUTTON") {
        return cur;
      }
      if (sel === "button[data-trip-page]" && cur.tagName === "BUTTON" && cur.hasAttribute("data-trip-page")) {
        return cur;
      }
      if (sel === ".auth-tab[data-auth-mode]" && cur.classList.contains("auth-tab") && cur.hasAttribute("data-auth-mode")) {
        return cur;
      }
      if (sel === ".studio-tab" && cur.classList.contains("studio-tab")) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  };
  return el;
}

const neededIds = [
  "login-card", "auth-error", "login-form", "email", "password", "auth-heading", "auth-subtitle", "demo-help",
  "register-form", "register-name", "register-email", "register-password",
  "logout-btn", "session-status", "role-nav-link", "search-panel", "search-form", "origin", "destination",
  "max-fare", "message", "trip-list", "trip-pagination", "studio-message",
  "ai-form", "ai-query", "ai-chips", "ai-parsed", "ai-results",
  "advisory-form", "advisory-query", "advisory-chips", "advisory-results",
  "timetable-form", "route-select", "op-a", "op-b", "timetable-results",
  "load-desk-btn", "desk-content", "pane-ai", "pane-timetable", "pane-role",
];
for (const id of neededIds) {
  elementsById[id] = makeEl(id.endsWith("-form") ? "form" : "div", id);
}
elementsById["auth-error"].className = "auth-error is-hidden";
elementsById["role-nav-link"].setAttribute("hidden", "");
elementsById["load-desk-btn"].textContent = "Load My Desk";
elementsById["search-form"]._submitBtn = makeEl("button");
elementsById["login-form"]._submitBtn = makeEl("button");
elementsById["register-form"]._submitBtn = makeEl("button");
elementsById["ai-form"]._submitBtn = makeEl("button");
elementsById["advisory-form"]._submitBtn = makeEl("button");
elementsById["timetable-form"]._submitBtn = makeEl("button");
for (const [containerId, promptAttr, prompts] of [
  ["ai-chips", "data-ai-prompt", ["Pune to Goa under 800", "Hyderabad to Pune"]],
  ["advisory-chips", "data-adv-prompt", ["refund for cancelling a ticket"]],
]) {
  for (const prompt of prompts) {
    const chip = makeEl("button");
    chip.className = "prompt-chip";
    chip.setAttribute(promptAttr, prompt);
    elementsById[containerId].appendChild(chip);
  }
}
const authTabsEl = makeEl("div");
const studioTabsEl = makeEl("div");
const deskHeroEl = makeEl("section");
const primaryNavEl = makeEl("nav");
const tripsNavLink = makeEl("a");
tripsNavLink.setAttribute("href", "#search-panel");
primaryNavEl.appendChild(tripsNavLink);
const aiNavLink = makeEl("a");
aiNavLink.setAttribute("href", "#pane-ai");
aiNavLink.setAttribute("data-studio-tab", "ai");
primaryNavEl.appendChild(aiNavLink);
const timetableNavLink = makeEl("a");
timetableNavLink.setAttribute("href", "#pane-timetable");
timetableNavLink.setAttribute("data-studio-tab", "timetable");
primaryNavEl.appendChild(timetableNavLink);
const roleNavLink = elementsById["role-nav-link"];
roleNavLink.setAttribute("href", "#pane-role");
primaryNavEl.appendChild(roleNavLink);
const authLoginTab = makeEl("button", "auth-tab-login");
authLoginTab.className = "auth-tab is-active";
authLoginTab.setAttribute("data-auth-mode", "login");
authLoginTab.setAttribute("aria-selected", "true");
authLoginTab.setAttribute("tabindex", "0");
authTabsEl.appendChild(authLoginTab);
const authRegisterTab = makeEl("button", "auth-tab-register");
authRegisterTab.className = "auth-tab";
authRegisterTab.setAttribute("data-auth-mode", "register");
authRegisterTab.setAttribute("aria-selected", "false");
authRegisterTab.setAttribute("tabindex", "-1");
authTabsEl.appendChild(authRegisterTab);
const studioAiTab = makeEl("button", "studio-tab-ai");
studioAiTab.className = "studio-tab is-active";
studioAiTab.setAttribute("data-tab", "ai");
studioAiTab.setAttribute("aria-selected", "true");
studioAiTab.setAttribute("tabindex", "0");
studioTabsEl.appendChild(studioAiTab);
const studioTimetableTab = makeEl("button", "studio-tab-timetable");
studioTimetableTab.className = "studio-tab";
studioTimetableTab.setAttribute("data-tab", "timetable");
studioTimetableTab.setAttribute("aria-selected", "false");
studioTimetableTab.setAttribute("tabindex", "-1");
studioTabsEl.appendChild(studioTimetableTab);
const studioRoleTab = makeEl("button", "studio-tab-role");
studioRoleTab.className = "studio-tab";
studioRoleTab.setAttribute("data-tab", "role");
studioRoleTab.setAttribute("aria-selected", "false");
studioRoleTab.setAttribute("tabindex", "-1");
studioTabsEl.appendChild(studioRoleTab);

const pending = [];
const requestLog = [];
let autoVerifyUser = null;
let autoDeskResponses = [];
let deferAutoDeskResponses = false;
function deferFetch(url, options) {
  let resolvePromise;
  let rejectPromise;
  const promise = new Promise((res, rej) => {
    resolvePromise = res;
    rejectPromise = rej;
  });
  const entry = {
    url,
    options,
    promise,
    resolve(status, data) {
      if ((url.endsWith("/auth/login") && status === 200) || (url.endsWith("/auth/register") && status === 201)) {
        const requestBody = JSON.parse(options.body);
        const email = requestBody.email;
        const role = email === "ops.manager@seatdesk.test"
          ? "operator"
          : email === "conductor.one@seatdesk.test" ? "conductor" : "passenger";
        autoVerifyUser = {
          id: 8,
          email,
          full_name: requestBody.full_name || (role === "operator" ? "Ops Manager" : role === "conductor" ? "Conductor One" : "Test Passenger"),
          role,
          offline: email === "offline-check@mail.test",
        };
      }
      resolvePromise({
        status,
        json: () => Promise.resolve(data),
        text: () => Promise.resolve(JSON.stringify(data)),
      });
    },
    reject(err) {
      rejectPromise(err);
    },
  };
  const requestPath = url.split("?")[0];
  const autoResponseIndex = autoDeskResponses.findIndex(endpoint => requestPath.endsWith(endpoint));
  if (autoResponseIndex >= 0) {
    const [endpoint] = autoDeskResponses.splice(autoResponseIndex, 1);
    const data = endpoint === "/operator/summary"
      ? {
          revenue_inr: 990,
          bookings_by_status: { confirmed: 2, held: 1 },
          busiest_route: "Pune to Goa",
          busiest_route_seats: 3,
        }
      : {
          items: [{ id: endpoint === "/bookings" ? 610 : 0, trip_id: 42, seats: 1, amount_inr: 620, status: "held" }],
          total: 1,
          page: 1,
          limit: 20,
        };
    if (deferAutoDeskResponses) {
      pending.push(entry);
    } else {
      Promise.resolve().then(() => entry.resolve(200, data));
    }
    return entry;
  }
  if (url.endsWith("/auth/me") && autoVerifyUser) {
    const user = autoVerifyUser;
    autoVerifyUser = null;
    Promise.resolve().then(() => {
      if (user.offline) {
        entry.reject(new Error("offline"));
        return;
      }
      autoDeskResponses = user.role === "operator"
        ? ["/operator/summary", "/bookings"]
        : user.role === "passenger" ? ["/bookings"] : [];
      entry.resolve(200, user);
    });
    return entry;
  }
  pending.push(entry);
  return entry;
}

function textTree(node) {
  return [node.textContent || "", ...node.children.map(textTree)].filter(Boolean).join(" | ");
}

function loggedPathsSince(index) {
  return requestLog.slice(index).map(url => url.slice(url.indexOf("8000") + 4));
}

async function flush() {
  for (let i = 0; i < 30; i++) {
    await Promise.resolve();
  }
}

const store = { seatdesk_token: "stale-startup-tok" };
let domReadyFn = null;
const ctx = {
  Element,
  localStorage: {
    getItem: k => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: k => { delete store[k]; },
  },
  document: {
    getElementById: id => elementsById[id] || null,
    querySelector: sel => (
      sel === ".auth-tabs" ? authTabsEl
        : sel === ".studio-tabs" ? studioTabsEl
          : sel === ".primary-nav" ? primaryNavEl
            : sel === ".desk-hero" ? deskHeroEl
            : null
    ),
    createElement: tag => makeEl(tag),
    addEventListener: (ev, fn) => {
      if (ev === "DOMContentLoaded") {
        domReadyFn = fn;
      }
    },
  },
  fetch: (url, options) => {
    requestLog.push(url);
    return deferFetch(url, options).promise;
  },
  Number, String, Array, Object, Math, JSON, Promise, Boolean, encodeURIComponent,
};
vm.createContext(ctx);
vm.runInContext(apiCode + "\n" + appCode, ctx);

(async () => {
  assert.strictEqual(tripsNavLink.getAttribute("aria-current"), "location");
  assert.strictEqual(aiNavLink.hasAttribute("aria-current"), false);
  let prevented = false;
  authTabsEl.dispatch("keydown", {
    target: authLoginTab,
    key: "ArrowRight",
    preventDefault() { prevented = true; },
  });
  assert.strictEqual(prevented, true);
  assert.strictEqual(focusedElement, authRegisterTab);
  assert.strictEqual(authRegisterTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(authRegisterTab.getAttribute("tabindex"), "0");
  assert.strictEqual(authLoginTab.getAttribute("tabindex"), "-1");
  authTabsEl.dispatch("keydown", {
    target: authRegisterTab,
    key: "ArrowLeft",
    preventDefault() {},
  });
  assert.strictEqual(focusedElement, authLoginTab);
  assert.strictEqual(authLoginTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(authLoginTab.getAttribute("tabindex"), "0");

  studioTabsEl.dispatch("keydown", {
    target: studioAiTab,
    key: "End",
    preventDefault() {},
  });
  assert.strictEqual(focusedElement, studioRoleTab);
  assert.strictEqual(studioRoleTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(studioRoleTab.getAttribute("tabindex"), "0");
  assert.strictEqual(elementsById["pane-role"].classList.contains("is-hidden"), false);
  assert.strictEqual(tripsNavLink.getAttribute("aria-current"), "location");
  studioTabsEl.dispatch("keydown", {
    target: studioRoleTab,
    key: "Home",
    preventDefault() {},
  });
  assert.strictEqual(focusedElement, studioAiTab);
  assert.strictEqual(studioAiTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(studioAiTab.getAttribute("tabindex"), "0");
  assert.strictEqual(elementsById["pane-ai"].classList.contains("is-hidden"), false);
  assert.strictEqual(aiNavLink.getAttribute("aria-current"), "location");
  primaryNavEl.dispatch("click", {
    target: tripsNavLink,
    preventDefault() {},
  });
  assert.strictEqual(tripsNavLink.getAttribute("aria-current"), "location");
  let navPrevented = false;
  primaryNavEl.dispatch("click", {
    target: timetableNavLink,
    preventDefault() { navPrevented = true; },
  });
  assert.strictEqual(navPrevented, true);
  assert.strictEqual(studioTimetableTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(elementsById["pane-timetable"].classList.contains("is-hidden"), false);
  assert.strictEqual(timetableNavLink.getAttribute("aria-current"), "location");

  domReadyFn();
  const startupMe = pending.shift();
  const initialTrips = pending.shift();
  assert(startupMe.url.endsWith("/auth/me"));
  assert(initialTrips.url.endsWith("/trips"));
  assert.strictEqual(elementsById["logout-btn"].textContent, "Sign Out");
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("hidden"), true);

  initialTrips.resolve(200, {
    items: [{ id: 1, origin: "Bengaluru", destination: "Chennai", operator: "Highway Kings", bus_type: "AC Sleeper", departure_at: "2026-12-01 18:00:00", fare_inr: 920, seats_left: 26 }],
    total: 40,
    page: 1,
    limit: 10,
  });
  await flush();
  assert.strictEqual(elementsById["message"].textContent, "40 trips found");
  assert.strictEqual(elementsById["trip-pagination"].children[1].textContent, "Page 1 of 4");

  // 1. Pagination busy guard + offline failure + 500 JSON failure + retry recovery
  const getNextBtn = () => elementsById["trip-pagination"].children[2];
  elementsById["trip-pagination"].dispatch("click", { target: getNextBtn() });
  assert.strictEqual(pending.length, 1);
  assert.strictEqual(elementsById["trip-list"].hasAttribute("aria-busy"), true);
  assert.strictEqual(getNextBtn().disabled, true);
  assert.strictEqual(getNextBtn().getAttribute("aria-busy"), "true");
  // Busy guard ignores repeat click while in flight
  elementsById["trip-pagination"].dispatch("click", { target: getNextBtn() });
  assert.strictEqual(pending.length, 1);

  const page2Offline = pending.shift();
  assert(page2Offline.url.includes("page=2"));
  page2Offline.reject(new Error("offline"));
  await flush();
  assert.strictEqual(elementsById["trip-list"].hasAttribute("aria-busy"), false);
  assert.strictEqual(getNextBtn().disabled, false);
  assert.strictEqual(getNextBtn().hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["message"].textContent, "Could not reach SeatDesk");
  assert.strictEqual(elementsById["trip-pagination"].children[1].textContent, "Page 1 of 4");
  assert(textTree(elementsById["trip-list"]).includes("Bengaluru to Chennai"));

  // Retrying Next after network failure still fires page=2
  elementsById["trip-pagination"].dispatch("click", { target: getNextBtn() });
  const page2ServerErr = pending.shift();
  assert(page2ServerErr.url.includes("page=2"));
  page2ServerErr.resolve(500, { detail: "Database busy" });
  await flush();
  assert.strictEqual(elementsById["message"].textContent, "Database busy");
  assert.strictEqual(elementsById["trip-pagination"].children[1].textContent, "Page 1 of 4");

  // Second retry succeeds and updates to Page 2
  elementsById["trip-pagination"].dispatch("click", { target: getNextBtn() });
  const page2Ok = pending.shift();
  assert(page2Ok.url.includes("page=2"));
  page2Ok.resolve(200, {
    items: [{ id: 12, origin: "Bengaluru", destination: "Hyderabad", operator: "Coastline Express", bus_type: "AC Seater", departure_at: "2026-12-01 20:00:00", fare_inr: 1100, seats_left: 30 }],
    total: 40,
    page: 2,
    limit: 10,
  });
  await flush();
  assert.strictEqual(elementsById["trip-pagination"].children[1].textContent, "Page 2 of 4");
  assert.strictEqual(elementsById["message"].textContent, "40 trips found");
  assert(textTree(elementsById["trip-list"]).includes("Bengaluru to Hyderabad"));

  // Stale trip search response ignored
  elementsById["origin"].value = "Pune";
  elementsById["search-form"].dispatch("submit");
  const slowSearch = pending.shift();
  assert.strictEqual(elementsById["search-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["search-form"]._submitBtn.getAttribute("aria-busy"), "true");
  elementsById["search-form"].dispatch("submit");
  assert.strictEqual(pending.length, 0);
  elementsById["origin"].value = "Goa";
  elementsById["search-form"].dispatch("submit");
  const fastSearch = pending.shift();
  fastSearch.resolve(200, {
    items: [{ id: 32, origin: "Goa", destination: "Mumbai", operator: "Highway Kings", bus_type: "AC Sleeper", departure_at: "2026-12-02 10:00:00", fare_inr: 1200, seats_left: 20 }],
    total: 1,
    page: 1,
    limit: 10,
  });
  await flush();
  slowSearch.resolve(200, {
    items: [{ id: 42, origin: "Pune", destination: "Goa", operator: "Coastline Express", bus_type: "Non-AC Seater", departure_at: "2026-12-02 10:00:00", fare_inr: 620, seats_left: 40 }],
    total: 4,
    page: 1,
    limit: 10,
  });
  await flush();
  assert.strictEqual(elementsById["message"].textContent, "1 trips found");
  assert.strictEqual(elementsById["search-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["search-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert(textTree(elementsById["trip-list"]).includes("Goa to Mumbai"));
  assert(!textTree(elementsById["trip-list"]).includes("Pune to Goa"));

  // 2. Login preserves session on 401/network failure; stale startup /auth/me ignored
  elementsById["email"].value = "offline-check@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "offline-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "offline-token");
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("hidden"), true);
  assert(elementsById["auth-error"].textContent.includes("Could not verify your session"));
  assert.strictEqual(findButton(elementsById["trip-list"], b => b.classList.contains("book-btn")), null);
  assert.strictEqual(elementsById["login-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["login-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["login-form"]._submitBtn.hasAttribute("aria-busy"), false);

  elementsById["email"].value = "diya@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  const passengerLoginStart = requestLog.length;
  elementsById["login-form"].dispatch("submit");
  const loginOk = pending.shift();
  loginOk.resolve(200, { access_token: "diya-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "diya-token");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: diya@mail.test (passenger)");
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), true);
  assert.strictEqual(deskHeroEl.classList.contains("is-authenticated"), true);
  assert.strictEqual(elementsById["role-nav-link"].textContent, "My Bookings");
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("hidden"), false);
  assert.strictEqual(elementsById["role-nav-link"].getAttribute("aria-current"), "location");
  assert.strictEqual(elementsById["load-desk-btn"].textContent, "Refresh My Desk");
  assert(textTree(elementsById["desk-content"]).includes("#610"));
  assert.deepStrictEqual(loggedPathsSince(passengerLoginStart), [
    "/auth/login",
    "/auth/me",
    "/bookings?page=1&limit=20",
  ]);
  const passengerBookButton = findButton(elementsById["trip-list"], b => b.classList.contains("book-btn"));
  assert(passengerBookButton);
  elementsById["role-nav-link"].dispatch("click");
  assert.strictEqual(studioRoleTab.getAttribute("aria-selected"), "true");
  assert.strictEqual(elementsById["pane-role"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["logout-btn"].textContent, "Sign Out");

  // A stale successful startup verification must not load a previous user's desk
  startupMe.resolve(200, { id: 1, email: "old.operator@seatdesk.test", full_name: "Old Operator", role: "operator" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "diya-token");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: diya@mail.test (passenger)");
  assert(textTree(elementsById["desk-content"]).includes("#610"));
  assert(!textTree(elementsById["desk-content"]).includes("Old Operator"));
  assert.strictEqual(pending.length, 0);

  // Load Role Desk (passenger page 1) before failed login test
  elementsById["load-desk-btn"].dispatch("click");
  assert.strictEqual(elementsById["load-desk-btn"].disabled, true);
  assert.strictEqual(elementsById["load-desk-btn"].getAttribute("aria-busy"), "true");
  elementsById["load-desk-btn"].dispatch("click");
  assert.strictEqual(pending.length, 1);
  pending.shift().resolve(200, { id: 6, email: "diya@mail.test", full_name: "Diya Rao", role: "passenger" });
  await flush();
  pending.shift().resolve(200, {
    items: [{ id: 10, trip_id: 42, seats: 1, amount_inr: 620, status: "held" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();
  assert.strictEqual(elementsById["load-desk-btn"].disabled, false);
  assert.strictEqual(elementsById["load-desk-btn"].hasAttribute("aria-busy"), false);
  assert(textTree(elementsById["desk-content"]).includes("#10"));

  // Failed login (401 + offline) retains active token, indicator, and Role Desk
  elementsById["email"].value = "ops.manager@seatdesk.test";
  elementsById["password"].value = "wrongpass";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(401, { detail: "Wrong email or password" });
  await flush();
  assert.strictEqual(elementsById["login-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["login-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(store.seatdesk_token, "diya-token");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: diya@mail.test (passenger)");
  assert.strictEqual(elementsById["auth-error"].textContent, "Try again. Username or password is incorrect.");
  assert.strictEqual(elementsById["message"].textContent, "Logged in as diya@mail.test");
  assert(textTree(elementsById["desk-content"]).includes("#10"));

  elementsById["email"].value = "unknown@mail.test";
  elementsById["password"].value = "wrongpass";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(401, { detail: "Wrong email or password" });
  await flush();
  assert.strictEqual(elementsById["auth-error"].textContent, "Try again. Username or password is incorrect.");
  assert.strictEqual(store.seatdesk_token, "diya-token");

  elementsById["login-form"].dispatch("submit");
  pending.shift().reject(new Error("offline"));
  await flush();
  assert.strictEqual(store.seatdesk_token, "diya-token");
  assert(elementsById["auth-error"].textContent.includes("Could not reach SeatDesk"));
  assert.strictEqual(elementsById["message"].textContent, "Logged in as diya@mail.test");
  assert(textTree(elementsById["desk-content"]).includes("#10"));

  // 3. Stale AI search, advisory search, timetable, and Role Desk pagination failure/races
  elementsById["ai-query"].value = "Pune to Goa under 800";
  elementsById["ai-form"].dispatch("submit");
  const slowAi = pending.shift();
  assert.strictEqual(elementsById["ai-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["ai-form"]._submitBtn.getAttribute("aria-busy"), "true");
  elementsById["ai-form"].dispatch("submit");
  assert.strictEqual(pending.length, 0);
  elementsById["ai-query"].value = "Hyderabad to Pune";
  elementsById["ai-form"].dispatch("submit");
  const fastAi = pending.shift();
  fastAi.resolve(200, {
    parsed: { origin: "Hyderabad", destination: "Pune", max_fare_inr: null, bus_type: null },
    total: 1,
    trips: [{ id: 47, origin: "Hyderabad", destination: "Pune", operator: "Highway Kings", bus_type: "Non-AC Seater", departure_at: "2026-12-02 06:15:00", fare_inr: 730, seats_left: 44 }],
  });
  await flush();
  assert.strictEqual(elementsById["ai-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["ai-form"]._submitBtn.hasAttribute("aria-busy"), false);
  slowAi.resolve(200, {
    parsed: { origin: "Pune", destination: "Goa", max_fare_inr: 800, bus_type: null },
    total: 1,
    trips: [{ id: 42, origin: "Pune", destination: "Goa", operator: "Coastline Express", bus_type: "Non-AC Seater", departure_at: "2026-12-01 18:00:00", fare_inr: 620, seats_left: 40 }],
  });
  await flush();
  assert(textTree(elementsById["ai-results"]).includes("Hyderabad to Pune"));
  assert(!textTree(elementsById["ai-results"]).includes("Pune to Goa"));
  const aiBookBtn = elementsById["ai-results"].children[0].children[3];
  assert.strictEqual(aiBookBtn.getAttribute("data-trip-id"), "47");

  elementsById["advisory-query"].value = "refund policy";
  elementsById["advisory-form"].dispatch("submit");
  const slowAdv = pending.shift();
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.getAttribute("aria-busy"), "true");
  assert.strictEqual(elementsById["advisory-results"].getAttribute("aria-busy"), "true");
  elementsById["advisory-form"].dispatch("submit");
  assert.strictEqual(pending.length, 0);
  elementsById["advisory-query"].value = "child ticket";
  elementsById["advisory-form"].dispatch("submit");
  pending.shift().resolve(200, [{ id: 7, title: "Child fares", score: 0.42 }]);
  await flush();
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["advisory-results"].getAttribute("aria-busy"), "false");
  slowAdv.resolve(200, [{ id: 1, title: "Cancellation and refund policy", score: 0.40 }]);
  await flush();
  assert(textTree(elementsById["advisory-results"]).includes("Top match"));
  assert(textTree(elementsById["advisory-results"]).includes("Child fares"));
  assert(!textTree(elementsById["advisory-results"]).includes("Cancellation and refund policy"));
  elementsById["advisory-form"].dispatch("submit");
  pending.shift().resolve(502, { detail: "Policy service unavailable" });
  await flush();
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["advisory-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["studio-message"].textContent, "Policy service unavailable");

  elementsById["route-select"].value = "1";
  elementsById["timetable-form"].dispatch("submit");
  const slowTt = pending.shift();
  assert.strictEqual(elementsById["timetable-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["timetable-form"]._submitBtn.getAttribute("aria-busy"), "true");
  elementsById["timetable-form"].dispatch("submit");
  assert.strictEqual(pending.length, 0);
  elementsById["route-select"].value = "2";
  elementsById["timetable-form"].dispatch("submit");
  pending.shift().resolve(200, [{ trip_id: 42, operator: "Coastline Express", departure_at: "2026-12-01 18:00:00" }]);
  await flush();
  assert.strictEqual(elementsById["timetable-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["timetable-form"]._submitBtn.hasAttribute("aria-busy"), false);
  slowTt.resolve(200, [{ trip_id: 2, operator: "Highway Kings", departure_at: "2026-12-01 18:00:00" }]);
  await flush();
  assert(textTree(elementsById["timetable-results"]).includes("Trip #42"));
  assert(!textTree(elementsById["timetable-results"]).includes("Trip #2"));

  // Role Desk keeps page 1 on page 2 failure and lets user retry cleanly
  const findDeskNextBtn = () => elementsById["desk-content"].children.at(-1).children[1];
  const firstDeskNextBtn = findDeskNextBtn();
  elementsById["desk-content"].dispatch("click", { target: firstDeskNextBtn });
  assert.strictEqual(firstDeskNextBtn.disabled, true);
  assert.strictEqual(firstDeskNextBtn.getAttribute("aria-busy"), "true");
  pending.shift().resolve(200, { id: 6, email: "diya@mail.test", full_name: "Diya Rao", role: "passenger" });
  await flush();
  pending.shift().reject(new Error("offline"));
  await flush();
  assert.strictEqual(firstDeskNextBtn.disabled, false);
  assert.strictEqual(firstDeskNextBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["studio-message"].textContent, "Could not reach SeatDesk");
  assert(textTree(elementsById["desk-content"]).includes("#10"));

  // Retrying Role Desk Next Page works and ignores stale concurrent response
  elementsById["desk-content"].dispatch("click", { target: findDeskNextBtn() });
  pending.shift().resolve(200, { id: 6, email: "diya@mail.test", full_name: "Diya Rao", role: "passenger" });
  await flush();
  const slowDeskPage2 = pending.shift();
  elementsById["load-desk-btn"].dispatch("click");
  pending.shift().resolve(200, { id: 6, email: "diya@mail.test", full_name: "Diya Rao", role: "passenger" });
  await flush();
  pending.shift().resolve(200, {
    items: [{ id: 101, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();
  slowDeskPage2.resolve(200, {
    items: [{ id: 202, trip_id: 43, seats: 1, amount_inr: 650, status: "held" }],
    total: 25,
    page: 2,
    limit: 20,
  });
  await flush();
  assert(textTree(elementsById["desk-content"]).includes("#101"));
  assert(!textTree(elementsById["desk-content"]).includes("#202"));

  // A verified conductor login auto-loads the conductor form without booking requests
  elementsById["email"].value = "conductor.one@seatdesk.test";
  elementsById["password"].value = "SeatDesk@2026";
  const conductorLoginStart = requestLog.length;
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "conductor-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(elementsById["conductor-booking-id"].getAttribute("aria-label"), "Booking ID");
  assert.strictEqual(elementsById["role-nav-link"].textContent, "Boarding Desk");
  assert.strictEqual(elementsById["role-nav-link"].getAttribute("aria-current"), "location");
  assert.strictEqual(elementsById["load-desk-btn"].textContent, "Refresh My Desk");
  assert.deepStrictEqual(loggedPathsSince(conductorLoginStart), ["/auth/login", "/auth/me"]);
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), true);
  assert.strictEqual(findButton(elementsById["trip-list"], b => b.classList.contains("book-btn")), null);
  assert.strictEqual(findButton(elementsById["ai-results"], b => b.classList.contains("ai-book-btn")), null);

  elementsById["email"].value = "ops.manager@seatdesk.test";
  elementsById["password"].value = "SeatDesk@2026";
  const operatorLoginStart = requestLog.length;
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "ops-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "ops-token");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: ops.manager@seatdesk.test (operator)");
  assert.strictEqual(elementsById["role-nav-link"].textContent, "Operations");
  assert.strictEqual(elementsById["role-nav-link"].getAttribute("aria-current"), "location");
  assert.strictEqual(elementsById["load-desk-btn"].textContent, "Refresh My Desk");
  assert.deepStrictEqual(loggedPathsSince(operatorLoginStart), [
    "/auth/login",
    "/auth/me",
    "/operator/summary",
    "/bookings?page=1&limit=20",
  ]);
  assert.strictEqual(findButton(elementsById["trip-list"], b => b.classList.contains("book-btn")), null);
  assert(textTree(elementsById["desk-content"]).includes("INR 990"));
  assert(textTree(elementsById["desk-content"]).includes("#610"));

  // Operator Role Desk retains current desk on HTTP 500 from summary or bookings
  const opsUser = { id: 1, email: "ops.manager@seatdesk.test", full_name: "Ops Manager", role: "operator" };
  const opsSummary = { revenue_inr: 182705, bookings_by_status: { confirmed: 62, held: 14 }, busiest_route: "Goa to Mumbai", busiest_route_seats: 38 };
  elementsById["load-desk-btn"].dispatch("click");
  pending.shift().resolve(200, opsUser);
  await flush();
  pending.shift().resolve(200, opsSummary);
  pending.shift().resolve(200, {
    items: [{ id: 501, trip_id: 22, seats: 2, amount_inr: 560, status: "held" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Operator summary loaded");
  assert(textTree(elementsById["desk-content"]).includes("INR 182705"));
  assert(textTree(elementsById["desk-content"]).includes("#501"));

  elementsById["desk-content"].dispatch("click", { target: findDeskNextBtn() });
  pending.shift().resolve(200, opsUser);
  await flush();
  pending.shift().resolve(500, { detail: "Summary unavailable" });
  pending.shift().resolve(200, {
    items: [{ id: 502, trip_id: 22, seats: 1, amount_inr: 280, status: "confirmed" }],
    total: 25,
    page: 2,
    limit: 20,
  });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Summary unavailable");
  assert(textTree(elementsById["desk-content"]).includes("INR 182705"));
  assert(textTree(elementsById["desk-content"]).includes("#501"));
  assert(!textTree(elementsById["desk-content"]).includes("#502"));

  elementsById["desk-content"].dispatch("click", { target: findDeskNextBtn() });
  pending.shift().resolve(200, opsUser);
  await flush();
  pending.shift().resolve(200, opsSummary);
  pending.shift().resolve(500, { detail: "Bookings unavailable" });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Bookings unavailable");
  assert(textTree(elementsById["desk-content"]).includes("INR 182705"));
  assert(textTree(elementsById["desk-content"]).includes("#501"));

  elementsById["desk-content"].dispatch("click", { target: findDeskNextBtn() });
  pending.shift().resolve(200, opsUser);
  await flush();
  pending.shift().resolve(200, opsSummary);
  pending.shift().resolve(200, {
    items: [{ id: 502, trip_id: 22, seats: 1, amount_inr: 280, status: "confirmed" }],
    total: 25,
    page: 2,
    limit: 20,
  });
  await flush();
  assert(textTree(elementsById["desk-content"]).includes("#502"));

  // Signing out while login or registration is pending ignores late auth completion
  elementsById["email"].value = "aarav@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  assert.strictEqual(elementsById["login-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["login-form"]._submitBtn.getAttribute("aria-busy"), "true");
  const pendingLogin = pending.shift();
  elementsById["logout-btn"].dispatch("click");
  assert.strictEqual(store.seatdesk_token, undefined);
  assert.strictEqual(elementsById["login-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["login-form"]._submitBtn.hasAttribute("aria-busy"), false);
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), false);
  assert.strictEqual(deskHeroEl.classList.contains("is-authenticated"), false);
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("hidden"), true);
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("aria-current"), false);
  assert.strictEqual(tripsNavLink.getAttribute("aria-current"), "location");
  assert.strictEqual(elementsById["session-status"].textContent, "Not signed in");
  assert.strictEqual(elementsById["message"].textContent, "Signed out");
  assert.strictEqual(elementsById["logout-btn"].textContent, "Please sign in");
  assert.strictEqual(elementsById["load-desk-btn"].textContent, "Load My Desk");
  pendingLogin.resolve(200, { access_token: "aarav-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, undefined);
  assert.strictEqual(elementsById["session-status"].textContent, "Not signed in");
  assert.strictEqual(elementsById["message"].textContent, "Signed out");
  assert.strictEqual(elementsById["login-form"]._submitBtn.disabled, false);

  elementsById["register-name"].value = "Mira Nair";
  elementsById["register-email"].value = "mira@mail.test";
  elementsById["register-password"].value = "SeatDesk@2026";
  elementsById["register-form"].dispatch("submit");
  assert.strictEqual(elementsById["register-form"]._submitBtn.disabled, true);
  assert.strictEqual(elementsById["register-form"]._submitBtn.getAttribute("aria-busy"), "true");
  const pendingRegister = pending.shift();
  elementsById["logout-btn"].dispatch("click");
  pendingRegister.resolve(201, { access_token: "mira-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, undefined);
  assert.strictEqual(elementsById["session-status"].textContent, "Not signed in");
  assert.strictEqual(elementsById["message"].textContent, "Please sign in to continue");
  assert.strictEqual(elementsById["register-form"]._submitBtn.disabled, false);
  assert.strictEqual(elementsById["register-form"]._submitBtn.hasAttribute("aria-busy"), false);
  authTabsEl.dispatch("click", { target: authRegisterTab });
  assert.strictEqual(elementsById["demo-help"].hidden, true);
  elementsById["logout-btn"].dispatch("click");
  assert.strictEqual(focusedElement, elementsById["email"]);
  assert.strictEqual(elementsById["login-form"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["register-form"].classList.contains("is-hidden"), true);
  assert.strictEqual(elementsById["demo-help"].hidden, false);
  assert.strictEqual(elementsById["message"].textContent, "Please sign in to continue");

  function findButton(node, pred) {
    if (node.tagName === "BUTTON" && pred(node)) {
      return node;
    }
    for (const child of node.children) {
      const hit = findButton(child, pred);
      if (hit) {
        return hit;
      }
    }
    return null;
  }

  // Protected actions while signed out reveal and focus the login form
  authTabsEl.dispatch("click", { target: authRegisterTab });
  assert.strictEqual(elementsById["demo-help"].hidden, true);
  focusedElement = null;
  const signedOutTripBookBtn = findButton(elementsById["trip-list"], b => b.classList.contains("book-btn"));
  elementsById["trip-list"].dispatch("click", { target: signedOutTripBookBtn });
  assert.strictEqual(focusedElement, elementsById["email"]);
  assert.strictEqual(elementsById["login-form"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["register-form"].classList.contains("is-hidden"), true);
  assert.strictEqual(pending.length, 0);

  focusedElement = null;
  elementsById["load-desk-btn"].dispatch("click");
  assert.strictEqual(focusedElement, elementsById["email"]);

  const staleProtectedAction = makeEl("button");
  elementsById["desk-content"].appendChild(staleProtectedAction);
  focusedElement = null;
  elementsById["desk-content"].dispatch("click", { target: staleProtectedAction });
  assert.strictEqual(focusedElement, elementsById["email"]);
  assert.strictEqual(pending.length, 0);
  elementsById["desk-content"].replaceChildren();

  // Delayed 401 on trip booking or AI booking after user switch does not log out new user
  elementsById["email"].value = "usera@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "token-a", token_type: "bearer" });
  await flush();

  const tripBookBtn = findButton(elementsById["trip-list"], b => b.classList.contains("book-btn"));
  elementsById["trip-list"].dispatch("click", { target: tripBookBtn });
  assert.strictEqual(tripBookBtn.disabled, true);
  assert.strictEqual(tripBookBtn.getAttribute("aria-busy"), "true");
  elementsById["trip-list"].dispatch("click", { target: tripBookBtn });
  assert.strictEqual(pending.length, 1);
  const delayedTripBook = pending.shift();

  elementsById["email"].value = "userb@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "token-b", token_type: "bearer" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "token-b");

  delayedTripBook.resolve(401, { detail: "Invalid or expired token" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "token-b");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: userb@mail.test (passenger)");
  assert.strictEqual(elementsById["message"].textContent, "Logged in as userb@mail.test");
  assert.strictEqual(tripBookBtn.disabled, false);
  assert.strictEqual(tripBookBtn.hasAttribute("aria-busy"), false);

  // Non-JSON / empty-body 502 on #trip-list booking shows fallback error in #message
  elementsById["trip-list"].dispatch("click", { target: tripBookBtn });
  pending.shift().resolve(502, {});
  await flush();
  assert.strictEqual(elementsById["message"].textContent, "Could not create booking");
  assert.strictEqual(tripBookBtn.disabled, false);
  assert.strictEqual(tripBookBtn.hasAttribute("aria-busy"), false);

  // Delayed 401 on AI booking after user switch + AI background refresh failure keeps confirmation & cards
  elementsById["ai-query"].value = "Pune to Goa under 800";
  elementsById["ai-form"].dispatch("submit");
  pending.shift().resolve(200, {
    parsed: { origin: "Pune", destination: "Goa", max_fare_inr: 800, bus_type: null },
    total: 1,
    trips: [{ id: 42, origin: "Pune", destination: "Goa", operator: "Coastline Express", bus_type: "Non-AC Seater", departure_at: "2026-12-01 18:00:00", fare_inr: 620, seats_left: 40 }],
  });
  await flush();

  const aiActionBtn = findButton(elementsById["ai-results"], b => b.classList.contains("ai-book-btn"));
  elementsById["ai-results"].dispatch("click", { target: aiActionBtn });
  assert.strictEqual(aiActionBtn.disabled, true);
  assert.strictEqual(aiActionBtn.getAttribute("aria-busy"), "true");
  const delayedAi401 = pending.shift();

  elementsById["email"].value = "userc@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "token-c", token_type: "bearer" });
  await flush();

  delayedAi401.resolve(401, { detail: "Invalid or expired token" });
  await flush();
  assert.strictEqual(store.seatdesk_token, "token-c");
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: userc@mail.test (passenger)");
  assert.strictEqual(aiActionBtn.disabled, false);
  assert.strictEqual(aiActionBtn.hasAttribute("aria-busy"), false);

  // AI booking background refresh 502 and offline keep "Seat held" message and AI cards
  elementsById["ai-results"].dispatch("click", { target: aiActionBtn });
  pending.shift().resolve(201, { id: 777, trip_id: 42, seats: 1, amount_inr: 620, status: "held" });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Seat held: booking #777, INR 620");
  const bgAiErr = pending.shift();
  const bgTripsOk1 = pending.shift();
  bgAiErr.resolve(502, { detail: "AI provider error" });
  bgTripsOk1.resolve(200, { items: [], total: 0, page: 1, limit: 10 });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Seat held: booking #777, INR 620");
  assert(textTree(elementsById["ai-results"]).includes("Pune to Goa"));

  elementsById["ai-results"].dispatch("click", { target: aiActionBtn });
  pending.shift().resolve(201, { id: 778, trip_id: 42, seats: 1, amount_inr: 620, status: "held" });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Seat held: booking #778, INR 620");
  const bgAiOffline = pending.shift();
  const bgTripsOk2 = pending.shift();
  bgAiOffline.reject(new Error("offline"));
  bgTripsOk2.resolve(200, { items: [], total: 0, page: 1, limit: 10 });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Seat held: booking #778, INR 620");
  assert(textTree(elementsById["ai-results"]).includes("Pune to Goa"));

  // Pending Role Desk action after sign-out is ignored; background desk refresh error preserves success message
  elementsById["load-desk-btn"].dispatch("click");
  const paxUser = { id: 7, email: "userc@mail.test", full_name: "User C", role: "passenger" };
  pending.shift().resolve(200, paxUser);
  await flush();
  pending.shift().resolve(200, {
    items: [{ id: 801, trip_id: 42, seats: 1, amount_inr: 620, status: "held" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();

  const payBtn1 = findButton(elementsById["desk-content"], b => b.getAttribute("data-action") === "pay");
  elementsById["desk-content"].dispatch("click", { target: payBtn1 });
  assert.strictEqual(payBtn1.disabled, true);
  const pendingPayAfterLogout = pending.shift();
  elementsById["logout-btn"].dispatch("click");
  assert.strictEqual(elementsById["studio-message"].textContent, "");
  assert.strictEqual(payBtn1.disabled, false);
  assert.strictEqual(payBtn1.hasAttribute("aria-busy"), false);
  pendingPayAfterLogout.resolve(200, { id: 801, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" });
  await flush();
  assert.strictEqual(store.seatdesk_token, undefined);
  assert.strictEqual(elementsById["studio-message"].textContent, "");
  assert.strictEqual(elementsById["desk-content"].children.length, 0);
  assert.strictEqual(payBtn1.disabled, false);

  // Re-login, pay booking with offline background refresh preserving payment confirmation, and Role Desk pager throttle + Load My Desk supersede
  elementsById["email"].value = "userc@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.shift().resolve(200, { access_token: "token-c2", token_type: "bearer" });
  await flush();
  elementsById["load-desk-btn"].dispatch("click");
  pending.shift().resolve(200, paxUser);
  await flush();
  pending.shift().resolve(200, {
    items: [{ id: 801, trip_id: 42, seats: 1, amount_inr: 620, status: "held" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();

  const payBtn2 = findButton(elementsById["desk-content"], b => b.getAttribute("data-action") === "pay");
  elementsById["desk-content"].dispatch("click", { target: payBtn2 });
  pending.shift().resolve(200, { id: 801, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" });
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Booking #801 confirmed (INR 620 charged)");
  pending.shift().resolve(200, paxUser);
  await flush();
  pending.shift().reject(new Error("offline"));
  await flush();
  assert.strictEqual(elementsById["studio-message"].textContent, "Booking #801 confirmed (INR 620 charged)");
  assert.strictEqual(elementsById["desk-content"].hasAttribute("aria-busy"), false);

  const deskNextBtn = findButton(elementsById["desk-content"], b => b.getAttribute("data-desk-page") === "2");
  elementsById["desk-content"].dispatch("click", { target: deskNextBtn });
  assert.strictEqual(elementsById["desk-content"].hasAttribute("aria-busy"), true);
  assert.strictEqual(pending.length, 1);
  // Rapid repeat click on Next Page is throttled while aria-busy is set
  elementsById["desk-content"].dispatch("click", { target: deskNextBtn });
  assert.strictEqual(pending.length, 1);
  // Load My Desk still supersedes an in-flight page load
  elementsById["load-desk-btn"].dispatch("click");
  assert.strictEqual(pending.length, 2);
  const staleMe = pending.shift();
  const freshMe = pending.shift();
  freshMe.resolve(200, paxUser);
  await flush();
  const freshPage1 = pending.shift();
  freshPage1.resolve(200, {
    items: [{ id: 901, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" }],
    total: 25,
    page: 1,
    limit: 20,
  });
  await flush();
  staleMe.resolve(200, paxUser);
  await flush();
  assert.strictEqual(elementsById["desk-content"].hasAttribute("aria-busy"), false);
  assert(textTree(elementsById["desk-content"]).includes("#901"));

  // Registering while a Role Desk load is in flight clears aria-busy for future desk paging
  elementsById["desk-content"].dispatch("click", { target: findButton(elementsById["desk-content"], b => b.getAttribute("data-desk-page") === "2") });
  assert.strictEqual(elementsById["desk-content"].hasAttribute("aria-busy"), true);
  elementsById["register-name"].value = "Kiran Sen";
  elementsById["register-email"].value = "kiran@mail.test";
  elementsById["register-password"].value = "SeatDesk@2026";
  const registrationStart = requestLog.length;
  elementsById["register-form"].dispatch("submit");
  pending.pop().resolve(201, { access_token: "token-kiran", token_type: "bearer" });
  await flush();
  pending.shift().resolve(200, paxUser);
  await flush();
  assert.strictEqual(store.seatdesk_token, "token-kiran");
  assert.strictEqual(elementsById["desk-content"].hasAttribute("aria-busy"), false);
  assert(textTree(elementsById["desk-content"]).includes("Kiran Sen (passenger)"));
  assert(textTree(elementsById["desk-content"]).includes("#610"));
  assert.deepStrictEqual(loggedPathsSince(registrationStart), [
    "/auth/register",
    "/auth/me",
    "/bookings?page=1&limit=20",
  ]);

  // An expired session from a protected action clears the token and focuses login
  elementsById["load-desk-btn"].dispatch("click");
  focusedElement = null;
  pending.shift().resolve(401, { detail: "Invalid or expired token" });
  await flush();
  assert.strictEqual(store.seatdesk_token, undefined);
  assert.strictEqual(elementsById["login-card"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["role-nav-link"].hasAttribute("hidden"), true);
  assert.strictEqual(elementsById["desk-content"].children.length, 0);
  assert.strictEqual(focusedElement, elementsById["email"]);
  assert.strictEqual(elementsById["login-form"].classList.contains("is-hidden"), false);
  assert.strictEqual(elementsById["auth-error"].textContent, "Your session expired. Please sign in again.");

  // A valid stored session verifies before requesting operator-only data and auto-loads the desk
  store.seatdesk_token = "stored-operator-token";
  ctx.syncSessionStatusOnLoad();
  const storedMe = pending.shift();
  assert(storedMe.url.endsWith("/auth/me"));
  assert.strictEqual(storedMe.options.headers.Authorization, "Bearer stored-operator-token");
  storedMe.resolve(200, {
    id: 1,
    email: "ops.manager@seatdesk.test",
    full_name: "Stored Ops",
    role: "operator",
  });
  await flush();
  assert.strictEqual(elementsById["role-nav-link"].getAttribute("aria-current"), "location");
  assert(pending[0].url.endsWith("/operator/summary"));
  assert(pending[1].url.endsWith("/bookings?page=1&limit=20"));
  assert.strictEqual(pending.length, 2);
  pending.shift().resolve(200, {
    revenue_inr: 1200,
    bookings_by_status: { confirmed: 4, held: 2 },
    busiest_route: "Pune to Goa",
    busiest_route_seats: 5,
  });
  pending.shift().resolve(200, {
    items: [{ id: 920, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" }],
    total: 1,
    page: 1,
    limit: 20,
  });
  await flush();
  assert(textTree(elementsById["desk-content"]).includes("Stored Ops (operator)"));
  assert(textTree(elementsById["desk-content"]).includes("INR 1200"));
  assert(textTree(elementsById["desk-content"]).includes("#920"));

  // Auto-loaded operator responses from a prior session cannot overwrite a newer passenger desk
  const raceStart = requestLog.length;
  deferAutoDeskResponses = true;
  elementsById["email"].value = "ops.manager@seatdesk.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.pop().resolve(200, { access_token: "racing-operator-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(pending.length, 2);
  const raceRequests = loggedPathsSince(raceStart);
  assert.deepStrictEqual(raceRequests, [
    "/auth/login",
    "/auth/me",
    "/operator/summary",
    "/bookings?page=1&limit=20",
  ]);
  deferAutoDeskResponses = false;

  elementsById["email"].value = "diya@mail.test";
  elementsById["password"].value = "SeatDesk@2026";
  elementsById["login-form"].dispatch("submit");
  pending.pop().resolve(200, { access_token: "racing-passenger-token", token_type: "bearer" });
  await flush();
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: diya@mail.test (passenger)");
  assert(textTree(elementsById["desk-content"]).includes("#610"));
  const staleOperatorSummary = pending.shift();
  const staleOperatorBookings = pending.shift();
  staleOperatorSummary.resolve(200, {
    revenue_inr: 88_888,
    bookings_by_status: { confirmed: 8, held: 8 },
    busiest_route: "Stale Route",
    busiest_route_seats: 8,
  });
  staleOperatorBookings.resolve(200, {
    items: [{ id: 888, trip_id: 42, seats: 1, amount_inr: 620, status: "confirmed" }],
    total: 1,
    page: 1,
    limit: 20,
  });
  await flush();
  assert.strictEqual(elementsById["session-status"].textContent, "Signed in: diya@mail.test (passenger)");
  assert(textTree(elementsById["desk-content"]).includes("Test Passenger (passenger)"));
  assert(textTree(elementsById["desk-content"]).includes("#610"));
  assert(!textTree(elementsById["desk-content"]).includes("Stale Route"));
  assert(!textTree(elementsById["desk-content"]).includes("#888"));
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-"],
            input=runtime_script,
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestSeatDeskCheckpoints(unittest.TestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        load()
        super().tearDownClass()

    def setUp(self) -> None:
        load()

    def _login_headers(self, email: str) -> dict[str, str]:
        resp = client.post("/auth/login", json={"email": email, "password": "SeatDesk@2026"})
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": "Bearer " + resp.json()["access_token"]}

    def test_sql_reports_r1_to_r5_and_booking_default(self):
        sqls = [s.strip() for s in (ROOT_DIR / "sql" / "reports.sql").read_text(encoding="utf-8").split(";") if s.strip()]
        self.assertEqual(len(sqls), 5)
        db_path = Path(_TMP_DIR.name) / "test_seatdesk.db"
        with closing(sqlite3.connect(db_path)) as con:
            rows_by_query = [con.execute(stmt).fetchall() for stmt in sqls]
            booking_cols = con.execute("PRAGMA table_info(bookings)").fetchall()
        self.assertEqual(len(rows_by_query[0]), 10)
        self.assertIn(("Goa", "Mumbai", 16, 38, 37440), rows_by_query[0])
        self.assertEqual(set(rows_by_query[1]), {("AC Seater", 67750), ("AC Sleeper", 70000)})
        self.assertEqual(
            set(rows_by_query[2]),
            {
                (13, "Bengaluru", "Hyderabad", 0),
                (17, "Hyderabad", "Bengaluru", 0),
                (20, "Hyderabad", "Bengaluru", 0),
                (50, "Hyderabad", "Pune", 0),
            },
        )
        self.assertEqual({row[0] for row in rows_by_query[3]}, {8, 11, 14, 25, 28, 58, 63, 78, 104, 105, 106, 107})
        self.assertEqual(set(rows_by_query[4]), {("charge", 90, 195670), ("refund", 12, 12965)})
        status_col = next(col for col in booking_cols if col[1] == "status")
        self.assertIn("held", str(status_col[4]))

    def test_operator_summary_and_release_stale_holds(self):
        ops_headers = self._login_headers("ops.manager@seatdesk.test")
        summary1 = client.get("/operator/summary", headers=ops_headers)
        self.assertEqual(summary1.status_code, 200)
        self.assertEqual(
            summary1.json(),
            {
                "revenue_inr": 182705,
                "bookings_by_status": {"cancelled": 18, "completed": 16, "confirmed": 62, "held": 14},
                "busiest_route": "Goa to Mumbai",
                "busiest_route_seats": 38,
            },
        )
        rel1 = client.post("/operator/release-stale-holds", headers=ops_headers)
        self.assertEqual(rel1.status_code, 200)
        self.assertEqual(
            rel1.json(),
            {"released": 12, "booking_ids": [8, 11, 14, 25, 28, 58, 63, 78, 104, 105, 106, 107]},
        )
        rel2 = client.post("/operator/release-stale-holds", headers=ops_headers)
        self.assertEqual(rel2.status_code, 200)
        self.assertEqual(rel2.json(), {"released": 0, "booking_ids": []})
        summary2 = client.get("/operator/summary", headers=ops_headers)
        self.assertEqual(summary2.status_code, 200)
        self.assertEqual(summary2.json()["bookings_by_status"]["held"], 2)
        self.assertEqual(summary2.json()["bookings_by_status"]["cancelled"], 30)
        self.assertEqual(summary2.json()["busiest_route_seats"], 34)

    def test_stale_hold_release_uses_strict_fifteen_minute_cutoff(self):
        ops_headers = self._login_headers("ops.manager@seatdesk.test")
        with db_module.SessionLocal() as db:
            boundary_hold = Booking(
                trip_id=2,
                passenger_id=5,
                seats=1,
                amount_inr=100,
                status="held",
                created_at="2026-12-01 08:45:00",
            )
            stale_hold = Booking(
                trip_id=2,
                passenger_id=5,
                seats=1,
                amount_inr=100,
                status="held",
                created_at="2026-12-01 08:44:59",
            )
            db.add_all([boundary_hold, stale_hold])
            db.commit()
            boundary_id = boundary_hold.id
            stale_id = stale_hold.id

        response = client.post("/operator/release-stale-holds", headers=ops_headers)
        self.assertEqual(response.status_code, 200, response.text)
        released_ids = response.json()["booking_ids"]
        self.assertIn(stale_id, released_ids)
        self.assertNotIn(boundary_id, released_ids)
        with db_module.SessionLocal() as db:
            self.assertEqual(db.get(Booking, stale_id).status, "cancelled")
            self.assertEqual(db.get(Booking, boundary_id).status, "held")

    def test_cancellation_tiered_refunds(self):
        cases = [
            ("dev@mail.test", 3, 200, 740),
            ("ishaan@mail.test", 18, 200, 2034),
            ("rohan@mail.test", 1, 200, 0),
            ("kabir@mail.test", 6, 200, 0),
        ]
        for email, booking_id, status_code, expected_refund in cases:
            resp = client.post(f"/bookings/{booking_id}/cancel", headers=self._login_headers(email))
            self.assertEqual(resp.status_code, status_code, resp.text)
            self.assertEqual(resp.json()["refund_inr"], expected_refund)
        repeat = client.post("/bookings/1/cancel", headers=self._login_headers("rohan@mail.test"))
        self.assertEqual(repeat.status_code, 400)

    def test_cancellation_refund_tier_boundaries(self):
        cases = [
            ("2026-12-02 09:00:00", 90),
            ("2026-12-02 08:59:59", 50),
            ("2026-12-01 21:00:00", 50),
            ("2026-12-01 20:59:59", 0),
        ]
        booking_cases = []
        with db_module.SessionLocal() as db:
            for departure_at, expected_percent in cases:
                trip = Trip(
                    route_id=1,
                    operator="Highway Kings",
                    departure_at=departure_at,
                    bus_type="AC Seater",
                    fare_inr=100,
                    total_seats=40,
                )
                db.add(trip)
                db.flush()
                booking = Booking(
                    trip_id=trip.id,
                    passenger_id=5,
                    seats=1,
                    amount_inr=100,
                    status="confirmed",
                    created_at="2026-12-01 09:00:00",
                )
                db.add(booking)
                db.flush()
                booking_cases.append((booking.id, expected_percent))
            db.commit()

        headers = self._login_headers("aarav@mail.test")
        for booking_id, expected_percent in booking_cases:
            with self.subTest(expected_percent=expected_percent, booking_id=booking_id):
                response = client.post(
                    f"/bookings/{booking_id}/cancel",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["refund_inr"], expected_percent)

    def test_gemini_mode_error_maps_to_502(self):
        seen_models: list[object] = []
        seen_instructions: list[object] = []
        seen_keys: list[object] = []
        seen_timeouts: list[object] = []

        def _fake_config(**kwargs: object) -> object:
            seen_instructions.append(kwargs.get("system_instruction"))
            return types.SimpleNamespace(**kwargs)

        def _fake_http_options(**kwargs: object) -> object:
            return types.SimpleNamespace(**kwargs)

        fake_types = types.SimpleNamespace(
            GenerateContentConfig=_fake_config,
            HttpOptions=_fake_http_options,
        )

        def _mock_modules(handler: object) -> dict[str, object]:
            class _Models:
                def generate_content(self, **kwargs: object) -> object:
                    seen_models.append(kwargs.get("model"))
                    return handler()  # type: ignore[operator]

            class _Client:
                def __init__(self, **kwargs: object) -> None:
                    seen_keys.append(kwargs.get("api_key"))
                    opts = kwargs.get("http_options")
                    seen_timeouts.append(getattr(opts, "timeout", None))
                    self.models = _Models()

            fake_genai = types.SimpleNamespace(Client=_Client, types=fake_types)
            return {
                "google": types.SimpleNamespace(genai=fake_genai),
                "google.genai": fake_genai,
                "google.genai.types": fake_types,
            }

        with patch.dict(os.environ, {"LLM_MODE": "gemini", "GEMINI_API_KEY": "   "}):
            blank_resp = client.post("/ai/search", json={"query": "Pune to Goa"})
        self.assertEqual(blank_resp.status_code, 502)
        self.assertEqual(blank_resp.json()["detail"], "GEMINI_API_KEY is not configured")

        def _raise_outage() -> object:
            raise RuntimeError("simulated Gemini outage")

        gemini_env = {"LLM_MODE": "gemini", "GEMINI_API_KEY": "  test-key  "}
        with self.assertLogs("seatdesk", level="ERROR") as gem_logs:
            with patch.dict(os.environ, gemini_env), patch.dict(sys.modules, _mock_modules(_raise_outage)):
                resp = client.post("/ai/search", json={"query": "Pune to Goa"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["detail"], "AI search provider request failed")
        self.assertNotIn("simulated Gemini outage", resp.text)
        self.assertEqual(len(gem_logs.output), 1)
        self.assertNotIn("\n", gem_logs.output[0])
        self.assertIn("simulated Gemini outage", gem_logs.output[0])

        with patch.dict(os.environ, gemini_env), patch.dict(
            sys.modules,
            _mock_modules(
                lambda: types.SimpleNamespace(
                    text='{"origin": null, "destination": null, "max_fare_inr": null, "bus_type": null}'
                )
            ),
        ):
            null_resp = client.post("/ai/search", json={"query": "hello there"})
        self.assertEqual(null_resp.status_code, 502)
        self.assertEqual(null_resp.json()["detail"], "Could not understand trip search query")

        with patch.dict(os.environ, gemini_env), patch.dict(
            sys.modules,
            _mock_modules(
                lambda: types.SimpleNamespace(
                    text='{"origin": "Pune", "destination": "Goa", "max_fare_inr": 800, "bus_type": null}'
                )
            ),
        ):
            ok_resp = client.post("/ai/search", json={"query": "Pune to Goa under 800"})
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp.json()["total"], 2)
        self.assertEqual([item["id"] for item in ok_resp.json()["trips"]], [42, 43])
        self.assertEqual(seen_models, ["gemini-3.5-flash-lite"] * 3)
        self.assertEqual(seen_keys, ["test-key"] * 3)
        self.assertEqual(seen_timeouts, [15_000] * 3)
        self.assertTrue(all("null" in str(instr).lower() for instr in seen_instructions))

    def test_multiprocess_booking_capacity_and_pg_locks(self):
        from sqlalchemy.dialects import postgresql

        pg_sql = str(
            select(main.Trip).where(main.Trip.id == 15).with_for_update().compile(dialect=postgresql.dialect())
        )
        self.assertIn("FOR UPDATE", pg_sql)
        self.assertFalse(db_module.engine.pool._pre_ping)
        pg_probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "from unittest.mock import patch; "
                "import sqlalchemy; "
                "\nwith patch('sqlalchemy.create_engine') as m:\n    import db\n"
                "assert m.call_args.kwargs.get('pool_pre_ping') is True",
            ],
            cwd=str(ROOT_DIR),
            env={**os.environ, "DATABASE_URL": "postgresql+psycopg://user:pass@localhost/seatdesk"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(pg_probe.returncode, 0, pg_probe.stderr)

        class _FakePgSession:
            def get_bind(self):
                return types.SimpleNamespace(dialect=types.SimpleNamespace(name="postgresql"))

            def rollback(self) -> None:
                pass

        with main._BOOKING_LOCK:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as lock_pool:
                def _enter_pg_tx() -> bool:
                    with main._booking_tx(_FakePgSession()):  # type: ignore[arg-type]
                        return True

                entered = lock_pool.submit(_enter_pg_tx)
                self.assertTrue(entered.result(timeout=2.0))

        mp_db = Path(_TMP_DIR.name) / "mp_race.db"
        mp_log = Path(_TMP_DIR.name) / "mp_notifications.log"
        go_file = Path(_TMP_DIR.name) / "mp_go"
        mp_env = dict(os.environ)
        mp_env["DATABASE_URL"] = f"sqlite:///{mp_db}"
        mp_env["JWT_SECRET"] = security.JWT_SECRET

        subprocess.run(
            [sys.executable, "-c", "from load_seed import load; import db; load(); db.engine.dispose()"],
            cwd=str(ROOT_DIR),
            env=mp_env,
            check=True,
            capture_output=True,
            text=True,
        )

        token = security.create_access_token(5, "passenger")
        worker_code = (
            "from pathlib import Path; import sys, time; "
            "from fastapi.testclient import TestClient; "
            "import db, main; "
            "main.NOTIFICATION_LOG = Path(sys.argv[1]); "
            "c = TestClient(main.app); "
            "Path(sys.argv[2]).write_text('1'); "
            "go = Path(sys.argv[3]); "
            "\nwhile not go.exists():\n    time.sleep(0.01)\n"
            "r = c.post('/bookings', json={'trip_id': 15, 'seats': 6}, "
            "headers={'Authorization': 'Bearer ' + sys.argv[4]}); "
            "print(r.status_code); "
            "db.engine.dispose()"
        )
        procs = []
        ready_files = [Path(_TMP_DIR.name) / f"mp_ready_{i}" for i in range(5)]
        for rf in ready_files:
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(mp_log), str(rf), str(go_file), token],
                    cwd=str(ROOT_DIR),
                    env=mp_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )

        import time

        deadline = time.monotonic() + 20.0
        while not all(rf.exists() for rf in ready_files):
            if time.monotonic() > deadline:
                for p in procs:
                    p.kill()
                self.fail("Timed out waiting for worker subprocesses")
            time.sleep(0.02)
        go_file.write_text("go")

        with closing(sqlite3.connect(mp_db)) as con:
            total_seats, initial_used = con.execute(
                "SELECT t.total_seats, COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.seats ELSE 0 END), 0) "
                "FROM trips t LEFT JOIN bookings b ON b.trip_id = t.id WHERE t.id = 15 GROUP BY t.id"
            ).fetchone()
        expected_wins = min(5, (total_seats - initial_used) // 6)

        codes = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
            codes.append(int(out.strip().splitlines()[-1]))
        self.assertEqual(sorted(codes), [201] * expected_wins + [400] * (5 - expected_wins))

        with closing(sqlite3.connect(mp_db)) as con:
            active_seats = con.execute(
                "SELECT COALESCE(SUM(seats), 0) FROM bookings WHERE trip_id = 15 AND status != 'cancelled'"
            ).fetchone()[0]
        self.assertEqual(active_seats, initial_used + expected_wins * 6)
        self.assertLessEqual(active_seats, total_seats)

    def test_operator_summary_consistent_snapshot_and_db_checks(self):
        db_path = Path(_TMP_DIR.name) / "test_seatdesk.db"
        with closing(sqlite3.connect(db_path)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            for bad_seats, bad_amt in [(7, 280), (0, 280), (1, -1)]:
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "INSERT INTO bookings (trip_id, passenger_id, seats, amount_inr, status, created_at) "
                        "VALUES (22, 5, ?, ?, 'held', '2026-12-01 09:00:00')",
                        (bad_seats, bad_amt),
                    )

        aarav_headers = self._login_headers("aarav@mail.test")
        ops_headers = self._login_headers("ops.manager@seatdesk.test")
        base_summary = client.get("/operator/summary", headers=ops_headers).json()
        base_rev = base_summary["revenue_inr"]
        base_confirmed = base_summary["bookings_by_status"]["confirmed"]
        base_held = base_summary["bookings_by_status"]["held"]

        created_ids = []
        for _ in range(4):
            r = client.post("/bookings", json={"trip_id": 22, "seats": 1}, headers=aarav_headers)
            self.assertEqual(r.status_code, 201)
            created_ids.append(r.json()["id"])

        def _pay_sequence() -> list[int]:
            with TestClient(main.app) as c:
                return [
                    c.post(f"/bookings/{bid}/pay", headers=aarav_headers).status_code
                    for bid in created_ids
                ]

        def _read_summaries() -> list[dict[str, object]]:
            with TestClient(main.app) as c:
                return [c.get("/operator/summary", headers=ops_headers).json() for _ in range(10)]

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            pay_fut = pool.submit(_pay_sequence)
            read_futs = [pool.submit(_read_summaries) for _ in range(2)]
            self.assertEqual(pay_fut.result(), [200, 200, 200, 200])
            summaries = [row for f in read_futs for row in f.result()]

        for snap in summaries:
            counts = snap["bookings_by_status"]
            paid_now = counts["confirmed"] - base_confirmed
            self.assertEqual(snap["revenue_inr"] - base_rev, paid_now * 280)
            self.assertEqual(counts["confirmed"] + counts["held"], base_confirmed + base_held + 4)

    def test_unhandled_error_timing_log_and_large_sqlite_fare_filter(self):
        with self.assertLogs("seatdesk", level="INFO") as opt_logs:
            preflight_ok = client.options(
                "/bookings",
                headers={"Origin": "http://localhost:5500", "Access-Control-Request-Method": "POST"},
            )
            preflight_bad = client.options(
                "/bookings",
                headers={"Origin": "http://evil.test", "Access-Control-Request-Method": "POST"},
            )
        self.assertEqual(preflight_ok.status_code, 200)
        self.assertEqual(preflight_bad.status_code, 400)
        self.assertIn("x-process-time", preflight_ok.headers)
        self.assertIn("x-process-time", preflight_bad.headers)
        self.assertEqual(len(opt_logs.records), 2)

        with self.assertLogs("seatdesk", level="INFO") as logs:
            with patch.object(main, "_search_future_trips", side_effect=RuntimeError("boom")):
                err_resp = client.get("/trips", headers={"Origin": "http://localhost:5500"})
        self.assertEqual(err_resp.status_code, 500)
        self.assertEqual(err_resp.json(), {"detail": "Internal server error"})
        self.assertIn("x-process-time", err_resp.headers)
        self.assertEqual(err_resp.headers.get("access-control-allow-origin"), "http://localhost:5500")
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("\n", logs.output[0])
        self.assertIn("GET /trips -> 500", logs.records[0].getMessage())
        self.assertIn("error=RuntimeError", logs.records[0].getMessage())

        with self.assertLogs("seatdesk", level="INFO") as crlf_logs:
            crlf_resp = client.get("/unknown/%0d%0aFORGED")
            ls_resp = client.get("/unknown/%E2%80%A8FORGED")
            nel_resp = client.get("/unknown/%C2%85FORGED")
            vt_resp = client.get("/unknown/%0BFORGED")
            ansi_resp = client.get("/unknown/%1B%5B31mRED")
            fake_req = types.SimpleNamespace(
                method="GET",
                url=types.SimpleNamespace(path="/trips/\r\nFORGED"),
                scope={},
            )

            async def _ok_next(_req):
                return main.Response(status_code=200)

            import asyncio

            asyncio.run(main.process_time_middleware(fake_req, _ok_next))
        self.assertEqual(crlf_resp.status_code, 404)
        self.assertEqual(ls_resp.status_code, 404)
        self.assertEqual(nel_resp.status_code, 404)
        self.assertEqual(vt_resp.status_code, 404)
        self.assertEqual(ansi_resp.status_code, 404)
        self.assertEqual(len(crlf_logs.records), 6)
        for line in crlf_logs.output:
            self.assertEqual(len(line.splitlines()), 1)
            for forbidden in ("\r", "\n", "\x0b", "\x85", "\x1b"):
                self.assertNotIn(forbidden, line)
        self.assertIn(r"GET /unknown/\u2028FORGED -> 404", crlf_logs.records[1].getMessage())
        self.assertIn(r"GET /unknown/\x85FORGED -> 404", crlf_logs.records[2].getMessage())
        self.assertIn(r"GET /unknown/\x0bFORGED -> 404", crlf_logs.records[3].getMessage())
        self.assertIn(r"GET /unknown/\x1b[31mRED -> 404", crlf_logs.records[4].getMessage())
        self.assertIn(r"GET /trips/\r\nFORGED -> 200", crlf_logs.records[5].getMessage())

        lz_resp = client.get("/trips", params={"origin": "Pune", "destination": "Goa", "max_fare": "0800"})
        self.assertEqual(lz_resp.status_code, 200)
        self.assertEqual([item["id"] for item in lz_resp.json()["items"]], [42, 43])

        db_path = Path(_TMP_DIR.name) / "test_seatdesk.db"
        with closing(sqlite3.connect(db_path)) as con:
            con.execute(
                "INSERT INTO trips (id, route_id, operator, departure_at, bus_type, fare_inr, total_seats) "
                "VALUES (901, 1, 'Highway Kings', '2026-12-03 12:00:00', 'AC Sleeper', 3000000000, 30)"
            )
            con.execute(
                "INSERT INTO trips (id, route_id, operator, departure_at, bus_type, fare_inr, total_seats) "
                "VALUES (902, 1, 'Highway Kings', '2026-12-03 13:00:00', 'AC Sleeper', 4000000000, 30)"
            )
            con.commit()

        filtered = client.get("/trips", params={"max_fare": 3_500_000_000, "limit": 50})
        self.assertEqual(filtered.status_code, 200)
        ids = {item["id"] for item in filtered.json()["items"]}
        self.assertIn(901, ids)
        self.assertNotIn(902, ids)

    def test_reports_timetable_summary_ai_validation_and_hardening(self):
        same_op = client.get(
            "/routes/1/timetable",
            params={"operator_a": "Highway Kings", "operator_b": "Highway Kings"},
        )
        self.assertEqual(same_op.status_code, 200)
        self.assertEqual([item["trip_id"] for item in same_op.json()], [2, 4])

        for bad_json in (
            '{"origin": "   ", "destination": "Goa", "max_fare_inr": 800, "bus_type": null}',
            '{"origin": "Pune", "destination": "Goa", "max_fare_inr": -50, "bus_type": null}',
            '{"origin": "Pune", "destination": "Goa", "max_fare_inr": true, "bus_type": null}',
            '{"origin": "Pu\\u0000ne", "destination": "Goa", "max_fare_inr": 800, "bus_type": null}',
            '{"origin": "' + ("x" * 51) + '", "destination": "Goa", "max_fare_inr": 800, "bus_type": null}',
            '{"origin": "Pune", "destination": "Goa", "max_fare_inr": 800, "bus_type": "' + ("x" * 21) + '"}',
        ):
            with patch("llm_client.mock_parse_trip_request", return_value=bad_json):
                bad_ai = client.post("/ai/search", json={"query": "Pune to Goa"})
            self.assertEqual(bad_ai.status_code, 502)

        for nul_path in (
            "/trips?origin=Pu%00ne",
            "/trips?destination=Go%00a",
            "/trips?bus_type=AC%00Seater",
        ):
            self.assertEqual(client.get(nul_path).status_code, 422)
        self.assertEqual(client.get("/trips", params={"origin": "x" * 51}).status_code, 422)
        self.assertEqual(client.get("/trips", params={"bus_type": "x" * 21}).status_code, 422)
        self.assertEqual(
            client.get("/bookings", params={"status": "x" * 21}, headers=self._login_headers("aarav@mail.test")).status_code,
            422,
        )
        self.assertEqual(
            client.get(
                "/routes/1/timetable",
                params={"operator_a": "x" * 51, "operator_b": "Highway Kings"},
            ).status_code,
            422,
        )
        self.assertEqual(
            client.get("/bookings?status=he%00ld", headers=self._login_headers("aarav@mail.test")).status_code,
            422,
        )

        with self.assertRaises(LLMParseError):
            extract_trip_query("Pune to Goa under " + ("9" * 5000))
        self.assertEqual(client.post("/ai/search", json={"query": "a" * 1000}).status_code, 502)
        self.assertEqual(client.post("/ai/search", json={"query": "a" * 1001}).status_code, 422)
        self.assertEqual(client.get("/advisories/search", params={"q": "a" * 1001}).status_code, 422)

        with patch(
            "llm_client.mock_parse_trip_request",
            return_value='{"origin": " Pune ", "destination": "Goa", "max_fare_inr": 800, "bus_type": null}',
        ):
            padded_ai = client.post("/ai/search", json={"query": "Pune to Goa under 800"})
        self.assertEqual(padded_ai.status_code, 200)
        self.assertEqual(padded_ai.json()["parsed"]["origin"], "Pune")

        for prod_missing_env in (
            {"SEATDESK_ENV": "production", "JWT_SECRET": ""},
            {"SEATDESK_ENV": "   ", "APP_ENV": "production", "DATABASE_URL": "sqlite:///./seatdesk.db", "JWT_SECRET": ""},
        ):
            with patch.dict(os.environ, prod_missing_env, clear=False):
                with self.assertRaises(RuntimeError):
                    security._resolve_jwt_secret()
        with patch.dict(
            os.environ,
            {"SEATDESK_ENV": "production", "JWT_SECRET": security._DEV_FALLBACK_JWT_SECRET},
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                security._resolve_jwt_secret()
        with patch.dict(
            os.environ,
            {"SEATDESK_ENV": "", "DATABASE_URL": "postgresql://user:pass@host/db", "JWT_SECRET": security._DEV_FALLBACK_JWT_SECRET},
            clear=False,
        ):
            self.assertEqual(security._resolve_jwt_secret(), security._DEV_FALLBACK_JWT_SECRET)
        with patch.dict(
            os.environ,
            {"SEATDESK_ENV": "production", "DATABASE_URL": "postgresql://user:pass@host/db", "JWT_SECRET": security._DEV_FALLBACK_JWT_SECRET},
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                security._resolve_jwt_secret()
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://user:pass@host/db", "JWT_SECRET": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                security._resolve_jwt_secret()
        for short_env in (
            {"SEATDESK_ENV": "production", "JWT_SECRET": "prod-private-secret-value"},
            {"DATABASE_URL": "postgresql://user:pass@host/db", "JWT_SECRET": "a" * 31},
        ):
            with patch.dict(os.environ, short_env, clear=False):
                with self.assertRaises(RuntimeError):
                    security._resolve_jwt_secret()
        valid_prod_secret = "prod-private-secret-key-at-least-32-bytes"
        for valid_env in (
            {"SEATDESK_ENV": "production", "JWT_SECRET": valid_prod_secret},
            {"DATABASE_URL": "postgresql://user:pass@host/db", "JWT_SECRET": valid_prod_secret},
        ):
            with patch.dict(os.environ, valid_env, clear=False):
                self.assertEqual(security._resolve_jwt_secret(), valid_prod_secret)
        with patch.dict(os.environ, {"SEATDESK_ENV": "development", "DATABASE_URL": "sqlite:///./seatdesk.db", "JWT_SECRET": ""}, clear=False):
            self.assertEqual(security._resolve_jwt_secret(), security._DEV_FALLBACK_JWT_SECRET)
        with patch.dict(
            os.environ,
            {"SEATDESK_ENV": "development", "DATABASE_URL": "sqlite:///./seatdesk.db", "JWT_SECRET": "x" * 31},
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                security._resolve_jwt_secret()

        db_path = Path(_TMP_DIR.name) / "test_seatdesk.db"
        r1_sql = (ROOT_DIR / "sql" / "reports.sql").read_text(encoding="utf-8").split(";")[0].strip()
        with closing(sqlite3.connect(db_path)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            for bad_sql in (
                "INSERT INTO routes (origin, destination, distance_km) VALUES ('A', 'B', 0)",
                "INSERT INTO trips (route_id, operator, departure_at, bus_type, fare_inr, total_seats) VALUES (1, 'X', '2026-12-03 10:00:00', 'AC Seater', 0, 30)",
                "INSERT INTO trips (route_id, operator, departure_at, bus_type, fare_inr, total_seats) VALUES (1, 'X', '2026-12-03 10:00:00', 'AC Seater', 500, 0)",
                "INSERT INTO ledger (booking_id, entry_type, amount_inr) VALUES (1, 'charge', -1)",
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(bad_sql)
            con.execute("UPDATE bookings SET status = 'cancelled' WHERE trip_id IN (SELECT id FROM trips WHERE route_id = 10)")
            con.commit()
            r1_rows = {(row[0], row[1]): (row[2], row[3], row[4]) for row in con.execute(r1_sql).fetchall()}
        self.assertEqual(len(r1_rows), 10)
        self.assertEqual(r1_rows[("Hyderabad", "Pune")], (0, 0, 0))

        with closing(sqlite3.connect(db_path)) as con:
            con.execute("UPDATE bookings SET status = 'cancelled'")
            con.commit()
        ops_headers = self._login_headers("ops.manager@seatdesk.test")
        empty_sum = client.get("/operator/summary", headers=ops_headers)
        self.assertEqual(empty_sum.status_code, 200)
        self.assertEqual(empty_sum.json()["busiest_route"], "Bengaluru to Chennai")
        self.assertEqual(empty_sum.json()["busiest_route_seats"], 0)

    def test_ordered_walkthrough_w01_to_w28_and_part_c_seed_checkpoints(self):
        aarav = self._login_headers("aarav@mail.test")
        ops = self._login_headers("ops.manager@seatdesk.test")
        cond = self._login_headers("conductor.one@seatdesk.test")

        self.assertEqual(client.get("/trips?max_fare=600").json()["total"], 12)
        self.assertEqual([x["id"] for x in client.get("/trips?origin=pune&destination=goa&max_fare=800").json()["items"]], [42, 43])
        self.assertEqual([x["id"] for x in client.get("/trips?page=2&limit=15").json()["items"]], [20, 22, 23, 24, 25, 27, 28, 29, 30, 32, 33, 34, 35, 37, 38])
        self.assertEqual(client.get("/trips?max_fare=0").status_code, 422)
        self.assertEqual(client.get("/trips?limit=51").status_code, 422)
        self.assertEqual(client.post("/operator/release-stale-holds", headers=ops).json()["released"], 12)

        w19 = client.post("/bookings", json={"trip_id": 22, "seats": 3}, headers=aarav)
        self.assertEqual(w19.status_code, 201)
        self.assertEqual(w19.json()["id"], 111)
        self.assertEqual(w19.json()["amount_inr"], 840)
        self.assertTrue(main.NOTIFICATION_LOG.read_text(encoding="utf-8").splitlines()[-1].startswith("booking 111:"))
        for _ in range(4):
            self.assertEqual(client.post("/bookings", json={"trip_id": 15, "seats": 6}, headers=aarav).status_code, 201)
        self.assertEqual(client.post("/bookings", json={"trip_id": 15, "seats": 1}, headers=aarav).status_code, 400)
        self.assertEqual(client.post("/bookings/111/pay", headers=aarav).json()["status"], "confirmed")
        self.assertEqual(client.get("/operator/summary", headers=ops).json()["revenue_inr"], 183545)
        self.assertEqual(client.patch("/bookings/111/status", json={"status": "boarded"}, headers=cond).status_code, 200)
        self.assertEqual(client.patch("/bookings/111/status", json={"status": "completed"}, headers=cond).status_code, 200)
        for email, bid in [("dev@mail.test", 3), ("ishaan@mail.test", 18), ("rohan@mail.test", 1), ("kabir@mail.test", 6)]:
            self.assertEqual(client.post(f"/bookings/{bid}/cancel", headers=self._login_headers(email)).status_code, 200)

        w26 = client.get("/bookings?status=held", headers=ops).json()
        self.assertEqual((w26["total"], [x["id"] for x in w26["items"]]), (5, [38, 112, 113, 114, 115]))
        self.assertEqual(client.get("/bookings", headers=aarav).json()["total"], 15)
        self.assertEqual(client.get("/bookings", headers=ops).json()["total"], 115)
        self.assertEqual(
            client.get("/operator/summary", headers=ops).json(),
            {
                "revenue_inr": 180771,
                "bookings_by_status": {"cancelled": 34, "completed": 17, "confirmed": 59, "held": 5},
                "busiest_route": "Bengaluru to Hyderabad",
                "busiest_route_seats": 45,
            },
        )
        with closing(sqlite3.connect(Path(_TMP_DIR.name) / "test_seatdesk.db")) as con:
            row = con.execute("SELECT COUNT(*), SUM(CASE WHEN entry_type='refund' THEN 1 ELSE 0 END) FROM ledger").fetchone()
        self.assertEqual(row, (105, 14))

        load()
        data = seed_data.build()
        fares = [t["fare_inr"] for t in data["trips"]]
        self.assertEqual(second_highest_fare(fares), 1500)
        self.assertEqual(duplicate_bookings(data["bookings"]), [(6, 15), (15, 48), (18, 47), (20, 43)])
        self.assertEqual(pairs_for_budget_nested(fares, 1000), ([(0, 25), (2, 24), (23, 42), (27, 42)], 1225))
        self.assertEqual(pairs_for_budget_hashed(fares, 1000), ([(0, 25), (2, 24), (23, 42), (27, 42)], 50))
        p1500 = [(0, 34), (2, 33), (17, 29), (20, 30), (20, 43), (25, 40), (35, 45), (35, 47), (42, 44), (45, 46), (46, 47)]
        self.assertEqual(pairs_for_budget_nested(fares, 1500), (p1500, 1225))
        self.assertEqual(pairs_for_budget_hashed(fares, 1500), (p1500, 50))

        for query, expected in [
            ("refund for cancelling a ticket", [(1, 0.4042), (3, 0.3397), (8, 0.2981)]),
            ("luggage kg allowance", [(2, 0.6236), (6, 0.2722), (3, 0.2265)]),
            ("pay seat hold within minutes", [(5, 0.6025), (7, 0.2683), (3, 0.2631)]),
            ("child ticket", [(7, 0.4243), (3, 0.2774), (8, 0.1826)]),
        ]:
            hits = client.get("/advisories/search", params={"q": query, "top_k": 3}).json()
            for hit, (eid, escore) in zip(hits, expected):
                self.assertEqual(hit["id"], eid)
                self.assertAlmostEqual(hit["score"], escore, delta=0.0005)


if __name__ == "__main__":
    unittest.main()
