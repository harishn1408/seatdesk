"""Standard-library tests for SeatDesk API checkpoints using an isolated temp DB."""
import concurrent.futures
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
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
from llm_client import LLMParseError, extract_trip_query
from load_seed import load
import main
from models import LedgerEntry
import security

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
        response = client.get("/advisories/search?q=child+ticket")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["id"], 7)

    def test_login_long_password(self):
        response = client.post(
            "/auth/login",
            json={"email": "aarav@mail.test", "password": "a" * 73},
        )
        self.assertEqual(response.status_code, 401)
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
                self.stylesheets: list[str] = []
                self.scripts: list[str] = []
                self.inline_attrs: list[tuple[str, str]] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                attr_map = {k.lower(): (v or "") for k, v in attrs}
                for key in attr_map:
                    if key == "style" or key.startswith("on"):
                        self.inline_attrs.append((tag, key))
                if attr_map.get("id"):
                    self.ids.add(attr_map["id"])
                if tag == "link" and attr_map.get("rel") == "stylesheet":
                    self.stylesheets.append(attr_map.get("href", ""))
                if tag == "script" and "src" in attr_map:
                    self.scripts.append(attr_map["src"])

        web_dir = ROOT_DIR / "web"
        index_html = (web_dir / "index.html").read_text(encoding="utf-8")
        parser = _IndexInspector()
        parser.feed(index_html)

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
            "search-form",
            "origin",
            "destination",
            "max-fare",
            "message",
            "trip-list",
            "trip-pagination",
        }
        self.assertTrue(required_ids.issubset(parser.ids), required_ids - parser.ids)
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
        self.assertIn("repeat(auto-fit, minmax(220px, 1fr))", css_text)
        self.assertIn("#047857", css_text)
        self.assertNotIn("#059669", css_text)
        eyebrow_block = css_text.split(".studio-eyebrow {", 1)[1].split("}", 1)[0]
        self.assertIn("#047857", eyebrow_block)
        self.assertNotIn("#10b981", eyebrow_block)

        api_js = (web_dir / "js" / "api.js").read_text(encoding="utf-8")
        app_js = (web_dir / "js" / "app.js").read_text(encoding="utf-8")
        combined_js = f"{api_js}\n{app_js}"
        self.assertNotIn("innerHTML", combined_js)
        self.assertIn("http://127.0.0.1:8000", api_js)
        self.assertIn("page=", api_js)
        self.assertIn("/auth/register", api_js)
        self.assertIn("registerRequest", api_js)
        self.assertIn("encodeURIComponent", combined_js)
        self.assertIn("seatdesk_token", app_js)
        self.assertEqual(len(re.findall(r'\btripListEl\.addEventListener\(\s*"click"', app_js)), 1)
        for dom_api in ("document.createElement", "appendChild", "textContent", "data-trip-id", "data-trip-page", "book-btn"):
            self.assertIn(dom_api, app_js)
        reg_handler = app_js.split("registerForm.addEventListener", 1)[1].split("logoutBtn.addEventListener", 1)[0]
        self.assertNotIn("clearStoredSession", reg_handler)
        self.assertLess(reg_handler.index("result.status === 201"), reg_handler.index("localStorage.setItem(TOKEN_KEY"))
        self.assertRegex(
            app_js,
            r"fetch\(\s*buildTripsUrl\([^)]*\)\s*\)\s*\.then\(\s*res\s*=>\s*res\.json\(\)\s*\)",
        )
        load_trips_fn = app_js.split("function loadTrips", 1)[1].split("searchForm.addEventListener", 1)[0]
        fare_guard_idx = load_trips_fn.index('setMessage("Max fare must be a positive whole number");')
        fare_return_idx = load_trips_fn.index("return;", fare_guard_idx)
        trip_fetch_idx = load_trips_fn.index("fetch(buildTripsUrl(")
        self.assertLess(fare_return_idx, trip_fetch_idx)
        self.assertIn("++tripSearchSeq", load_trips_fn)
        self.assertEqual(load_trips_fn.count("requestSeq !== tripSearchSeq"), 2)
        pager_handler = app_js.split("tripPaginationEl.addEventListener", 1)[1].split("function setAuthMode", 1)[0]
        self.assertIn('tripListEl.hasAttribute("aria-busy")', pager_handler)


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

    def test_gemini_mode_error_maps_to_502(self):
        seen_models: list[object] = []
        seen_instructions: list[object] = []

        def _fake_config(**kwargs: object) -> object:
            seen_instructions.append(kwargs.get("system_instruction"))
            return types.SimpleNamespace(**kwargs)

        fake_types = types.SimpleNamespace(GenerateContentConfig=_fake_config)

        def _mock_modules(handler: object) -> dict[str, object]:
            class _Models:
                def generate_content(self, **kwargs: object) -> object:
                    seen_models.append(kwargs.get("model"))
                    return handler()  # type: ignore[operator]

            class _Client:
                def __init__(self, **_kwargs: object) -> None:
                    self.models = _Models()

            fake_genai = types.SimpleNamespace(Client=_Client, types=fake_types)
            return {
                "google": types.SimpleNamespace(genai=fake_genai),
                "google.genai": fake_genai,
                "google.genai.types": fake_types,
            }

        def _raise_outage() -> object:
            raise RuntimeError("simulated Gemini outage")

        gemini_env = {"LLM_MODE": "gemini", "GEMINI_API_KEY": "test-key"}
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
        self.assertTrue(all("null" in str(instr).lower() for instr in seen_instructions))

    def test_multiprocess_booking_capacity_and_pg_locks(self):
        from sqlalchemy.dialects import postgresql

        pg_sql = str(
            select(main.Trip).where(main.Trip.id == 15).with_for_update().compile(dialect=postgresql.dialect())
        )
        self.assertIn("FOR UPDATE", pg_sql)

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
        self.assertEqual(len(crlf_logs.records), 3)
        for line in crlf_logs.output:
            self.assertNotIn("\r", line)
            self.assertNotIn("\n", line)
        self.assertIn(r"GET /unknown/\u2028FORGED -> 404", crlf_logs.records[1].getMessage())
        self.assertIn(r"GET /trips/\r\nFORGED -> 200", crlf_logs.records[2].getMessage())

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
        self.assertEqual(
            client.get("/bookings?status=he%00ld", headers=self._login_headers("aarav@mail.test")).status_code,
            422,
        )

        with self.assertRaises(LLMParseError):
            extract_trip_query("Pune to Goa under " + ("9" * 5000))
        self.assertEqual(client.post("/ai/search", json={"query": "a" * 1000}).status_code, 502)
        self.assertEqual(client.post("/ai/search", json={"query": "a" * 1001}).status_code, 422)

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


if __name__ == "__main__":
    unittest.main()
