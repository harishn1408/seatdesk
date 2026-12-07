"""SeatDesk FastAPI application covering Part B booking API and Part C search/timetable."""
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    status as http_status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from advisories import ADVISORIES
from algo import cosine_similarity, merge_sorted
from db import DB_INT_MAX, SQLITE_INT_MAX, get_db
from llm_client import LLMParseError, extract_trip_query
from mock_llm import mock_embed
from models import Booking, LedgerEntry, Route, Trip, User
from schemas import (
    AISearchRequest,
    AISearchResponse,
    AdvisorySearchHit,
    BookingCreate,
    BookingOut,
    BookingPage,
    BookingStatusUpdate,
    CancelResponse,
    LoginRequest,
    NoNulStr,
    OperatorSummary,
    RegisterRequest,
    ReleaseHoldsResponse,
    TimetableEntry,
    TokenResponse,
    TripOut,
    TripPage,
    UserOut,
)
from security import (
    DUMMY_PASSWORD_HASH,
    create_access_token,
    get_current_user,
    hash_password,
    require_roles,
    verify_password,
)
from seed_data import DESK_NOW, FMT

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logger = logging.getLogger("seatdesk")

ACTIVE_SEAT_STATUSES = ("held", "confirmed", "boarded", "completed")
_BOOKING_LOCK = threading.Lock()
_ModelT = TypeVar("_ModelT", bound=Any)
MAX_REQUEST_BODY_BYTES = 64 * 1024
_PUBLIC_RATE_LIMIT_RULES = {
    ("POST", "/auth/login"): (30, 60),
    ("POST", "/auth/register"): (20, 60),
    ("POST", "/ai/search"): (20, 60),
}
_MAX_RATE_LIMIT_BUCKETS = 4096


@contextmanager
def _booking_tx(db: Session) -> Iterator[None]:
    """Serialize booking writes across threads and across multi-worker database processes."""
    is_sqlite = db.get_bind().dialect.name == "sqlite"
    with _BOOKING_LOCK:
        if is_sqlite:
            # Clear any prior read snapshot from auth dependencies before acquiring SQLite's write lock.
            if db.in_transaction():
                db.rollback()
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            db.rollback()
            raise


@contextmanager
def _read_snapshot_tx(db: Session) -> Iterator[None]:
    """Run multi-query reads inside one consistent SQLite/PostgreSQL snapshot."""
    dialect = db.get_bind().dialect.name
    if db.in_transaction():
        db.rollback()
    if dialect == "sqlite":
        db.connection().exec_driver_sql("BEGIN")
    elif dialect == "postgresql":
        db.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    try:
        yield
    finally:
        db.rollback()


def _get_by_id_or_404(
    db: Session,
    model: type[_ModelT],
    row_id: int,
    detail: str,
    options: tuple[Any, ...] = (),
    for_update: bool = False,
) -> _ModelT:
    """Fetch a row by positive 32-bit integer primary key or raise 404 before SQL execution."""
    if row_id < 1 or row_id > DB_INT_MAX:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=detail)
    if options or for_update:
        stmt = select(model).where(model.id == row_id)
        if options:
            stmt = stmt.options(*options)
        if for_update:
            stmt = stmt.with_for_update()
        row = db.scalar(stmt)
    else:
        row = db.get(model, row_id)
    if row is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=detail)
    return row


ALLOWED_STATUS_MOVES = {
    ("confirmed", "boarded"),
    ("boarded", "completed"),
}
STALE_HOLD_CUTOFF = (datetime.strptime(DESK_NOW, FMT) - timedelta(minutes=15)).strftime(FMT)
NOTIFICATION_LOG = Path(__file__).resolve().parent / "notifications.log"

# Precompute advisory embeddings once instead of rebuilding them on every search.
_ADVISORY_VECTORS = [
    (adv, mock_embed(f"{adv['title']} {adv['text']}")) for adv in ADVISORIES
]

