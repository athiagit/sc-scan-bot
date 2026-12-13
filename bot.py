import logging
import psycopg2
import google.generativeai as genai
from telegram import Update
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, filters
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import yfinance as yf

# Environment Variables
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
DB_URL = os.environ.get("DB_URL")

if not TELEGRAM_BOT_TOKEN or not GEMINI_API_KEY or not DB_URL:
    print("ERROR: Environment Variables missing!")
    exit(1)

# জেমিনাই কনফিগার
genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel('gemini-3.5-flash-lite')

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)

def get_db_connection():
    return psycopg2.connect(DB_URL)

def init_bot_db():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS telegram_links (
                chat_id TEXT PRIMARY KEY,
                email TEXT NOT NULL
            );
        """)
        conn.commit()
        cur.close()
        conn.close()
        print("✅ Database initialized.")
    except Exception as e:
        print(f"❌ DB Init Error: {e}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = ("স্বাগতম! আমি **অরন্যা**, SC Scan-এর ডেটাবেস-কানেক্টেড এআই অ্যাসিস্ট্যান্ট।\n\n"
           "প্রথমে আপনার অ্যাপের ইমেইল দিয়ে নিজেকে লিংক করুন:\n"
           "`/link আপনার_ইমেইল@gmail.com`\n\n"
           "এরপর আপনি প্রাইস অ্যালার্ট পাবেন এবং অরন্যাকে প্রশ্ন করতে পারবেন।")
    await context.bot.send_message(chat_id=update.effective_chat.id, text=msg, parse_mode="Markdown")

async def link_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not context.args:
        await context.bot.send_message(chat_id=chat_id, text="ব্যবহারবিধি: `/link your_email@gmail.com`", parse_mode="Markdown")
        return
    
    email = context.args[0].lower().strip()
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT email FROM users WHERE email = %s", (email,))
        user_exists = cur.fetchone()
        
        if user_exists:
            cur.execute("""
                INSERT INTO telegram_links (chat_id, email) VALUES (%s, %s)
                ON CONFLICT (chat_id) DO UPDATE SET email = EXCLUDED.email
            """, (chat_id, email))
            conn.commit()
            await context.bot.send_message(chat_id=chat_id, text=f"✅ সফলভাবে লিংক হয়েছে: {email}")
        else:
            await context.bot.send_message(chat_id=chat_id, text="❌ এই ইমেইলটি আমাদের অ্যাপে পাওয়া যায়নি।")
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Link Error: {e}")
        await context.bot.send_message(chat_id=chat_id, text="ডেটাবেসে সমস্যা হচ্ছে।")

async def chat_with_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    user_message = update.message.text
    
    user_email = None
    watchlist_str = "খালি"
    
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT email FROM telegram_links WHERE chat_id = %s", (chat_id,))
        row = cur.fetchone()
        
        if row:
            user_email = row[0]
            cur.execute("SELECT symbol FROM watchlist WHERE email = %s", (user_email,))
            watchlist = [r[0] for r in cur.fetchall()]
            if watchlist:
                watchlist_str = ", ".join(watchlist)
                
        cur.close()
        conn.close()
    except Exception as e:
        print(f"DB Fetch Error: {e}")

    await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    
    prompt = f"""
    You are Aranya (অরন্যা), an intelligent and helpful AI trading assistant for the SC Scan app.
    The user's app email is: {user_email if user_email else 'Not Linked'}.
    The user's current watchlist contains: {watchlist_str}.
    User's question: {user_message}
    Answer the question in Bengali.
    """
    
    try:
        response = model.generate_content(prompt)
        ai_reply = response.text
        if len(ai_reply) > 4000:
            for i in range(0, len(ai_reply), 4000):
                await context.bot.send_message(chat_id=chat_id, text=ai_reply[i:i+4000])
        else:
            await context.bot.send_message(chat_id=chat_id, text=ai_reply)
    except Exception as e:
        print(f"AI Error Details: {e}")
        error_msg = str(e)[:150] 
        await context.bot.send_message(chat_id=chat_id, text=f"দুঃখিত, এরর: {error_msg}")

# ==============================================================================
# প্রাইস অ্যালার্ট চেকার (আলাদা থ্রেডে চলবে)
# ==============================================================================
def get_current_price(symbol):
    try:
        if "USDT" in symbol:
            url = f"https://data-api.binance.vision/api/v3/ticker/price?symbol={symbol}"
            res = requests.get(url, timeout=5).json()
            return float(res['price'])
        else:
            ticker = yf.Ticker(symbol)
            data = ticker.history(period="1d")
            if not data.empty:
                return float(data['Close'].iloc[-1])
    except Exception as e:
        print(f"Price fetch error for {symbol}: {e}")
    return None

def alert_checker_loop(bot_token):
    print("🚀 Alert Checker Thread Started.")
    while True:
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                SELECT a.id, a.symbol, a.target_price, a.condition, t.chat_id 
                FROM alerts a
                JOIN telegram_links t ON a.email = t.email
            """)
            alerts = cur.fetchall()
            
            for alert in alerts:
                alert_id, symbol, target_price, condition, chat_id = alert
                current_price = get_current_price(symbol)
                
                if current_price is None:
                    continue
                    
                triggered = False
                msg = ""
                if condition == 'above' and current_price >= target_price:
                    triggered = True
                    msg = f"🚨 **অ্যালার্ট ট্রিগার!**\n\n{symbol} এর দাম এখন **${current_price:.4f}**, যা আপনার টার্গেট **${target_price}** এর উপরে চলে গেছে।"
                elif condition == 'below' and current_price <= target_price:
                    triggered = True
                    msg = f"🚨 **অ্যালার্ট ট্রিগার!**\n\n{symbol} এর দাম এখন **${current_price:.4f}**, যা আপনার টার্গেট **${target_price}** এর নিচে নেমে গেছে।"
                    
                if triggered:
                    # requests দিয়ে সরাসরি টেলিগ্রামে মেসেজ পাঠানো হচ্ছে
                    send_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                    payload = {"chat_id": chat_id, "text": msg, "parse_mode": "Markdown"}
                    requests.post(send_url, data=payload)
                    
                    cur.execute("DELETE FROM alerts WHERE id = %s", (alert_id,))
                    conn.commit()
                    
            cur.close()
            conn.close()
        except Exception as e:
            print(f"Alert Checker Error: {e}")
            
        time.sleep(300) # ৩০০ সেকেন্ড = ৫ মিনিট অপেক্ষা করবে

class WebServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        self.wfile.write(b"Aranya Bot and Alert Service is running!")

def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), WebServer)
    server.serve_forever()

if __name__ == '__main__':
    init_bot_db()
    threading.Thread(target=run_web_server, daemon=True).start()
    
    # অ্যালার্ট চেকার থ্রেড চালু করা
    alert_thread = threading.Thread(target=alert_checker_loop, args=(TELEGRAM_BOT_TOKEN,), daemon=True)
    alert_thread.start()
    
    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('link', link_account))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), chat_with_ai))
    
    print("অরন্যা বট এবং অ্যালার্ট সার্ভিস চালু হয়েছে...")
    application.run_polling()
