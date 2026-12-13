import asyncio
import logging
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import google.generativeai as genai
import psycopg2
import requests
import yfinance as yf
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==============================================================================
# লগিং (flush হয়, তাই হোস্টিং কনসোলে সাথে সাথে দেখা যাবে)
# ==============================================================================
logging.basicConfig(
    stream=sys.stdout,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx প্রতিটি রিকোয়েস্টের পুরো URL লগ করে, যাতে বটের টোকেন থাকে। তাই এগুলো চুপ করানো হলো।
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("aranya")

# ==============================================================================
# Environment Variables
# ==============================================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
DB_URL = os.environ.get("DB_URL")

if not TELEGRAM_BOT_TOKEN or not GEMINI_API_KEY or not DB_URL:
    log.error("Environment Variables missing! (TELEGRAM_BOT_TOKEN / GEMINI_API_KEY / DB_URL)")
    sys.exit(1)

# অ্যাপের SQLAlchemy URL (postgresql+psycopg://...) হলেও যেন psycopg2 পড়তে পারে
DB_URL = re.sub(r"^postgresql\+\w+://", "postgresql://", DB_URL.strip())

# কত সেকেন্ড পরপর দাম চেক হবে (ডিফল্ট ৬০ সেকেন্ড)
try:
    CHECK_INTERVAL = max(30, int(os.environ.get("ALERT_INTERVAL", "60")))
except ValueError:
    CHECK_INTERVAL = 60

# জেমিনাই কনফিগার
genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-3.5-flash-lite")

SYMBOL_RE = re.compile(r"^[A-Z0-9.\-=^]{1,20}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def get_db_connection():
    return psycopg2.connect(DB_URL, connect_timeout=10)


def init_bot_db():
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_links (
                        chat_id TEXT PRIMARY KEY,
                        email TEXT NOT NULL
                    );
                    """
                )
            conn.commit()
        finally:
            conn.close()
        log.info("✅ Database initialized.")
    except Exception as e:
        log.error("❌ DB Init Error: %s", e)


# ==============================================================================
# টেলিগ্রামে মেসেজ পাঠানো (অ্যালার্ট চেকার এটা ব্যবহার করে)
# ==============================================================================
def send_telegram(chat_id, text):
    """মেসেজ সত্যিই পাঠানো গেলে True ফেরত দেয়।"""
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=10,
        )
        if r.ok:
            return True
        log.warning("Telegram send failed: HTTP %s %s", r.status_code, r.text[:200])
    except requests.RequestException as e:
        # e.message-এ URL (টোকেনসহ) থাকতে পারে, তাই শুধু ধরনটা লগ করা হচ্ছে
        log.warning("Telegram send error: %s", type(e).__name__)
    return False


# ==============================================================================
# বটের কমান্ড
# ==============================================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "স্বাগতম! আমি অরন্যা, SC Scan-এর এআই অ্যাসিস্ট্যান্ট।\n\n"
        "প্রথমে আপনার অ্যাপের ইমেইল দিয়ে নিজেকে লিংক করুন:\n"
        "/link আপনার_ইমেইল@gmail.com\n\n"
        "এরপর আপনি প্রাইস অ্যালার্ট পাবেন এবং অরন্যাকে প্রশ্ন করতে পারবেন।\n\n"
        "অন্যান্য কমান্ড:\n"
        "/status - লিংক ও অ্যালার্টের অবস্থা\n"
        "/myalerts - আপনার অ্যালার্টের তালিকা\n"
        "/testalert - টেস্ট নোটিফিকেশন পাঠান\n"
        "/unlink - লিংক বাতিল করুন"
    )
    await context.bot.send_message(chat_id=update.effective_chat.id, text=msg)


async def link_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not context.args:
        await context.bot.send_message(chat_id=chat_id, text="ব্যবহারবিধি: /link your_email@gmail.com")
        return

    email = context.args[0].lower().strip()
    if not EMAIL_RE.match(email) or len(email) > 254:
        await context.bot.send_message(chat_id=chat_id, text="❌ ইমেইলের ফরম্যাট সঠিক নয়।")
        return

    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT email FROM users WHERE LOWER(email) = %s", (email,))
                user_exists = cur.fetchone()
                if user_exists:
                    cur.execute(
                        """
                        INSERT INTO telegram_links (chat_id, email) VALUES (%s, %s)
                        ON CONFLICT (chat_id) DO UPDATE SET email = EXCLUDED.email
                        """,
                        (chat_id, email),
                    )
                    conn.commit()
                    await context.bot.send_message(chat_id=chat_id, text=f"✅ সফলভাবে লিংক হয়েছে: {email}")
                else:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text="❌ এই ইমেইলটি অ্যাপে পাওয়া যায়নি। আগে অ্যাপে গুগল দিয়ে একবার লগইন করুন।",
                    )
        finally:
            conn.close()
    except Exception as e:
        log.error("Link Error: %s", e)
        await context.bot.send_message(chat_id=chat_id, text="ডেটাবেসে সমস্যা হচ্ছে।")


def _get_linked_email(cur, chat_id):
    cur.execute("SELECT email FROM telegram_links WHERE chat_id = %s", (chat_id,))
    row = cur.fetchone()
    return row[0] if row else None


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                email = _get_linked_email(cur, chat_id)
                if not email:
                    text = "❌ এই চ্যাট কোনো অ্যাকাউন্টের সাথে লিংক করা নেই।\n/link আপনার_ইমেইল@gmail.com"
                else:
                    cur.execute("SELECT COUNT(*) FROM alerts WHERE LOWER(email) = LOWER(%s)", (email,))
                    count = cur.fetchone()[0]
                    text = (
                        f"✅ লিংক করা ইমেইল: {email}\n"
                        f"🔔 সক্রিয় অ্যালার্ট: {count}টি\n"
                        f"⏱ প্রতি {CHECK_INTERVAL} সেকেন্ডে দাম চেক হয়"
                    )
        finally:
            conn.close()
    except Exception as e:
        log.error("Status Error: %s", e)
        text = "ডেটাবেসে সমস্যা হচ্ছে।"
    await context.bot.send_message(chat_id=chat_id, text=text)


async def my_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                email = _get_linked_email(cur, chat_id)
                if not email:
                    text = "আগে /link দিয়ে অ্যাকাউন্ট লিংক করুন।"
                else:
                    cur.execute(
                        "SELECT symbol, condition, target_price FROM alerts "
                        "WHERE LOWER(email) = LOWER(%s) ORDER BY created_at DESC LIMIT 30",
                        (email,),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        text = "কোনো সক্রিয় অ্যালার্ট নেই। অ্যাপের অ্যালার্ট ট্যাব থেকে সেট করুন।"
                    else:
                        lines = ["🔔 আপনার অ্যালার্টগুলো:"]
                        for sym, cond, price in rows:
                            arrow = "উপরে গেলে" if cond == "above" else "নিচে নামলে"
                            lines.append(f"• {sym} — {arrow} → {price}")
                        text = "\n".join(lines)
        finally:
            conn.close()
    except Exception as e:
        log.error("MyAlerts Error: %s", e)
        text = "ডেটাবেসে সমস্যা হচ্ছে।"
    await context.bot.send_message(chat_id=chat_id, text=text)


async def test_alert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যালার্ট চেকার যে পথে মেসেজ পাঠায়, ঠিক সেই পথেই একটা টেস্ট মেসেজ পাঠায়।"""
    chat_id = str(update.effective_chat.id)
    ok = await asyncio.to_thread(send_telegram, chat_id, "✅ টেস্ট অ্যালার্ট: নোটিফিকেশন ঠিকমতো কাজ করছে!")
    if not ok:
        await context.bot.send_message(chat_id=chat_id, text="❌ টেস্ট মেসেজ পাঠানো যায়নি। কনসোল লগ দেখুন।")


async def unlink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM telegram_links WHERE chat_id = %s", (chat_id,))
            conn.commit()
        finally:
            conn.close()
        text = "লিংক বাতিল করা হয়েছে।"
    except Exception as e:
        log.error("Unlink Error: %s", e)
        text = "ডেটাবেসে সমস্যা হচ্ছে।"
    await context.bot.send_message(chat_id=chat_id, text=text)


# ==============================================================================
# এআই চ্যাট (প্রতি চ্যাটে ঘণ্টায় সর্বোচ্চ ২০টি প্রশ্ন, যাতে আপনার Gemini কোটা শেষ না হয়)
# ==============================================================================
_recent_requests = {}


def is_rate_limited(chat_id, limit=20, window=3600):
    now = time.time()
    recent = [t for t in _recent_requests.get(chat_id, []) if now - t < window]
    if len(recent) >= limit:
        _recent_requests[chat_id] = recent
        return True
    recent.append(now)
    _recent_requests[chat_id] = recent
    return False


async def chat_with_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    user_message = (update.message.text or "")[:1500]

    if is_rate_limited(chat_id):
        await context.bot.send_message(chat_id=chat_id, text="আপনি অনেক বেশি প্রশ্ন করেছেন। কিছুক্ষণ পর আবার চেষ্টা করুন।")
        return

    user_email = None
    watchlist_str = "খালি"

    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                user_email = _get_linked_email(cur, chat_id)
                if user_email:
                    cur.execute("SELECT symbol FROM watchlist WHERE LOWER(email) = LOWER(%s)", (user_email,))
                    watchlist = [r[0] for r in cur.fetchall()]
                    if watchlist:
                        watchlist_str = ", ".join(watchlist)
        finally:
            conn.close()
    except Exception as e:
        log.error("DB Fetch Error: %s", e)

    await context.bot.send_chat_action(chat_id=chat_id, action="typing")

    prompt = f"""
    You are Aranya (অরন্যা), an intelligent and helpful AI trading assistant for the SC Scan app.
    The user's app email is: {user_email if user_email else 'Not Linked'}.
    The user's current watchlist contains: {watchlist_str}.
    User's question: {user_message}
    Answer the question in Bengali.
    """

    try:
        # Gemini কল ব্লকিং, তাই আলাদা থ্রেডে চালানো হচ্ছে, যেন বট আটকে না যায়
        response = await asyncio.to_thread(model.generate_content, prompt)
        ai_reply = response.text
        for i in range(0, len(ai_reply), 4000):
            await context.bot.send_message(chat_id=chat_id, text=ai_reply[i:i + 4000])
    except Exception as e:
        log.error("AI Error: %s", str(e)[:300])
        await context.bot.send_message(chat_id=chat_id, text="দুঃখিত, এখন উত্তর দিতে পারছি না। একটু পরে আবার চেষ্টা করুন।")


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Bot handler error: %s", type(context.error).__name__)


# ==============================================================================
# প্রাইস অ্যালার্ট চেকার (আলাদা থ্রেডে চলে)
# ==============================================================================
def get_current_price(symbol):
    if not SYMBOL_RE.match(symbol):
        log.warning("Skipping invalid symbol: %r", symbol[:30])
        return None
    try:
        if symbol.endswith("USDT"):
            res = requests.get(
                "https://data-api.binance.vision/api/v3/ticker/price",
                params={"symbol": symbol},
                timeout=8,
            )
            data = res.json()
            if "price" not in data:
                log.warning("Binance returned no price for %s: %s", symbol, str(data)[:120])
                return None
            return float(data["price"])
        # শেয়ার বাজার বন্ধ থাকলেও যেন শেষ ক্লোজিং দাম পাওয়া যায়, তাই ৫ দিনের ডেটা
        hist = yf.Ticker(symbol).history(period="5d")
        if not hist.empty:
            return float(hist["Close"].iloc[-1])
        log.warning("No price data for %s", symbol)
    except Exception as e:
        log.warning("Price fetch error for %s: %s", symbol, type(e).__name__)
    return None


def check_alerts_once():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT a.id, a.symbol, a.target_price, a.condition, t.chat_id
                FROM alerts a
                JOIN telegram_links t ON LOWER(a.email) = LOWER(t.email)
                """
            )
            alerts = cur.fetchall()

        log.info("Checking %d alert(s)", len(alerts))
        prices = {}  # একই সিম্বল বারবার না আনার জন্য

        for alert_id, symbol, target_price, condition, chat_id in alerts:
            try:
                symbol = (symbol or "").strip().upper()
                if symbol not in prices:
                    prices[symbol] = get_current_price(symbol)
                current_price = prices[symbol]
                if current_price is None:
                    continue

                target = float(target_price)
                msg = None
                if condition == "above" and current_price >= target:
                    msg = f"🚨 অ্যালার্ট ট্রিগার!\n\n{symbol} এর দাম এখন ${current_price:.4f}, যা আপনার টার্গেট ${target} এর উপরে চলে গেছে।"
                elif condition == "below" and current_price <= target:
                    msg = f"🚨 অ্যালার্ট ট্রিগার!\n\n{symbol} এর দাম এখন ${current_price:.4f}, যা আপনার টার্গেট ${target} এর নিচে নেমে গেছে।"

                if msg is None:
                    continue

                # মেসেজ সত্যিই গেলে তবেই অ্যালার্ট মুছবে, না গেলে পরের রাউন্ডে আবার চেষ্টা হবে
                if send_telegram(chat_id, msg):
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM alerts WHERE id = %s", (alert_id,))
                    conn.commit()
                    log.info("Alert %s (%s) triggered and sent.", alert_id, symbol)
                else:
                    log.warning("Alert %s (%s) triggered but message failed; will retry.", alert_id, symbol)
            except Exception as e:
                conn.rollback()
                log.error("Error handling alert %s: %s", alert_id, e)
    finally:
        conn.close()


def alert_checker_loop():
    log.info("🚀 Alert Checker Thread Started (every %ss).", CHECK_INTERVAL)
    while True:
        try:
            check_alerts_once()
        except Exception as e:
            log.error("Alert Checker Error: %s", e)
        time.sleep(CHECK_INTERVAL)


# ==============================================================================
# ছোট ওয়েব সার্ভার (হোস্টিং চালু রাখার জন্য)
# ==============================================================================
class WebServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Aranya Bot and Alert Service is running!")

    def log_message(self, format, *args):
        pass  # প্রতিটি পিং কনসোলে লগ হওয়া বন্ধ


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), WebServer)
    server.serve_forever()


if __name__ == "__main__":
    init_bot_db()
    threading.Thread(target=run_web_server, daemon=True).start()
    threading.Thread(target=alert_checker_loop, daemon=True).start()

    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("link", link_account))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("myalerts", my_alerts))
    application.add_handler(CommandHandler("testalert", test_alert))
    application.add_handler(CommandHandler("unlink", unlink))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), chat_with_ai))
    application.add_error_handler(on_error)

    log.info("অরন্যা বট এবং অ্যালার্ট সার্ভিস চালু হয়েছে...")
    application.run_polling()