app = FastAPI(title="SeatDesk API", version="1.0.0")


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> Response:
    """Return 422 JSON even when invalid inputs contain lone UTF-16 surrogates or non-finite floats."""
    content = jsonable_encoder(
        {"detail": exc.errors()},
        custom_encoder={float: lambda value: value if math.isfinite(value) else str(value)},
    )
    try:
        return JSONResponse(status_code=422, content=content)
    except UnicodeEncodeError:
        body = json.dumps(content, ensure_ascii=True, allow_nan=False).encode("utf-8")
        return Response(content=body, status_code=422, media_type="application/json")


class _InnerExceptionMiddleware:
    """Turn unhandled route errors into JSON 500s inside CORSMiddleware so CORS headers remain intact."""

    def __init__(self, asgi_app: Callable[..., Awaitable[None]]) -> None:
        self.app = asgi_app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[dict[str, Any]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def _send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as exc:
            scope.setdefault("state", {})["unhandled_exc"] = exc
            if response_started:
                raise
            response = JSONResponse({"detail": "Internal server error"}, status_code=500)
            await response(scope, receive, send)


class _RequestBodyLimitMiddleware:
    def __init__(self, asgi_app: Callable[..., Awaitable[None]]) -> None:
        self.app = asgi_app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[dict[str, Any]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_REQUEST_BODY_BYTES:
                response = JSONResponse(
                    {"detail": "Request body too large"},
                    status_code=http_status.HTTP_413_CONTENT_TOO_LARGE,
                )
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        body_bytes = bytes(body)
        body_sent = False

        async def replay_body() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return await receive()

        await self.app(scope, replay_body, send)


class _PublicRateLimitMiddleware:
    def __init__(self, asgi_app: Callable[..., Awaitable[None]]) -> None:
        self.app = asgi_app
        self._lock = threading.Lock()
        self._requests: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    def _record_request(
        self,
        key: tuple[str, str],
        limit: int,
        window_seconds: int,
    ) -> float | None:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            requests = self._requests.get(key)
            if requests is not None:
                while requests and requests[0] <= cutoff:
                    requests.popleft()
                if not requests:
                    del self._requests[key]
                    requests = None

            if requests is None:
                if len(self._requests) >= _MAX_RATE_LIMIT_BUCKETS:
                    self._requests.popitem(last=False)
                requests = deque()
                self._requests[key] = requests
            else:
                self._requests.move_to_end(key)

            if len(requests) >= limit:
                return requests[0] + window_seconds - now
            requests.append(now)
            return None

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[dict[str, Any]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        rule = _PUBLIC_RATE_LIMIT_RULES.get((scope["method"], scope["path"]))
        if rule is not None:
            limit, window_seconds = rule
            client = scope.get("client")
            client_ip = str(client[0]) if client else "unknown"
            retry_after = self._record_request(
                (client_ip, scope["path"]),
                limit,
                window_seconds,
            )
            if retry_after is not None:
                response = JSONResponse(
                    {"detail": "Rate limit exceeded"},
                    status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


# Add innermost-to-outermost: _InnerExceptionMiddleware -> _RequestBodyLimitMiddleware
# -> _PublicRateLimitMiddleware -> CORSMiddleware -> process_time_middleware.
app.add_middleware(_InnerExceptionMiddleware)
app.add_middleware(_RequestBodyLimitMiddleware)
app.add_middleware(_PublicRateLimitMiddleware)


def _resolve_cors_origins(value: str | None) -> list[str]:
    if value is None:
        return ["http://localhost:5500"]
    origins = [origin.strip().rstrip("/") for origin in value.split(",") if origin.strip()]
    if not origins or "*" in origins:
        raise RuntimeError("CORS_ORIGINS must contain explicit, comma-separated origins")
    return origins


CORS_ORIGINS = _resolve_cors_origins(os.getenv("CORS_ORIGINS"))
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

_LOG_ESCAPE = str.maketrans(
    {
        **{chr(cp): f"\\x{cp:02x}" for cp in (*range(0x00, 0x20), *range(0x7F, 0xA0))},
        "\r": "\\r",
        "\n": "\\n",
        "\u2028": "\\u2028",
        "\u2029": "\\u2029",
    }
)


@app.middleware("http")
async def process_time_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    start = time.perf_counter()
    response: Response | None = None
    error_exc: BaseException | None = None
    try:
        response = await call_next(request)
        error_exc = request.scope.get("state", {}).get("unhandled_exc")
    except Exception as exc:
        error_exc = exc
        response = JSONResponse({"detail": "Internal server error"}, status_code=500)
    finally:
        elapsed = time.perf_counter() - start
        status_code = response.status_code if response is not None else 500
        safe_method = request.method.translate(_LOG_ESCAPE)
        safe_path = request.url.path.translate(_LOG_ESCAPE)
        if response is not None:
            response.headers["X-Process-Time"] = f"{elapsed:.6f}"
        if error_exc is not None:
            logger.error(
                "%s %s -> %s (%.6fs) error=%s",
                safe_method,
                safe_path,
                status_code,
                elapsed,
                type(error_exc).__name__,
            )
        else:
            logger.info("%s %s -> %s (%.6fs)", safe_method, safe_path, status_code, elapsed)
    return response


def hours_until(departure_at: str, now: str) -> float:
    """Return hours remaining from `now` until `departure_at`."""
    return (datetime.strptime(departure_at, FMT) - datetime.strptime(now, FMT)).total_seconds() / 3600


def append_booking_notification(
    booking_id: int,
    trip_id: int,
    passenger_id: int,
    seats: int,
    amount_inr: int,
) -> None:
    """Append a single booking notification line after the response has been sent."""
    line = (
        f"booking {booking_id}: trip={trip_id} passenger={passenger_id} "
        f"seats={seats} amount_inr={amount_inr}\n"
    )
    with NOTIFICATION_LOG.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _append_booking_notification_best_effort(
    booking_id: int,
    trip_id: int,
    passenger_id: int,
    seats: int,
    amount_inr: int,
) -> None:
    try:
        append_booking_notification(booking_id, trip_id, passenger_id, seats, amount_inr)
    except OSError:
        logger.exception("Could not write notification for booking %s", booking_id)


def _booked_seats_by_trip(db: Session, trip_ids: list[int] | None = None) -> dict[int, int]:
    stmt = (
        select(Booking.trip_id, func.coalesce(func.sum(Booking.seats), 0))
        .where(Booking.status.in_(ACTIVE_SEAT_STATUSES))
        .group_by(Booking.trip_id)
    )
    if trip_ids is not None:
        if not trip_ids:
            return {}
        stmt = stmt.where(Booking.trip_id.in_(trip_ids))
    return {trip_id: int(booked) for trip_id, booked in db.execute(stmt).all()}


def _trip_to_out(trip: Trip, booked_seats: int) -> TripOut:
    return TripOut(
        id=trip.id,
        origin=trip.route.origin,
        destination=trip.route.destination,
        operator=trip.operator,
        departure_at=trip.departure_at,
        bus_type=trip.bus_type,
        fare_inr=trip.fare_inr,
        seats_left=trip.total_seats - booked_seats,
    )


def _search_future_trips(
    db: Session,
    origin: str | None = None,
    destination: str | None = None,
    bus_type: str | None = None,
    max_fare: int | None = None,
    page: int = 1,
    limit: int = 10,
) -> tuple[int, list[TripOut]]:
    stmt = (
        select(Trip)
        .join(Route)
        .options(joinedload(Trip.route))
        .where(Trip.departure_at >= DESK_NOW)
    )
    origin_clean = origin.strip().lower() if origin else ""
    destination_clean = destination.strip().lower() if destination else ""
    bus_type_clean = bus_type.strip().lower() if bus_type else ""
    if origin_clean:
        stmt = stmt.where(func.lower(Route.origin) == origin_clean)
    if destination_clean:
        stmt = stmt.where(func.lower(Route.destination) == destination_clean)
    if bus_type_clean:
        stmt = stmt.where(func.lower(Trip.bus_type) == bus_type_clean)
    fare_ceiling = SQLITE_INT_MAX if db.get_bind().dialect.name == "sqlite" else DB_INT_MAX
    if max_fare is not None and max_fare <= fare_ceiling:
        stmt = stmt.where(Trip.fare_inr <= max_fare)

    with _read_snapshot_tx(db):
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        offset = (page - 1) * limit
        if total == 0 or offset >= total or offset > DB_INT_MAX:
            return total, []
        trips = db.scalars(stmt.order_by(Trip.id.asc()).offset(offset).limit(limit)).all()
        booked_map = _booked_seats_by_trip(db, [trip.id for trip in trips])
        items = [_trip_to_out(trip, booked_map.get(trip.id, 0)) for trip in trips]
    return total, items


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/auth/register", response_model=TokenResponse, status_code=http_status.HTTP_201_CREATED)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> TokenResponse:
    existing = db.scalar(select(User).where(func.lower(User.email) == payload.email))
    if existing is not None:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Email already registered")

    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        role="passenger",
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        ) from exc
    db.refresh(user)
    return TokenResponse(access_token=create_access_token(user.id, user.role))


@app.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    try:
        payload.email.encode("utf-8")
    except UnicodeEncodeError:
        user = None
    else:
        user = db.scalar(select(User).where(func.lower(User.email) == payload.email))
    password_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    password_ok = verify_password(payload.password, password_hash)
    if user is None or not password_ok:
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="Wrong email or password",
        )
    return TokenResponse(access_token=create_access_token(user.id, user.role))


@app.get("/auth/me", response_model=UserOut)
def get_me(current_user: User = Depends(get_current_user)) -> User:
    return current_user


@app.get("/trips", response_model=TripPage)
def list_trips(
    origin: NoNulStr | None = Query(default=None, max_length=50),
    destination: NoNulStr | None = Query(default=None, max_length=50),
    bus_type: NoNulStr | None = Query(default=None, max_length=20),
    max_fare: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
) -> TripPage:
    total, items = _search_future_trips(db, origin, destination, bus_type, max_fare, page, limit)
    return TripPage(items=items, total=total, page=page, limit=limit)


@app.get("/trips/{trip_id}", response_model=TripOut)
def get_trip(trip_id: int, db: Session = Depends(get_db)) -> TripOut:
    with _read_snapshot_tx(db):
        trip = _get_by_id_or_404(db, Trip, trip_id, "Trip not found", options=(joinedload(Trip.route),))
        booked = _booked_seats_by_trip(db, [trip.id]).get(trip.id, 0)
        return _trip_to_out(trip, booked)


@app.post("/bookings", response_model=BookingOut, status_code=http_status.HTTP_201_CREATED)
def create_booking(
    payload: BookingCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_roles("passenger")),
    db: Session = Depends(get_db),
) -> Booking:
    passenger_id = current_user.id
    with _booking_tx(db):
        trip = _get_by_id_or_404(db, Trip, payload.trip_id, "Trip not found", for_update=True)
        if trip.departure_at < DESK_NOW:
            raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Trip has already departed")

        booked = _booked_seats_by_trip(db, [trip.id]).get(trip.id, 0)
        seats_left = trip.total_seats - booked
        if payload.seats > seats_left:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"Only {seats_left} seats are left on this trip",
            )

        booking = Booking(
            trip_id=trip.id,
            passenger_id=passenger_id,
            seats=payload.seats,
            amount_inr=payload.seats * trip.fare_inr,
            status="held",
            created_at=DESK_NOW,
        )
        db.add(booking)
        db.commit()
        db.refresh(booking)

        background_tasks.add_task(
            _append_booking_notification_best_effort,
            booking.id,
            booking.trip_id,
            booking.passenger_id,
            booking.seats,
            booking.amount_inr,
        )
        return booking


