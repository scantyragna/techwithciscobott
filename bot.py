import os
import io
import csv
import html
import sqlite3
import logging
import time
import threading
import urllib.request
from contextlib import closing
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler

try:
    import psycopg2
except ImportError:  # only needed when DATABASE_URL is set
    psycopg2 = None

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes
)

# ==================== CONFIG ====================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
MOMO_NUMBER = os.environ.get("MOMO_NUMBER", "0243812365")
MOMO_NAME = os.environ.get("MOMO_NAME", "Your Name")

# Option A: static invite links (reusable by anyone who has them)
COURSE_LINK = os.environ.get("COURSE_LINK", "")
PRO_LINK = os.environ.get("PRO_LINK", "")

# Option B (recommended): group chat IDs (e.g. -1001234567890). Bot must be an
# admin in each group with "Invite users" permission. Generates single-use links.
COURSE_CHAT_ID = os.environ.get("COURSE_CHAT_ID", "")
PRO_CHAT_ID = os.environ.get("PRO_CHAT_ID", "")

SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "the admin")

PRICES = {"course": 350, "pro": 500}
LABELS = {"course": "Course", "pro": "Course + Pro"}
DB_PATH = os.environ.get("DB_PATH", "enrollments.db")  # SQLite fallback (local dev)
DATABASE_URL = os.environ.get("DATABASE_URL", "")      # Postgres (recommended on Render)
USE_PG = bool(DATABASE_URL)
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL", "")   # set automatically by Render
# =================================================

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def esc(text) -> str:
    return html.escape(str(text or ""))


# ---------------------------- DATABASE ----------------------------
def db_execute(query, params=(), returning_id=False):
    """Returns (rows, rowcount, lastrowid). Works on SQLite or Postgres."""
    if USE_PG:
        q = query.replace("?", "%s")
        if returning_id:
            q += " RETURNING id"
        conn = psycopg2.connect(DATABASE_URL)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(q, params)
                rows = cur.fetchall() if cur.description else []
                return rows, cur.rowcount, (rows[0][0] if returning_id else None)
        finally:
            conn.close()
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(query, params)
        rows = cur.fetchall()
        conn.commit()
        return rows, cur.rowcount, cur.lastrowid


def db_rows(query, params=()):
    return db_execute(query, params)[0]


