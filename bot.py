import logging
import psycopg2
import google.generativeai as genai
from telegram import Update
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, filters
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

# Environment Variables থেকে ডেটা নেওয়া
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
DB_URL = os.environ.get("DB_URL")

# চেক করা হচ্ছে টোকেনগুলো ঠিকমতো এসেছে কি না
if not TELEGRAM_BOT_TOKEN:
    print("ERROR: TELEGRAM_BOT_TOKEN is missing!")
    exit(1)
if not GEMINI_API_KEY:
    print("ERROR: GEMINI_API_KEY is missing!")
    exit(1)
if not DB_URL:
    print("ERROR: DB_URL is missing!")
    exit(1)

genai.configure(api_key=GEMINI_API_KEY)
# মডেলের নাম আপডেট করা হলো (যদি 2.5 না থাকে তবে 1.5 ব্যবহার করবে)
try:
    model = genai.GenerativeModel('gemini-2.5-flash-lite')
except:
    model = genai.GenerativeModel('gemini-1.5-flash')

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
        print("✅ Database initialized successfully.")
    except Exception as e:
        print(f"❌ DB Init Error: {e}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = ("স্বাগতম! আমি **অরন্যা**, SC Scan-এর ডেটাবেস-কানেক্টেড এআই অ্যাসিস্ট্যান্ট।\n\n"
           "প্রথমে আপনার অ্যাপের ইমেইল দিয়ে নিজেকে লিংক করুন:\n"
           "`/link আপনার_ইমেইল@gmail.com`\n\n"
           "এরপর আপনি আমাকে যেকোনো প্রশ্ন করতে পারেন।")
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
            await context.bot.send_message(chat_id=chat_id, text=f"✅ সফলভাবে লিংক হয়েছে: {email}\nএখন আপনি অরন্যাকে প্রশ্ন করতে পারেন!")
        else:
            await context.bot.send_message(chat_id=chat_id, text="❌ এই ইমেইলটি আমাদের অ্যাপে পাওয়া যায়নি। আগে অ্যাপে গুগল দিয়ে লগইন করুন।")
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
    Your tone should be polite, professional, and friendly. Always introduce yourself as Aranya if asked.
    
    The user's app email is: {user_email if user_email else 'Not Linked'}.
    The user's current watchlist contains: {watchlist_str}.
    
    User's question: {user_message}
    
    Answer the question in Bengali. If they ask about their watchlist, use the provided list.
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
    print(f"AI Error: {e}") # এটি টার্মিনালে এরর দেখাবে
    await context.bot.send_message(chat_id=chat_id, text=f"দুঃখিত, এরর: {str(e)[:100]}...") # এটি টেলিগ্রামে দেখাবে
class WebServer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        self.wfile.write(b"Aranya Bot is running!")

def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), WebServer)
    server.serve_forever()

if __name__ == '__main__':
    init_bot_db()
    threading.Thread(target=run_web_server, daemon=True).start()
    
    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('link', link_account))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), chat_with_ai))
    
    print("অরন্যা বট চালু হয়েছে...")
    application.run_polling()