@app.get("/bookings", response_model=BookingPage)
def list_bookings(
    status: NoNulStr | None = Query(default=None, max_length=20),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=50),
    current_user: User = Depends(require_roles("passenger", "operator")),
    db: Session = Depends(get_db),
) -> BookingPage:
    stmt = select(Booking)
    if current_user.role == "passenger":
        stmt = stmt.where(Booking.passenger_id == current_user.id)
    status_clean = status.strip() if status else ""
    if status_clean:
        stmt = stmt.where(Booking.status == status_clean)

    with _read_snapshot_tx(db):
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        offset = (page - 1) * limit
        if total == 0 or offset >= total or offset > DB_INT_MAX:
            return BookingPage(items=[], total=total, page=page, limit=limit)
        rows = db.scalars(stmt.order_by(Booking.id.asc()).offset(offset).limit(limit)).all()
        items = [BookingOut.model_validate(row) for row in rows]
    return BookingPage(items=items, total=total, page=page, limit=limit)


def _get_owned_booking(
    db: Session,
    booking_id: int,
    passenger_id: int,
    for_update: bool = False,
) -> Booking:
    booking = _get_by_id_or_404(db, Booking, booking_id, "Booking not found", for_update=for_update)
    if booking.passenger_id != passenger_id:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="Not your booking")
    return booking


