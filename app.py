import logging
import os
import re
import threading
import time as time_module
from datetime import date, datetime
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

import database
from database import ReservationError
from mailer import send_reservation_confirmation

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
database.initialize_db()
line_handler = WebhookHandler(os.getenv("LINE_CHANNEL_SECRET", ""))
_conversation_states: dict[str, dict[str, Any]] = {}
_conversation_lock = threading.RLock()
_scheduler_started = False

BOOKING_TEMPLATE = """請複製以下格式並填寫後傳送：
預約
日期: 2026-12-24
時間: HH:MM
人數: 2
姓名: 王小明
電話: 0912345678
信箱: example@gmail.com"""


def _reply_line(reply_token: str, text: str) -> None:
    access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if not access_token:
        logger.error("LINE_CHANNEL_ACCESS_TOKEN is not configured.")
        return
    configuration = Configuration(access_token=access_token)
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[TextMessage(text=text)],
            )
        )


def _push_line(line_user_id: str, text: str) -> None:
    access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if not access_token:
        logger.error("LINE_CHANNEL_ACCESS_TOKEN is not configured; push was not sent.")
        return
    configuration = Configuration(access_token=access_token)
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).push_message(
            PushMessageRequest(to=line_user_id, messages=[TextMessage(text=text)])
        )


def _dispatch_reminders(reminders: list[dict[str, Any]]) -> None:
    for reservation in reminders:
        current = database.get_reservation(reservation["id"])
        if not current or current["status"] != "confirmed":
            continue
        try:
            _push_line(
                current["line_user_id"],
                f"用餐提醒：您於 {current['res_date']} {current['start_time']} "
                f"有 {current['party_size']} 人訂位（{current['id']}），期待您的光臨！",
            )
        except Exception:
            logger.exception("Unable to send reminder for reservation %s.", current["id"])


def _start_reminder_scheduler() -> None:
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def run() -> None:
        while True:
            try:
                _dispatch_reminders(database.pop_due_reminders())
            except Exception:
                logger.exception("Reminder scheduler check failed.")
            time_module.sleep(30)

    threading.Thread(target=run, name="reservation-reminders", daemon=True).start()


def _parse_booking(text: str) -> dict[str, str] | None:
    fields: dict[str, str] = {}
    labels = {
        "日期": "res_date",
        "時間": "start_time",
        "人數": "party_size",
        "姓名": "customer_name",
        "電話": "phone",
        "信箱": "email",
    }
    for line in text.splitlines():
        line = line.strip()
        if ":" in line:
            label, value = line.split(":", 1)
        elif "：" in line:
            label, value = line.split("：", 1)
        else:
            continue
        key = labels.get(label.strip())
        if key:
            fields[key] = value.strip()
    if all(key in fields and fields[key] for key in labels.values()):
        return fields
    return None


def _booking_fields(line_user_id: str, fields: dict[str, str]) -> dict[str, Any]:
    try:
        party_size = int(fields["party_size"])
    except ValueError:
        raise ReservationError("人數請填寫 1-4 的整數。") from None
    return {
        **fields,
        "line_user_id": line_user_id,
        "party_size": party_size,
    }


def _success_text(reservation: dict[str, Any], email_sent: bool) -> str:
    return (
        "預約成功！\n"
        f"預約編號：{reservation['id']}\n"
        f"日期：{reservation['res_date']}\n"
        f"時間：{reservation['start_time']} - {reservation['end_time']}\n"
        f"人數：{reservation['party_size']} 人（{reservation['table_type']} 人桌）\n"
        + (
            "預約通知信已寄送至您提供的信箱。"
            if email_sent
            else "通知信暫時無法寄送，請確認信箱或聯絡餐廳。"
        )
    )


def _attempt_booking(
    line_user_id: str, fields: dict[str, Any], check_duplicates: bool = True
) -> str:
    fields = database.validate_booking(**fields)
    if check_duplicates:
        conflicts = database.get_phone_conflicts(
            fields["phone"], fields["res_date"], fields["start_time"]
        )
        if conflicts:
            existing = conflicts[0]
            with _conversation_lock:
                _conversation_states[line_user_id] = {
                    "kind": "duplicate",
                    "fields": fields,
                }
            if existing["kind"] == "reservation":
                existing_info = (
                    f"{existing['start_time']} 的訂位（{existing['id']}，"
                    f"{existing['party_size']} 人）"
                )
            else:
                existing_info = (
                    f"{existing['start_time']} 的候補（{existing['id']}，"
                    f"{existing['party_size']} 人）"
                )
            return (
                f"這支電話在 {fields['res_date'][5:].replace('-', '/')} 已有{existing_info}，"
                f"和這次 {fields['start_time']} 的時間重疊，請問是重複訂位嗎？\n"
                "要再訂一筆請回覆「確認」；不需要請回覆「取消」。"
            )

    reservation = database.try_add_reservation(**fields)
    if reservation is None:
        with _conversation_lock:
            _conversation_states[line_user_id] = {
                "kind": "waitlist",
                "fields": fields,
            }
        return "該時段目前沒有空桌，要不要登記候補？請回覆「要」或「不要」。"
    email_sent = send_reservation_confirmation(reservation)
    return _success_text(reservation, email_sent)


