from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from roommonitor.selector import Block, hourly_slots
from roommonitor.state import StateStore


class StateTests(TestCase):
    def test_locked_store_persists_booking_and_prevents_duplicate_date(self):
        with TemporaryDirectory() as tmpdir:
            store = StateStore(Path(tmpdir) / "state.json")
            block = Block(tuple(hourly_slots("2026-05-15", 13, 15)))
            result = SimpleNamespace(
                confirmation_id="ABC123",
                confirmation_pending=False,
                cancel_url="https://umd.libcal.com/cancel/ABC123",
            )

            with store.locked() as state:
                state.add_booking(date(2026, 5, 15), block, result)
                state.add_booking(date(2026, 5, 15), block, result)

            loaded = store.load()
            self.assertEqual(len(loaded.bookings), 1)
            self.assertEqual(loaded.bookings[0]["confirmation_id"], "ABC123")
            self.assertEqual(loaded.bookings[0]["cancel_url"], "https://umd.libcal.com/cancel/ABC123")
            self.assertEqual(
                loaded.get_booking(date(2026, 5, 15))["cancel_url"],
                "https://umd.libcal.com/cancel/ABC123",
            )

    def test_prune_before_removes_past_bookings(self):
        with TemporaryDirectory() as tmpdir:
            store = StateStore(Path(tmpdir) / "state.json")
            result = SimpleNamespace(confirmation_id=None, confirmation_pending=False)

            with store.locked() as state:
                state.add_booking(
                    date(2026, 5, 10),
                    Block(tuple(hourly_slots("2026-05-10", 13, 15))),
                    result,
                )
                state.add_booking(
                    date(2026, 5, 12),
                    Block(tuple(hourly_slots("2026-05-12", 13, 15))),
                    result,
                )
                state.prune_before(date(2026, 5, 11))

            loaded = store.load()
            self.assertEqual({booking["date"] for booking in loaded.bookings}, {"2026-05-12"})
