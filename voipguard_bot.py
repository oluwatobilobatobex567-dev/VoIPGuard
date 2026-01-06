#!/usr/bin/env python3
import os
import asyncio
import aiosqlite
import datetime
import io
import json
import uuid
from dotenv import load_dotenv
from telegram import (
    Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    LabeledPrice, PreCheckoutQuery, Bot
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes,
    filters, CallbackQueryHandler, PreCheckoutQueryHandler
)
from telethon.sync import TelegramClient
from telethon.tl.functions.contacts import ImportContactsRequest, DeleteContactsRequest
from telethon.tl.types import InputPhoneContact
from telethon.errors import FloodWaitError
from crypto_pay_api_sdk import cryptopay
from aiohttp import web
import aiohttp

load_dotenv()

# ==================== CONFIGURATION ====================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN not set in environment")
BOT = Bot(TELEGRAM_BOT_TOKEN)

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN")
CRYPTO_PAY = cryptopay.CryptoPay(CRYPTO_PAY_TOKEN) if CRYPTO_PAY_TOKEN else None

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", uuid.uuid4().hex)  # Set in env or generate

TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
TELEGRAM_PHONE = os.getenv("TELEGRAM_PHONE", "")

ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS", "").split(","))) if os.getenv("ADMIN_IDS") else []

DB_FILE = 'voipguard.db'

# Plans (Stars + Crypto)
PLANS = {
    "daily":   {"name": "Daily",   "usd": 2.0,  "stars": 100,  "days": 1},
    "weekly":  {"name": "Weekly",  "usd": 10.0, "stars": 500,  "days": 7},
    "monthly": {"name": "Monthly", "usd": 30.0, "stars": 1500, "days": 30}
}

client = TelegramClient('voipguard_session', TELEGRAM_API_ID, TELEGRAM_API_HASH)

# Global aiohttp session (initialized in main)
HTTP_SESSION: aiohttp.ClientSession | None = None

# ======================================================

# Database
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

async def is_premium(user_id: int) -> bool:
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT premium_expiry FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        if row and row[0]:
            try:
                expiry = datetime.date.fromisoformat(row[0])
                return expiry >= datetime.date.today()
            except Exception:
                return False
    return False

async def add_premium(user_id: int, days: int):
    expiry = (datetime.date.today() + datetime.timedelta(days=days)).isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT OR REPLACE INTO users (id, premium_expiry) VALUES (?, ?)", (user_id, expiry))
        await db.commit()
    try:
        await BOT.send_message(user_id, f"⭐ Premium activated! Valid for {days} days. Enjoy unlimited checks!")
    except Exception:
        pass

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

async def add_report(number: str, platform: str, success: bool, user_id: int):
    timestamp = datetime.datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?)",
                         (number, platform.lower(), 1 if success else 0, timestamp, user_id))
        await db.commit()

async def get_weighted_reports(number: str, platform: str = None):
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
    total_weight = 0.0
    weighted_success = 0.0
    now = datetime.datetime.utcnow()
    for success, ts in rows:
        try:
            ts_dt = datetime.datetime.fromisoformat(ts)
        except Exception:
            ts_dt = now
        days_old = max(0, (now - ts_dt).days)
        weight = 1.0 / (days_old + 1)
        total_weight += weight
        weighted_success += success * weight
    return (weighted_success / total_weight) * 100 if total_weight > 0 else 100.0

