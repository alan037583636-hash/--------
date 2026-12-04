import heapq
import math
import re
import sqlite3
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from data_structures import ReservationIndexes, reservation_code, waitlist_code


DB_PATH = Path(__file__).resolve().with_name("restaurant.db")
TABLE_CAPACITY = {2: 6, 4: 6}
MEAL_DURATION = timedelta(minutes=90)
RESERVATION_WINDOWS = ((time(11, 30), time(13, 0)), (time(17, 0), time(18, 30)))

indexes = ReservationIndexes.create()
_lock = threading.RLock()
_simulated_time: datetime | None = None


class ReservationError(ValueError):
    """A booking request that cannot be accepted."""


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def _db_id(identifier: str | int, prefix: str = "R") -> int:
    value = str(identifier).strip()
    if value[:1].upper() == prefix:
        value = value[1:]
    try:
        return int(value)
    except ValueError as exc:
        raise ReservationError("找不到此編號。") from exc


def _public_reservation(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["id"] = reservation_code(result["id"])
    return result


def _public_waitlist(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["id"] = waitlist_code(result["id"])
    return result


def now() -> datetime:
    with _lock:
        return _simulated_time or datetime.now()


def set_simulated_time(value: datetime | None) -> list[dict[str, Any]]:
    global _simulated_time
    with _lock:
        _simulated_time = value
    return pop_due_reminders()


def reset_simulated_time() -> list[dict[str, Any]]:
    return set_simulated_time(None)


def is_simulated_time() -> bool:
    with _lock:
        return _simulated_time is not None


def initialize_db() -> None:
    connection = _connect()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                res_date TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                table_type INTEGER NOT NULL CHECK (table_type IN (2, 4)),
                status TEXT NOT NULL DEFAULT 'confirmed'
                    CHECK (status IN ('confirmed', 'cancelled')),
                reminder_sent INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(reservations)")
        }
        if "reminder_sent" not in columns:
            connection.execute(
                "ALTER TABLE reservations ADD COLUMN reminder_sent INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS waitlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                res_date TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                table_type INTEGER NOT NULL CHECK (table_type IN (2, 4)),
                status TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting', 'promoted', 'cancelled')),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_reservations_date_status "
            "ON reservations (res_date, status)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_waitlist_slot_status "
            "ON waitlist (res_date, start_time, table_type, status)"
        )
        connection.commit()
    finally:
        connection.close()
    rebuild_from_db()


def rebuild_from_db() -> None:
    global indexes
    current_time = now()
    connection = _connect()
    try:
        reservation_rows = connection.execute(
            "SELECT * FROM reservations WHERE status = 'confirmed'"
        ).fetchall()
        waitlist_rows = connection.execute(
            "SELECT * FROM waitlist WHERE status = 'waiting'"
        ).fetchall()
    finally:
        connection.close()

    rebuilt = ReservationIndexes.create()
    for row in reservation_rows:
        reservation = _public_reservation(row)
        end = datetime.strptime(
            f"{reservation['res_date']} {reservation['end_time']}", "%Y-%m-%d %H:%M"
        )
        if end > current_time:
            rebuilt.add_reservation(reservation)
            if not reservation["reminder_sent"]:
                remind_at = datetime.strptime(
                    f"{reservation['res_date']} {reservation['start_time']}", "%Y-%m-%d %H:%M"
                ) - timedelta(minutes=60)
                heapq.heappush(rebuilt.reminders, (remind_at, reservation["id"]))

    for row in sorted(waitlist_rows, key=lambda item: int(item["id"])):
        entry = _public_waitlist(row)
        start = datetime.strptime(
            f"{entry['res_date']} {entry['start_time']}", "%Y-%m-%d %H:%M"
        )
        if start > current_time:
            rebuilt.add_waitlist(entry)
    with _lock:
        indexes = rebuilt


def _parse_booking_datetime(res_date: str, start_time: str) -> tuple[date, time]:
    try:
        booking_date = datetime.strptime(res_date, "%Y-%m-%d").date()
        booking_time = datetime.strptime(start_time, "%H:%M").time()
    except (TypeError, ValueError) as exc:
        raise ReservationError("日期請使用 YYYY-MM-DD，時間請使用 HH:MM。") from exc

    if booking_date.isoformat() != res_date or booking_time.strftime("%H:%M") != start_time:
        raise ReservationError("日期請使用 YYYY-MM-DD，時間請使用 HH:MM。")
    current = now()
    if booking_date < current.date():
        raise ReservationError("不能預約過去的日期。")
    if booking_date == current.date() and booking_time <= current.time().replace(second=0, microsecond=0):
        raise ReservationError("不能預約已經過去的時間。")
    if not any(start <= booking_time <= end for start, end in RESERVATION_WINDOWS):
        raise ReservationError("可預約時間為 11:30-13:00 或 17:00-18:30。")
    return booking_date, booking_time


def _validated_booking(
    *,
    line_user_id: str,
    customer_name: str,
    phone: str,
    email: str,
    res_date: str,
    start_time: str,
    party_size: int,
    end_time: str | None = None,
) -> dict[str, Any]:
    if not isinstance(party_size, int) or isinstance(party_size, bool) or not 1 <= party_size <= 4:
        raise ReservationError("線上預約限 1-4 人，5 人以上請致電餐廳")
    if not all(value and value.strip() for value in (line_user_id, customer_name, phone, email)):
        raise ReservationError("姓名、電話、信箱資料不可空白。")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        raise ReservationError("請提供有效的電子信箱。")

    booking_date, booking_time = _parse_booking_datetime(res_date, start_time)
    start = datetime.combine(booking_date, booking_time)
    end = start + MEAL_DURATION
    closing_time = time(14, 30) if booking_time < time(15, 0) else time(20, 0)
    if end.time() > closing_time:
        raise ReservationError("用餐時間為 90 分鐘，請選擇營業時間內可完成的時段。")
    if end_time is not None and end_time != end.strftime("%H:%M"):
        raise ReservationError("用餐結束時間與訂位時間不符。")
    return {
        "line_user_id": line_user_id.strip(),
        "customer_name": customer_name.strip(),
        "phone": phone.strip(),
        "email": email.strip(),
        "res_date": booking_date.isoformat(),
        "start_time": booking_time.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "party_size": party_size,
    }


def validate_booking(**fields: Any) -> dict[str, Any]:
    return _validated_booking(**fields)


def _available_table_type(
    booking: dict[str, Any], reservations: dict[str, dict[str, Any]] | None = None
) -> int | None:
    reservations = reservations if reservations is not None else indexes.reservations_by_id
    booking_start = datetime.strptime(
        f"{booking['res_date']} {booking['start_time']}", "%Y-%m-%d %H:%M"
    )
    booking_end = booking_start + MEAL_DURATION
    occupied = {2: 0, 4: 0}
    for reservation in reservations.values():
        if reservation["status"] != "confirmed" or reservation["res_date"] != booking["res_date"]:
            continue
        existing_start = datetime.strptime(
            f"{reservation['res_date']} {reservation['start_time']}", "%Y-%m-%d %H:%M"
        )
        existing_end = datetime.strptime(
            f"{reservation['res_date']} {reservation['end_time']}", "%Y-%m-%d %H:%M"
        )
        if existing_start < booking_end and existing_end > booking_start:
            occupied[int(reservation["table_type"])] += 1
    eligible = (2,) if booking["party_size"] <= 2 else (4,)
    return next(
        (table_type for table_type in eligible if occupied[table_type] < TABLE_CAPACITY[table_type]),
        None,
    )


def try_add_reservation(**fields: Any) -> dict[str, Any] | None:
    booking = _validated_booking(**fields)
    with _lock:
        table_type = _available_table_type(booking)
        if table_type is None:
            return None
        connection = _connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO reservations (
                    line_user_id, customer_name, phone, email, res_date,
                    start_time, end_time, party_size, table_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    booking["line_user_id"], booking["customer_name"], booking["phone"],
                    booking["email"], booking["res_date"], booking["start_time"],
                    booking["end_time"], booking["party_size"], table_type,
                ),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM reservations WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            reservation = _public_reservation(row)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        indexes.add_reservation(reservation)
        remind_at = datetime.strptime(
            f"{reservation['res_date']} {reservation['start_time']}", "%Y-%m-%d %H:%M"
        ) - timedelta(minutes=60)
        heapq.heappush(indexes.reminders, (remind_at, reservation["id"]))
        return reservation


def add_reservation(**fields: Any) -> dict[str, Any]:
    reservation = try_add_reservation(**fields)
    if reservation is None:
        raise ReservationError("該時段目前沒有空桌。")
    return reservation


def add_waitlist(**fields: Any) -> dict[str, Any]:
    booking = _validated_booking(**fields)
    with _lock:
        table_type = 2 if booking["party_size"] <= 2 else 4
        connection = _connect()
        try:
            cursor = connection.execute(
                """
                INSERT INTO waitlist (
                    line_user_id, customer_name, phone, email, res_date,
                    start_time, end_time, party_size, table_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    booking["line_user_id"], booking["customer_name"], booking["phone"],
                    booking["email"], booking["res_date"], booking["start_time"],
                    booking["end_time"], booking["party_size"], table_type,
                ),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM waitlist WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            entry = _public_waitlist(row)
        finally:
            connection.close()
        indexes.add_waitlist(entry)
        return entry


def get_phone_conflicts(phone: str, res_date: str, start_time: str) -> list[dict[str, Any]]:
    start = datetime.strptime(f"{res_date} {start_time}", "%Y-%m-%d %H:%M")
    with _lock:
        conflicts = []
        for reservation_id in indexes.reservations_by_phone.get(phone.strip(), []):
            reservation = indexes.reservations_by_id.get(reservation_id)
            if reservation and reservation["status"] == "confirmed":
                existing_start = datetime.strptime(
                    f"{reservation['res_date']} {reservation['start_time']}", "%Y-%m-%d %H:%M"
                )
                if reservation["res_date"] == res_date and abs(start - existing_start) < MEAL_DURATION:
                    conflicts.append({"kind": "reservation", **reservation})
        for waitlist_id in indexes.waitlist_by_phone.get(phone.strip(), []):
            entry = indexes.waitlist_by_id.get(waitlist_id)
            if entry:
                existing_start = datetime.strptime(
                    f"{entry['res_date']} {entry['start_time']}", "%Y-%m-%d %H:%M"
                )
                if entry["res_date"] == res_date and abs(start - existing_start) < MEAL_DURATION:
                    conflicts.append({"kind": "waitlist", **entry})
        return conflicts


def reservations_for_phone(phone: str, line_user_id: str) -> list[dict[str, Any]]:
    with _lock:
        result = []
        for reservation_id in indexes.reservations_by_phone.get(phone.strip(), []):
            reservation = indexes.reservations_by_id.get(reservation_id)
            if reservation and reservation["line_user_id"] == line_user_id:
                result.append(dict(reservation))
        for waitlist_id in indexes.waitlist_by_phone.get(phone.strip(), []):
            entry = indexes.waitlist_by_id.get(waitlist_id)
            if entry and entry["line_user_id"] == line_user_id:
                slot = (entry["res_date"], entry["start_time"], int(entry["table_type"]))
                queue = indexes.waitlists_by_slot[slot]
                result.append({**entry, "rank": list(queue).index(waitlist_id) + 1})
        return result


def get_reservation(reservation_id: str | int) -> dict[str, Any] | None:
    try:
        code = reservation_code(_db_id(reservation_id))
    except ReservationError:
        return None
    with _lock:
        reservation = indexes.reservations_by_id.get(code)
        if reservation:
            return dict(reservation)
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT * FROM reservations WHERE id = ?", (_db_id(reservation_id),)
        ).fetchone()
        return _public_reservation(row) if row else None
    finally:
        connection.close()


def get_waitlist_entry(waitlist_id: str | int) -> dict[str, Any] | None:
    try:
        code = waitlist_code(_db_id(waitlist_id, "W"))
    except ReservationError:
        return None
    with _lock:
        entry = indexes.waitlist_by_id.get(code)
        return dict(entry) if entry else None


def waitlist_position(waitlist_id: str | int) -> int | None:
    entry = get_waitlist_entry(waitlist_id)
    if not entry:
        return None
    slot = (entry["res_date"], entry["start_time"], int(entry["table_type"]))
    with _lock:
        try:
            return list(indexes.waitlists_by_slot[slot]).index(str(entry["id"])) + 1
        except ValueError:
            return None


def _promote_one(res_date: str, start_time: str, table_type: int) -> dict[str, Any] | None:
    slot = (res_date, start_time, table_type)
    queue = indexes.waitlists_by_slot[slot]
    while queue:
        waitlist_id = queue.popleft()
        entry = indexes.waitlist_by_id.get(waitlist_id)
        if not entry:
            continue
        connection = _connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE waitlist SET status = 'promoted' WHERE id = ? AND status = 'waiting'",
                (_db_id(waitlist_id, "W"),),
            )
            cursor = connection.execute(
                """
                INSERT INTO reservations (
                    line_user_id, customer_name, phone, email, res_date,
                    start_time, end_time, party_size, table_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["line_user_id"], entry["customer_name"], entry["phone"],
                    entry["email"], entry["res_date"], entry["start_time"],
                    entry["end_time"], entry["party_size"], table_type,
                ),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM reservations WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            promoted = _public_reservation(row)
        except Exception:
            connection.rollback()
            queue.appendleft(waitlist_id)
            raise
        finally:
            connection.close()
        indexes.remove_waitlist(waitlist_id)
        indexes.add_reservation(promoted)
        remind_at = datetime.strptime(
            f"{promoted['res_date']} {promoted['start_time']}", "%Y-%m-%d %H:%M"
        ) - timedelta(minutes=60)
        heapq.heappush(indexes.reminders, (remind_at, promoted["id"]))
        return promoted
    return None


def cancel_reservation_and_promote(
    reservation_id: str | int,
) -> tuple[bool, list[dict[str, Any]]]:
    code = reservation_code(_db_id(reservation_id))
    with _lock:
        reservation = indexes.reservations_by_id.get(code)
        if not reservation or reservation["status"] != "confirmed":
            return False, []
        connection = _connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE reservations SET status = 'cancelled' WHERE id = ? AND status = 'confirmed'",
                (_db_id(code),),
            )
            connection.commit()
        finally:
            connection.close()
        if cursor.rowcount != 1:
            return False, []
        reservation["status"] = "cancelled"
        phone_ids = indexes.reservations_by_phone[reservation["phone"]]
        if code in phone_ids:
            phone_ids.remove(code)
        promoted = _promote_one(
            reservation["res_date"], reservation["start_time"], int(reservation["table_type"])
        )
        return True, [promoted] if promoted else []


def cancel_reservation(reservation_id: str | int) -> bool:
    cancelled, _ = cancel_reservation_and_promote(reservation_id)
    return cancelled


def cancel_waitlist(waitlist_id: str | int, line_user_id: str) -> bool:
    entry = get_waitlist_entry(waitlist_id)
    if not entry or entry["line_user_id"] != line_user_id:
        return False
    with _lock:
        connection = _connect()
        try:
            cursor = connection.execute(
                "UPDATE waitlist SET status = 'cancelled' WHERE id = ? AND status = 'waiting'",
                (_db_id(entry["id"], "W"),),
            )
            connection.commit()
        finally:
            connection.close()
        if cursor.rowcount != 1:
            return False
        indexes.remove_waitlist(str(entry["id"]))
        return True


def pop_due_reminders() -> list[dict[str, Any]]:
    due: list[dict[str, Any]] = []
    current = now()
    with _lock:
        while indexes.reminders and indexes.reminders[0][0] <= current:
            _, reservation_id = heapq.heappop(indexes.reminders)
            reservation = indexes.reservations_by_id.get(reservation_id)
            if not reservation or reservation["status"] != "confirmed":
                continue
            connection = _connect()
            try:
                cursor = connection.execute(
                    "UPDATE reservations SET reminder_sent = 1 "
                    "WHERE id = ? AND status = 'confirmed' AND reminder_sent = 0",
                    (_db_id(reservation_id),),
                )
                connection.commit()
            finally:
                connection.close()
            if cursor.rowcount == 1:
                reservation["reminder_sent"] = 1
                due.append(dict(reservation))
    return due


def get_reservations(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    values: list[str] = []
    if start_date:
        conditions.append("res_date >= ?")
        values.append(start_date)
    if end_date:
        conditions.append("res_date < ?")
        values.append(end_date)
    if status:
        conditions.append("status = ?")
        values.append(status)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    connection = _connect()
    try:
        rows = connection.execute(
            f"SELECT * FROM reservations {where_clause}", values
        ).fetchall()
        reservations = [_public_reservation(row) for row in rows]
        return sorted(
            reservations,
            key=lambda row: (row["res_date"], row["start_time"], row["id"]),
        )
    finally:
        connection.close()


def get_waitlist_summary(res_date: str) -> list[dict[str, Any]]:
    with _lock:
        result = []
        for (day, start_time, table_type), queue in indexes.waitlists_by_slot.items():
            if day == res_date:
                result.append(
                    {
                        "res_date": day,
                        "start_time": start_time,
                        "table_type": table_type,
                        "count": len(queue),
                        "entries": [
                            dict(indexes.waitlist_by_id[waitlist_id])
                            for waitlist_id in queue
                            if waitlist_id in indexes.waitlist_by_id
                        ],
                    }
                )
        return sorted(result, key=lambda item: (item["start_time"], item["table_type"]))


def get_daily_summary(res_date: str) -> dict[str, int | str]:
    connection = _connect()
    try:
        row = connection.execute(
            """
            SELECT COUNT(*) AS reservation_count,
                   COALESCE(SUM(party_size), 0) AS total_people
            FROM reservations
            WHERE res_date = ? AND status = 'confirmed'
            """,
            (res_date,),
        ).fetchone()
    finally:
        connection.close()
    total_people = int(row["total_people"])
    return {
        "date": res_date,
        "reservation_count": int(row["reservation_count"]),
        "total_people": total_people,
        "prep_servings": math.ceil(total_people * 1.2),
    }
