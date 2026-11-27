import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

logger = logging.getLogger(__name__)


def send_reservation_confirmation(reservation: dict[str, Any]) -> bool:
    gmail_user = os.getenv("GMAIL_USER")
    app_password = os.getenv("GMAIL_APP_PASSWORD")
    if not gmail_user or not app_password:
        logger.warning("Email notification skipped: Gmail SMTP credentials are not configured.")
        return False

    message = MIMEMultipart("alternative")
    message["Subject"] = "舜舜餐廳預約成功通知"
    message["From"] = gmail_user
    message["To"] = reservation["email"]
    text = (
        f"{reservation['customer_name']} 您好，\n\n"
        "您的舜舜餐廳預約已成立：\n"
        f"日期：{reservation['res_date']}\n"
        f"時間：{reservation['start_time']} - {reservation['end_time']}\n"
        f"人數：{reservation['party_size']} 人\n"
        f"桌型：{reservation['table_type']} 人桌\n"
        f"預約編號：{reservation['id']}\n\n"
        "如需取消，請聯絡餐廳。期待您的光臨！"
    )
    message.attach(MIMEText(text, "plain", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as server:
            server.login(gmail_user, app_password)
            server.sendmail(gmail_user, [reservation["email"]], message.as_string())
        return True
    except (smtplib.SMTPException, OSError) as exc:
        logger.exception("Failed to send reservation confirmation email: %s", exc)
        return False
