"""LibCal integration for UMD McKeldin 4-hour carrels.

Verification status: UMD's public page currently serves the newer LibCal Spaces
flow. Availability is fetched with ``POST /spaces/availability/grid`` and comes
back as JSON half-hour grid entries with ``itemId`` and ``checksum``. The older
``process_roombookings.php?m=calscroll`` HTML flow from the plan is still kept
as a fallback parser because some LibCal instances use it.

Live Spaces booking was verified on May 11, 2026. The current flow is:
``/spaces/availability/booking/add`` to create a pending hold,
``/ajax/space/times`` to fetch the booking form, then ``/ajax/space/book`` with
``session``, name/email fields, UID field ``q16114``, compact JSON ``bookings``,
``returnUrl``, ``pickupHolds``, and ``method``. The generated form includes a
JavaScript-removed honeypot field; do not submit that field. The older
``process_roombookings.php?m=booking_full`` path remains implemented for legacy
9-digit SID fragments.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

import httpx
from selectolax.parser import HTMLParser, Node

from .selector import Block, Slot

BASE_URL = "https://umd.libcal.com"
BOOKING_PATH = "/process_roombookings.php"
GRID_AVAILABILITY_PATH = "/spaces/availability/grid"
SPACES_BOOKING_ADD_PATH = "/spaces/availability/booking/add"
SPACES_TIMES_PATH = "/ajax/space/times"
SPACES_BOOK_PATH = "/ajax/space/book"
SPACES_CREATE_CART_PATH = "/ajax/space/createcart"
DEFAULT_GID = "23067"
DEFAULT_LID = "2552"
GRID_SID_PREFIX = "grid:"
SID_RE = re.compile(r"(?<!\d)(\d{9})(?!\d)")
ISO_DATETIME_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[ T](?P<time>\d{1,2}:\d{2})(?::\d{2})?"
)
TIME_RANGE_RE = re.compile(
    r"(?P<start>\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?)"
    r"\s*(?:-|–|—|to)\s*"
    r"(?P<end>\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?)",
    re.IGNORECASE,
)
FIELD_START_KEYS = (
    "data-start",
    "data-start-time",
    "data-from",
    "data-begin",
    "start",
)
FIELD_END_KEYS = (
    "data-end",
    "data-end-time",
    "data-to",
    "data-finish",
    "end",
)
SPACE_ID_KEYS = (
    "data-room-id",
    "data-space-id",
    "data-resource-id",
    "data-item-id",
    "data-eid",
    "data-iid",
    "data-room",
    "data-space",
)


class LibCalError(RuntimeError):
    pass


class RateLimitError(LibCalError):
    def __init__(self, message: str, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class NetworkError(LibCalError):
    pass


class ParseError(LibCalError):
    pass


class BookingError(LibCalError):
    pass


@dataclass(frozen=True)
class BookingResult:
    confirmation_id: str | None
    confirmation_pending: bool = False
    cancel_url: str | None = None
    response_summary: str = ""


@dataclass(frozen=True)
class CapturedCurl:
    method: str
    url: str
    headers: dict[str, str]
    fields: dict[str, str]

    @property
    def endpoint(self) -> str:
        parsed = urlparse(self.url)
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")

    @property
    def uid_field_candidates(self) -> tuple[str, ...]:
        return tuple(
            name
            for name, value in self.fields.items()
            if re.fullmatch(r"q\d+", name) and re.fullmatch(r"\d{9}", value)
        )


@dataclass(frozen=True)
class GridSlotRef:
    item_id: str
    checksum: str
    start: datetime

    def encode(self) -> str:
        return f"{GRID_SID_PREFIX}{self.item_id}:{self.checksum}:{self.start:%Y%m%d%H%M}"

    @classmethod
    def decode(cls, sid: str) -> "GridSlotRef":
        if not sid.startswith(GRID_SID_PREFIX):
            raise ValueError("not a LibCal Spaces grid SID")
        parts = sid[len(GRID_SID_PREFIX) :].split(":", 2)
        if len(parts) != 3:
            raise ValueError("malformed LibCal Spaces grid SID")
        item_id, checksum, start_key = parts
        if not item_id or not checksum:
            raise ValueError("malformed LibCal Spaces grid SID")
        try:
            start = datetime.strptime(start_key, "%Y%m%d%H%M")
        except ValueError as exc:
            raise ValueError("malformed LibCal Spaces grid SID start time") from exc
        return cls(item_id=item_id, checksum=checksum, start=start)


class LibCalClient:
    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        gid: str = DEFAULT_GID,
        lid: str = DEFAULT_LID,
        page_size: int = 100,
        http: httpx.Client | None = None,
        timeout_seconds: float = 15.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.gid = gid
        self.lid = lid
        self.page_size = page_size
        self._owns_http = http is None
        self.http = http or httpx.Client(http2=True, timeout=timeout_seconds)

    def __enter__(self) -> "LibCalClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def fetch_availability(self, day: date) -> str:
        try:
            return self._fetch_grid_availability(day)
        except RateLimitError:
            raise
        except LibCalError:
            return self._fetch_legacy_availability(day)

    def _fetch_grid_availability(self, day: date) -> str:
        end_day = day + timedelta(days=1)
        payload = {
            "lid": self.lid,
            "gid": self.gid,
            "eid": "-1",
            "seat": "0",
            "seatId": "0",
            "zone": "0",
            "filters": "[]",
            "start": day.isoformat(),
            "end": end_day.isoformat(),
            "bookings": "[]",
            "pageIndex": "0",
            "pageSize": str(self.page_size),
        }
        try:
            response = self.http.post(
                self._url(GRID_AVAILABILITY_PATH),
                data=payload,
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{self.base_url}/reserve/carrels-4hr",
                },
            )
        except httpx.HTTPError as exc:
            raise NetworkError(f"availability grid request failed: {exc}") from exc

        _raise_for_status(response, "availability grid", error_cls=NetworkError)
        return response.text

    def _fetch_legacy_availability(self, day: date) -> str:
        try:
            response = self.http.get(
                self._url(BOOKING_PATH),
                params={
                    "m": "calscroll",
                    "lid": self.lid,
                    "gid": self.gid,
                    "date": day.isoformat(),
                },
            )
        except httpx.HTTPError as exc:
            raise NetworkError(f"availability request failed: {exc}") from exc

        _raise_for_status(response, "availability", error_cls=NetworkError)
        return response.text

    def book(self, block: Block, user: Any, uid_field_name: str) -> BookingResult:
        uid_field_name = uid_field_name.strip()
        if not uid_field_name:
            raise BookingError(
                "live booking requires [libcal].uid_field_name from a captured LibCal POST"
            )
        if is_grid_block(block):
            return self._book_spaces(block, user, uid_field_name)
        if any(SID_RE.fullmatch(sid) is None for sid in block.sids):
            raise BookingError("legacy live booking requires 9-digit LibCal SIDs")

        payload = {
            "sid": block.sid_pipe,
            "gid": self.gid,
            "name": user.name,
            "email": user.email,
            "nick": _default_nick(user.email),
            "tc": "done",
            "qcount": "0",
            "fid": "0",
            uid_field_name: user.uid,
        }

        try:
            response = self.http.post(
                self._url(BOOKING_PATH),
                params={"m": "booking_full"},
                data=payload,
            )
        except httpx.HTTPError as exc:
            raise NetworkError(f"booking request failed: {exc}") from exc

        _raise_for_status(response, "booking")
        text = response.text
        if _looks_like_booking_error(text):
            raise BookingError(_summarize_response(text))

        return BookingResult(
            confirmation_id=_extract_confirmation_id(text),
            confirmation_pending=_looks_confirmation_pending(text),
            cancel_url=_extract_cancel_url(text, self.base_url),
            response_summary=_summarize_response(text),
        )

    def _url(self, path: str) -> str:
        return urljoin(f"{self.base_url}/", path.lstrip("/"))

    def _book_spaces(self, block: Block, user: Any, uid_field_name: str) -> BookingResult:
        add_response = self.http.post(
            self._url(SPACES_BOOKING_ADD_PATH),
            content=form_encoded(
                build_spaces_add_payload(block, lid=self.lid, gid=self.gid)
            ),
            headers=self._spaces_headers(),
        )
        _raise_for_status(add_response, "Spaces booking add")
        add_data = _json_response(add_response, "Spaces booking add")
        if add_data.get("error"):
            raise BookingError(str(add_data["error"]))
        bookings = add_data.get("bookings") or []
        if not bookings:
            raise BookingError("LibCal did not return a pending booking")

        pending = bookings[0]
        if _parse_libcal_datetime(str(pending.get("end"))) != block.end:
            pending = self._update_spaces_booking_end(pending, block.end)

        prepared_bookings = [_prepare_spaces_booking(pending)]
        times_response = self.http.post(
            self._url(SPACES_TIMES_PATH),
            content=form_encoded(
                {
                    "patron": "",
                    "patronHash": "",
                    "returnUrl": self._return_url(),
                    "bookings": prepared_bookings,
                    "method": "11",
                }
            ),
            headers=self._spaces_headers(),
        )
        _raise_for_status(times_response, "Spaces booking form")
        times_data = _json_response(times_response, "Spaces booking form")
        form_html = str(times_data.get("html") or "")
        session, detected_uid_field = _extract_spaces_form_fields(form_html)
        if detected_uid_field != uid_field_name:
            raise BookingError(
                f"configured uid_field_name {uid_field_name!r} does not match LibCal form field "
                f"{detected_uid_field!r}"
            )

        first_name, last_name = _split_name(user.name)
        final_payload = {
            "session": session,
            "fname": first_name,
            "lname": last_name,
            "email": user.email,
            uid_field_name: user.uid,
            "bookings": json.dumps(prepared_bookings, separators=(",", ":")),
            "returnUrl": self._return_url(),
            "pickupHolds": "",
            "method": "11",
        }
        final_response = self.http.post(
            self._url(SPACES_BOOK_PATH),
            content=form_encoded(final_payload),
            headers=self._spaces_headers(),
        )
        _raise_for_status(final_response, "Spaces booking")
        final_data = _json_response(final_response, "Spaces booking")
        if final_data.get("error"):
            raise BookingError(_summarize_response(str(final_data["error"])))

        html = str(final_data.get("html") or "")
        summary = _summarize_response(html or final_response.text)
        if "booking confirmed" not in summary.lower() and "bookId" not in final_data:
            raise BookingError(f"LibCal booking response did not confirm success: {summary}")

        return BookingResult(
            confirmation_id=str(final_data.get("bookId") or _extract_confirmation_id(html) or ""),
            confirmation_pending=_looks_confirmation_pending(html),
            cancel_url=_extract_cancel_url(html, self.base_url),
            response_summary=summary,
        )

    def _update_spaces_booking_end(self, pending: dict[str, Any], end: datetime) -> dict[str, Any]:
        options = [str(option) for option in pending.get("options") or []]
        checksums = [str(checksum) for checksum in pending.get("optionChecksums") or []]
        end_text = _format_php_datetime(end)
        try:
            option_index = options.index(end_text)
        except ValueError as exc:
            raise BookingError(f"LibCal did not offer requested end time {end_text}") from exc
        if option_index >= len(checksums):
            raise BookingError(f"LibCal did not return a checksum for end time {end_text}")

        response = self.http.post(
            self._url(SPACES_BOOKING_ADD_PATH),
            content=form_encoded(
                build_spaces_update_payload(
                    pending,
                    end=end,
                    option_checksum=checksums[option_index],
                    lid=self.lid,
                    gid=self.gid,
                    view_start=_parse_libcal_datetime(str(pending["start"])).date(),
                    bookings=[_prepare_spaces_booking(pending)],
                )
            ),
            headers=self._spaces_headers(),
        )
        _raise_for_status(response, "Spaces booking update")
        data = _json_response(response, "Spaces booking update")
        if data.get("error"):
            raise BookingError(str(data["error"]))
        bookings = data.get("bookings") or []
        if not bookings:
            raise BookingError("LibCal did not return the updated pending booking")
        return bookings[0]

    def _spaces_headers(self) -> dict[str, str]:
        return {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base_url}{self._return_url()}",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }

    def _return_url(self) -> str:
        return "/reserve/carrels-4hr"


def parse_sids(html: str, day: date | None = None) -> list[Slot]:
    stripped = html.lstrip()
    if stripped.startswith("{"):
        return parse_grid_slots(stripped)

    tree = HTMLParser(html)
    slots: list[Slot] = []
    seen: set[tuple[str, datetime, datetime]] = set()
    sid_candidates = 0

    for node in tree.css("a"):
        sid = _extract_sid(_node_values(node))
        if sid is None:
            continue
        sid_candidates += 1

        start, end = _extract_start_end(node, day)
        if start is None or end is None:
            continue

        key = (sid, start, end)
        if key in seen:
            continue
        seen.add(key)
        slots.append(
            Slot(
                sid=sid,
                start=start,
                end=end,
                space_id=_extract_space_id(node),
                label=_extract_label(node),
            )
        )

    if sid_candidates and not slots:
        raise ParseError("found LibCal SID links but could not parse their times")

    return sorted(slots, key=lambda slot: (slot.start, slot.space_id or "", slot.sid))


def parse_grid_slots(raw_json: str) -> list[Slot]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ParseError(f"availability grid returned invalid JSON: {exc}") from exc

    slots: list[Slot] = []
    for item in data.get("slots", []):
        if item.get("className"):
            continue
        start = _first_datetime(item.get("start"), None)
        end = _first_datetime(item.get("end"), None)
        checksum = item.get("checksum")
        item_id = item.get("itemId")
        if start is None or end is None or not checksum or item_id is None:
            continue
        start, end = _normalize_range(start, end)
        slots.append(
            Slot(
                sid=GridSlotRef(
                    item_id=str(item_id),
                    checksum=str(checksum),
                    start=start,
                ).encode(),
                start=start,
                end=end,
                space_id=str(item_id),
                label=str(item_id),
            )
        )

    return sorted(slots, key=lambda slot: (slot.start, slot.space_id or "", slot.sid))


def is_grid_sid(sid: str) -> bool:
    try:
        GridSlotRef.decode(sid)
    except ValueError:
        return False
    return True


def is_grid_block(block: Block) -> bool:
    return all(is_grid_sid(sid) for sid in block.sids)


def build_spaces_add_payload(
    block: Block,
    *,
    lid: str = DEFAULT_LID,
    gid: str = DEFAULT_GID,
    view_start: date | None = None,
    view_end: date | None = None,
    bookings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the current LibCal Spaces pending-booking payload.

    This is the non-final step posted by the browser to
    ``/spaces/availability/booking/add``. It is safe to unit-test locally, but
    sending it to LibCal may create a temporary hold and should only happen with
    explicit user approval.
    """

    refs = [GridSlotRef.decode(slot.sid) for slot in block.slots]
    item_ids = {ref.item_id for ref in refs}
    if len(item_ids) != 1:
        raise BookingError("LibCal Spaces blocks must use one room/item")

    range_start = view_start or block.start.date()
    range_end = view_end or (range_start + timedelta(days=1))
    first = refs[0]
    return {
        "add": {
            "eid": first.item_id,
            "seat_id": "0",
            "gid": str(gid),
            "lid": str(lid),
            "start": _format_php_datetime(block.start),
            "checksum": first.checksum,
        },
        "lid": str(lid),
        "gid": str(gid),
        "start": range_start.isoformat(),
        "end": range_end.isoformat(),
        "bookings": bookings or [],
    }


