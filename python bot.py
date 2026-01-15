import os
import sys
import logging
import asyncio
import atexit
import sqlite3
import uuid
import time
import warnings
from typing import Tuple, Optional, Dict, List

# --- 1. WINDOWS & ENV FIXES ---
# Fix paths to be absolute (solves "File not found" errors in VS Code)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(SCRIPT_DIR)

# Fix Event Loop for Windows Python 3.10+
try:
    asyncio.get_running_loop()
except RuntimeError:
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    except Exception:
        pass

# Suppress "TgCrypto" warning since we are using pyaes on Windows
warnings.filterwarnings("ignore", message="TgCrypto is missing")

# --- 2. SELF-DIAGNOSIS ---
def check_environment():
    """Checks for libraries and .env file existence before crashing."""
    
    # Check Libraries
    missing = []
    for lib in ["dotenv", "pyrogram", "pyaes"]:
        try:
            __import__(lib)
        except ImportError:
            if lib == "dotenv": lib = "python-dotenv"
            missing.append(lib)
    
    if missing:
        print("\n❌ MISSING LIBRARIES")
        print(f"Run this: pip install {' '.join(missing)}")
        input("Press Enter to exit...")
        sys.exit(1)

    # Check .env File
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if not os.path.exists(env_path):
        print(f"\n❌ MISSING CONFIGURATION FILE")
        print(f"I could not find the '.env' file at:\n{env_path}")
        print("\nPlease create this file with your API_ID, BOT_TOKEN, etc.")
        input("Press Enter to exit...")
        sys.exit(1)

check_environment()

# Imports
from dotenv import load_dotenv
from pyrogram import Client, filters, enums
from pyrogram.types import Message
from pyrogram.errors import FileReferenceExpired, BadRequest, FloodWait, InputUserDeactivated, UserIsBlocked, PeerIdInvalid

# Load Config
load_dotenv(os.path.join(SCRIPT_DIR, ".env"))

# --- 3. LOGGING SETUP ---
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", mode="a", encoding="utf-8")
    ]
)
logger = logging.getLogger("FileBot")

# --- 4. CONFIG VALIDATION ---
try:
    API_ID = int(os.getenv("API_ID", 0))
    API_HASH = os.getenv("API_HASH")
    BOT_TOKEN = os.getenv("BOT_TOKEN")
    ADMIN_ID = int(os.getenv("ADMIN_ID", 0))
    BOT_USERNAME = os.getenv("BOT_USERNAME", "").replace("@", "")

    if not all([API_ID, API_HASH, BOT_TOKEN, ADMIN_ID, BOT_USERNAME]):
        raise ValueError("One or more .env variables are empty.")
except Exception as e:
    logger.critical(f"Configuration Error: {e}")
    print(f"\n❌ Configuration Error: {e}")
    print("Check your .env file values.")
    input("Press Enter to exit...")
    sys.exit(1)

