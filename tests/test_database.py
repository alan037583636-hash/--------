import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import database
from data_structures import ReservationIndexes


class DatabaseFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.db_path_patch = patch.object(database, "DB_PATH", self.db_path)
        self.db_path_patch.start()
        database.reset_simulated_time()
        database.initialize_db()

    def tearDown(self):
        database.reset_simulated_time()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    @property
    def booking_date(self):
        return (datetime.now().date() + timedelta(days=2)).isoformat()

    def booking(self, *, number=0, size=2, time="17:00", phone=None, user=None):
        return database.add_reservation(
            line_user_id=user or f"line-{number}",
            customer_name=f"Guest {number}",
            phone=phone or f"0912345{number:04d}",
            email=f"guest{number}@example.com",
            res_date=self.booking_date,
            start_time=time,
            party_size=size,
        )

    def fill_table(self, table_type, time="17:00", first_number=1):
        size = 2 if table_type == 2 else 4
        return [
            self.booking(number=first_number + offset, size=size, time=time)
            for offset in range(6)
        ]

    def test_waitlists_are_separate_and_cancel_promotes_fifo(self):
        two_person_bookings = self.fill_table(2, first_number=1)
        four_person_bookings = self.fill_table(4, first_number=20)
        self.assertEqual({2}, {item["table_type"] for item in two_person_bookings})
        self.assertEqual({4}, {item["table_type"] for item in four_person_bookings})

        two_waitlist = database.add_waitlist(
            line_user_id="line-two", customer_name="Two", phone="0922000001",
            email="two@example.com", res_date=self.booking_date, start_time="17:00", party_size=2,
        )
        four_waitlist = database.add_waitlist(
            line_user_id="line-four", customer_name="Four", phone="0922000002",
            email="four@example.com", res_date=self.booking_date, start_time="17:00", party_size=4,
        )
        self.assertEqual(1, database.waitlist_position(two_waitlist["id"]))
        self.assertEqual(1, database.waitlist_position(four_waitlist["id"]))

        cancelled, promoted = database.cancel_reservation_and_promote(two_person_bookings[0]["id"])
        self.assertTrue(cancelled)
        self.assertEqual(1, len(promoted))
        self.assertEqual(two_waitlist["phone"], promoted[0]["phone"])
        self.assertEqual(2, promoted[0]["table_type"])
        self.assertIsNone(database.get_waitlist_entry(two_waitlist["id"]))
        self.assertEqual(1, database.waitlist_position(four_waitlist["id"]))
        self.assertEqual(13, len(database.indexes.reservations_by_id))

        cancelled, promoted = database.cancel_reservation_and_promote(four_person_bookings[0]["id"])
        self.assertTrue(cancelled)
        self.assertEqual(four_waitlist["phone"], promoted[0]["phone"])
        self.assertEqual(4, promoted[0]["table_type"])

    def test_min_heap_reminders_and_cancelled_lazy_deletion(self):
        reservation = self.booking(number=1, time="17:00")
        cancelled = self.booking(number=2, time="17:00")
        cancelled_id = cancelled["id"]
        database.cancel_reservation(cancelled_id)
        reminder_time = datetime.strptime(
            f"{self.booking_date} 16:00", "%Y-%m-%d %H:%M"
        )
        due = database.set_simulated_time(reminder_time)
        self.assertEqual([reservation["id"]], [item["id"] for item in due])
        self.assertEqual([], database.pop_due_reminders())
        self.assertEqual(1, database.get_reservation(reservation["id"])["reminder_sent"])

    def test_hash_indexes_query_by_id_and_phone_and_remove_cancelled(self):
        first = self.booking(number=1, phone="0912345678")
        second = self.booking(number=2, phone="0912345678", time="18:30")
        self.assertEqual(first["id"], database.get_reservation(first["id"])["id"])
        self.assertEqual(
            {first["id"], second["id"]},
            {item["id"] for item in database.reservations_for_phone("0912345678", "line-1")}
            | {item["id"] for item in database.reservations_for_phone("0912345678", "line-2")},
        )
        database.cancel_reservation(first["id"])
        self.assertEqual([second["id"]], database.indexes.reservations_by_phone["0912345678"])

    def test_rebuild_restores_queue_heap_and_hash_indexes(self):
        reservation = self.booking(number=1)
        waitlist = database.add_waitlist(
            line_user_id="line-wait", customer_name="Wait", phone="0999000001",
            email="wait@example.com", res_date=self.booking_date, start_time="18:00", party_size=4,
        )
        database.indexes = ReservationIndexes.create()

        database.rebuild_from_db()

        self.assertIn(reservation["id"], database.indexes.reservations_by_id)
        self.assertIn(reservation["id"], database.indexes.reservations_by_phone["09123450001"])
        self.assertEqual(1, database.waitlist_position(waitlist["id"]))
        self.assertIn((datetime.strptime(
            f"{self.booking_date} 16:00", "%Y-%m-%d %H:%M"
        ), reservation["id"]), database.indexes.reminders)


if __name__ == "__main__":
    unittest.main()