def build_spaces_update_payload(
    booking: dict[str, Any],
    *,
    end: datetime,
    option_checksum: str,
    lid: str = DEFAULT_LID,
    gid: str = DEFAULT_GID,
    view_start: date | None = None,
    view_end: date | None = None,
    bookings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    booking_id = booking.get("id")
    if booking_id is None:
        raise BookingError("LibCal Spaces update requires a pending booking id")

    range_start = view_start or end.date()
    range_end = view_end or (range_start + timedelta(days=1))
    return {
        "update": {
            "id": str(booking_id),
            "checksum": option_checksum,
            "end": _format_php_datetime(end),
        },
        "lid": str(lid),
        "gid": str(gid),
        "start": range_start.isoformat(),
        "end": range_end.isoformat(),
        "bookings": bookings or [],
    }


def _prepare_spaces_booking(booking: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": booking["id"],
        "eid": booking["eid"],
        "seat_id": booking["seat_id"],
        "gid": booking["gid"],
        "lid": booking["lid"],
        "start": booking["start"],
        "end": booking["end"],
        "checksum": booking["checksum"],
    }


def form_items(payload: dict[str, Any]) -> list[tuple[str, str]]:
    return list(_flatten_form_items("", payload))


def form_encoded(payload: dict[str, Any]) -> str:
    return urlencode(form_items(payload))


def parse_curl_form(command: str) -> CapturedCurl:
    """Parse a DevTools "Copy as cURL" command for non-network inspection."""

    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise ParseError(f"could not parse cURL command: {exc}") from exc

    if not tokens or tokens[0] != "curl":
        raise ParseError("expected a command beginning with curl")

    method = "GET"
    url = ""
    headers: dict[str, str] = {}
    data_parts: list[str] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in ("-X", "--request") and index + 1 < len(tokens):
            method = tokens[index + 1].upper()
            index += 2
        elif token in ("-H", "--header") and index + 1 < len(tokens):
            name, _, value = tokens[index + 1].partition(":")
            if name and value:
                headers[name.strip()] = value.strip()
            index += 2
        elif token in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--form") and index + 1 < len(tokens):
            data_parts.append(tokens[index + 1])
            if method == "GET":
                method = "POST"
            index += 2
        elif token.startswith("http://") or token.startswith("https://"):
            url = token
            index += 1
        elif token == "--url" and index + 1 < len(tokens):
            url = tokens[index + 1]
            index += 2
        else:
            index += 1

    if not url:
        raise ParseError("could not find URL in cURL command")

    fields: dict[str, str] = {}
    for key, value in parse_qsl("&".join(data_parts), keep_blank_values=True):
        fields[key] = value

    return CapturedCurl(method=method, url=url, headers=headers, fields=fields)


def _raise_for_status(
    response: httpx.Response,
    action: str,
    *,
    error_cls: type[LibCalError] = BookingError,
) -> None:
    if response.status_code == 429 or response.status_code >= 500:
        retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
        raise RateLimitError(
            f"LibCal {action} returned HTTP {response.status_code}",
            retry_after_seconds=retry_after,
        )
    if response.status_code >= 400:
        raise error_cls(
            f"LibCal {action} returned HTTP {response.status_code}: "
            f"{_summarize_response(response.text)}"
        )


def _retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    if value.isdigit():
        return int(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0, int((retry_at - datetime.now(UTC)).total_seconds()))


def _extract_sid(values: Iterable[str]) -> str | None:
    for value in values:
        match = SID_RE.search(value)
        if match:
            return match.group(1)
    return None


def _extract_start_end(node: Node, fallback_day: date | None) -> tuple[datetime | None, datetime | None]:
    attrs = node.attributes
    start_dt = _first_not_none(
        _first_datetime(attrs.get(key), fallback_day) for key in FIELD_START_KEYS
    )
    end_dt = _first_not_none(
        _first_datetime(attrs.get(key), fallback_day) for key in FIELD_END_KEYS
    )
    if start_dt is not None and end_dt is not None:
        return _normalize_range(start_dt, end_dt)

    for value in _node_context_values(node):
        parsed = _parse_datetime_range(value, fallback_day)
        if parsed != (None, None):
            return parsed

    return None, None


def _first_not_none(values: Iterable[datetime | None]) -> datetime | None:
    for value in values:
        if value is not None:
            return value
    return None


def _node_values(node: Node) -> list[str]:
    values = [node.text(separator=" ", strip=True)]
    values.extend(str(value) for value in node.attributes.values())
    return values


def _node_context_values(node: Node) -> list[str]:
    values = _node_values(node)
    parent = node.parent
    for _ in range(2):
        if parent is None:
            break
        values.append(parent.text(separator=" ", strip=True))
        values.extend(str(value) for value in parent.attributes.values())
        parent = parent.parent
    return values


def _extract_space_id(node: Node) -> str | None:
    current: Node | None = node
    for _ in range(3):
        if current is None:
            return None
        for key in SPACE_ID_KEYS:
            value = current.attributes.get(key)
            if value:
                return str(value)
        current = current.parent
    return None


def _extract_label(node: Node) -> str | None:
    for key in ("aria-label", "title"):
        value = node.attributes.get(key)
        if value:
            return str(value).strip()
    text = node.text(separator=" ", strip=True)
    return text or None


def _first_datetime(value: str | None, fallback_day: date | None) -> datetime | None:
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None

    timestamp = _parse_timestamp(value)
    if timestamp is not None:
        return timestamp

    iso_match = ISO_DATETIME_RE.search(value)
    if iso_match:
        return datetime.fromisoformat(f"{iso_match.group('date')}T{iso_match.group('time')}")

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass

    parsed_time = _parse_clock_time(value)
    if parsed_time and fallback_day:
        return datetime.combine(fallback_day, parsed_time)

    return None


def _parse_libcal_datetime(value: str) -> datetime:
    parsed = _first_datetime(value, None)
    if parsed is None:
        raise BookingError(f"could not parse LibCal datetime {value!r}")
    return parsed


def _parse_datetime_range(value: str, fallback_day: date | None) -> tuple[datetime | None, datetime | None]:
    iso_values = list(ISO_DATETIME_RE.finditer(value))
    if len(iso_values) >= 2:
        start = datetime.fromisoformat(
            f"{iso_values[0].group('date')}T{iso_values[0].group('time')}"
        )
        end = datetime.fromisoformat(f"{iso_values[1].group('date')}T{iso_values[1].group('time')}")
        return _normalize_range(start, end)

    if fallback_day is None:
        return None, None

    match = TIME_RANGE_RE.search(value)
    if not match:
        return None, None

    start_time = _parse_clock_time(match.group("start"), default_suffix=_suffix(match.group("end")))
    end_time = _parse_clock_time(match.group("end"))
    if start_time is None or end_time is None:
        return None, None

    return _normalize_range(
        datetime.combine(fallback_day, start_time),
        datetime.combine(fallback_day, end_time),
    )


def _normalize_range(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    if end <= start:
        end = end + timedelta(days=1)
    return start, end


def _parse_timestamp(value: str) -> datetime | None:
    if not re.fullmatch(r"\d{10,13}", value):
        return None
    timestamp = int(value)
    if len(value) == 13:
        timestamp = timestamp // 1000
    return datetime.fromtimestamp(timestamp)


def _parse_clock_time(value: str, default_suffix: str | None = None) -> time | None:
    normalized = value.strip().lower().replace(".", "")
    normalized = re.sub(r"\s+", "", normalized)
    suffix = _suffix(normalized) or default_suffix
    normalized = re.sub(r"(am|pm)$", "", normalized)

    match = re.fullmatch(r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?", normalized)
    if not match:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute") or "0")
    if suffix == "pm" and hour != 12:
        hour += 12
    elif suffix == "am" and hour == 12:
        hour = 0

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


def _suffix(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.lower().replace(".", "")
    if "am" in normalized:
        return "am"
    if "pm" in normalized:
        return "pm"
    return None


def _format_php_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _flatten_form_items(prefix: str, value: Any):
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}[{key}]" if prefix else str(key)
            yield from _flatten_form_items(child_prefix, child)
    elif isinstance(value, list):
        if not value and prefix:
            yield prefix, "[]"
        for index, child in enumerate(value):
            child_prefix = f"{prefix}[{index}]"
            yield from _flatten_form_items(child_prefix, child)
    elif value is not None:
        yield prefix, str(value)


def _json_response(response: httpx.Response, action: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise BookingError(f"LibCal {action} returned non-JSON response: {response.text[:200]}") from exc
    if not isinstance(data, dict):
        raise BookingError(f"LibCal {action} returned unexpected JSON shape")
    return data


def _extract_spaces_form_fields(html: str) -> tuple[str, str]:
    tree = HTMLParser(html)
    session_node = tree.css_first('form#s-lc-eq-bform input[name="session"]')
    if session_node is None:
        raise BookingError("LibCal booking form did not include a session field")
    session = session_node.attributes.get("value")
    if not session:
        raise BookingError("LibCal booking form session field was blank")

    for node in tree.css('form#s-lc-eq-bform input[name]'):
        name = node.attributes.get("name", "")
        if re.fullmatch(r"q\d+", name):
            return session, name
    raise BookingError("LibCal booking form did not include a UID q#### field")


def _split_name(name: str) -> tuple[str, str]:
    parts = name.strip().split(None, 1)
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1]


def _looks_like_booking_error(text: str) -> bool:
    lowered = text.lower()
    error_markers = ("error", "unable", "failed", "not available", "maximum", "invalid")
    success_markers = ("success", "confirmed", "thank you", "booked", "reservation")
    return any(marker in lowered for marker in error_markers) and not any(
        marker in lowered for marker in success_markers
    )


def _looks_confirmation_pending(text: str) -> bool:
    lowered = text.lower()
    if "booking confirmed" in lowered:
        return False
    return "email" in lowered and any(word in lowered for word in ("confirm", "verify", "click"))


def _extract_confirmation_id(text: str) -> str | None:
    patterns = (
        r"confirmation(?:\s+number|\s+id)?[:#\s]+([A-Z0-9-]{5,})",
        r"booking(?:\s+id)?[:#\s]+([A-Z0-9-]{5,})",
        r"reservation(?:\s+id)?[:#\s]+([A-Z0-9-]{5,})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _extract_cancel_url(text: str, base_url: str = BASE_URL) -> str | None:
    tree = HTMLParser(text)
    for node in tree.css("a"):
        href = node.attributes.get("href")
        if not href:
            continue
        haystack = f"{href} {node.text(separator=' ', strip=True)}".lower()
        if "cancel" in haystack:
            return urljoin(f"{base_url.rstrip('/')}/", str(href))
    match = re.search(r"https?://[^\s\"']*cancel[^\s\"']*", text, re.IGNORECASE)
    if match:
        return match.group(0)
    return None


def _summarize_response(text: str) -> str:
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:300]


def _default_nick(email: str) -> str:
    return email.split("@", 1)[0]