@app.post("/bookings/{booking_id}/pay", response_model=BookingOut)
def pay_booking(
    booking_id: int,
    current_user: User = Depends(require_roles("passenger")),
    db: Session = Depends(get_db),
) -> Booking:
    passenger_id = current_user.id
    with _booking_tx(db):
        booking = _get_owned_booking(db, booking_id, passenger_id, for_update=True)
        if booking.status != "held":
            raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Only held bookings can be paid")

        booking.status = "confirmed"
        db.add(LedgerEntry(booking_id=booking.id, entry_type="charge", amount_inr=booking.amount_inr))
        db.commit()
        db.refresh(booking)
        return booking


@app.patch("/bookings/{booking_id}/status", response_model=BookingOut)
def update_booking_status(
    booking_id: int,
    payload: BookingStatusUpdate,
    _current_user: User = Depends(require_roles("operator", "conductor")),
    db: Session = Depends(get_db),
) -> Booking:
    with _booking_tx(db):
        booking = _get_by_id_or_404(db, Booking, booking_id, "Booking not found", for_update=True)
        if (booking.status, payload.status) not in ALLOWED_STATUS_MOVES:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot move booking from {booking.status} to {payload.status}",
            )

        booking.status = payload.status
        db.commit()
        db.refresh(booking)
        return booking


