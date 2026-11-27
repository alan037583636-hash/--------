# 舜舜餐廳 LINE 預約系統

使用 Flask、LINE Messaging API v3、SQLite 與 Gmail SMTP 的餐廳預約範例。需要 Python 3.10 或更新版本。

## 安裝與啟動

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

編輯 `.env`，填入 LINE Messaging API 的 Channel access token、Channel secret，以及 Gmail 帳號和 Gmail App Password。啟動：

```powershell
python app.py
```

資料庫 `restaurant.db` 會在首次啟動時自動建立。後台網址為 `http://127.0.0.1:5000/admin`。

## LINE 與郵件設定

- 將 LINE Developers Console 的 Webhook URL 設為可由 LINE 存取的 HTTPS 網址，路徑為 `/callback`，並啟用 Webhook。
- Gmail 寄信需在 Google 帳號啟用兩步驟驗證後建立 App Password；請勿把 `.env` 或 App Password 提交至版本控制。
- 若未設定 LINE 憑證，Webhook 會回覆未設定錯誤；若未設定 Gmail 憑證或寄信失敗，預約仍會成立，系統會記錄錯誤並在 LINE 回覆中提示通知信未寄出。

## 後台 API

- `GET /api/reservations?start=YYYY-MM-DD&end=YYYY-MM-DD`：取得日曆預約事件，`end` 為不包含的結束日期。
- `GET /api/summary?date=YYYY-MM-DD`：取得當日預約數、人數及建議備料份數。
- `POST /api/reservations/<id>/cancel`：取消指定預約。

後台與 API 目前沒有登入驗證，請僅在本機或受信任的內部網路使用。正式部署前，需在應用程式前方設定身分驗證、HTTPS 與存取限制。
