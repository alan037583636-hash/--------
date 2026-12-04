from __future__ import annotations

import heapq
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class ReservationIndexes:
    reservations_by_id: dict[str, dict[str, Any]]
    reservations_by_phone: dict[str, list[str]]
    waitlists_by_slot: dict[tuple[str, str, int], deque[str]]
    waitlist_by_id: dict[str, dict[str, Any]]
    waitlist_by_phone: dict[str, list[str]]
    reminders: list[tuple[datetime, str]]

    @classmethod
    def create(cls) -> ReservationIndexes:
        return cls({}, defaultdict(list), defaultdict(deque), {}, defaultdict(list), [])

    def add_reservation(self, reservation: dict[str, Any]) -> None:
        reservation_id = str(reservation["id"])
        self.reservations_by_id[reservation_id] = reservation
        if reservation["status"] == "confirmed":
            phone_ids = self.reservations_by_phone[str(reservation["phone"])]
            if reservation_id not in phone_ids:
                phone_ids.append(reservation_id)

    def add_waitlist(self, entry: dict[str, Any]) -> None:
        waitlist_id = str(entry["id"])
        self.waitlist_by_id[waitlist_id] = entry
        slot = (str(entry["res_date"]), str(entry["start_time"]), int(entry["table_type"]))
        self.waitlists_by_slot[slot].append(waitlist_id)
        phone_ids = self.waitlist_by_phone[str(entry["phone"])]
        if waitlist_id not in phone_ids:
            phone_ids.append(waitlist_id)

    def remove_waitlist(self, waitlist_id: str) -> dict[str, Any] | None:
        entry = self.waitlist_by_id.pop(str(waitlist_id), None)
        if entry is None:
            return None
        slot = (str(entry["res_date"]), str(entry["start_time"]), int(entry["table_type"]))
        queue = self.waitlists_by_slot[slot]
        try:
            queue.remove(str(waitlist_id))
        except ValueError:
            pass
        phone_ids = self.waitlist_by_phone[str(entry["phone"])]
        try:
            phone_ids.remove(str(waitlist_id))
        except ValueError:
            pass
        return entry

    def rebuild_reminders(self) -> None:
        heapq.heapify(self.reminders)


def reservation_code(database_id: int | str) -> str:
    return f"R{int(database_id):04d}"


def waitlist_code(database_id: int | str) -> str:
    return f"W{int(database_id):04d}"
