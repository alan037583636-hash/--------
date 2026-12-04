# 舜舜餐廳 LINE 預約系統

使用 Flask、LINE Messaging API v3、SQLite 與 Gmail SMTP 的餐廳預約系統。需要 Python 3.10 或更新版本。訂位容量與候補順位由記憶體中的索引管理；每次啟動會透過 `rebuild_from_db()` 從 SQLite 重建候補佇列、提醒堆積及查詢雜湊表。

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

## LINE 指令

- 傳送「預約」取得訂位格式。時段為 11:30–13:00 或 17:00–18:30，每筆用餐 90 分鐘。
- 滿位時可回覆「要」登記候補，或回覆「不要」放棄；取消訂位後系統會依桌型及候補順序自動遞補並推播。
- `查詢 R0001` 查詢訂位；`查詢 0912345678` 查詢該 LINE 帳號名下的訂位及候補；`候補查詢 W0001` 查詢候補順位。
- `取消 R0001` 取消訂位並觸發候補遞補；`取消候補 W0001` 取消候補。
- 同電話 90 分鐘內已有訂位或候補時，需回覆「確認」才繼續；回覆「取消」不會影響既有紀錄。
- `設定時間 2026-12-24 11:00` 設定模擬時間並立即檢查提醒；`重設時間` 恢復真實時間。

## 後台 API

- `GET /api/reservations?start=YYYY-MM-DD&end=YYYY-MM-DD`：取得日曆預約事件，`end` 為不包含的結束日期。
- `GET /api/summary?date=YYYY-MM-DD`：取得當日預約數、人數、建議備料份數及候補佇列。
- `GET /api/time`：取得目前真實/模擬時間狀態。
- `POST /api/time`：JSON `{ "datetime": "2026-12-24T11:00" }` 設定模擬時間並檢查提醒；傳入 `{ "datetime": "real" }` 恢復真實時間。
- `POST /api/reservations/R0001/cancel`：取消指定預約並執行候補遞補。

## 測試

```powershell
python -m unittest discover -s tests -v
```

後台與 API 目前沒有登入驗證，請僅在本機或受信任的內部網路使用。正式部署前，需在應用程式前方設定身分驗證、HTTPS 與存取限制。