# Scoring Engine
async def calculate_score(number: str, user_id: int = 0):
    global HTTP_SESSION
    # WhatsApp (public wa.me)
    wa_score = 100
    try:
        if HTTP_SESSION is None:
            # fallback to synchronous requests only if session missing
            import requests
            resp = requests.head(f"https://wa.me/{number[1:]}", allow_redirects=True, timeout=8)
            if resp.status_code == 200 and "chat" in resp.url.lower():
                wa_score = 0
        else:
            url = f"https://wa.me/{number[1:]}"
            try:
                timeout = aiohttp.ClientTimeout(total=8)
                async with HTTP_SESSION.head(url, allow_redirects=True, timeout=timeout) as resp:
                    # If a redirect ended on a chat URL, we consider it present
                    final_url = str(resp.url).lower()
                    if resp.status == 200 and "chat" in final_url:
                        wa_score = 0
            except asyncio.TimeoutError:
                wa_score = 60
            except Exception:
                wa_score = 60
    except Exception:
        wa_score = 60  # uncertain

    # Telegram (premium-only direct check)
    tg_score = 100
    try:
        if user_id and await is_premium(user_id):
            try:
                contact = InputPhoneContact(0, number, "temp", "")
                imported = await client(ImportContactsRequest([contact]))
                if getattr(imported, 'users', None):
                    tg_score = 0
                # Attempt cleanup but don't fail if it errors
                try:
                    ids = []
                    for u in getattr(imported, 'users', []) or []:
                        if hasattr(u, 'id'):
                            ids.append(u.id)
                    if ids:
                        await client(DeleteContactsRequest(ids))
                except Exception:
                    pass
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds)
            except Exception:
                tg_score = 60
        else:
            tg_score = 100
    except Exception:
        tg_score = 60

    # Facebook & Community
    fb_score = await get_weighted_reports(number, "facebook")
    community_score = await get_weighted_reports(number)

    # Provider reputation (example)
    provider_rep = 70  # can be expanded with prefix DB

    overall = (
        wa_score * 0.35 +
        tg_score * 0.30 +
        fb_score * 0.15 +
        community_score * 0.10 +
        provider_rep * 0.10
    )
    if overall >= 70:
        category = "GOOD 😊👍"
    elif overall >= 40:
        category = "MEDIUM ⚠️"
    else:
        category = "BAD ❌"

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
        "Use /help to see commands.",
        parse_mode='Markdown'
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "/check +1234567890 — Single number analysis\n"
        "/bulkcheck — Upload .txt file (Premium only)\n"
        "/report +1234567890 whatsapp success|fail — Report outcome\n"
        "/premium — Upgrade with Stars or Crypto\n"
        "/stats — Your daily usage\n"
    )
    if update.effective_user.id in ADMIN_IDS:
        text += "/adminstats — Global stats (Admin)\n"
    await update.message.reply_text(text)

async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await get_remaining(user_id) <= 0:
        await update.message.reply_text("❌ Daily limit reached (5 free). Upgrade: /premium")
        return

    if not context.args or not context.args[0].startswith('+'):
        await update.message.reply_text("Usage: /check +584123456789")
        return

    number = context.args[0]
    await update.message.reply_text("🔍 Analyzing...")
    score = await calculate_score(number, user_id)

    result = (
        f"📱 *VoIPGuard Analysis*\n\n"
        f"Number: `{number}`\n\n"
        f"WhatsApp: {score['whatsapp']}%\n"
        f"Telegram: {score['telegram']}%\n"
        f"Facebook: {score['facebook']}%\n"
        f"Community: {score['community']}%\n\n"
        f"Overall Risk Score: *{score['overall']}%* → **{score['category']}**\n\n"
        f"{DISCLAIMER}"
    )
    await update.message.reply_text(result, parse_mode='Markdown')
    await increment_check(user_id)

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) < 3 or args[2] not in ("success", "fail"):
        await update.message.reply_text("Usage: /report +1234567890 whatsapp success|fail")
        return
    number, platform, outcome = args[0], args[1].lower(), args[2] == "success"
    await add_report(number, platform, outcome, update.effective_user.id)
    await update.message.reply_text("✅ Report saved. Thank you!")

async def bulkcheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not await is_premium(user_id):
        await update.message.reply_text("❌ Bulk check is Premium-only. Use /premium")
        return

    if not update.message.document or not (update.message.document.file_name or "").endswith('.txt'):
        await update.message.reply_text("Please upload a .txt file with one number per line (+format).")
        return

    file = await update.message.document.get_file()
    data = await file.download_as_bytearray()
    try:
        text = data.decode('utf-8')
    except Exception:
        text = data.decode('latin1')
    numbers = [line.strip() for line in text.splitlines() if line.strip().startswith('+')]

    if not numbers:
        await update.message.reply_text("No valid numbers found.")
        return

    status_msg = await update.message.reply_text(f"Processing {len(numbers)} numbers...")
    good, medium, bad = [], [], []

    for i, num in enumerate(numbers):
        score = await calculate_score(num, user_id)
        if score['overall'] >= 70:
            good.append(f"{num} — {score['overall']}% GOOD")
        elif score['overall'] >= 40:
            medium.append(f"{num} — {score['overall']}% MEDIUM")
        else:
            bad.append(f"{num} — {score['overall']}% BAD")
        await increment_check(user_id)
        if (i + 1) % 10 == 0:
            await status_msg.edit_text(f"Processed {i+1}/{len(numbers)}...")

    report = (
        f"VoIPGuard Bulk Report ({datetime.date.today()})\n\n"
        f"GOOD 😊👍 ({len(good)})\n" + ("\n".join(good[:50]) if good else "") + ("\n..." if len(good)>50 else "") + "\n\n"
        f"MEDIUM ⚠️ ({len(medium)})\n" + ("\n".join(medium[:50]) if medium else "") + ("\n..." if len(medium)>50 else "") + "\n\n"
        f"BAD ❌ ({len(bad)})\n" + ("\n".join(bad[:50]) if bad else "") + ("\n..." if len(bad)>50 else "") + "\n\n"
        f"{DISCLAIMER}"
    )

    file_io = io.BytesIO(report.encode())
    file_io.name = "voipguard_report.txt"
    await status_msg.edit_text("✅ Done! Report attached.")
    await update.message.reply_document(InputFile(file_io))

