from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, Sequence

SelectionStrategy = Literal["earliest", "latest", "longest", "midday"]


@dataclass(frozen=True)
class Slot:
    sid: str
    start: datetime
    end: datetime
    space_id: str | None = None
    label: str | None = None

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("slot end must be after slot start")


@dataclass(frozen=True)
class Block:
    slots: tuple[Slot, ...]

    def __post_init__(self) -> None:
        if not self.slots:
            raise ValueError("block requires at least one slot")

    @property
    def date(self):
        return self.start.date()

    @property
    def start(self) -> datetime:
        return self.slots[0].start

    @property
    def end(self) -> datetime:
        return self.slots[-1].end

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    @property
    def duration_hours(self) -> int:
        return int((self.end - self.start).total_seconds() // 3600)

    @property
    def sids(self) -> tuple[str, ...]:
        return tuple(slot.sid for slot in self.slots)

    @property
    def sid_pipe(self) -> str:
        return "|".join(self.sids)

    @property
    def label(self) -> str:
        return f"{self.date.isoformat()} {self.start:%H:%M}-{self.end:%H:%M}"


@dataclass(frozen=True)
class SelectionPreferences:
    time_window_start: time
    time_window_end: time
    duration_min_hours: int = 2
    duration_max_hours: int = 4
    selection_strategy: SelectionStrategy = "earliest"


def pick(slots: Sequence[Slot], preferences: SelectionPreferences) -> Block | None:
    """Pick the best contiguous block of slots for the given preferences."""

    filtered = [
        slot
        for slot in slots
        if slot.start.time() >= preferences.time_window_start
        and slot.end.time() <= preferences.time_window_end
    ]
    if not filtered:
        return None

    runs = _contiguous_runs(filtered)
    candidates: list[Block] = []
    for run in runs:
        candidates.extend(_candidate_windows(run, preferences))

    if not candidates:
        return None

    return min(candidates, key=lambda block: _rank_key(block, preferences.selection_strategy))


def _contiguous_runs(slots: Sequence[Slot]) -> list[list[Slot]]:
    ordered = sorted(slots, key=lambda slot: (_space_sort_key(slot), slot.start, slot.sid))
    runs: list[list[Slot]] = []

    for slot in ordered:
        if runs and _can_append(runs[-1], slot):
            runs[-1].append(slot)
        else:
            runs.append([slot])

    return runs


def _can_append(run: list[Slot], slot: Slot) -> bool:
    previous = run[-1]
    if previous.end != slot.start:
        return False

    if previous.space_id or slot.space_id:
        return previous.space_id == slot.space_id

    if _sid_room_hint(previous.sid) == _sid_room_hint(slot.sid):
        return True

    return _is_consecutive_sid(previous.sid, slot.sid)


def _candidate_windows(run: list[Slot], preferences: SelectionPreferences) -> list[Block]:
    min_duration = timedelta(hours=preferences.duration_min_hours)
    max_duration = timedelta(hours=preferences.duration_max_hours)
    candidates: list[Block] = []

    for start_index in range(len(run)):
        window: list[Slot] = []
        window_start = run[start_index].start
        for slot in run[start_index:]:
            if slot.end - window_start > max_duration:
                break
            window.append(slot)

        if window and window[-1].end - window_start >= min_duration:
            candidates.append(Block(tuple(window)))

    return candidates


def _rank_key(block: Block, strategy: SelectionStrategy):
    if strategy == "longest":
        return (-_duration_seconds(block), _datetime_minutes(block.start), block.sid_pipe)
    if strategy == "latest":
        return (-_datetime_minutes(block.end), -_duration_seconds(block), block.sid_pipe)
    if strategy == "midday":
        return (_midday_distance(block), -_duration_seconds(block), _datetime_minutes(block.start))
    return (_datetime_minutes(block.start), -_duration_seconds(block), block.sid_pipe)


def _duration_seconds(block: Block) -> int:
    return int(block.duration.total_seconds())


def _midday_distance(block: Block) -> int:
    target = datetime.combine(block.start.date(), time(15, 0), tzinfo=block.start.tzinfo)
    center = block.start + (block.end - block.start) / 2
    return int(abs((center - target).total_seconds()) // 60)


def _datetime_minutes(value: datetime) -> int:
    return value.toordinal() * 24 * 60 + value.hour * 60 + value.minute


def _space_sort_key(slot: Slot) -> str:
    return slot.space_id or _sid_room_hint(slot.sid)


def _sid_room_hint(sid: str) -> str:
    return sid[:-2] if len(sid) > 2 else sid


def _is_consecutive_sid(left: str, right: str) -> bool:
    if not (left.isdigit() and right.isdigit()):
        return False
    return int(right) == int(left) + 1


def hourly_slots(
    date_text: str,
    start_hour: int,
    end_hour: int,
    *,
    sid_start: int = 123456780,
    space_id: str | None = "test-room",
) -> list[Slot]:
    """Test helper for synthetic contiguous hourly slots."""

    from datetime import date

    day = date.fromisoformat(date_text)
    return [
        Slot(
            sid=str(sid_start + offset),
            start=datetime.combine(day, time(hour, 0)),
            end=datetime.combine(day, time(hour + 1, 0)),
            space_id=space_id,
        )
        for offset, hour in enumerate(range(start_hour, end_hour))
    ]