@app.post("/bookings/{booking_id}/cancel", response_model=CancelResponse)
def cancel_booking(
    booking_id: int,
    current_user: User = Depends(require_roles("passenger")),
    db: Session = Depends(get_db),
) -> CancelResponse:
    passenger_id = current_user.id
    with _booking_tx(db):
        booking = _get_owned_booking(db, booking_id, passenger_id, for_update=True)
        if booking.status not in ("held", "confirmed"):
            raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Booking cannot be cancelled")

        refund_inr = 0
        if booking.status == "confirmed":
            trip = db.get(Trip, booking.trip_id)
            if trip is None:
                raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Trip not found")
            hours = hours_until(trip.departure_at, DESK_NOW)
            pct = 90 if hours >= 24 else (50 if hours >= 12 else 0)
            refund_inr = booking.amount_inr * pct // 100
            if refund_inr > 0:
                db.add(LedgerEntry(booking_id=booking.id, entry_type="refund", amount_inr=refund_inr))

        booking.status = "cancelled"
        db.commit()
        return CancelResponse(id=booking.id, status="cancelled", refund_inr=refund_inr)


@app.get("/operator/summary", response_model=OperatorSummary)
def operator_summary(
    _current_user: User = Depends(require_roles("operator")),
    db: Session = Depends(get_db),
) -> OperatorSummary:
    with _read_snapshot_tx(db):
        totals = db.execute(
            select(
                func.coalesce(
                    func.sum(case((LedgerEntry.entry_type == "charge", LedgerEntry.amount_inr), else_=0)),
                    0,
                ).label("charges"),
                func.coalesce(
                    func.sum(case((LedgerEntry.entry_type == "refund", LedgerEntry.amount_inr), else_=0)),
                    0,
                ).label("refunds"),
            )
        ).one()
        charges = int(totals.charges)
        refunds = int(totals.refunds)
        status_rows = db.execute(select(Booking.status, func.count(Booking.id)).group_by(Booking.status)).all()
        bookings_by_status = {row_status: int(cnt) for row_status, cnt in status_rows if cnt > 0}

        total_seats_expr = func.coalesce(func.sum(Booking.seats), 0)
        busiest = db.execute(
            select(
                Route.id,
                Route.origin,
                Route.destination,
                total_seats_expr.label("total_seats"),
            )
            .outerjoin(Trip, Trip.route_id == Route.id)
            .outerjoin(Booking, and_(Booking.trip_id == Trip.id, Booking.status != "cancelled"))
            .group_by(Route.id, Route.origin, Route.destination)
            .order_by(total_seats_expr.desc(), Route.id.asc())
            .limit(1)
        ).first()

        if busiest is None:
            busiest_route = ""
            busiest_route_seats = 0
        else:
            busiest_route = f"{busiest.origin} to {busiest.destination}"
            busiest_route_seats = int(busiest.total_seats)

    return OperatorSummary(
        revenue_inr=charges - refunds,
        bookings_by_status=bookings_by_status,
        busiest_route=busiest_route,
        busiest_route_seats=busiest_route_seats,
    )