async def premium(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton(f"{p['name']} — ⭐{p['stars']} Stars", callback_data=f"stars_{key}"),
         InlineKeyboardButton(f"${p['usd']} Crypto", callback_data=f"crypto_{key}")]
        for key, p in PLANS.items()
    ]
    await update.message.reply_text(
        "⭐ *Upgrade to Premium*\n\n"
        "Unlock:\n• 5000 checks/day\n• Bulk analysis\n• Direct Telegram status\n\n"
        "Choose payment method:",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data.startswith("stars_"):
        plan_key = data[6:]
        plan = PLANS.get(plan_key)
        if not plan:
            await query.edit_message_text("Plan not found.")
            return
        # NOTE: provider_token empty is intentional for placeholder
        try:
            await context.bot.send_invoice(
                chat_id=query.from_user.id,
                title=f"{plan['name']} Premium",
                description="Unlimited checks + bulk",
                payload=f"stars_{plan_key}_{query.from_user.id}",
                provider_token="",  # Fill with valid provider token for real payments
                currency="XTR",
                prices=[LabeledPrice(plan['name'], plan['stars'] * 100)],  # currency subunits
                start_parameter="voipguard"
            )
        except Exception as e:
            await query.edit_message_text(f"Failed to create invoice: {e}")

    elif data.startswith("crypto_"):
        plan_key = data[7:]
        plan = PLANS.get(plan_key)
        if not plan:
            await query.edit_message_text("Plan not found.")
            return
        if CRYPTO_PAY is None:
            await query.edit_message_text("Crypto pay is not configured.")
            return
        try:
            invoice = CRYPTO_PAY.createInvoice(
                amount=plan["usd"],
                asset="USDT",
                description=f"{plan['name']} Premium",
                payload=json.dumps({"user_id": query.from_user.id, "plan": plan_key})
            )
            url = getattr(invoice, 'invoice_url', None) or invoice.get('invoice_url') if isinstance(invoice, dict) else None
            await query.edit_message_text(
                f"💳 Pay ${plan['usd']} (USDT recommended):\n{url}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Pay Now", url=url)]])
            )
        except Exception as e:
            await query.edit_message_text(f"Failed to create crypto invoice: {e}")

async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query: PreCheckoutQuery = update.pre_checkout_query
    await query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        payload = update.message.successful_payment.invoice_payload
        if payload.startswith("stars_"):
            _, plan_key, user_id = payload.split("_")
            user_id = int(user_id)
            plan = PLANS.get(plan_key)
            if plan:
                await add_premium(user_id, plan["days"])
    except Exception:
        pass

# Crypto Webhook
async def crypto_webhook(request):
    try:
        data = await request.json()
    except Exception:
        return web.Response(status=400, text="invalid json")
    try:
        if data.get("update_type") == "invoice_paid":
            # payload shape may vary depending on SDK/webhook; try to find inner payload
            payload_raw = data.get("payload") or {}
            payload_text = payload_raw.get("payload") if isinstance(payload_raw, dict) else None
            if not payload_text:
                payload_text = data.get("payload", {}).get("payload", None)
            if payload_text:
                payload = json.loads(payload_text)
                user_id = payload["user_id"]
                plan_key = payload["plan"]
                await add_premium(user_id, PLANS[plan_key]["days"])
    except Exception:
        pass
    return web.Response(text="OK")

async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM users WHERE premium_expiry >= ?", (datetime.date.today().isoformat(),))
        premium_count = (await cursor.fetchone())[0]
        cursor = await db.execute("SELECT COUNT(*) FROM reports")
        reports_count = (await cursor.fetchone())[0]
    await update.message.reply_text(f"Admin Stats:\nPremium users: {premium_count}\nTotal reports: {reports_count}")

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remaining = await get_remaining(update.effective_user.id)
    await update.message.reply_text(f"Remaining today: {remaining}")

# ==================== MAIN ====================
async def main():
    global HTTP_SESSION
    await init_db()
    await client.start()
    HTTP_SESSION = aiohttp.ClientSession()

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("check", check))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("premium", premium))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("adminstats", admin_stats))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.Document.TEXT, bulkcheck))

    # Webhook server for Crypto Pay
    webhook_app = web.Application()
    webhook_app.router.add_post(f"/webhook/{WEBHOOK_SECRET}", crypto_webhook)
    runner = web.AppRunner(webhook_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080)))
    await site.start()

    print("VoIPGuard Bot is running...")
    await app.run_polling()

    # close session on exit
    if HTTP_SESSION:
        await HTTP_SESSION.close()

if __name__ == '__main__':
    asyncio.run(main())