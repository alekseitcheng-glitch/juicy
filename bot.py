import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# -------------------------------
# CONFIG
# -------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
YAMBLOX_API_KEY = os.environ["YAMBLOX_API_KEY"]
PAYMEGATE_API_KEY = os.environ["PAYMEGATE_API_KEY"]
PAYMEGATE_WEBHOOK_SECRET = os.getenv("PAYMEGATE_WEBHOOK_SECRET", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
LABEL_PRICE_USD = os.getenv("LABEL_PRICE_USD", "5.00")

ADMIN_ID = int(os.environ["ADMIN_ID"])
SUPPORT_HANDLE = os.getenv("SUPPORT_HANDLE", "@support")
HEALTH_PORT = int(os.getenv("HEALTH_PORT", "8000"))
YAMBLOX_BASE_URL = "https://api.yamblox.com"
DB_PATH = os.getenv("DB_PATH", "/data/bot_data.db")
MAX_WEIGHT_LBS = 69.0

KEY_INPUT, SENDER, RECIPIENT = range(3)
BOT_APP = None
BOT_LOOP: asyncio.AbstractEventLoop | None = None


# -------------------------------
# SQLITE PERSISTENCE
# -------------------------------
def get_db() -> sqlite3.Connection:
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS keys_store (
                code TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'unused',
                claimed_by INTEGER,
                used_by INTEGER,
                tracking_id TEXT,
                pdf_url TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_stats (
                user_id INTEGER PRIMARY KEY,
                labels_created INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paid_orders (
                order_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                key_code TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def create_keys_in_db(count: int) -> list[str]:
    generated = []
    with get_db() as conn:
        for _ in range(count):
            code = "USPS-" + "-".join(str(uuid.uuid4()).upper()[:4] for _ in range(3))
            conn.execute(
                "INSERT INTO keys_store (code, status) VALUES (?, 'unused')",
                (code,),
            )
            generated.append(code)
        conn.commit()
    return generated


def issue_paid_key_for_order(order_id: str, user_id: int) -> str | None:
    with get_db() as conn:
        existing = conn.execute(
            "SELECT key_code FROM paid_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if existing:
            return None

        code = "USPS-" + "-".join(str(uuid.uuid4()).upper()[:4] for _ in range(3))
        conn.execute(
            "INSERT INTO keys_store (code, status) VALUES (?, 'unused')",
            (code,),
        )
        conn.execute(
            "INSERT INTO paid_orders (order_id, user_id, key_code) VALUES (?, ?, ?)",
            (order_id, user_id, code),
        )
        conn.commit()
        return code


def claim_key_in_db(code: str, user_id: int) -> tuple[bool, str]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT code, status, claimed_by FROM keys_store WHERE code = ?",
            (code,),
        ).fetchone()
        if not row:
            return False, f"Invalid key. Please check and try again.\nSupport: {SUPPORT_HANDLE}"
        if row["status"] == "used":
            return False, f"This key has already been used.\nSupport: {SUPPORT_HANDLE}"
        if row["status"] == "pending" and row["claimed_by"] not in (None, user_id):
            return False, f"This key is currently being redeemed.\nSupport: {SUPPORT_HANDLE}"

        conn.execute(
            "UPDATE keys_store SET status = 'pending', claimed_by = ? WHERE code = ?",
            (user_id, code),
        )
        conn.commit()
        return True, ""


def release_key_in_db(code: str) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE keys_store SET status = 'unused', claimed_by = NULL WHERE code = ? AND status = 'pending'",
            (code,),
        )
        conn.commit()


def mark_key_used_in_db(code: str, user_id: int, tracking_id: str, pdf_url: str) -> None:
    with get_db() as conn:
        conn.execute(
            """
            UPDATE keys_store
            SET status = 'used', used_by = ?, tracking_id = ?, pdf_url = ?
            WHERE code = ?
            """,
            (user_id, tracking_id, pdf_url, code),
        )
        conn.execute(
            """
            INSERT INTO user_stats (user_id, labels_created)
            VALUES (?, 1)
            ON CONFLICT(user_id) DO UPDATE SET labels_created = labels_created + 1
            """,
            (user_id,),
        )
        conn.commit()


def get_user_label_count(user_id: int) -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT labels_created FROM user_stats WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return int(row["labels_created"]) if row else 0


# -------------------------------
# PAYMEGATE CLIENT & WEBHOOK VERIFIER
# -------------------------------
async def create_paymegate_checkout(user_id: int, chat_id: int) -> dict:
    external_id = f"tg_{user_id}_{uuid.uuid4().hex[:8]}"
    payload = {
        "externalId": external_id,
        "amount": str(LABEL_PRICE_USD),
        "currency": "USD",
        "paymentMethodsKeys": ["*"],
        "metadata": {
            "telegramUserId": user_id,
            "chatId": chat_id,
        },
    }
    if PUBLIC_BASE_URL:
        payload["backUrl"] = f"{PUBLIC_BASE_URL}/paid"

    headers = {
        "X-API-Key": PAYMEGATE_API_KEY,
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            "https://api.paymegate.com/v1/orders",
            json=payload,
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()


def verify_paymegate_signature(raw_body: bytes, headers_dict: dict[str, str]) -> bool:
    if not PAYMEGATE_WEBHOOK_SECRET:
        return True

    sig = (
        headers_dict.get("x-paymegate-signature")
        or headers_dict.get("x-webhook-signature")
        or headers_dict.get("x-signature")
        or ""
    ).strip()
    if not sig:
        return False

    clean_sig = sig.removeprefix("sha256=").removeprefix("SHA256=")
    expected = hmac.new(
        PAYMEGATE_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(clean_sig.lower(), expected.lower())


def notify_user_with_key(chat_id: int, key_code: str, order_id: str) -> None:
    if BOT_APP is None or BOT_LOOP is None:
        logger.warning("Bot loop not ready; cannot send key for order %s", order_id)
        return

    text = (
        f"Payment confirmed (${LABEL_PRICE_USD} USD).\n"
        f"Order: {order_id}\n\n"
        f"Your label key:\n{key_code}\n\n"
        f"Send /redeem {key_code} to generate your shipping label."
    )

    future = asyncio.run_coroutine_threadsafe(
        BOT_APP.bot.send_message(chat_id=chat_id, text=text),
        BOT_LOOP,
    )
    future.add_done_callback(
        lambda fut: logger.error("Failed sending Telegram key: %s", fut.exception())
        if fut.exception()
        else None
    )


# -------------------------------
# HTTP HEALTH & PAYMEGATE WEBHOOK SERVER
# -------------------------------
class BotHttpHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/paid":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Payment submitted. Return to Telegram for your key.")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_POST(self):
        if self.path != "/webhooks/paymegate":
            self.send_response(404)
            self.end_headers()
            return

        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length)
        lower_headers = {k.lower(): v for k, v in self.headers.items()}

        if not verify_paymegate_signature(raw_body, lower_headers):
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Invalid signature")
            return

        try:
            event = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Invalid JSON")
            return

        event_name = event.get("event") or event.get("type")
        order_data = event.get("data") if isinstance(event.get("data"), dict) else event
        status = str(order_data.get("status", "")).upper()

        if event_name == "order.paid" or status == "PAID":
            order_id = str(order_data.get("id") or order_data.get("externalId") or "")
            meta = order_data.get("metadata") if isinstance(order_data.get("metadata"), dict) else {}
            user_id = meta.get("telegramUserId")
            chat_id = meta.get("chatId")

            if order_id and user_id is not None:
                issued_key = issue_paid_key_for_order(order_id, int(user_id))
                if issued_key and chat_id is not None:
                    notify_user_with_key(int(chat_id), issued_key, order_id)

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def run_http_server() -> None:
    server = HTTPServer(("0.0.0.0", HEALTH_PORT), BotHttpHandler)
    server.serve_forever()


# -------------------------------
# YAMBLOX SHIPPING HELPERS
# -------------------------------
async def select_service(client: httpx.AsyncClient) -> dict:
    headers = {"X-API-Key": YAMBLOX_API_KEY}
    resp = await client.get(f"{YAMBLOX_BASE_URL}/api/user/services", headers=headers)
    resp.raise_for_status()
    payload = resp.json()

    services = payload.get("data") if payload.get("success") else None
    if not services:
        raise RuntimeError("No shipping services returned by Yamblox for this account.")

    for service in services:
        if "priority" in str(service.get("name", "")).lower():
            return service

    def parse_price(s: dict) -> float:
        raw = str(s.get("price", "0")).replace("$", "").strip()
        try:
            return float(raw)
        except ValueError:
            return 0.0

    return max(services, key=parse_price)


async def create_shipping_label(
    from_info: dict,
    to_info: dict,
    weight: float,
    length: float = 10.0,
    width: float = 8.0,
    height: float = 4.0,
    reference: str = "ORDER",
) -> dict:
    headers = {
        "X-API-Key": YAMBLOX_API_KEY,
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        service = await select_service(client)

        payload = {
            "fromName": from_info.get("name"),
            "fromCompany": from_info.get("company", ""),
            "fromAddress": from_info.get("address"),
            "fromAddress2": from_info.get("address2", ""),
            "fromCity": from_info.get("city"),
            "fromState": from_info.get("state"),
            "fromZip": from_info.get("zip"),
            "fromCountry": from_info.get("country", "US"),
            "toName": to_info.get("name"),
            "toCompany": to_info.get("company", ""),
            "toAddress": to_info.get("address"),
            "toAddress2": to_info.get("address2", ""),
            "toCity": to_info.get("city"),
            "toState": to_info.get("state"),
            "toZip": to_info.get("zip"),
            "toCountry": to_info.get("country", "US"),
            "weight": weight,
            "length": length,
            "width": width,
            "height": height,
            "reference_1": reference,
            "description": "Cheap USPS Bot shipment",
        }

        if service.get("label_type") and service.get("tracking_prefix"):
            payload["label_type"] = service["label_type"]
            payload["tracking_prefix"] = service["tracking_prefix"]
        elif service.get("id") is not None:
            payload["label_id"] = str(service["id"])

        resp = await client.post(
            f"{YAMBLOX_BASE_URL}/api/user/create-order",
            json=payload,
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

    if not data.get("success") or not isinstance(data.get("data"), dict):
        raise RuntimeError(data.get("error") or data.get("message") or "Yamblox returned failure.")

    label_data = data["data"]
    barcode_status = label_data.get("barcodes_status")
    if barcode_status and barcode_status != "complete":
        raise RuntimeError(f"Label barcode status is '{barcode_status}', not complete.")

    if not label_data.get("tracking_id"):
        raise RuntimeError("Yamblox response missing tracking_id.")

    return label_data


# -------------------------------
# BOT HANDLERS
# -------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = [
        [InlineKeyboardButton(f"Buy Key (${LABEL_PRICE_USD})", callback_data="buy_key")],
        [InlineKeyboardButton("Redeem Key", callback_data="redeem")],
        [InlineKeyboardButton("My Stats", callback_data="stats")],
        [InlineKeyboardButton("Help", callback_data="help")],
    ]
    await update.message.reply_text(
        "Cheap USPS Bot\n\n"
        f"Buy a key for ${LABEL_PRICE_USD} USD via PayMeGate or redeem an existing key to generate a shipping label.\n\n"
        f"Support: {SUPPORT_HANDLE}",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def buy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_checkout_link(
        update.effective_user.id,
        update.effective_chat.id,
        update.message.reply_text,
    )


async def send_checkout_link(user_id: int, chat_id: int, reply_fn) -> None:
    try:
        order = await create_paymegate_checkout(user_id=user_id, chat_id=chat_id)
        checkout_url = order.get("checkoutUrl")
        if not checkout_url:
            await reply_fn("Checkout link missing from PayMeGate response. Please try again.")
            return

        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"Pay ${LABEL_PRICE_USD} Now", url=checkout_url)]]
        )
        await reply_fn(
            f"Pay ${LABEL_PRICE_USD} USD to receive your single-use label key automatically:\n\n"
            "Once payment clears, I will send your key here.",
            reply_markup=kb,
        )
    except Exception as exc:
        logger.exception("PayMeGate checkout creation failed")
        await reply_fn(f"Could not create payment link: {exc}\nSupport: {SUPPORT_HANDLE}")


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "buy_key":
        await send_checkout_link(
            user_id=update.effective_user.id,
            chat_id=update.effective_chat.id,
            reply_fn=query.message.reply_text,
        )
    elif query.data == "redeem":
        await query.message.reply_text("Send your key now.\nExample: USPS-XXXX-XXXX-XXXX")
        return KEY_INPUT
    elif query.data == "stats":
        count = get_user_label_count(update.effective_user.id)
        await query.message.reply_text(f"Labels generated: {count}")
    elif query.data == "help":
        await query.message.reply_text(
            "Cheap USPS Bot\n\n"
            f"1. Tap Buy Key (${LABEL_PRICE_USD}) or run /buy to pay via PayMeGate\n"
            "2. Receive your key automatically after payment\n"
            "3. Tap Redeem Key or run /redeem <key> and enter sender/recipient details\n\n"
            f"Max weight: {MAX_WEIGHT_LBS:g} lbs\n"
            f"Support: {SUPPORT_HANDLE}"
        )
    return None


async def redeem_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Send your key now.\nExample: USPS-XXXX-XXXX-XXXX")
        return KEY_INPUT
    key = context.args[0].strip().upper()
    return await process_key(update, context, key)


async def key_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = update.message.text.strip().upper()
    return await process_key(update, context, key)


async def process_key(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str):
    user_id = update.effective_user.id
    ok, msg = claim_key_in_db(key, user_id)
    if not ok:
        await update.message.reply_text(msg)
        return ConversationHandler.END

    context.user_data["active_key"] = key
    await update.message.reply_text(
        "Key accepted.\n\n"
        "Step 1: Send sender info:\n"
        "Name, Address, City, State, ZIP\n\n"
        "Example:\nJohn Doe, 123 Main Street, Los Angeles, CA, 90001"
    )
    return SENDER


async def sender_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = [x.strip() for x in update.message.text.split(",")]
    if len(parts) < 5 or not all(parts[:5]):
        await update.message.reply_text("Invalid format. Use:\nName, Address, City, State, ZIP")
        return SENDER

    context.user_data["from_info"] = {
        "name": parts[0],
        "address": parts[1],
        "city": parts[2],
        "state": parts[3].upper(),
        "zip": parts[4],
        "country": "US",
    }

    await update.message.reply_text(
        "Sender saved.\n\n"
        "Step 2: Send recipient info:\n"
        f"Name, Address, City, State, ZIP, Weight (lbs, max {MAX_WEIGHT_LBS:g})\n\n"
        "Example:\nJane Smith, 456 Elm Street, New York, NY, 10001, 5"
    )
    return RECIPIENT


async def recipient_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = [x.strip() for x in update.message.text.split(",")]
    if len(parts) < 6 or not all(parts[:5]):
        await update.message.reply_text(
            "Invalid format. Use:\nName, Address, City, State, ZIP, Weight"
        )
        return RECIPIENT

    try:
        weight = float(parts[5])
    except ValueError:
        await update.message.reply_text("Weight must be a valid number in lbs.")
        return RECIPIENT

    if weight <= 0 or weight > MAX_WEIGHT_LBS:
        await update.message.reply_text(
            f"Weight must be greater than 0 and up to {MAX_WEIGHT_LBS:g} lbs."
        )
        return RECIPIENT

    to_info = {
        "name": parts[0],
        "address": parts[1],
        "city": parts[2],
        "state": parts[3].upper(),
        "zip": parts[4],
        "country": "US",
    }

    active_key = context.user_data.get("active_key")

    try:
        label_data = await create_shipping_label(
            context.user_data["from_info"],
            to_info,
            weight=weight,
            reference=active_key or "ORDER",
        )
        tracking_id = str(label_data["tracking_id"])
        pdf_url = label_data.get("pdf") or "Not provided"

        if active_key:
            mark_key_used_in_db(active_key, update.effective_user.id, tracking_id, pdf_url)
            context.user_data.pop("active_key", None)

        await update.message.reply_text(
            "Label created.\n\n"
            f"Tracking: {tracking_id}\n"
            f"PDF: {pdf_url}\n\n"
            f"Support: {SUPPORT_HANDLE}"
        )
    except Exception as exc:
        logger.exception("Label creation failed")
        if active_key:
            release_key_in_db(active_key)
            context.user_data.pop("active_key", None)
        await update.message.reply_text(
            f"Label creation failed: {exc}\n\nContact support: {SUPPORT_HANDLE}"
        )

    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    active_key = context.user_data.pop("active_key", None)
    if active_key:
        release_key_in_db(active_key)
    await update.message.reply_text("Action cancelled.")
    return ConversationHandler.END


# -------------------------------
# ADMIN COMMANDS
# -------------------------------
async def gen_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Not authorized.")
        return

    amount = 1
    if context.args:
        try:
            amount = max(1, min(int(context.args[0]), 50))
        except ValueError:
            amount = 1

    keys = create_keys_in_db(amount)
    await update.message.reply_text(f"Generated {len(keys)} key(s):\n\n" + "\n".join(keys))


async def list_keys(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Not authorized.")
        return

    with get_db() as conn:
        rows = conn.execute(
            "SELECT code, status, used_by, tracking_id FROM keys_store ORDER BY rowid DESC"
        ).fetchall()

    if not rows:
        await update.message.reply_text("No keys in database yet.")
        return

    unused = [r["code"] for r in rows if r["status"] == "unused"]
    used = [r for r in rows if r["status"] == "used"]

    lines = [
        "Key Stats",
        f"Unused: {len(unused)}",
        f"Used: {len(used)}",
    ]
    if unused:
        lines.append("\nUnused Keys:")
        lines.extend(unused[:30])
    if used:
        lines.append("\nUsed Keys:")
        lines.extend(f"{r['code']} — user {r['used_by']} ({r['tracking_id']})" for r in used[:30])

    await update.message.reply_text("\n".join(lines))


async def del_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Not authorized.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /delkey YOUR-KEY-HERE")
        return

    code = context.args[0].strip().upper()
    with get_db() as conn:
        cur = conn.execute("DELETE FROM keys_store WHERE code = ?", (code,))
        conn.commit()

    if cur.rowcount > 0:
        await update.message.reply_text(f"Key {code} deleted.")
    else:
        await update.message.reply_text("Key not found.")


async def view_logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Not authorized.")
        return

    with get_db() as conn:
        rows = conn.execute(
            "SELECT code, used_by, tracking_id FROM keys_store WHERE status = 'used' ORDER BY rowid DESC LIMIT 50"
        ).fetchall()

    if not rows:
        await update.message.reply_text("No used keys yet.")
        return

    lines = [f"Used Keys Log ({len(rows)} shown)\n"]
    lines.extend(f"{r['code']} — User: {r['used_by']} — Tracking: {r['tracking_id']}" for r in rows)
    await update.message.reply_text("\n".join(lines))


async def post_init(application) -> None:
    global BOT_LOOP
    BOT_LOOP = asyncio.get_running_loop()


# -------------------------------
# MAIN
# -------------------------------
def main() -> None:
    global BOT_APP
    init_db()

    http_thread = threading.Thread(target=run_http_server, daemon=True)
    http_thread.start()
    logger.info("HTTP health & webhook server running on port %s", HEALTH_PORT)

    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()
    BOT_APP = app

    conv_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(button, pattern="^redeem$"),
            CommandHandler("redeem", redeem_command),
        ],
        states={
            KEY_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, key_input)],
            SENDER: [MessageHandler(filters.TEXT & ~filters.COMMAND, sender_info)],
            RECIPIENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, recipient_info)],
        },
        fallbacks=[
            CommandHandler("start", start),
            CommandHandler("cancel", cancel),
        ],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy_command))
    app.add_handler(CommandHandler("genkey", gen_key))
    app.add_handler(CommandHandler("listkeys", list_keys))
    app.add_handler(CommandHandler("delkey", del_key))
    app.add_handler(CommandHandler("viewlogs", view_logs))
    app.add_handler(conv_handler)
    app.add_handler(CallbackQueryHandler(button))

    logger.info("Cheap USPS Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
