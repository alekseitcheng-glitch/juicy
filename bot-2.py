import os
import uuid
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from dotenv import load_dotenv

load_dotenv()

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ConversationHandler,
    filters,
    ContextTypes
)

# -------------------------------
# CONFIG
# -------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
SHIPHUB_API_KEY = os.environ["SHIPHUB_API_KEY"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

# key_store: { "JUICY-XXXX-XXXX-XXXX": {"used": False, "used_by": None, "claimed_by": None} }
key_store = {}

SENDER, RECIPIENT = range(2)

# -------------------------------
# HEALTH CHECK SERVER (port 8000)
# -------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, format, *args):
        pass  # silence access logs

def run_health_server():
    server = HTTPServer(("0.0.0.0", 8000), HealthHandler)
    server.serve_forever()

# -------------------------------
# SHIPHUB HELPERS
# -------------------------------
def get_priority_label():
    url = "https://shiphub-production.up.railway.app/api/user/services"
    headers = {"X-API-Key": SHIPHUB_API_KEY}
    r = requests.get(url, headers=headers)
    data = r.json()
    if not data.get("success"):
        return "1"
    for service in data["data"]:
        if "priority" in service.get("name", "").lower():
            return service["id"]
    # Fallback to most expensive if no priority service found by name
    priciest = max(data["data"], key=lambda x: float(x["price"].replace("$", "")))
    return priciest["id"]

def create_label(from_info, to_info, weight=16, length=10, width=8, height=4, reference="ORDER"):
    url = "https://shiphub-production.up.railway.app/api/user/create-order"
    label_id = get_priority_label()
    payload = {
        "label_id": label_id,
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
        "description": "juicy.fo label"
    }
    headers = {"X-API-Key": SHIPHUB_API_KEY, "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=15)
        return r.json()
    except Exception as e:
        return {"success": False, "error": str(e)}

# -------------------------------
# BOT HANDLERS
# -------------------------------
async def start(update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("🔑 Redeem Key", callback_data="redeem")],
        [InlineKeyboardButton("📊 My Stats", callback_data="stats")],
        [InlineKeyboardButton("ℹ️ Help", callback_data="help")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        "📦 *juicy.fo USPS Bot*\n\n"
        "Purchase a key at juicy.fo then redeem it here to generate your shipping label.\n\n"
        "💬 Support: @dfdfsfewrbot",
        parse_mode="Markdown",
        reply_markup=reply_markup
    )

async def button(update, context):
    query = update.callback_query
    await query.answer()

    if query.data == "redeem":
        await query.message.reply_text(
            "🔑 Send your key now.\nExample: `JUICY-XXXX-XXXX-XXXX`",
            parse_mode="Markdown"
        )
        context.user_data["awaiting_key"] = True
    elif query.data == "stats":
        count = context.user_data.get("labels", 0)
        await query.message.reply_text(f"📊 Labels generated: {count}")
    elif query.data == "help":
        await query.message.reply_text(
            "📦 *juicy.fo USPS Bot*\n\n"
            "1. Buy a key at juicy.fo\n"
            "2. Use /redeem <key> or press Redeem Key\n"
            "3. Enter sender and recipient info\n"
            "4. Get your shipping label PDF\n\n"
            "Weight limit: 69 lbs\n"
            "Support: @dfdfsfewrbot",
            parse_mode="Markdown"
        )

async def redeem_command(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /redeem YOUR-KEY-HERE")
        return ConversationHandler.END
    key = context.args[0].strip().upper()
    return await process_key(update, context, key)

async def handle_message(update, context):
    if context.user_data.get("awaiting_key"):
        context.user_data["awaiting_key"] = False
        key = update.message.text.strip().upper()
        await process_key(update, context, key)
        return
    await update.message.reply_text("Use /start to begin.")

async def process_key(update, context, key):
    if key not in key_store:
        await update.message.reply_text("❌ Invalid key. Please check and try again.\nSupport: @dfdfsfewrbot")
        return ConversationHandler.END

    if key_store[key]["used"]:
        await update.message.reply_text("❌ This key has already been used.\nSupport: @dfdfsfewrbot")
        return ConversationHandler.END

    key_store[key]["claimed_by"] = update.effective_user.id
    context.user_data["active_key"] = key

    await update.message.reply_text(
        "✅ Key accepted!\n\n"
        "Step 1: Send sender info:\n"
        "Name, Address, City, State, ZIP\n\n"
        "Example:\n`John Doe, 123 Main Street, Los Angeles, CA, 90001`",
        parse_mode="Markdown"
    )
    return SENDER

async def sender_info(update, context):
    if not context.user_data.get("active_key"):
        await update.message.reply_text("Please redeem a key first using /redeem")
        return ConversationHandler.END

    parts = [x.strip() for x in update.message.text.split(",")]
    if len(parts) < 5:
        await update.message.reply_text("❌ Invalid format. Use: Name, Address, City, State, ZIP")
        return SENDER

    context.user_data["from_info"] = {
        "name": parts[0],
        "address": parts[1],
        "city": parts[2],
        "state": parts[3],
        "zip": parts[4],
        "country": "US"
    }

    await update.message.reply_text(
        "✅ Sender saved!\n\n"
        "Step 2: Send recipient info:\n"
        "Name, Address, City, State, ZIP, Weight (lbs, max 69)\n\n"
        "Example:\n`Jane Smith, 456 Elm Street, New York, NY, 10001, 5`",
        parse_mode="Markdown"
    )
    return RECIPIENT

async def recipient_info(update, context):
    if not context.user_data.get("active_key"):
        await update.message.reply_text("Please redeem a key first using /redeem")
        return ConversationHandler.END

    parts = [x.strip() for x in update.message.text.split(",")]
    if len(parts) < 6:
        await update.message.reply_text("❌ Invalid format. Use: Name, Address, City, State, ZIP, Weight")
        return RECIPIENT

    try:
        weight = float(parts[5])
        if weight > 69:
            await update.message.reply_text("❌ Weight exceeds 69 lbs limit.")
            return RECIPIENT

        to_info = {
            "name": parts[0],
            "address": parts[1],
            "city": parts[2],
            "state": parts[3],
            "zip": parts[4],
            "country": "US"
        }

        resp = create_label(context.user_data["from_info"], to_info, weight=weight)

        if resp.get("success"):
            label_data = resp["data"]
            key = context.user_data.pop("active_key")
            key_store[key]["used"] = True
            key_store[key]["used_by"] = update.effective_user.id
            context.user_data["labels"] = context.user_data.get("labels", 0) + 1

            await update.message.reply_text(
                f"✅ *Label Created!*\n\n"
                f"🔍 Tracking: `{label_data['tracking_id']}`\n"
                f"📄 PDF: {label_data['pdf']}\n\n"
                "Support: @dfdfsfewrbot",
                parse_mode="Markdown"
            )
        else:
            error_msg = resp.get("error", "Unknown error")
            await update.message.reply_text(
                f"❌ Label creation failed.\nError: {error_msg}\n\nContact support: @dfdfsfewrbot"
            )

    except Exception as e:
        await update.message.reply_text(f"❌ Unexpected error: {e}\n\nContact support: @dfdfsfewrbot")

    return ConversationHandler.END

# -------------------------------
# ADMIN COMMANDS
# -------------------------------
async def gen_key(update, context):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Not authorized.")
        return

    amount = 1
    if context.args:
        try:
            amount = min(int(context.args[0]), 50)
        except ValueError:
            pass

    keys = []
    for _ in range(amount):
        key = "JUICY-" + "-".join(str(uuid.uuid4()).upper()[:4] for _ in range(3))
        key_store[key] = {"used": False, "used_by": None, "claimed_by": None}
        keys.append(key)

    key_list = "\n".join(f"`{k}`" for k in keys)
    await update.message.reply_text(
        f"🔑 Generated {amount} key(s):\n\n{key_list}",
        parse_mode="Markdown"
    )

async def list_keys(update, context):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Not authorized.")
        return

    if not key_store:
        await update.message.reply_text("No keys generated yet.")
        return

    unused = [k for k, v in key_store.items() if not v["used"]]
    used = [k for k, v in key_store.items() if v["used"]]

    msg = f"📊 *Key Stats*\n✅ Unused: {len(unused)}\n❌ Used: {len(used)}\n\n"
    if unused:
        msg += "*Unused Keys:*\n" + "\n".join(f"`{k}`" for k in unused) + "\n\n"
    if used:
        msg += "*Used Keys:*\n" + "\n".join(f"`{k}` — by {key_store[k]['used_by']}" for k in used)

    await update.message.reply_text(msg, parse_mode="Markdown")

async def del_key(update, context):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Not authorized.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /delkey YOUR-KEY-HERE")
        return

    key = context.args[0].strip().upper()
    if key in key_store:
        del key_store[key]
        await update.message.reply_text(f"🗑️ Key `{key}` deleted.", parse_mode="Markdown")
    else:
        await update.message.reply_text("❌ Key not found.")

async def view_logs(update, context):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Not authorized.")
        return

    used_keys = {k: v for k, v in key_store.items() if v["used"]}
    if not used_keys:
        await update.message.reply_text("No used keys yet.")
        return

    msg = f"📋 *Used Keys Log* ({len(used_keys)} total)\n\n"
    for k, v in used_keys.items():
        msg += f"`{k}` — User: {v['used_by']}\n"

    await update.message.reply_text(msg, parse_mode="Markdown")

# -------------------------------
# MAIN
# -------------------------------
def main():
    health_thread = threading.Thread(target=run_health_server, daemon=True)
    health_thread.start()
    print("Health check server running on port 8000")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[
            CommandHandler("redeem", redeem_command),
        ],
        states={
            SENDER: [MessageHandler(filters.TEXT & ~filters.COMMAND, sender_info)],
            RECIPIENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, recipient_info)]
        },
        fallbacks=[]
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("genkey", gen_key))
    app.add_handler(CommandHandler("listkeys", list_keys))
    app.add_handler(CommandHandler("delkey", del_key))
    app.add_handler(CommandHandler("viewlogs", view_logs))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(conv_handler)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("juicy.fo USPS Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
