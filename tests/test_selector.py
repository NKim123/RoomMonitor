from datetime import date, datetime, time, timedelta
from unittest import TestCase

from roommonitor.selector import SelectionPreferences, Slot, hourly_slots, pick


class SelectorTests(TestCase):
    def test_earliest_picks_first_max_length_block(self):
        prefs = SelectionPreferences(time(13), time(21), 2, 4, "earliest")
        block = pick(hourly_slots("2026-05-15", 13, 18), prefs)

        self.assertIsNotNone(block)
        self.assertEqual(block.start.hour, 13)
        self.assertEqual(block.end.hour, 17)
        self.assertEqual(block.duration_hours, 4)

    def test_latest_picks_last_max_length_block(self):
        prefs = SelectionPreferences(time(13), time(21), 2, 4, "latest")
        block = pick(hourly_slots("2026-05-15", 13, 18), prefs)

        self.assertIsNotNone(block)
        self.assertEqual(block.start.hour, 14)
        self.assertEqual(block.end.hour, 18)

    def test_discards_runs_shorter_than_minimum(self):
        prefs = SelectionPreferences(time(13), time(21), 3, 4, "earliest")
        block = pick(hourly_slots("2026-05-15", 13, 15), prefs)

        self.assertIsNone(block)

    def test_longest_prefers_longer_run_then_earlier(self):
        prefs = SelectionPreferences(time(9), time(21), 2, 4, "longest")
        slots = hourly_slots("2026-05-15", 9, 11, sid_start=123456780, space_id="a")
        slots += hourly_slots("2026-05-15", 13, 17, sid_start=223456780, space_id="b")
        block = pick(slots, prefs)

        self.assertIsNotNone(block)
        self.assertEqual(block.start.hour, 13)
        self.assertEqual(block.duration_hours, 4)

    def test_midday_picks_block_centered_near_1500(self):
        prefs = SelectionPreferences(time(9), time(21), 2, 4, "midday")
        block = pick(hourly_slots("2026-05-15", 11, 18), prefs)

        self.assertIsNotNone(block)
        self.assertEqual(block.start.hour, 13)
        self.assertEqual(block.end.hour, 17)

    def test_half_hour_slots_are_ranked_by_elapsed_duration(self):
        prefs = SelectionPreferences(time(13), time(21), 2, 4, "earliest")
        day = date(2026, 5, 15)
        slots = []
        start = datetime.combine(day, time(13, 0))
        for index in range(8):
            slot_start = start + timedelta(minutes=30 * index)
            slots.append(
                Slot(
                    sid=f"grid:a:{index}",
                    start=slot_start,
                    end=slot_start + timedelta(minutes=30),
                    space_id="a",
                )
            )

        block = pick(slots, prefs)

        self.assertIsNotNone(block)
        self.assertEqual(block.start.hour, 13)
        self.assertEqual(block.end.hour, 17)
        self.assertEqual(block.duration_hours, 4)