def init_db():
    if USE_PG:
        id_col, int_t = "SERIAL PRIMARY KEY", "BIGINT"
    else:
        d = os.path.dirname(DB_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        id_col, int_t = "INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER"
    db_execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            user_id {int_t} PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            tier TEXT,
            joined_at TEXT
        )
    """)
    db_execute(f"""
        CREATE TABLE IF NOT EXISTS payments (
            id {id_col},
            user_id {int_t},
            tier TEXT,
            file_id TEXT,
            status TEXT DEFAULT 'pending',
            submitted_at TEXT,
            reviewed_at TEXT
        )
    """)


def save_user(user):
    db_execute(
        """INSERT INTO users (user_id, username, full_name, tier, joined_at)
           VALUES (?, ?, ?, '', ?)
           ON CONFLICT(user_id) DO UPDATE SET
               username = excluded.username,
               full_name = excluded.full_name""",
        (user.id, user.username or "", user.full_name, datetime.now().isoformat())
    )


def set_user_tier(user_id, tier):
    db_execute("UPDATE users SET tier = ? WHERE user_id = ?", (tier, user_id))


def save_payment(user_id, tier, file_id):
    _, _, rowid = db_execute(
        "INSERT INTO payments (user_id, tier, file_id, submitted_at) VALUES (?, ?, ?, ?)",
        (user_id, tier, file_id, datetime.now().isoformat()),
        returning_id=True
    )
    return rowid


def claim_payment(payment_id, new_status):
    """Atomically move a payment from pending to new_status. True if we won."""
    _, count, _ = db_execute(
        "UPDATE payments SET status = ?, reviewed_at = ? WHERE id = ? AND status = 'pending'",
        (new_status, datetime.now().isoformat(), payment_id)
    )
    return count == 1


def revert_to_pending(payment_id):
    db_execute("UPDATE payments SET status = 'pending', reviewed_at = NULL WHERE id = ?", (payment_id,))


def get_payment(payment_id):
    rows = db_rows("SELECT user_id, tier FROM payments WHERE id = ?", (payment_id,))
    return rows[0] if rows else None


def is_already_paid(user_id):
    return db_rows(
        "SELECT COUNT(*) FROM payments WHERE user_id = ? AND status = 'approved'", (user_id,)
    )[0][0] > 0


def has_pending(user_id):
    return db_rows(
        "SELECT COUNT(*) FROM payments WHERE user_id = ? AND status = 'pending'", (user_id,)
    )[0][0] > 0


# ---------------------------- INVITE LINKS ----------------------------
async def get_invite_link(context: ContextTypes.DEFAULT_TYPE, tier: str) -> str:
    chat_id = COURSE_CHAT_ID if tier == "course" else PRO_CHAT_ID
    static = COURSE_LINK if tier == "course" else PRO_LINK

    if chat_id:
        try:
            link = await context.bot.create_chat_invite_link(
                chat_id=int(chat_id), member_limit=1, name=f"paid-{tier}"
            )
            return link.invite_link
        except Exception as e:
            logger.error(f"Single-use link failed ({e}), falling back to static link")

    if not static:
        raise RuntimeError(f"No invite link configured for tier '{tier}'")
    return static


# ---------------------------- HANDLERS ----------------------------
async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram ID: {update.effective_user.id}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)

    if is_already_paid(user.id):
        await update.message.reply_text(
            f"✅ You're already enrolled! Check your messages for your group link.\n"
            f"Lost it? Contact {SUPPORT_CONTACT}."
        )
        return

    keyboard = [[
        InlineKeyboardButton(f"Course — GHS {PRICES['course']}", callback_data="tier:course"),
        InlineKeyboardButton(f"Course + Pro — GHS {PRICES['pro']}", callback_data="tier:pro"),
    ]]

    await update.message.reply_text(
        "👋 Welcome to <b>Python Clarity</b> enrolment.\n\n"
        "Pick your tier below to see payment details:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def tier_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    tier = query.data.split(":")[1]
    if tier not in PRICES:
        return
    user = query.from_user
    save_user(user)
    set_user_tier(user.id, tier)

    price = f"GHS {PRICES[tier]}"
    await query.edit_message_text(
        f"<b>{LABELS[tier]} — {price}</b>\n\n"
        f"To lock your seat:\n"
        f"1️⃣ Send <b>{price}</b> to MTN MoMo: <code>{esc(MOMO_NUMBER)}</code>\n"
        f"   Name: <b>{esc(MOMO_NAME)}</b>\n"
        f"2️⃣ Screenshot the confirmation\n"
        f"3️⃣ Send that screenshot here\n\n"
        f"You'll get your group link once approved.",
        parse_mode=ParseMode.HTML
    )


async def handle_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    save_user(user)

    if is_already_paid(user.id):
        await msg.reply_text("✅ You're already approved — no need to resend.")
        return

    if has_pending(user.id):
        await msg.reply_text("⏳ Your screenshot is already waiting for review. Please hold on.")
        return

    rows = db_rows("SELECT tier FROM users WHERE user_id = ?", (user.id,))
    tier = rows[0][0] if rows and rows[0][0] else None
    if not tier:
        await msg.reply_text("Please tap /start first and pick a tier so I know which course you want.")
        return

    is_photo = bool(msg.photo)
    file_id = msg.photo[-1].file_id if is_photo else msg.document.file_id
    payment_id = save_payment(user.id, tier, file_id)

    keyboard = [[
        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{payment_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"reject:{payment_id}"),
    ]]
    caption = (
        f"💰 <b>New payment screenshot</b>\n"
        f"Name: {esc(user.full_name)}\n"
        f"Username: @{esc(user.username or 'none')}\n"
        f"User ID: <code>{user.id}</code>\n"
        f"Tier: <b>{LABELS[tier]} (GHS {PRICES[tier]})</b>\n"
        f"Payment ID: <code>{payment_id}</code>"
    )

    try:
        if is_photo:
            await context.bot.send_photo(
                chat_id=ADMIN_ID, photo=file_id, caption=caption,
                parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard)
            )
        else:
            await context.bot.send_document(
                chat_id=ADMIN_ID, document=file_id, caption=caption,
                parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard)
            )
    except Exception as e:
        logger.error(f"Could not notify admin: {e}")
        db_execute("DELETE FROM payments WHERE id = ?", (payment_id,))
        await msg.reply_text("⚠️ Something went wrong sending your screenshot. Please try again shortly.")
        return

    await msg.reply_text("✅ Screenshot received! You'll get your group link as soon as it's verified.")


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if query.from_user.id != ADMIN_ID:
        await query.answer("Not allowed.", show_alert=True)
        return
    await query.answer()

    action, payment_id_str = query.data.split(":")[:2]
    payment_id = int(payment_id_str)
    original = query.message.caption or ""

    payment = get_payment(payment_id)
    if not payment:
        await query.edit_message_caption(caption=original + "\n\n⚠️ Payment not found.")
        return
    user_id, tier = payment

    if not claim_payment(payment_id, "approved" if action == "approve" else "rejected"):
        await query.edit_message_caption(caption=original + "\n\nℹ️ Already reviewed.")
        return

    if action == "approve":
        try:
            link = await get_invite_link(context, tier)
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    f"🎉 <b>Payment approved!</b>\n\n"
                    f"You're in the <b>{LABELS[tier]}</b> group. Tap to join:\n{esc(link)}\n\n"
                    f"See you inside."
                ),
                parse_mode=ParseMode.HTML
            )
            await query.edit_message_caption(caption=original + "\n\n✅ APPROVED — link sent.")
        except Exception as e:
            logger.error(f"Approve failed: {e}")
            revert_to_pending(payment_id)
            await query.edit_message_caption(
                caption=original + f"\n\n⚠️ Could not send link: {e}\nStill pending, tap Approve to retry.",
                reply_markup=query.message.reply_markup
            )
    else:
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    f"❌ We couldn't verify your payment. Please resend a clearer "
                    f"screenshot or contact {SUPPORT_CONTACT}."
                )
            )
        except Exception as e:
            logger.warning(f"Reject DM failed: {e}")
        await query.edit_message_caption(caption=original + "\n\n❌ REJECTED.")


# ---------------------------- ADMIN COMMANDS ----------------------------
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    total = db_rows("SELECT COUNT(*) FROM users")[0][0]
    pending = db_rows("SELECT COUNT(*) FROM payments WHERE status='pending'")[0][0]
    course_paid = db_rows("SELECT COUNT(DISTINCT user_id) FROM payments WHERE status='approved' AND tier='course'")[0][0]
    pro_paid = db_rows("SELECT COUNT(DISTINCT user_id) FROM payments WHERE status='approved' AND tier='pro'")[0][0]
    revenue = course_paid * PRICES["course"] + pro_paid * PRICES["pro"]
    await update.message.reply_text(
        f"📊 <b>Stats</b>\n"
        f"Users who started: {total}\n"
        f"Pending screenshots: {pending}\n"
        f"✅ Course paid: {course_paid}\n"
        f"✅ Pro paid: {pro_paid}\n"
        f"💰 Estimated revenue: GHS {revenue:,}",
        parse_mode=ParseMode.HTML
    )


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    rows = db_rows("SELECT id, user_id, tier, submitted_at FROM payments WHERE status='pending' ORDER BY id")
    if not rows:
        await update.message.reply_text("No pending payments. 🎉")
        return
    text = "⏳ <b>Pending:</b>\n" + "\n".join(
        f"ID {r[0]} — user <code>{r[1]}</code> — {esc(r[2])} — {esc(r[3][:16])}" for r in rows
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_prolist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    rows = db_rows("""
        SELECT u.full_name, u.username, u.user_id
        FROM payments p JOIN users u ON u.user_id = p.user_id
        WHERE p.status = 'approved' AND p.tier = 'pro'
        ORDER BY p.reviewed_at
    """)
    if not rows:
        await update.message.reply_text("No Pro students yet.")
        return
    text = f"⭐ <b>Pro students ({len(rows)})</b> — owe a 1-on-1 call:\n\n" + "\n".join(
        f"• {esc(r[0])} (@{esc(r[1] or 'none')}) — <code>{r[2]}</code>" for r in rows
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


def _safe_cell(value):
    s = str(value if value is not None else "")
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    rows = db_rows("""
        SELECT u.full_name, u.username, u.user_id, p.tier, p.reviewed_at
        FROM payments p JOIN users u ON u.user_id = p.user_id
        WHERE p.status = 'approved'
        ORDER BY p.reviewed_at
    """)
    if not rows:
        await update.message.reply_text("No approved payments yet.")
        return
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "username", "user_id", "tier", "approved_at"])
    for r in rows:
        w.writerow([_safe_cell(x) for x in r])
    await update.message.reply_document(
        document=buf.getvalue().encode("utf-8"),
        filename=f"paid-students-{datetime.now():%Y-%m-%d}.csv",
        caption=f"✅ {len(rows)} paid students"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(
        "🔧 <b>Admin commands</b>\n"
        "/stats — enrolment summary + revenue\n"
        "/pending — list pending payments\n"
        "/prolist — Pro students owed a call\n"
        "/export — download CSV of paid students",
        parse_mode=ParseMode.HTML
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled exception", exc_info=context.error)


# ---------------------------- KEEP-ALIVE ----------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def _ok(self, body=True):
        self.send_response(200)
        self.end_headers()
        if body:
            self.wfile.write(b"OK")

    def do_GET(self):
        self._ok()

    def do_HEAD(self):
        self._ok(body=False)

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def run_self_ping():
    """Hit our own public URL every 10 min so Render's free tier doesn't sleep."""
    if not SELF_URL:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(SELF_URL, timeout=15).read()
        except Exception as e:
            logger.warning(f"Self-ping failed: {e}")


# ---------------------------- MAIN ----------------------------
def main():
    if not BOT_TOKEN or not ADMIN_ID:
        raise SystemExit("Set BOT_TOKEN and ADMIN_ID.")

    init_db()
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=run_self_ping, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("prolist", cmd_prolist))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(tier_selected, pattern="^tier:"))
    app.add_handler(CallbackQueryHandler(button_handler, pattern="^(approve|reject):"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_screenshot))
    app.add_error_handler(on_error)

    logger.info(f"Bot running (db: {'postgres' if USE_PG else 'sqlite'})...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
