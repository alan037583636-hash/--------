import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import app
import database


class LineConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(
            database, "DB_PATH", Path(self.temp_dir.name) / "app-test.db"
        )
        self.db_path_patch.start()
        database.reset_simulated_time()
        database.initialize_db()
        app._conversation_states.clear()
        self.date = (datetime.now().date() + timedelta(days=3)).isoformat()

    def tearDown(self):
        database.reset_simulated_time()
        app._conversation_states.clear()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def booking_text(self, *, name="Guest", phone="0912345678", date=None, time="17:00", size=2):
        return (
            "預約\n"
            f"日期: {date or self.date}\n"
            f"時間: {time}\n"
            f"人數: {size}\n"
            f"姓名: {name}\n"
            f"電話: {phone}\n"
            f"信箱: {name.lower()}@example.com"
        )

    def fill_two_person_tables(self):
        return [
            database.add_reservation(
                line_user_id=f"full-{index}",
                customer_name=f"Full {index}",
                phone=f"09990000{index:02d}",
                email=f"full{index}@example.com",
                res_date=self.date,
                start_time="17:00",
                party_size=2,
            )
            for index in range(6)
        ]

    def test_full_booking_can_join_query_and_cancel_waitlist(self):
        self.fill_two_person_tables()
        text = self.booking_text(name="Waiter", phone="0911111111")
        self.assertIn("要不要登記候補", app._handle_line_text("wait-user", text))
        accepted = app._handle_line_text("wait-user", "要")
        self.assertIn("第 1 位候補", accepted)
        found = app._handle_line_text("wait-user", "查詢 0911111111")
        self.assertIn("候補第 1 位", found)
        waitlist_id = next(iter(database.indexes.waitlist_by_id))
        self.assertIn("已取消", app._handle_line_text("wait-user", f"取消候補 {waitlist_id}"))
        self.assertEqual(0, len(database.indexes.waitlists_by_slot[(self.date, "17:00", 2)]))

    def test_duplicate_prompt_confirm_and_cancel_leave_existing_untouched(self):
        original = database.add_reservation(
            line_user_id="duplicate-user",
            customer_name="Original",
            phone="0912345678",
            email="original@example.com",
            res_date=self.date,
            start_time="17:00",
            party_size=2,
        )
        prompt = app._handle_line_text(
            "duplicate-user", self.booking_text(name="New", time="17:30")
        )
        self.assertIn("時間重疊", prompt)
        self.assertEqual(1, len(database.indexes.reservations_by_id))
        self.assertIn("原有訂位不受影響", app._handle_line_text("duplicate-user", "取消"))
        self.assertEqual("confirmed", database.get_reservation(original["id"])["status"])
        self.assertEqual(1, len(database.indexes.reservations_by_id))

        app._handle_line_text("duplicate-user", self.booking_text(name="Again", time="17:30"))
        created = app._handle_line_text("duplicate-user", "確認")
        self.assertIn("預約成功", created)
        self.assertEqual(2, len(database.indexes.reservations_by_id))

    def test_exactly_90_minutes_apart_is_not_a_duplicate(self):
        database.add_reservation(
            line_user_id="boundary-user",
            customer_name="Original",
            phone="0912345678",
            email="original@example.com",
            res_date=self.date,
            start_time="17:00",
            party_size=2,
        )
        response = app._handle_line_text(
            "boundary-user",
            self.booking_text(name="Boundary", time="18:30"),
        )
        self.assertIn("預約成功", response)
        self.assertEqual(2, len(database.indexes.reservations_by_id))

    def test_duplicate_waitlist_is_confirmed_before_waitlist_registration(self):
        self.fill_two_person_tables()
        first = self.booking_text(name="Candidate", phone="0912345678")
        app._handle_line_text("candidate", first)
        app._handle_line_text("candidate", "要")
        self.assertEqual(1, len(database.indexes.waitlist_by_id))

        duplicate = app._handle_line_text(
            "candidate", self.booking_text(name="Second", phone="0912345678", time="17:30")
        )
        self.assertIn("已有17:00 的候補", duplicate)
        self.assertEqual(1, len(database.indexes.waitlist_by_id))
        waitlist_prompt = app._handle_line_text("candidate", "確認")
        self.assertEqual(1, len(database.indexes.waitlist_by_id))
        self.assertIn("要不要登記候補", waitlist_prompt)
        self.assertEqual(1, len(database.indexes.waitlist_by_id))
        app._handle_line_text("candidate", "取消")
        self.assertEqual(1, len(database.indexes.waitlist_by_id))

    def test_booking_query_cancel_promotes_waitlist_and_marks_reminder_invalid(self):
        bookings = self.fill_two_person_tables()
        waitlist_text = self.booking_text(name="Promoted", phone="0911222333")
        app._handle_line_text("promoted-user", waitlist_text)
        app._handle_line_text("promoted-user", "要")
        with patch.object(app, "_push_line") as push:
            response = app._handle_line_text("full-0", f"取消 {bookings[0]['id']}")
        self.assertIn("自動遞補", response)
        push.assert_called_once()
        promoted = next(
            item for item in database.indexes.reservations_by_id.values()
            if item["phone"] == "0911222333"
        )
        self.assertEqual("confirmed", database.get_reservation(promoted["id"])["status"])
        self.assertIn(promoted["id"], app._handle_line_text("promoted-user", f"查詢 {promoted['id']}"))
        self.assertEqual(7, len(database.indexes.reminders))

        self.assertIn("找不到此訂位", app._handle_line_text("other-user", f"查詢 {promoted['id']}"))
        reminder_time = datetime.strptime(
            f"{self.date} 16:00", "%Y-%m-%d %H:%M"
        )
        with patch.object(app, "_push_line") as push:
            _due = database.set_simulated_time(reminder_time)
            self.assertNotIn(bookings[0]["id"], {item["id"] for item in _due})
            self.assertEqual(6, len(_due))
            app._dispatch_reminders(_due)
        self.assertEqual(6, push.call_count)


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path_patch = patch.object(
            database, "DB_PATH", Path(self.temp_dir.name) / "api-test.db"
        )
        self.db_path_patch.start()
        database.reset_simulated_time()
        database.initialize_db()
        app._conversation_states.clear()
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()

    def tearDown(self):
        database.reset_simulated_time()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    def test_time_and_daily_summary_endpoints_expose_simulation_and_waitlists(self):
        future = datetime.now() + timedelta(days=1)
        response = self.client.post(
            "/api/time", json={"datetime": future.strftime("%Y-%m-%dT%H:%M")}
        )
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.get_json()["simulated"])
        self.assertTrue(self.client.get("/api/time").get_json()["simulated"])
        self.assertEqual(400, self.client.post("/api/time", json={"datetime": "bad"}).status_code)
        self.assertEqual(200, self.client.post("/api/time", json={"datetime": "real"}).status_code)

        day = (datetime.now().date() + timedelta(days=2)).isoformat()
        summary = self.client.get(f"/api/summary?date={day}").get_json()
        self.assertEqual([], summary["waitlists"])


if __name__ == "__main__":
    unittest.main()