def _format_lookup(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "目前沒有找到有效的訂位或候補紀錄。"
    lines = []
    for item in rows:
        if "rank" in item:
            lines.append(
                f"候補 {item['id']}：{item['res_date']} {item['start_time']}，"
                f"{item['party_size']} 人，候補第 {item['rank']} 位"
            )
        else:
            status = "已確認" if item["status"] == "confirmed" else "已取消"
            lines.append(
                f"訂位 {item['id']}：{item['res_date']} {item['start_time']}，"
                f"{item['party_size']} 人，{item['table_type']} 人桌（{status}）"
            )
    return "\n".join(lines)


def _handle_line_text(line_user_id: str, text: str) -> str:
    text = text.strip()
    with _conversation_lock:
        state = _conversation_states.get(line_user_id)

    if state and state["kind"] == "duplicate":
        if text == "確認":
            with _conversation_lock:
                _conversation_states.pop(line_user_id, None)
            try:
                return _attempt_booking(line_user_id, state["fields"], check_duplicates=False)
            except ReservationError as exc:
                return str(exc)
            except Exception:
                logger.exception("Unable to confirm duplicate reservation.")
                return "預約處理時發生錯誤，請稍後再試或聯絡餐廳。"
        if text in ("取消", "不用", "不要"):
            with _conversation_lock:
                _conversation_states.pop(line_user_id, None)
            return "已取消這次待確認的訂位，原有訂位不受影響。"
        return "請回覆「確認」成立這筆訂位，或回覆「取消」放棄。"

    if state and state["kind"] == "waitlist":
        if text in ("要", "好", "是", "候補"):
            with _conversation_lock:
                _conversation_states.pop(line_user_id, None)
            try:
                entry = database.add_waitlist(**state["fields"])
                position = database.waitlist_position(entry["id"])
                return f"已登記候補（{entry['id']}），你是第 {position} 位候補。"
            except ReservationError as exc:
                return str(exc)
            except Exception:
                logger.exception("Unable to add LINE user to the waitlist.")
                return "候補處理時發生錯誤，請稍後再試或聯絡餐廳。"
        if text in ("不要", "不用", "取消"):
            with _conversation_lock:
                _conversation_states.pop(line_user_id, None)
            return "已取消候補登記。"
        return "請回覆「要」登記候補，或回覆「不要」取消。"

    if text in ("預約", "格式"):
        return BOOKING_TEMPLATE

    simulated = re.fullmatch(r"設定時間\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", text)
    if simulated:
        try:
            value = datetime.strptime(
                f"{simulated.group(1)} {simulated.group(2)}", "%Y-%m-%d %H:%M"
            )
            if value.strftime("%Y-%m-%d %H:%M") != f"{simulated.group(1)} {simulated.group(2)}":
                raise ValueError
            _dispatch_reminders(database.set_simulated_time(value))
            return f"系統時間已設定為 {value:%Y-%m-%d %H:%M}，已立即檢查用餐提醒。"
        except ValueError:
            return "日期時間格式錯誤，請使用：設定時間 2026-12-24 11:00"
    if text == "重設時間":
        _dispatch_reminders(database.reset_simulated_time())
        return "已恢復使用真實系統時間，並立即檢查用餐提醒。"

    if text.startswith("查詢 "):
        identifier = text[3:].strip()
        if re.fullmatch(r"R\d+", identifier, flags=re.IGNORECASE):
            reservation = database.get_reservation(identifier)
            if not reservation or reservation["line_user_id"] != line_user_id:
                return "找不到此訂位，或此訂位不屬於你的 LINE 帳號。"
            return _format_lookup([reservation])
        return _format_lookup(database.reservations_for_phone(identifier, line_user_id))

    if text.startswith("候補查詢 "):
        waitlist_id = text[len("候補查詢 "):].strip()
        entry = database.get_waitlist_entry(waitlist_id)
        if not entry or entry["line_user_id"] != line_user_id:
            return "找不到此候補，或此候補不屬於你的 LINE 帳號。"
        return f"候補 {entry['id']}：目前排第 {database.waitlist_position(entry['id'])} 位。"

    cancel_waitlist = re.fullmatch(r"取消候補\s+(W\d+)", text, flags=re.IGNORECASE)
    if cancel_waitlist:
        if database.cancel_waitlist(cancel_waitlist.group(1), line_user_id):
            return "候補已取消。"
        return "找不到此候補，或此候補不屬於你的 LINE 帳號。"

    cancel_reservation = re.fullmatch(r"取消\s+(R\d+)", text, flags=re.IGNORECASE)
    if cancel_reservation:
        reservation = database.get_reservation(cancel_reservation.group(1))
        if not reservation or reservation["line_user_id"] != line_user_id:
            return "找不到此訂位，或此訂位不屬於你的 LINE 帳號。"
        cancelled, promoted = database.cancel_reservation_and_promote(reservation["id"])
        if not cancelled:
            return "此訂位已取消或無法取消。"
        for item in promoted:
            try:
                _push_line(
                    item["line_user_id"],
                    f"候補遞補成功！{item['res_date']} {item['start_time']} "
                    f"{item['party_size']} 人訂位已成立，編號 {item['id']}。",
                )
            except Exception:
                logger.exception("Unable to notify promoted waitlist entry %s.", item["id"])
        message = "訂位已取消。"
        if promoted:
            message += f"已自動遞補候補者 {promoted[0]['id']}。"
        return message

    if text == "候補查詢":
        return "請輸入「候補查詢 W0001」查看候補順位，或「查詢 電話」查看該電話的訂位/候補。"

    fields = _parse_booking(text)
    if not fields:
        return f"無法辨識指令，請輸入「預約」查看格式，或使用「查詢 R0001」、「取消 R0001」。"
    try:
        return _attempt_booking(line_user_id, _booking_fields(line_user_id, fields))
    except ReservationError as exc:
        return str(exc)
    except Exception:
        logger.exception("Unable to create LINE reservation.")
        return "預約處理時發生錯誤，請稍後再試或聯絡餐廳。"


@line_handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent) -> None:
    response = _handle_line_text(event.source.user_id or "", event.message.text)
    try:
        _reply_line(event.reply_token, response)
    except Exception:
        logger.exception("Unable to send LINE reply.")