# --- 5. DATABASE MANAGER ---
class Database:
    def __init__(self, db_name="database.db"):
        self.path = os.path.join(SCRIPT_DIR, db_name)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = asyncio.Lock() # Async lock for thread safety
        self.init_db()

    def init_db(self):
        with self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS files (
                    code TEXT PRIMARY KEY,
                    file_id TEXT NOT NULL,
                    file_unique_id TEXT NOT NULL,
                    file_type TEXT NOT NULL,
                    file_name TEXT,
                    caption TEXT,
                    created_at INTEGER,
                    downloads INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    joined_at INTEGER
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_unique_id ON files(file_unique_id)")

    async def execute(self, query: str, args: tuple = (), fetch: str = None):
        """Thread-safe async execution."""
        async with self.lock:
            def _run():
                cursor = self.conn.cursor()
                cursor.execute(query, args)
                if fetch:
                    res = cursor.fetchone() if fetch == 'one' else cursor.fetchall()
                    return res
                self.conn.commit()
                return None
            return await asyncio.to_thread(_run)

    def close(self):
        if self.conn:
            self.conn.close()

db = Database()
atexit.register(db.close)

# --- 6. BOT CLIENT ---
app = Client(
    "secure_file_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

# --- 7. HELPER FUNCTIONS ---
RATE_LIMIT = {}

def is_rate_limited(user_id: int) -> bool:
    now = time.time()
    if now - RATE_LIMIT.get(user_id, 0) < 1.5: # 1.5s delay
        return True
    RATE_LIMIT[user_id] = now
    return False

def get_file_details(msg: Message):
    media = msg.document or msg.video or msg.photo
    if not media: return None
    
    # Handle Photo List
    if isinstance(media, list): media = media[-1]
    
    f_type = "photo" if msg.photo else "video" if msg.video else "document"
    f_name = getattr(media, "file_name", "image.jpg" if f_type == "photo" else "video.mp4")
    
    return media.file_id, media.file_unique_id, f_type, f_name, msg.caption or ""

async def add_user(user_id: int):
    """Track users for broadcasting."""
    try:
        await db.execute("INSERT OR IGNORE INTO users (user_id, joined_at) VALUES (?, ?)", (user_id, int(time.time())))
    except Exception:
        pass

# --- 8. HANDLERS ---

@app.on_message(filters.command("start"))
async def start(client: Client, message: Message):
    await add_user(message.from_user.id)
    
    if len(message.command) < 2:
        return await message.reply_text(
            f"👋 **Hello {message.from_user.first_name}!**\n\n"
            "I am a secure file vault.\n"
            "If you have a file link, send it to me to download."
        )

    if is_rate_limited(message.from_user.id): return

    code = message.command[1]
    data = await db.execute("SELECT * FROM files WHERE code=?", (code,), fetch='one')

    if not data:
        return await message.reply_text("❌ **Invalid Link:** File not found.")
    
    if not data['is_active']:
        return await message.reply_text("🔒 **Link Revoked:** This file is no longer accessible.")

    try:
        # Send Typing Action
        action_map = {
            "video": enums.ChatAction.UPLOAD_VIDEO,
            "photo": enums.ChatAction.UPLOAD_PHOTO,
            "document": enums.ChatAction.UPLOAD_DOCUMENT
        }
        await client.send_chat_action(message.chat.id, action_map.get(data['file_type'], enums.ChatAction.TYPING))

        # Send File
        send_func = getattr(client, f"send_{data['file_type']}")
        await send_func(message.chat.id, data['file_id'], caption=data['caption'])
        
        # Update Stats
        await db.execute("UPDATE files SET downloads = downloads + 1 WHERE code=?", (code,))
    
    except (FileReferenceExpired, BadRequest):
        await message.reply_text("❌ **Telegram Error:** File has been deleted from servers.")
        await db.execute("UPDATE files SET is_active=0 WHERE code=?", (code,))
    except Exception as e:
        logger.error(f"Send Error: {e}")
        await message.reply_text("❌ **Error:** Failed to send file.")

@app.on_message(filters.private & (filters.document | filters.video | filters.photo))
async def upload(client: Client, message: Message):
    if message.from_user.id != ADMIN_ID:
        return await message.reply_text("⛔ **Admin Only:** You cannot upload files.")

    status = await message.reply_text("Please wait...")
    
    try:
        details = get_file_details(message)
        if not details: return await status.edit("❌ Unknown media type.")
        
        f_id, f_uid, f_type, f_name, cap = details
        
        # Check Duplicate
        exist = await db.execute("SELECT code FROM files WHERE file_unique_id=?", (f_uid,), fetch='one')
        if exist:
            code = exist['code']
            is_new = False
        else:
            code = uuid.uuid4().hex[:16] # 16 chars is enough entropy
            await db.execute(
                "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1)",
                (code, f_id, f_uid, f_type, f_name, cap, int(time.time()))
            )
            is_new = True

        link = f"https://t.me/{BOT_USERNAME}?start={code}"
        await status.edit(
            f"{'✅ **New File Secured**' if is_new else 'ℹ️ **File Exists**'}\n\n"
            f"📂 Type: `{f_type}`\n"
            f"🔗 Link:\n`{link}`"
        )
    except Exception as e:
        logger.error(f"Upload Error: {e}")
        await status.edit("❌ Database Error.")

@app.on_message(filters.command("stats") & filters.user(ADMIN_ID))
async def stats(client: Client, message: Message):
    files = await db.execute("SELECT COUNT(*), SUM(downloads) FROM files", fetch='one')
    users = await db.execute("SELECT COUNT(*) FROM users", fetch='one')
    
    await message.reply_text(
        f"📊 **System Stats**\n\n"
        f"👥 Users: `{users[0]}`\n"
        f"📂 Files: `{files[0]}`\n"
        f"⬇️ Total Downloads: `{files[1] or 0}`"
    )

@app.on_message(filters.command("broadcast") & filters.user(ADMIN_ID))
async def broadcast(client: Client, message: Message):
    if not message.reply_to_message:
        return await message.reply_text("❌ Reply to a message to broadcast it.")
    
    status = await message.reply_text("📢 Starting broadcast...")
    users = await db.execute("SELECT user_id FROM users", fetch='all')
    
    sent, failed = 0, 0
    for user in users:
        try:
            await message.reply_to_message.copy(user['user_id'])
            sent += 1
            await asyncio.sleep(0.1) # Prevent FloodWait
        except (InputUserDeactivated, UserIsBlocked, PeerIdInvalid):
            failed += 1
        except FloodWait as e:
            await asyncio.sleep(e.value)
            await message.reply_to_message.copy(user['user_id'])
            sent += 1
        except Exception:
            failed += 1
            
    await status.edit(f"✅ **Broadcast Complete**\n\nSent: {sent}\nFailed: {failed}")

# --- 9. RUNNER ---
if __name__ == "__main__":
    print("---------------------------------------")
    print(f"✅ Bot Started as @{BOT_USERNAME}")
    print(f"📂 Admin ID: {ADMIN_ID}")
    print("---------------------------------------")
    app.run()