import os
import asyncio
import aiosqlite
import datetime
import io
import requests
import json
from dotenv import load_dotenv
from telegram import (
    Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    LabeledPrice, Bot
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes,
    filters, CallbackQueryHandler, PreCheckoutQueryHandler
)
from crypto_pay_api_sdk import cryptopay
from aiohttp import web

load_dotenv()

# ==================== CONFIGURATION ====================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BOT = Bot(TELEGRAM_BOT_TOKEN)

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN")
CRYPTO_PAY = cryptopay.CryptoPay(CRYPTO_PAY_TOKEN)

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "change-this-secret-now")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x]  # e.g., 123456789

DB_FILE = 'voipguard.db'

PLANS = {
    "daily":   {"name": "Daily",   "usd": 2.0,  "stars": 100,  "days": 1},
    "weekly":  {"name": "Weekly",  "usd": 10.0, "stars": 500, "days": 7},
    "monthly": {"name": "Monthly", "usd": 30.0, "stars": 1500, "days": 30}
}

# ======================================================

# Database Initialization
async def init_db():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.executescript('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                premium_expiry TEXT,
                trust REAL DEFAULT 1.0
            );
            CREATE TABLE IF NOT EXISTS reports (
                number TEXT,
                platform TEXT,
                success INTEGER,
                timestamp TEXT,
                user_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS checks (
                user_id INTEGER,
                date TEXT,
                count INTEGER,
                PRIMARY KEY(user_id, date)
            );
        ''')
        await db.commit()

# User & Check Management
async def is_premium(user_id: int) -> bool:
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT premium_expiry FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        if row and row[0]:
            try:
                expiry = datetime.date.fromisoformat(row[0])
                return expiry >= datetime.date.today()
            except:
                return False
    return False

async def add_premium(user_id: int, days: int):
    expiry = (datetime.date.today() + datetime.timedelta(days=days)).isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO users (id, premium_expiry) VALUES (?, ?)", (user_id, expiry))
        await db.commit()
    await BOT.send_message(user_id, f"⭐ Premium activated! Valid for {days} days. Enjoy bulk checks and 5000/day limit!")

async def increment_check(user_id: int):
    today = datetime.date.today().isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT count FROM checks WHERE user_id=? AND date=?", (user_id, today))
        row = await cursor.fetchone()
        count = (row[0] + 1) if row else 1
        await db.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, ?)", (user_id, today, count))
        await db.commit()

async def get_remaining(user_id: int) -> int:
    limit = 5000 if await is_premium(user_id) else 5
    today = datetime.date.today().isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT count FROM checks WHERE user_id=? AND date=?", (user_id, today))
        row = await cursor.fetchone()
        used = row[0] if row else 0
    return max(0, limit - used)

# Report System
async def add_report(number: str, platform: str, success: bool, user_id: int):
    timestamp = datetime.datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?)",
                         (number, platform.lower(), 1 if success else 0, timestamp, user_id))
        await db.commit()

async def get_weighted_reports(number: str, platform: str = None) -> float:
    query = "SELECT success, timestamp FROM reports WHERE number = ?"
    params = [number]
    if platform:
        query += " AND platform = ?"
        params.append(platform.lower())
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()
    if not rows:
        return 100.0
    total_weight = 0
    weighted_success = 0
    now = datetime.datetime.utcnow()
    for success, ts_str in rows:
        try:
            ts = datetime.datetime.fromisoformat(ts_str)
            days_old = (now - ts).days
            weight = 1 / (days_old + 1)
            total_weight += weight
            weighted_success += success * weight
        except:
            continue
    return (weighted_success / total_weight) * 100 if total_weight > 0 else 100.0

# Scoring Engine (No Telethon)
async def calculate_score(number: str):
    # WhatsApp (public)
    wa_score = 100
    try:
        resp = requests.head(f"https://wa.me/{number[1:]}", allow_redirects=True, timeout=8)
        if resp.status_code == 200 and "chat" in resp.url.lower():
            wa_score = 0
    except:
        wa_score = 60

    # Telegram (community reports only)
    tg_score = await get_weighted_reports(number, "telegram")

    # Facebook (community)
    fb_score = await get_weighted_reports(number, "facebook")

    # General community
    community_score = await get_weighted_reports(number)

    # Provider reputation placeholder
    provider_rep = 70

    overall = (
        wa_score * 0.40 +
        tg_score * 0.25 +
        fb_score * 0.15 +
        community_score * 0.10 +
        provider_rep * 0.10
    )

    category = "GOOD 😊👍" if overall >= 70 else "MEDIUM ⚠️" if overall >= 40 else "BAD ❌"

    return {
        "whatsapp": round(wa_score),
        "telegram": round(tg_score),
        "facebook": round(fb_score),
        "community": round(community_score),
        "overall": round(overall),
        "category": category
    }

# ==================== COMMANDS ====================

DISCLAIMER = (
    "⚠️ **VoIPGuard Legal Notice**\n\n"
    "VoIPGuard provides probability-based risk analysis only.\n"
    "Results are not guarantees and do not access private databases.\n"
    "We use only public endpoints and community reports.\n"
    "You are responsible for complying with all platform Terms of Service.\n"
    "No liability for account bans, losses, or misuse.\n"
    "Use at your own risk."
)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        DISCLAIMER + "\n\n"
        "🔒 Welcome to *VoIPGuard Bot*!\n"
        "Evaluate VoIP number risk before purchase.\n\n"
        "Use /help for commands.",
        parse_mode='Markdown'
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "/check +1234567890 — Single number analysis\n"
        "/report +1234567890 whatsapp success|fail — Report outcome\n"
        "/bulkcheck — Upload .txt file (Premium only)\n"
        "/premium — Upgrade with Stars or Crypto\n"
        "/stats — Your daily usage"
    )
    await update.message.reply_text(text)

async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await get_remaining(user_id) <= 0:
        await update.message.reply_text("❌ Daily limit reached (5 free). Upgrade: /premium")
        return

    if not context.args or not context.args[0].startswith('+'):
        await update.message.reply_text("Usage: /check +2348111845738")
        return

    number = context.args[0]
    await update.message.reply_text("🔍 Analyzing...")
    score = await calculate_score(number)

    result = (
        f"📱 *VoIPGuard Analysis*\n\n"
        f"Number: `{number}`\n\n"
        f"WhatsApp: {score['whatsapp']}%\n"
        f"Telegram: {score['telegram']}%\n"
        f"Facebook: {score['facebook']}%\n"
        f"Community: {score['community']}%\n\n"
        f"Overall Score: *{score['overall']}%* → **{score['category']}**\n\n"
        f"{DISCLAIMER}"
    )
    await update.message.reply_text(result, parse_mode='Markdown')
    await increment_check(user_id)

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = " ".join(context.args).split()
    if len(args) < 3 or args[2] not in ("success", "fail"):
        await update.message.reply_text("Usage: /report +2348111845738 whatsapp success|fail")
        return
    number, platform, outcome = args[0], args[1].lower(), args[2] == "success"
    await add_report(number, platform, outcome, update.effective_user.id)
    await update.message.reply_text("✅ Report saved. Thank you for improving accuracy!")

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    remaining = await get_remaining(user_id)
    limit = 5000 if await is_premium(user_id) else 5
    status = "Premium ⭐" if await is_premium(user_id) else "Free"
    await update.message.reply_text(f"📊 Stats\nStatus: {status}\nRemaining today: {remaining}/{limit}")

async def bulkcheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not await is_premium(user_id):
        await update.message.reply_text("❌ Bulk check is Premium-only. Use /premium")
        return

    if not update.message.document or not update.message.document.file_name.lower().endswith('.txt'):
        await update.message.reply_text("Upload a .txt file with one number per line (e.g., +2348111845738)")
        return

    file = await update.message.document.get_file()
    data = await file.download_as_bytearray()
    numbers = [line.decode().strip() for line in data.splitlines() if line.strip().startswith('+')]

    if not numbers:
        await update.message.reply_text("No valid numbers found.")
        return

    status_msg = await update.message.reply_text(f"Processing {len(numbers)} numbers...")
    good, medium, bad = [], [], []

    for i, num in enumerate(numbers):
        score = await calculate_score(num)
        if score['overall'] >= 70:
            good.append(f"{num} — {score['overall']}% GOOD")
        elif score['overall'] >= 40:
            medium.append(f"{num} — {score['overall']}% MEDIUM")
        else:
            bad.append(f"{num} — {score['overall']}% BAD")
        await increment_check(user_id)
        if (i + 1) % 5 == 0:
            await status_msg.edit_text(f"Processed {i+1}/{len(numbers)}...")

    report_text = (
        f"VoIPGuard Bulk Report — {datetime.date.today()}\n\n"
        f"GOOD 😊👍 ({len(good)})\n" + "\n".join(good) + "\n\n"
        f"MEDIUM ⚠️ ({len(medium)})\n" + "\n".join(medium) + "\n\n"
        f"BAD ❌ ({len(bad)})\n" + "\n".join(bad) + "\n\n"
        f"{DISCLAIMER}"
    )

    report_file = io.BytesIO(report_text.encode())
    report_file.name = "voipguard_report.txt"

    await status_msg.edit_text("✅ Complete! Report attached.")
    await update.message.reply_document(InputFile(report_file))

async def premium(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton(f"{p['name']} — ⭐{p['stars']} Stars", callback_data=f"stars_{k}"),
         InlineKeyboardButton(f"${p['usd']} Crypto", callback_data=f"crypto_{k}")]
        for k, p in PLANS.items()
    ]
    await update.message.reply_text(
        "⭐ *Upgrade to Premium*\n\n"
        "Benefits:\n• 5000 checks/day\n• Bulk analysis & export\n• Higher accuracy over time\n\n"
        "Choose payment:",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data.startswith("stars_"):
        plan_key = data[6:]
        plan = PLANS[plan_key]
        await context.bot.send_invoice(
            chat_id=query.from_user.id,
            title=f"VoIPGuard {plan['name']} Premium",
            description="Unlimited checks + bulk analysis",
            payload=f"stars_{plan_key}_{query.from_user.id}",
            provider_token="",  # Empty for Stars
            currency="XTR",
            prices=[LabeledPrice(plan['name'], plan['stars'] * 100)],
        )

    elif data.startswith("crypto_"):
        plan_key = data[7:]
        plan = PLANS[plan_key]
        invoice = CRYPTO_PAY.createInvoice(
            amount=plan["usd"],
            asset="USDT",
            description=f"VoIPGuard {plan['name']} Premium",
            payload=json.dumps({"user_id": query.from_user.id, "plan": plan_key})
        )
        await query.edit_message_text(
            f"💳 Pay ${plan['usd']} (USDT recommended):\n{invoice.invoice_url}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Pay Now", url=invoice.invoice_url)]])
        )

async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    await query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payload = update.message.successful_payment.invoice_payload
    if payload.startswith("stars_"):
        parts = payload.split("_")
        plan_key = parts[1]
        user_id = int(parts[2])
        plan = PLANS[plan_key]
        await add_premium(user_id, plan["days"])

# Crypto Webhook
async def crypto_webhook(request):
    data = await request.json()
    if data.get("update_type") == "invoice_paid":
        payload = json.loads(data["payload"]["payload"])
        user_id = payload["user_id"]
        plan_key = payload["plan"]
        await add_premium(user_id, PLANS[plan_key]["days"])
    return web.Response(text="OK")

# ==================== MAIN ====================
async def main():
    await init_db()

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("check", check))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("premium", premium))
    app.add_handler(MessageHandler(filters.Document.TEXT, bulkcheck))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))

    # Crypto Pay webhook
    webhook_app = web.Application()
    webhook_app.router.add_post(f"/webhook/{WEBHOOK_SECRET}", crypto_webhook)
    runner = web.AppRunner(webhook_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080)))
    await site.start()

    print("VoIPGuard Bot is running – Ready for deployment!")
    await app.run_polling()

if __name__ == '__main__':
    asyncio.run(main())
