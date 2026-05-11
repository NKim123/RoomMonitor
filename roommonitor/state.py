from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterator

from .selector import Block


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class State:
    bookings: list[dict[str, Any]] = field(default_factory=list)
    last_poll_at: str | None = None
    failures: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "State":
        return cls(
            bookings=list(raw.get("bookings") or []),
            last_poll_at=raw.get("last_poll_at"),
            failures=list(raw.get("failures") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bookings": self.bookings,
            "last_poll_at": self.last_poll_at,
            "failures": self.failures,
        }

    def booked_dates(self) -> set[date]:
        dates: set[date] = set()
        for booking in self.bookings:
            try:
                dates.add(date.fromisoformat(str(booking["date"])))
            except (KeyError, ValueError):
                continue
        return dates

    def is_covered(self, day: date) -> bool:
        return day in self.booked_dates()

    def prune_before(self, today: date) -> None:
        self.bookings = [
            booking
            for booking in self.bookings
            if _parse_date(booking.get("date")) is not None
            and _parse_date(booking.get("date")) >= today
        ]

    def mark_polled(self, at: datetime | None = None) -> None:
        self.last_poll_at = iso_z(at or utc_now())

    def add_booking(self, day: date, block: Block, result: Any) -> None:
        if self.is_covered(day):
            return

        self.bookings.append(
            {
                "date": day.isoformat(),
                "sids": list(block.sids),
                "start": block.start.strftime("%H:%M"),
                "end": block.end.strftime("%H:%M"),
                "booked_at": iso_z(utc_now()),
                "confirmation_id": getattr(result, "confirmation_id", None),
                "confirmation_pending": bool(getattr(result, "confirmation_pending", False)),
                "cancel_url": getattr(result, "cancel_url", None),
            }
        )

    def add_failure(self, day: date, reason: str, at: datetime | None = None) -> None:
        self.failures.append(
            {
                "date": day.isoformat(),
                "reason": reason,
                "at": iso_z(at or utc_now()),
            }
        )
        self.failures = self.failures[-50:]

    def remove_booking(self, day: date) -> bool:
        original_count = len(self.bookings)
        self.bookings = [
            booking
            for booking in self.bookings
            if _parse_date(booking.get("date")) != day
        ]
        return len(self.bookings) != original_count

    def get_booking(self, day: date) -> dict[str, Any] | None:
        for booking in self.bookings:
            if _parse_date(booking.get("date")) == day:
                return booking
        return None


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock_path = path.with_suffix(path.suffix + ".lock")

    def load(self) -> State:
        if not self.path.exists():
            return State()
        with self.path.open("r", encoding="utf-8") as file:
            return State.from_dict(json.load(file))

    def save(self, state: State) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as file:
            json.dump(state.to_dict(), file, indent=2, sort_keys=True)
            file.write("\n")
        os.replace(tmp_path, self.path)

    @contextmanager
    def locked(self) -> Iterator[State]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                state = self.load()
                yield state
                self.save(state)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
