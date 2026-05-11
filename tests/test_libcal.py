from types import SimpleNamespace
from unittest import TestCase

import httpx

from roommonitor.libcal import (
    BookingError,
    GridSlotRef,
    LibCalClient,
    build_spaces_add_payload,
    build_spaces_update_payload,
    form_encoded,
    form_items,
    is_grid_block,
    parse_curl_form,
    parse_sids,
)
from roommonitor.selector import Block


class LibCalParserTests(TestCase):
    def test_parse_grid_slots_keeps_only_available_slots(self):
        raw = """
        {
          "slots": [
            {
              "start": "2026-05-15 13:00:00",
              "end": "2026-05-15 13:30:00",
              "itemId": 86403,
              "checksum": "abc"
            },
            {
              "start": "2026-05-15 13:30:00",
              "end": "2026-05-15 14:00:00",
              "itemId": 86403,
              "checksum": "def",
              "className": "s-lc-eq-checkout"
            }
          ]
        }
        """

        slots = parse_sids(raw)

        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].space_id, "86403")
        self.assertEqual(slots[0].start.hour, 13)
        self.assertTrue(slots[0].sid.startswith("grid:86403:abc"))
        self.assertEqual(GridSlotRef.decode(slots[0].sid).item_id, "86403")

    def test_spaces_booking_uses_verified_three_step_flow(self):
        raw = """
        {"slots": [{
          "start": "2026-05-15 13:00:00",
          "end": "2026-05-15 13:30:00",
          "itemId": 86403,
          "checksum": "abc"
        }]}
        """
        block = Block(tuple(parse_sids(raw)))
        user = SimpleNamespace(name="Noah Kim", email="noahkim@umd.edu", uid="123456789")
        calls = []

        def handler(request):
            calls.append((request.url.path, request.content.decode()))
            if request.url.path == "/spaces/availability/booking/add":
                return httpx.Response(
                    200,
                    json={
                        "bookings": [
                            {
                                "id": 1,
                                "eid": 86403,
                                "seat_id": 0,
                                "gid": 23067,
                                "lid": 2552,
                                "start": "2026-05-15 13:00:00",
                                "end": "2026-05-15 13:30:00",
                                "checksum": "pending-checksum",
                                "options": ["2026-05-15 13:30:00"],
                                "optionChecksums": ["duration-checksum"],
                            }
                        ]
                    },
                )
            if request.url.path == "/ajax/space/times":
                return httpx.Response(
                    200,
                    json={
                        "html": """
                        <form id="s-lc-eq-bform" action="/ajax/space/book">
                          <input type="hidden" name="session" value="session-1">
                          <input name="fname">
                          <input name="lname">
                          <input name="email">
                          <input name="q16114">
                          <div class="s-input-hp"><input name="E-mail"></div>
                        </form>
                        """
                    },
                )
            if request.url.path == "/ajax/space/book":
                body = request.content.decode()
                self.assertIn("fname=Noah", body)
                self.assertIn("lname=Kim", body)
                self.assertIn("q16114=123456789", body)
                self.assertIn("bookings=", body)
                self.assertNotIn("E-mail", body)
                return httpx.Response(
                    200,
                    json={
                        "bookId": "SPACE123",
                        "html": "<h1>Booking Confirmed</h1>",
                        "bookingCost": 0,
                    },
                )
            return httpx.Response(404)

        http = httpx.Client(transport=httpx.MockTransport(handler))
        result = LibCalClient(http=http).book(block, user, "q16114")

        self.assertEqual(
            [path for path, _body in calls],
            ["/spaces/availability/booking/add", "/ajax/space/times", "/ajax/space/book"],
        )
        self.assertEqual(result.confirmation_id, "SPACE123")
        self.assertFalse(result.confirmation_pending)

    def test_spaces_add_payload_matches_current_grid_flow_shape(self):
        raw = """
        {"slots": [
          {"start": "2026-05-15 13:00:00", "end": "2026-05-15 13:30:00", "itemId": 86403, "checksum": "abc"},
          {"start": "2026-05-15 13:30:00", "end": "2026-05-15 14:00:00", "itemId": 86403, "checksum": "def"}
        ]}
        """
        block = Block(tuple(parse_sids(raw)))

        payload = build_spaces_add_payload(block)
        items = form_items(payload)

        self.assertTrue(is_grid_block(block))
        self.assertEqual(payload["add"]["eid"], "86403")
        self.assertEqual(payload["add"]["start"], "2026-05-15 13:00:00")
        self.assertEqual(payload["add"]["checksum"], "abc")
        self.assertIn(("add[eid]", "86403"), items)
        self.assertIn(("bookings", "[]"), items)
        self.assertIn("add%5Beid%5D=86403", form_encoded(payload))

    def test_spaces_update_payload_uses_pending_booking_option_checksum(self):
        raw = """
        {"slots": [{
          "start": "2026-05-15 13:00:00",
          "end": "2026-05-15 13:30:00",
          "itemId": 86403,
          "checksum": "abc"
        }]}
        """
        block = Block(tuple(parse_sids(raw)))

        payload = build_spaces_update_payload(
            {"id": 42},
            end=block.end,
            option_checksum="duration-checksum",
        )
        items = form_items(payload)

        self.assertEqual(payload["update"]["id"], "42")
        self.assertEqual(payload["update"]["end"], "2026-05-15 13:30:00")
        self.assertIn(("update[checksum]", "duration-checksum"), items)

    def test_legacy_booking_posts_expected_payload(self):
        captured = {}

        def handler(request):
            captured["url"] = str(request.url)
            captured["body"] = request.content.decode()
            return httpx.Response(
                200,
                text=(
                    "Reservation confirmed. Confirmation ABC123 "
                    '<a href="/cancel/ABC123">Cancel booking</a>'
                ),
            )

        http = httpx.Client(transport=httpx.MockTransport(handler))
        block = Block(tuple(parse_sids(_legacy_html())))
        user = SimpleNamespace(name="Noah Kim", email="noahkim@umd.edu", uid="123456789")

        client = LibCalClient(http=http)
        result = client.book(block, user, "q1234")

        self.assertIn("m=booking_full", captured["url"])
        self.assertIn("sid=123456789%7C123456790", captured["body"])
        self.assertIn("gid=23067", captured["body"])
        self.assertIn("name=Noah+Kim", captured["body"])
        self.assertIn("email=noahkim%40umd.edu", captured["body"])
        self.assertIn("nick=noahkim", captured["body"])
        self.assertIn("q1234=123456789", captured["body"])
        self.assertEqual(result.confirmation_id, "ABC123")
        self.assertEqual(result.cancel_url, "https://umd.libcal.com/cancel/ABC123")

    def test_parse_curl_form_identifies_uid_field_candidate(self):
        captured = parse_curl_form(
            "curl 'https://umd.libcal.com/ajax/space/book' "
            "-H 'content-type: application/x-www-form-urlencoded' "
            "--data-raw 'fname=Noah&lname=Kim&q16114=123456789&email=n%40umd.edu'"
        )

        self.assertEqual(captured.method, "POST")
        self.assertEqual(captured.endpoint, "/ajax/space/book")
        self.assertEqual(captured.fields["q16114"], "123456789")
        self.assertEqual(captured.uid_field_candidates, ("q16114",))


def _legacy_html() -> str:
    return """
    <div data-room-id="carrel-1">
      <a href="/reserve?sid=123456789" data-start="2026-05-15 13:00:00" data-end="2026-05-15 14:00:00">Book</a>
      <a href="/reserve?sid=123456790" data-start="2026-05-15 14:00:00" data-end="2026-05-15 15:00:00">Book</a>
    </div>
    """
