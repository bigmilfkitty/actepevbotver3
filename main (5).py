import asyncio
import os
import logging
import sqlite3
import threading
import time 
import json
from datetime import datetime
from functools import wraps

from flask import Flask, request, jsonify
from dotenv import load_dotenv
import httpx
import smtplib
from email.mime.text import MIMEText

app = Flask(__name__)

load_dotenv()

MAX_BOT_TOKEN     = os.getenv("MAX_BOT_TOKEN", "")
MAX_GROUP_CHAT_ID = os.getenv("MAX_GROUP_CHAT_ID", "").strip()
MAX_API_BASE      = "https://platform-api2.max.ru"

EMAIL_TO = [e.strip() for e in os.getenv("EMAIL_TO", "").split(",") if e.strip()]

SMTP_HOST     = os.getenv("SMTP_HOST", "smtp.yandex.ru")
SMTP_PORT     = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER     = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
PORT           = int(os.getenv("PORT", "8080"))

QUEUE_DB = os.getenv("QUEUE_DB", "leads_queue.db")
MAX_ATTEMS = 5
REATRY_DELAYS_SEK = [60, 300, 900, 1800, 3600]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)


def require_secret(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if request.method == "OPTIONS":
            return f(*args, **kwargs)
        if WEBHOOK_SECRET:
            token = (
                request.headers.get("X-Secret")
                or request.args.get("secret")
            )
            if token != WEBHOOK_SECRET:
                log.warning("Unauthorized request from %s", request.remote_addr)
                return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def format_lead_message(data: dict) -> str:
    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    lines = [
        "📩 Новая заявка с сайта",
        f"🕐 {now}",
        "",
    ]
    field_labels = {
        "name":          "👤 Имя",
        "phone":         "📞 Телефон",
        "service":       "🔧 Услуга",
        "callback_time": "🕐 Удобное время",
        "direction":     "📌 Направление",
        "message":       "📝 Комментарий",
        "url":           "🌐 Страница",
    }
    for key, label in field_labels.items():
        value = data.get(key, "")
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        value = str(value).strip()
        if value:
            lines.append(f"{label}: {value}")
            lines.append("")

    extra = {k: v for k, v in data.items() if k not in field_labels and v}
    for key, value in extra.items():
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        lines.append(f"• {key}: {value}")

    while lines and lines[-1] == "":
        lines.pop()

    return "\n".join(lines)


async def send_to_max(text: str) -> bool:
    if not MAX_BOT_TOKEN or not MAX_GROUP_CHAT_ID:
        log.warning("MAX_BOT_TOKEN или MAX_GROUP_CHAT_ID не заданы")
        return False

    try:
        chat_id = int(MAX_GROUP_CHAT_ID)
    except ValueError:
        log.error("MAX_GROUP_CHAT_ID не является числом: %r", MAX_GROUP_CHAT_ID)
        return False

    url = f"{MAX_API_BASE}/messages"
    payload = {"text": text}
    headers = {
        "Authorization": MAX_BOT_TOKEN,
        "Content-Type": "application/json",
    }
    params = {"chat_id": chat_id, "disable_link_preview": "true"}

    try:
        async with httpx.AsyncClient(timeout=10, verify=False) as client:
            r = await client.post(url, json=payload, headers=headers, params=params)
            r.raise_for_status()
            log.info("Сообщение отправлено в MAX")
            return True
    except httpx.HTTPStatusError as e:
        log.error("MAX API вернул ошибку: %s — %s", e.response.status_code, e.response.text)
    except Exception as e:
        log.error("Ошибка отправки в MAX: %s", e)
    return False


def send_email(subject: str, body: str) -> bool:
    if not SMTP_USER or not SMTP_PASSWORD:
        log.warning("SMTP_USER/SMTP_PASSWORD не заданы — email не настроен")
        return False
    if not EMAIL_TO:
        log.warning("EMAIL_TO не задан — email не настроен")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(EMAIL_TO)

    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_USER, EMAIL_TO, msg.as_string())
        log.info("Email отправлен через SMTP на %s", EMAIL_TO)
        return True
    except Exception as e:
        log.error("Ошибка отправки email через SMTP: %s", e)
    return False