@app.post("/callback")
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    if not os.getenv("LINE_CHANNEL_SECRET"):
        logger.error("LINE_CHANNEL_SECRET is not configured.")
        return "LINE webhook is not configured", 503
    try:
        line_handler.handle(body, signature)
    except InvalidSignatureError:
        logger.warning("Received a LINE webhook with an invalid signature.")
        return "Invalid signature", 400
    except Exception:
        logger.exception("Unable to process LINE webhook.")
        return "Webhook processing failed", 500
    return "OK"


@app.get("/admin")
def admin():
    return render_template("admin.html")


@app.get("/api/reservations")
def api_reservations():
    start_date = request.args.get("start")
    end_date = request.args.get("end")
    if start_date:
        start_date = start_date[:10]
    if end_date:
        end_date = end_date[:10]
    reservations = database.get_reservations(start_date=start_date, end_date=end_date)
    events = [
        {
            "id": reservation["id"],
            "title": f"{reservation['customer_name']}（{reservation['party_size']}人）",
            "start": f"{reservation['res_date']}T{reservation['start_time']}:00",
            "end": f"{reservation['res_date']}T{reservation['end_time']}:00",
            "extendedProps": reservation,
            "backgroundColor": "#198754" if reservation["status"] == "confirmed" else "#6c757d",
            "borderColor": "#198754" if reservation["status"] == "confirmed" else "#6c757d",
        }
        for reservation in reservations
    ]
    return jsonify(events)


@app.get("/api/summary")
def api_summary():
    res_date = request.args.get("date", date.today().isoformat())
    try:
        if date.fromisoformat(res_date).isoformat() != res_date:
            raise ValueError
    except ValueError:
        return jsonify({"error": "日期格式須為 YYYY-MM-DD。"}), 400
    return jsonify({
        **database.get_daily_summary(res_date),
        "waitlists": database.get_waitlist_summary(res_date),
    })


@app.get("/api/time")
def api_get_time():
    current = database.now()
    return jsonify({
        "current_time": current.strftime("%Y-%m-%dT%H:%M"),
        "simulated": database.is_simulated_time(),
    })


@app.post("/api/time")
def api_set_time():
    data = request.get_json(silent=True) or {}
    value = data.get("datetime")
    if value == "real":
        due = database.reset_simulated_time()
        _dispatch_reminders(due)
        return jsonify({"message": "已恢復真實時間。", "current_time": database.now().isoformat()})
    try:
        simulated_time = datetime.fromisoformat(str(value))
        if simulated_time.second or simulated_time.microsecond:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "請提供有效的模擬時間。"}), 400
    due = database.set_simulated_time(simulated_time)
    _dispatch_reminders(due)
    return jsonify({
        "message": "模擬時間已更新並完成提醒檢查。",
        "current_time": database.now().strftime("%Y-%m-%dT%H:%M"),
        "simulated": True,
    })


@app.post("/api/reservations/<reservation_id>/cancel")
def api_cancel_reservation(reservation_id: str):
    reservation = database.get_reservation(reservation_id)
    if reservation is None:
        return jsonify({"error": "找不到此預約。"}), 404
    if reservation["status"] == "cancelled":
        return jsonify({"error": "此預約已取消。"}), 409
    cancelled, promoted = database.cancel_reservation_and_promote(reservation_id)
    if not cancelled:
        return jsonify({"error": "此預約已取消。"}), 409
    for item in promoted:
        try:
            _push_line(
                item["line_user_id"],
                f"候補遞補成功！{item['res_date']} {item['start_time']} "
                f"{item['party_size']} 人訂位已成立，編號 {item['id']}。",
            )
        except Exception:
            logger.exception("Unable to notify promoted waitlist entry %s.", item["id"])
    return jsonify({
        "message": "預約已取消。",
        "promoted": [item["id"] for item in promoted],
    })


database.rebuild_from_db()
_start_reminder_scheduler()


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