@app.post("/operator/release-stale-holds", response_model=ReleaseHoldsResponse)
def release_stale_holds(
    _current_user: User = Depends(require_roles("operator")),
    db: Session = Depends(get_db),
) -> ReleaseHoldsResponse:
    with _booking_tx(db):
        stale_bookings = db.scalars(
            select(Booking)
            .where(Booking.status == "held", Booking.created_at < STALE_HOLD_CUTOFF)
            .order_by(Booking.id.asc())
            .with_for_update()
        ).all()
        released_ids = [booking.id for booking in stale_bookings]
        for booking in stale_bookings:
            booking.status = "cancelled"
        db.commit()
        return ReleaseHoldsResponse(released=len(released_ids), booking_ids=released_ids)


@app.get("/routes/{route_id}/timetable", response_model=list[TimetableEntry])
def get_route_timetable(
    route_id: int,
    operator_a: str = Query(..., max_length=50),
    operator_b: str = Query(..., max_length=50),
    db: Session = Depends(get_db),
) -> list[TimetableEntry]:
    _get_by_id_or_404(db, Route, route_id, "Route not found")

    trips = db.scalars(
        select(Trip)
        .where(Trip.route_id == route_id, Trip.departure_at >= DESK_NOW)
        .order_by(Trip.departure_at.asc(), Trip.id.asc())
    ).all()
    op_a_lower = operator_a.strip().lower()
    op_b_lower = operator_b.strip().lower()
    list_a = [
        {"trip_id": t.id, "operator": t.operator, "departure_at": t.departure_at}
        for t in trips
        if t.operator.lower() == op_a_lower
    ]
    list_b = [
        {"trip_id": t.id, "operator": t.operator, "departure_at": t.departure_at}
        for t in trips
        if t.operator.lower() == op_b_lower
    ]
    merged = merge_sorted(list_a, list_b, key=lambda item: item["departure_at"])
    seen_ids: set[int] = set()
    unique: list[TimetableEntry] = []
    for item in merged:
        trip_id = item["trip_id"]
        if trip_id not in seen_ids:
            seen_ids.add(trip_id)
            unique.append(TimetableEntry(**item))
    return unique


@app.post("/ai/search", response_model=AISearchResponse)
def ai_search(payload: AISearchRequest, db: Session = Depends(get_db)) -> AISearchResponse:
    try:
        parsed = extract_trip_query(payload.query)
    except LLMParseError as exc:
        raise HTTPException(status_code=http_status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    total, items = _search_future_trips(
        db,
        origin=parsed.origin,
        destination=parsed.destination,
        bus_type=parsed.bus_type,
        max_fare=parsed.max_fare_inr,
        page=1,
        limit=5,
    )
    return AISearchResponse(parsed=parsed, total=total, trips=items)


@app.get("/advisories/search", response_model=list[AdvisorySearchHit])
def search_advisories(
    q: str = Query(..., min_length=3, max_length=1000),
    top_k: int = Query(default=3, ge=1, le=8),
) -> list[AdvisorySearchHit]:
    if len(q.strip()) < 3:
        raise HTTPException(
            status_code=422,
            detail="Query must contain at least 3 non-whitespace characters",
        )
    query_vec = mock_embed(q)
    scored = []
    for adv, doc_vec in _ADVISORY_VECTORS:
        score = round(cosine_similarity(query_vec, doc_vec), 4)
        scored.append({"id": adv["id"], "title": adv["title"], "score": score})

    scored.sort(key=lambda item: (-item["score"], item["id"]))
    return [AdvisorySearchHit(**item) for item in scored[:top_k]]