def init_queue_db():
    conn = sqlite3.connect(QUEUE_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS leads_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payload TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            next_attempt_at REAL,
            last_error TEXT
        )
    """)
    conn.commit()
    conn.close()

def enqueue_lead(data: dict):
    conn = sqlite3.connect(QUEUE_DB)
    conn.execute(
        "INSERT INTO leads_queue (payload, attempts, status, created_at, next_attempt_at) "
        "VALUES (?, 0, 'pending', ?, ?)",
        (json.dumps(data, ensure_ascii=False), datetime.now().isoformat(), time.time())
    )
    conn.commit()
    conn.close()
    log.info("Заявка поставлена в очередь на повтор")


def retry_worker():
    while True:
        time.sleep(30)
        try:
            conn = sqlite3.connect(QUEUE_DB)
            rows = conn.execute(
                "SELECT id, payload, attempts FROM leads_queue "
                "WHERE status = 'pending' AND next_attempt_at <= ?",
                (time.time(),)
            ).fetchall()

            for row_id, payload_json, attempts in rows:
                data = json.loads(payload_json)
                text = format_lead_message(data)
                ok = asyncio.run(send_to_max(text))

                if ok:
                    conn.execute(
                        "UPDATE leads_queue SET status='sent' WHERE id=?", (row_id,)
                    )
                    log.info("Заявка из очереди (id=%s) успешно отправлена", row_id)
                else:
                    attempts += 1
                    if attempts >= MAX_ATTEMS:
                        conn.execute(
                            "UPDATE leads_queue SET status='failed', attempts=? WHERE id=?",
                            (attempts, row_id)
                        )
                        log.error("Заявка id=%s не отправлена после %d попыток, помечена failed", row_id, attempts)
                    else:
                        delay = REATRY_DELAYS_SEK[min(attempts - 1, len(REATRY_DELAYS_SEK) - 1)]
                        conn.execute(
                            "UPDATE leads_queue SET attempts=?, next_attempt_at=? WHERE id=?",
                            (attempts, time.time() + delay, row_id)
                        )
                        log.warning("Заявка id=%s не отправлена, попытка %d/%d, следующая через %ds",
                                    row_id, attempts, MAX_ATTEMS, delay)
            conn.commit()
            conn.close()
        except Exception as e:
            log.error("Ошибка в retry_worker: %s", e)

@app.after_request
def add_cors(response):
    response.headers.add("Access-Control-Allow-Origin", "*")
    response.headers.add("Access-Control-Allow-Headers", "Content-Type, X-Secret")
    response.headers.add("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
    return response


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "MAX Lead Bot"})


@app.route("/lead", methods=["POST", "OPTIONS"])
@require_secret
def receive_lead():
    if request.method == "OPTIONS":
        return jsonify({"ok": True}), 200

    if request.is_json:
        data = request.get_json(silent=True) or {}
    else:
        data = {}
        for key in request.form:
            values = request.form.getlist(key)
            data[key] = values if len(values) > 1 else values[0]

    if not data:
        return jsonify({"ok": False, "error": "Пустой запрос"}), 400

    name = data.get("name", "").strip()
    phone = data.get("phone", "").strip()
    if not name or not phone:
        return jsonify({"ok": False, "error": "Поля name и phone обязательны"}), 400

    log.info("Получена заявка: %s", data)

    text    = format_lead_message(data)
    subject = f"Новая заявка — {data.get('direction', 'сайт')} [{datetime.now().strftime('%d.%m %H:%M')}]"

    max_ok   = asyncio.run(send_to_max(text))
    if not max_ok:
        enqueue_lead(data)   # не удалось — уйдёт на повторные попытки в фоне

    email_ok = send_email(subject, text)

    result = {"ok": True, "max_sent": max_ok, "queued_for_retry": not max_ok, "email_sent": email_ok}
    log.info("Результат: %s", result)
    return jsonify(result), 200


@app.errorhandler(404)
def not_found(_):
    return jsonify({"ok": False, "error": "Not found"}), 404


@app.errorhandler(500)
def server_error(e):
    log.error("500: %s", e)
    return jsonify({"ok": False, "error": "Internal server error"}), 500


if __name__ == "__main__":
    init_queue_db()
    threading.Thread(target=retry_worker, daemon=True).start()
    log.info("БОТ запускается на порту %d", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False)
