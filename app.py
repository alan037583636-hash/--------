import logging
import os
from datetime import date

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import ApiClient, Configuration, MessagingApi, ReplyMessageRequest, TextMessage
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

BOOKING_TEMPLATE = """請複製以下格式並填寫後傳送：
預約
日期: 2026-12-01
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


@line_handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent) -> None:
    text = event.message.text.strip()
    if text in ("預約", "格式"):
        response = BOOKING_TEMPLATE
    else:
        fields = _parse_booking(text)
        if not fields:
            response = f"預約資料格式不完整，請依照以下範本填寫：\n\n{BOOKING_TEMPLATE}"
        else:
            try:
                try:
                    party_size = int(fields["party_size"])
                except ValueError:
                    raise ReservationError("人數請填寫 1-4 的整數。") from None
                reservation = database.add_reservation(
                    line_user_id=event.source.user_id or "",
                    customer_name=fields["customer_name"],
                    phone=fields["phone"],
                    email=fields["email"],
                    res_date=fields["res_date"],
                    start_time=fields["start_time"],
                    party_size=party_size,
                )
                email_sent = send_reservation_confirmation(reservation)
                response = (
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
            except ValueError as exc:
                response = str(exc)
            except Exception:
                logger.exception("Unable to create LINE reservation.")
                response = "預約處理時發生錯誤，請稍後再試或聯絡餐廳。"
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
    return jsonify(database.get_daily_summary(res_date))


@app.post("/api/reservations/<int:reservation_id>/cancel")
def api_cancel_reservation(reservation_id: int):
    reservation = database.get_reservation(reservation_id)
    if reservation is None:
        return jsonify({"error": "找不到此預約。"}), 404
    if reservation["status"] == "cancelled":
        return jsonify({"error": "此預約已取消。"}), 409
    database.cancel_reservation(reservation_id)
    return jsonify({"message": "預約已取消。"})


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
