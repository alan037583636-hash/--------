import math
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any


DB_PATH = Path(__file__).resolve().with_name("restaurant.db")
TABLE_CAPACITY = {2: 6, 4: 6}
MEAL_DURATION = timedelta(minutes=90)
RESERVATION_WINDOWS = ((time(11, 30), time(13, 0)), (time(17, 0), time(18, 30)))


class ReservationError(ValueError):
    """A booking request that cannot be accepted."""


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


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
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_reservations_date_status "
            "ON reservations (res_date, status)"
        )
        connection.commit()
    finally:
        connection.close()


def _parse_booking_datetime(res_date: str, start_time: str) -> tuple[date, time]:
    try:
        booking_date = datetime.strptime(res_date, "%Y-%m-%d").date()
        booking_time = datetime.strptime(start_time, "%H:%M").time()
    except (TypeError, ValueError) as exc:
        raise ReservationError("日期請使用 YYYY-MM-DD，時間請使用 HH:MM。") from exc

    if booking_date.isoformat() != res_date or booking_time.strftime("%H:%M") != start_time:
        raise ReservationError("日期請使用 YYYY-MM-DD，時間請使用 HH:MM。")
    if booking_date < date.today():
        raise ReservationError("不能預約過去的日期。")
    if booking_date == date.today() and booking_time <= datetime.now().time().replace(second=0, microsecond=0):
        raise ReservationError("不能預約已經過去的時間。")
    if not any(start <= booking_time <= end for start, end in RESERVATION_WINDOWS):
        raise ReservationError("可預約時間為 11:30-13:00 或 17:00-18:30。")
    return booking_date, booking_time


def _overlap_counts(
    connection: sqlite3.Connection, res_date: str, start_time: str, end_time: str
) -> dict[int, int]:
    rows = connection.execute(
        """
        SELECT table_type, COUNT(*) AS occupied
        FROM reservations
        WHERE status = 'confirmed'
          AND res_date = ?
          AND start_time < ?
          AND end_time > ?
        GROUP BY table_type
        """,
        (res_date, end_time, start_time),
    ).fetchall()
    return {int(row["table_type"]): int(row["occupied"]) for row in rows}


def add_reservation(
    *,
    line_user_id: str,
    customer_name: str,
    phone: str,
    email: str,
    res_date: str,
    start_time: str,
    party_size: int,
) -> dict[str, Any]:
    if not isinstance(party_size, int) or isinstance(party_size, bool) or not 1 <= party_size <= 4:
        raise ReservationError("線上預約限 1-4 人，5 人以上請致電餐廳")
    if not all(value and value.strip() for value in (line_user_id, customer_name, phone, email)):
        raise ReservationError("姓名、電話、信箱資料不可空白。")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        raise ReservationError("請提供有效的電子信箱。")

    booking_date, booking_time = _parse_booking_datetime(res_date, start_time)
    normalized_date = booking_date.isoformat()
    normalized_start = booking_time.strftime("%H:%M")
    normalized_end = (datetime.combine(booking_date, booking_time) + MEAL_DURATION).strftime("%H:%M")

    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        occupied = _overlap_counts(connection, normalized_date, normalized_start, normalized_end)
        if party_size <= 2:
            eligible_tables = (2, 4)
        else:
            eligible_tables = (4,)
        table_type = next(
            (
                candidate
                for candidate in eligible_tables
                if occupied.get(candidate, 0) < TABLE_CAPACITY[candidate]
            ),
            None,
        )
        if table_type is None:
            raise ReservationError("該時段目前沒有空桌，請選擇其他時間。")

        cursor = connection.execute(
            """
            INSERT INTO reservations (
                line_user_id, customer_name, phone, email, res_date,
                start_time, end_time, party_size, table_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                line_user_id.strip(),
                customer_name.strip(),
                phone.strip(),
                email.strip(),
                normalized_date,
                normalized_start,
                normalized_end,
                party_size,
                table_type,
            ),
        )
        connection.commit()
        reservation = connection.execute(
            "SELECT * FROM reservations WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return dict(reservation)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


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
            f"SELECT * FROM reservations {where_clause} ORDER BY res_date, start_time, id",
            values,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def get_reservation(reservation_id: int) -> dict[str, Any] | None:
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        connection.close()


def cancel_reservation(reservation_id: int) -> bool:
    connection = _connect()
    try:
        cursor = connection.execute(
            "UPDATE reservations SET status = 'cancelled' "
            "WHERE id = ? AND status = 'confirmed'",
            (reservation_id,),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def get_daily_summary(res_date: str) -> dict[str, int | str]:
    connection = _connect()
    try:
        row = connection.execute(
            """
            SELECT COUNT(*) AS reservation_count, COALESCE(SUM(party_size), 0) AS total_people
            FROM reservations
            WHERE res_date = ? AND status = 'confirmed'
            """,
            (res_date,),
        ).fetchone()
        total_people = int(row["total_people"])
        return {
            "date": res_date,
            "reservation_count": int(row["reservation_count"]),
            "total_people": total_people,
            "prep_servings": math.ceil(total_people * 1.2),
        }
    finally:
        connection.close()
