from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from rich.console import Console

from roommonitor.config import AppConfig
from roommonitor.daemon import run_once
from roommonitor.libcal import BookingError
from roommonitor.selector import Block, hourly_slots
from roommonitor.state import StateStore


class FakeClient:
    def __init__(
        self,
        body: str,
        *,
        book_exception: Exception | None = None,
        confirmation_pending: bool = False,
    ):
        self.body = body
        self.book_exception = book_exception
        self.confirmation_pending = confirmation_pending
        self.fetches = []
        self.bookings = []

    def fetch_availability(self, day):
        self.fetches.append(day)
        return self.body

    def book(self, block, user, uid_field_name):
        self.bookings.append((block, user, uid_field_name))
        if self.book_exception:
            raise self.book_exception
        return SimpleNamespace(
            confirmation_id="CONFIRM",
            confirmation_pending=self.confirmation_pending,
        )


class DaemonTests(TestCase):
    def test_dry_run_selects_block_without_booking(self):
        with TemporaryDirectory() as tmpdir:
            config = _config(dry_run=True)
            store = StateStore(Path(tmpdir) / "state.json")
            client = FakeClient(_grid_body())

            result = run_once(
                config,
                store=store,
                client=client,
                today=date(2026, 5, 15),
                console=_quiet_console(),
            )

            self.assertEqual(result.dry_run_matches, 1)
            self.assertEqual(client.bookings, [])
            state = store.load()
            self.assertEqual(state.bookings, [])
            self.assertIsNotNone(state.last_poll_at)

    def test_covered_date_is_not_fetched_or_double_booked(self):
        with TemporaryDirectory() as tmpdir:
            config = _config(dry_run=False)
            store = StateStore(Path(tmpdir) / "state.json")
            result = SimpleNamespace(confirmation_id="EXISTING", confirmation_pending=False)
            with store.locked() as state:
                state.add_booking(
                    date(2026, 5, 15),
                    Block(tuple(hourly_slots("2026-05-15", 13, 15))),
                    result,
                )
            client = FakeClient(_grid_body())

            run_once(
                config,
                store=store,
                client=client,
                today=date(2026, 5, 15),
                console=_quiet_console(),
            )

            self.assertEqual(client.fetches, [])
            self.assertEqual(len(store.load().bookings), 1)

    def test_parse_failure_writes_debug_response(self):
        with TemporaryDirectory() as tmpdir:
            config = _config(dry_run=True)
            store = StateStore(Path(tmpdir) / "state.json")
            client = FakeClient('<a href="/reserve?sid=123456789">Book</a>')

            run_once(
                config,
                store=store,
                client=client,
                today=date(2026, 5, 15),
                console=_quiet_console(),
            )

            debug_file = Path(tmpdir) / "debug" / "availability-2026-05-15.html"
            self.assertTrue(debug_file.exists())
            self.assertIn("123456789", debug_file.read_text(encoding="utf-8"))
            self.assertEqual(len(store.load().failures), 1)

    def test_live_booking_failure_stops_after_one_post_attempt(self):
        with TemporaryDirectory() as tmpdir:
            config = _config(dry_run=False, days_ahead=1)
            store = StateStore(Path(tmpdir) / "state.json")
            client = FakeClient(_grid_body(), book_exception=BookingError("nope"))

            result = run_once(
                config,
                store=store,
                client=client,
                today=date(2026, 5, 15),
                console=_quiet_console(),
            )

            self.assertEqual(result.live_attempts, 1)
            self.assertEqual(result.live_posts, 0)
            self.assertEqual(len(client.bookings), 1)
            self.assertEqual(client.fetches, [date(2026, 5, 15)])

    def test_confirmation_pending_is_stored_in_booking_state(self):
        with TemporaryDirectory() as tmpdir:
            config = _config(dry_run=False)
            store = StateStore(Path(tmpdir) / "state.json")
            client = FakeClient(_legacy_body(), confirmation_pending=True)

            result = run_once(
                config,
                store=store,
                client=client,
                today=date(2026, 5, 15),
                console=_quiet_console(),
            )

            self.assertEqual(result.live_posts, 1)
            booking = store.load().get_booking(date(2026, 5, 15))
            self.assertIsNotNone(booking)
            self.assertTrue(booking["confirmation_pending"])


def _config(*, dry_run: bool, days_ahead: int = 0) -> AppConfig:
    return AppConfig.model_validate(
        {
            "user": {
                "name": "Noah Kim",
                "email": "noahkim@umd.edu",
                "uid": "123456789",
            },
            "preferences": {
                "days_ahead": days_ahead,
                "time_window_start": "13:00",
                "time_window_end": "21:00",
                "duration_min_hours": 2,
                "duration_max_hours": 4,
                "selection_strategy": "earliest",
            },
            "daemon": {
                "poll_interval_seconds": 300,
                "jitter_seconds": 60,
                "dry_run": dry_run,
            },
            "libcal": {"uid_field_name": "q1234"},
        }
    )


def _grid_body() -> str:
    return """
    {"slots": [
      {"start": "2026-05-15 13:00:00", "end": "2026-05-15 13:30:00", "itemId": 1, "checksum": "a"},
      {"start": "2026-05-15 13:30:00", "end": "2026-05-15 14:00:00", "itemId": 1, "checksum": "b"},
      {"start": "2026-05-15 14:00:00", "end": "2026-05-15 14:30:00", "itemId": 1, "checksum": "c"},
      {"start": "2026-05-15 14:30:00", "end": "2026-05-15 15:00:00", "itemId": 1, "checksum": "d"}
    ]}
    """


def _legacy_body() -> str:
    return """
    <div data-room-id="carrel-1">
      <a href="/reserve?sid=123456789" data-start="2026-05-15 13:00:00" data-end="2026-05-15 14:00:00">Book</a>
      <a href="/reserve?sid=123456790" data-start="2026-05-15 14:00:00" data-end="2026-05-15 15:00:00">Book</a>
    </div>
    """


def _quiet_console() -> Console:
    return Console(file=StringIO(), force_terminal=False)
