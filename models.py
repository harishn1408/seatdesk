"""SQLAlchemy 2.x ORM models for SeatDesk inventory, bookings, and ledger."""
from sqlalchemy import CheckConstraint, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('passenger', 'operator', 'conductor')", name="ck_users_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="passenger", server_default="passenger", index=True
    )


class Route(Base):
    __tablename__ = "routes"
    __table_args__ = (
        CheckConstraint("distance_km > 0", name="ck_routes_distance_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    origin: Mapped[str] = mapped_column(String(50), nullable=False)
    destination: Mapped[str] = mapped_column(String(50), nullable=False)
    distance_km: Mapped[int] = mapped_column(Integer, nullable=False)


class Trip(Base):
    __tablename__ = "trips"
    __table_args__ = (
        CheckConstraint("fare_inr > 0", name="ck_trips_fare_positive"),
        CheckConstraint("total_seats > 0", name="ck_trips_total_seats_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    route_id: Mapped[int] = mapped_column(ForeignKey("routes.id"), nullable=False, index=True)
    operator: Mapped[str] = mapped_column(String(50), nullable=False)
    departure_at: Mapped[str] = mapped_column(String(19), nullable=False, index=True)
    bus_type: Mapped[str] = mapped_column(String(20), nullable=False)
    fare_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    total_seats: Mapped[int] = mapped_column(Integer, nullable=False)

    route: Mapped["Route"] = relationship("Route")


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("seats >= 1 AND seats <= 6", name="ck_bookings_seats_range"),
        CheckConstraint("amount_inr >= 0", name="ck_bookings_amount_non_negative"),
        CheckConstraint(
            "status IN ('held', 'confirmed', 'boarded', 'completed', 'cancelled')",
            name="ck_bookings_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id"), nullable=False, index=True)
    passenger_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    seats: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="held", server_default="held", index=True
    )
    created_at: Mapped[str] = mapped_column(String(19), nullable=False, index=True)

    trip: Mapped["Trip"] = relationship("Trip")


class LedgerEntry(Base):
    __tablename__ = "ledger"
    __table_args__ = (
        CheckConstraint("entry_type IN ('charge', 'refund')", name="ck_ledger_entry_type"),
        CheckConstraint("amount_inr >= 0", name="ck_ledger_amount_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), nullable=False, index=True)
    entry_type: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    amount_inr: Mapped[int] = mapped_column(Integer, nullable=False)
