import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("CyberEmonbroVotingBot")

# প্রাথমিক কনফিগারেশন (প্রয়োজনে .env অথবা এনভায়রনমেন্ট ভ্যারিয়েবলে সেট করুন)
DEFAULT_BOT_TOKEN = "8762445241:AAF_JM93-l60gFIwVN4iEXCSWBonGv1DtBc"
BOT_TOKEN = os.getenv("BOT_TOKEN", DEFAULT_BOT_TOKEN).strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8157936845"))
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "@cyberemonbro").strip()
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/cyberemonbro").strip()
DB_PATH = os.getenv("DB_PATH", "voting_bot.db").strip()

DEFAULT_TITLE = "🗳️ PUBLIC VOTING COMPETITION"
MEMBER_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class VotingDatabase:
    def __init__(self, db_path: str) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE,
                    username TEXT,
                    full_name TEXT,
                    candidate_id INTEGER NOT NULL,
                    voted_at TEXT NOT NULL,
                    FOREIGN KEY (candidate_id) REFERENCES candidates(id)
                );

                CREATE TABLE IF NOT EXISTS admin_vote_adjustments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    candidate_id INTEGER NOT NULL,
                    delta INTEGER NOT NULL,
                    admin_id INTEGER NOT NULL,
                    note TEXT,
                    adjusted_at TEXT NOT NULL,
                    FOREIGN KEY (candidate_id) REFERENCES candidates(id)
                );

                CREATE TABLE IF NOT EXISTS voting_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    is_open INTEGER NOT NULL DEFAULT 1,
                    voting_title TEXT NOT NULL,
                    channel_username TEXT NOT NULL,
                    channel_message_id INTEGER,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS admin_activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin_id INTEGER NOT NULL,
                    action_type TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO voting_state (
                    id, is_open, voting_title, channel_username, channel_message_id, updated_at
                ) VALUES (
                    1, 1, ?, ?, NULL, ?
                )
                """,
                (DEFAULT_TITLE, CHANNEL_USERNAME, now_iso()),
            )
            conn.commit()

    def log_admin_action(self, conn: sqlite3.Connection, admin_id: int, action_type: str, details: str) -> None:
        conn.execute(
            "INSERT INTO admin_activity_log (admin_id, action_type, details, created_at) VALUES (?, ?, ?, ?)",
            (admin_id, action_type, details, now_iso()),
        )

    def get_state(self) -> sqlite3.Row:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM voting_state WHERE id = 1").fetchone()
            assert row is not None
            return row

    def set_voting_status(self, is_open: bool, admin_id: int) -> sqlite3.Row:
        with self._connect() as conn:
            val = 1 if is_open else 0
            conn.execute(
                "UPDATE voting_state SET is_open = ?, updated_at = ? WHERE id = 1",
                (val, now_iso()),
            )
            self.log_admin_action(
                conn,
                admin_id,
                "OPEN_VOTING" if is_open else "CLOSE_VOTING",
                f"Voting status changed to {'OPEN' if is_open else 'CLOSED'}",
            )
            conn.commit()
            row = conn.execute("SELECT * FROM voting_state WHERE id = 1").fetchone()
            assert row is not None
            return row

    def set_voting_title(self, title: str, admin_id: int) -> None:
        clean_title = title.strip()[:120]
        with self._connect() as conn:
            conn.execute(
                "UPDATE voting_state SET voting_title = ?, updated_at = ? WHERE id = 1",
                (clean_title, now_iso()),
            )
            self.log_admin_action(conn, admin_id, "UPDATE_TITLE", f"Title updated to: {clean_title}")
            conn.commit()

    def set_channel_message_id(self, message_id: int, admin_id: Optional[int] = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE voting_state SET channel_message_id = ?, updated_at = ? WHERE id = 1",
                (message_id, now_iso()),
            )
            if admin_id is not None:
                self.log_admin_action(
                    conn,
                    admin_id,
                    "PUBLISH_POST",
                    f"Published voting post message_id={message_id} in {CHANNEL_USERNAME}",
                )
            conn.commit()

    def add_candidate(self, name: str, admin_id: int) -> tuple[bool, str]:
        clean_name = " ".join(name.strip().split())
        if not clean_name:
            return False, "প্রার্থীর নাম খালি হতে পারবে না।"
        if len(clean_name) > 50:
            return False, "প্রার্থীর নাম ৫০ অক্ষরের মধ্যে হতে হবে।"

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, name, is_active FROM candidates WHERE LOWER(name) = LOWER(?)",
                (clean_name,),
            ).fetchone()

            if existing:
                if existing["is_active"] == 1:
                    return False, f"'{existing['name']}' ইতিমধ্যে তালিকায় আছে।"
                conn.execute(
                    "UPDATE candidates SET is_active = 1 WHERE id = ?",
                    (existing["id"],),
                )
                self.log_admin_action(
                    conn,
                    admin_id,
                    "RESTORE_CANDIDATE",
                    f"Reactivated candidate id={existing['id']} ({existing['name']})",
                )
                conn.commit()
                return True, f"সফলভাবে {existing['name']} পুনরায় যোগ করা হয়েছে।"

            cur = conn.execute(
                "INSERT INTO candidates (name, is_active, created_at) VALUES (?, 1, ?)",
                (clean_name, now_iso()),
            )
            cand_id = cur.lastrowid
            self.log_admin_action(
                conn,
                admin_id,
                "ADD_CANDIDATE",
                f"Added candidate id={cand_id} ({clean_name})",
            )
            conn.commit()
            return True, f"সফলভাবে {clean_name} যোগ করা হয়েছে।"

    def deactivate_candidate(self, candidate_id: int, admin_id: int) -> tuple[bool, str]:
        # ঐতিহাসিক ভোট রেকর্ড (user_votes ও admin_vote_adjustments) মুছে ফেলা হয় না
        with self._connect() as conn:
            cand = conn.execute(
                "SELECT id, name, is_active FROM candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if not cand:
                return False, "প্রার্থী খুঁজে পাওয়া যায়নি।"
            if cand["is_active"] == 0:
                return False, f"{cand['name']} ইতিমধ্যে বাদ দেওয়া হয়েছে।"

            conn.execute("UPDATE candidates SET is_active = 0 WHERE id = ?", (candidate_id,))
            self.log_admin_action(
                conn,
                admin_id,
                "REMOVE_CANDIDATE",
                f"Deactivated candidate id={candidate_id} ({cand['name']}); historical vote records preserved",
            )
            conn.commit()
            return True, f"সফলভাবে {cand['name']}-কে তালিকা থেকে বাদ দেওয়া হয়েছে (ভোটের ইতিহাস সংরক্ষিত আছে)।"

    def get_active_candidates(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    COALESCE(uv.user_votes, 0) AS user_votes,
                    COALESCE(adj.admin_votes, 0) AS admin_votes
                FROM candidates c
                LEFT JOIN (
                    SELECT candidate_id, COUNT(*) AS user_votes
                    FROM user_votes
                    GROUP BY candidate_id
                ) uv ON uv.candidate_id = c.id
                LEFT JOIN (
                    SELECT candidate_id, COALESCE(SUM(delta), 0) AS admin_votes
                    FROM admin_vote_adjustments
                    GROUP BY candidate_id
                ) adj ON adj.candidate_id = c.id
                WHERE c.is_active = 1
                ORDER BY c.id ASC
                """
            ).fetchall()

            results = []
            for r in rows:
                total_votes = max(0, int(r["user_votes"]) + int(r["admin_votes"]))
                results.append(
                    {
                        "id": int(r["id"]),
                        "name": str(r["name"]),
                        "user_votes": int(r["user_votes"]),
                        "admin_votes": int(r["admin_votes"]),
                        "total_votes": total_votes,
                    }
                )
            return results

    def get_all_results_sorted(self) -> list[dict]:
        # ফলাফলে সব প্রার্থী (যাদের ভোট আছে বা সক্রিয়) সর্বোচ্চ ভোট অনুযায়ী সাজানো থাকবে
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    c.is_active,
                    COALESCE(uv.user_votes, 0) AS user_votes,
                    COALESCE(adj.admin_votes, 0) AS admin_votes
                FROM candidates c
                LEFT JOIN (
                    SELECT candidate_id, COUNT(*) AS user_votes
                    FROM user_votes
                    GROUP BY candidate_id
                ) uv ON uv.candidate_id = c.id
                LEFT JOIN (
                    SELECT candidate_id, COALESCE(SUM(delta), 0) AS admin_votes
                    FROM admin_vote_adjustments
                    GROUP BY candidate_id
                ) adj ON adj.candidate_id = c.id
                WHERE c.is_active = 1
                   OR COALESCE(uv.user_votes, 0) > 0
                   OR COALESCE(adj.admin_votes, 0) != 0
                ORDER BY
                    MAX(0, COALESCE(uv.user_votes, 0) + COALESCE(adj.admin_votes, 0)) DESC,
                    c.id ASC
                """
            ).fetchall()

            items = []
            for r in rows:
                u_votes = int(r["user_votes"])
                a_votes = int(r["admin_votes"])
                total = max(0, u_votes + a_votes)
                items.append(
                    {
                        "id": int(r["id"]),
                        "name": str(r["name"]),
                        "is_active": bool(r["is_active"]),
                        "user_votes": u_votes,
                        "admin_votes": a_votes,
                        "total_votes": total,
                    }
                )
            return items

    def cast_vote(
        self, user_id: int, username: Optional[str], full_name: Optional[str], candidate_id: int
    ) -> tuple[str, str]:
        with self._connect() as conn:
            state = conn.execute("SELECT is_open FROM voting_state WHERE id = 1").fetchone()
            if not state or state["is_open"] != 1:
                return "CLOSED", "দুঃখিত, বর্তমানে ভোট গ্রহণ বন্ধ রয়েছে।"

            cand = conn.execute(
                "SELECT id, name, is_active FROM candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if not cand or cand["is_active"] != 1:
                return "INVALID", "এই প্রার্থীটি বর্তমানে সক্রিয় নেই।"

            existing_vote = conn.execute(
                "SELECT uv.candidate_id, c.name FROM user_votes uv LEFT JOIN candidates c ON c.id = uv.candidate_id WHERE uv.user_id = ?",
                (user_id,),
            ).fetchone()
            if existing_vote:
                voted_name = existing_vote["name"] or "একজন প্রার্থী"
                return (
                    "ALREADY_VOTED",
                    f"আপনি ইতিমধ্যে ভোট দিয়েছেন ({voted_name})। একজন ইউজার একটি প্রতিযোগিতায় একবারই ভোট দিতে পারবে।",
                )

            try:
                conn.execute(
                    """
                    INSERT INTO user_votes (user_id, username, full_name, candidate_id, voted_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, username, full_name, candidate_id, now_iso()),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return (
                    "ALREADY_VOTED",
                    "আপনি ইতিমধ্যে ভোট দিয়েছেন। একজন ইউজার একটি প্রতিযোগিতায় একবারই ভোট দিতে পারবে।",
                )

            return "OK", f"সফলভাবে {cand['name']}-কে আপনার ভোট দেওয়া হয়েছে! ধন্যবাদ।"

    def adjust_votes(self, candidate_id: int, delta: int, admin_id: int) -> tuple[bool, str]:
        with self._connect() as conn:
            cand = conn.execute(
                "SELECT id, name FROM candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if not cand:
                return False, "প্রার্থী খুঁজে পাওয়া যায়নি।"

            u_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM user_votes WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            a_row = conn.execute(
                "SELECT COALESCE(SUM(delta), 0) AS total_delta FROM admin_vote_adjustments WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()

            current_user_votes = int(u_row["cnt"]) if u_row else 0
            current_admin_delta = int(a_row["total_delta"]) if a_row else 0
            current_total = max(0, current_user_votes + current_admin_delta)

            # ভোটের সংখ্যা শূন্যের নিচে যেতে পারবে না
            new_total = max(0, current_total + delta)
            effective_delta = new_total - current_total

            if effective_delta == 0:
                if delta < 0 and current_total == 0:
                    return False, f"{cand['name']}-এর মোট ভোট ইতিমধ্যে ০ আছে। ভোট ০-এর নিচে নামানো যাবে না।"
                return True, f"{cand['name']}-এর ভোটে কোনো পরিবর্তন হয়নি। বর্তমান মোট ভোট: {new_total}"

            conn.execute(
                """
                INSERT INTO admin_vote_adjustments (candidate_id, delta, admin_id, note, adjusted_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    effective_delta,
                    admin_id,
                    f"Requested delta={delta}, applied delta={effective_delta}",
                    now_iso(),
                ),
            )
            self.log_admin_action(
                conn,
                admin_id,
                "ADJUST_VOTES",
                f"Candidate={cand['name']} (id={candidate_id}), requested={delta}, applied={effective_delta}, new_total={new_total}",
            )
            conn.commit()

            sign_text = f"+{effective_delta}" if effective_delta > 0 else str(effective_delta)
            return (
                True,
                f"{cand['name']}-এর ভোট ({sign_text}) আপডেট হয়েছে।\n"
                f"• প্রকৃত User ভোট: {current_user_votes}\n"
                f"• সর্বমোট ভোট: {new_total}",
            )


db = VotingDatabase(DB_PATH)


def is_admin(user_id: Optional[int]) -> bool:
    return user_id is not None and int(user_id) == ADMIN_ID


def build_voting_post_text(state: sqlite3.Row, candidates: list[dict]) -> str:
    status_badge = "🟢 ভোট চালু আছে" if state["is_open"] == 1 else "🔴 ভোট বন্ধ রয়েছে"
    lines = [
        state["voting_title"],
        f"স্ট্যাটাস: {status_badge}",
        "",
        "আপনার পছন্দের প্রতিযোগীকে ভোট দিন।",
        "",
    ]

    if not candidates:
        lines.append("⚠️ বর্তমানে কোনো সক্রিয় প্রতিযোগী যুক্ত নেই।")
    else:
        for c in candidates:
            status_note = "" if c.get("is_active", True) else " (অব্যাহত ইতিহাস)"
            lines.append(f"• {c['name']} — {c['total_votes']} ভোট{status_note}")

    lines.extend(
        [
            "",
            f"📢 চ্যানেল: {CHANNEL_USERNAME}",
        ]
    )
    return "\n".join(lines)


def build_voting_keyboard(candidates: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []

    # প্রতি লাইনে ২টি করে প্রতিযোগীর Button
    for c in candidates:
        btn = InlineKeyboardButton(
            text=f"{c['name']} ({c['total_votes']})",
            callback_data=f"vote:{c['id']}",
        )
        current_row.append(btn)
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []

    if current_row:
        rows.append(current_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="📊 Stop And Get Result",
                callback_data="stop_or_result",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="➕ Join Channel",
                url=CHANNEL_LINK,
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📢 ভোট পোস্ট প্রকাশ করুন", callback_data="adm:publish"),
                InlineKeyboardButton("➕ প্রার্থী যোগ করুন", callback_data="adm:add_cand"),
            ],
            [
                InlineKeyboardButton("➖ প্রার্থী বাদ দিন", callback_data="adm:del_cand"),
                InlineKeyboardButton("➕ ভোট অ্যাড করুন", callback_data="adm:adj_vote"),
            ],
            [
                InlineKeyboardButton("📊 ফলাফল দেখুন", callback_data="adm:results"),
            ],
            [
                InlineKeyboardButton("🛑 ভোট বন্ধ করুন", callback_data="adm:close_vote"),
                InlineKeyboardButton("▶️ ভোট চালু করুন", callback_data="adm:open_vote"),
            ],
            [
                InlineKeyboardButton("✏️ ভোটের শিরোনাম বদলান", callback_data="adm:set_title"),
            ],
        ]
    )


def format_results_message(results: list[dict], is_open: bool, title: str, detailed: bool = True) -> str:
    medals = ["🥇 ১ম স্থান", "🥈 ২য় স্থান", "🥉 ৩য় স্থান"]
    status_text = "🟢 চালু" if is_open else "🔴 বন্ধ"
    lines = [
        f"📊 <b>ভোটের ফলাফল — {title}</b>",
        f"ভোটের অবস্থা: <b>{status_text}</b>",
        "",
    ]

    if not results:
        lines.append("এখনো কোনো ফলাফল বা প্রার্থী পাওয়া যায়নি।")
        return "\n".join(lines)

    for idx, item in enumerate(results):
        rank_label = medals[idx] if idx < 3 else f"#{idx + 1}"
        if detailed:
            adj_str = f"+{item['admin_votes']}" if item["admin_votes"] > 0 else str(item["admin_votes"])
            lines.append(
                f"{rank_label}: <b>{item['name']}</b>\n"
                f"   • প্রকৃত User ভোট: <b>{item['user_votes']}</b>\n"
                f"   • Admin যোগ-বিয়োগ: <b>{adj_str}</b>\n"
                f"   • সর্বমোট ভোট: <b>{item['total_votes']}</b>"
            )
        else:
            lines.append(f"{rank_label}: <b>{item['name']}</b> — <b>{item['total_votes']}</b> ভোট")

    return "\n".join(lines)


async def sync_channel_voting_post(bot, force_new: bool = False, admin_id: Optional[int] = None) -> tuple[bool, str]:
    async with db._lock:
        state = db.get_state()
        candidates = db.get_active_candidates()
        text = build_voting_post_text(state, candidates)
        markup = build_voting_keyboard(candidates)
        msg_id = state["channel_message_id"]

        if not force_new and msg_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=CHANNEL_USERNAME,
                    message_id=int(msg_id),
                    text=text,
                    reply_markup=markup,
                )
                return True, f"চ্যানেল ({CHANNEL_USERNAME})-এর ভোটিং পোস্ট আপডেট হয়েছে।"
            except BadRequest as exc:
                err_low = str(exc).lower()
                if "message is not modified" in err_low:
                    return True, "চ্যানেলের ভোটিং পোস্ট ইতিমধ্যে আপডেটেড আছে।"
                logger.warning("Could not edit channel post (%s), publishing new post.", exc)
            except TelegramError as exc:
                logger.error("Failed editing channel post: %s", exc)
                return False, f"চ্যানেল পোস্ট আপডেট করতে সমস্যা হয়েছে: {exc}"

        try:
            sent = await bot.send_message(
                chat_id=CHANNEL_USERNAME,
                text=text,
                reply_markup=markup,
            )
            db.set_channel_message_id(sent.message_id, admin_id=admin_id)
            return True, f"সফলভাবে {CHANNEL_USERNAME} চ্যানেলে নতুন ভোটিং পোস্ট প্রকাশ করা হয়েছে (Message ID: {sent.message_id})।"
        except TelegramError as exc:
            logger.error("Failed publishing channel post: %s", exc)
            return False, (
                f"চ্যানেলে পোস্ট প্রকাশ করা যায়নি। নিশ্চিত করুন বটটি {CHANNEL_USERNAME} চ্যানেলে Admin হিসেবে যুক্ত আছে।\n"
                f"বিস্তারিত: {exc}"
            )


async def is_channel_member(bot, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_USERNAME, user_id=user_id)
        return member.status in MEMBER_STATUSES
    except TelegramError as exc:
        logger.warning("Membership check failed for user %s in %s: %s", user_id, CHANNEL_USERNAME, exc)
        return False


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    user = update.effective_user
    if is_admin(user.id):
        await update.effective_message.reply_text(
            "স্বাগতম অ্যাডমিন! অ্যাডমিন প্যানেল ওপেন করতে /admin লিখুন অথবা নিচের বাটন ব্যবহার করুন:",
            reply_markup=build_admin_panel_keyboard(),
        )
    else:
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("➕ Join Channel", url=CHANNEL_LINK)]]
        )
        await update.effective_message.reply_text(
            f"স্বাগতম! ভোটিং প্রতিযোগিতায় অংশ নিতে আগে আমাদের চ্যানেল {CHANNEL_USERNAME}-এ Join করুন এবং চ্যানেলের ভোটিং পোস্ট থেকে ভোট দিন।",
            reply_markup=keyboard,
        )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ এই কমান্ডটি শুধুমাত্র নির্ধারিত Admin ব্যবহার করতে পারবেন।")
        return

    context.user_data.pop("admin_awaiting", None)
    context.user_data.pop("admin_target_candidate_id", None)

    state = db.get_state()
    status_str = "🟢 চালু" if state["is_open"] == 1 else "🔴 বন্ধ"
    await update.effective_message.reply_text(
        f"🛠️ <b>Admin Control Panel</b>\n"
        f"বট: <b>Cyber Emonbro Voting Bot</b>\n"
        f"চ্যানেল: <b>{CHANNEL_USERNAME}</b>\n"
        f"ভোটের অবস্থা: <b>{status_str}</b>\n"
        f"শিরোনাম: <b>{state['voting_title']}</b>\n\n"
        f"নিচের যেকোনো বাটনে ক্লিক করে নিয়ন্ত্রণ করুন:",
        parse_mode=ParseMode.HTML,
        reply_markup=build_admin_panel_keyboard(),
    )


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return

    data = query.data
    user = query.from_user

    # ১. চ্যানেল থেকে ভোটিং বাটন ক্লিক
    if data.startswith("vote:"):
        await query.answer()
        try:
            candidate_id = int(data.split(":", 1)[1])
        except ValueError:
            return

        state = db.get_state()
        if state["is_open"] != 1:
            await context.bot.send_message(
                chat_id=user.id,
                text="🛑 বর্তমানে ভোট গ্রহণ বন্ধ রয়েছে। নতুন ভোট গ্রহণ করা হচ্ছে না।",
            )
            return

        joined = await is_channel_member(context.bot, user.id)
        if not joined:
            join_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("➕ Join Channel", url=CHANNEL_LINK)]]
            )
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    f"⚠️ ভোট দেওয়ার আগে অবশ্যই {CHANNEL_USERNAME} চ্যানেলে Join থাকতে হবে।\n"
                    f"Join করার পর আবার ভোটিং পোস্টে গিয়ে পছন্দের বাটনে ক্লিক করুন।"
                ),
                reply_markup=join_kb,
            )
            return

        status, msg = db.cast_vote(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            candidate_id=candidate_id,
        )

        if status == "OK":
            await sync_channel_voting_post(context.bot, force_new=False)

        await context.bot.send_message(chat_id=user.id, text=msg)
        return

    # ২. Stop And Get Result বাটন (সাধারণ ইউজার শুধু ফলাফল দেখবে; ভোট বন্ধ করতে পারবে না)
    if data == "stop_or_result":
        await query.answer()
        state = db.get_state()
        results = db.get_all_results_sorted()

        if is_admin(user.id):
            if state["is_open"] == 1:
                db.set_voting_status(False, admin_id=user.id)
                state = db.get_state()
                await sync_channel_voting_post(context.bot, force_new=False)
                text = (
                    "🛑 <b>Admin কর্তৃক ভোট বন্ধ করা হয়েছে।</b>\n\n"
                    + format_results_message(results, is_open=False, title=state["voting_title"], detailed=True)
                )
            else:
                text = format_results_message(results, is_open=False, title=state["voting_title"], detailed=True)
            await context.bot.send_message(chat_id=user.id, text=text, parse_mode=ParseMode.HTML)
        else:
            # সাধারণ ইউজারের জন্য শুধু ফলাফল প্রদর্শন
            public_text = format_results_message(
                results, is_open=bool(state["is_open"]), title=state["voting_title"], detailed=False
            )
            await context.bot.send_message(chat_id=user.id, text=public_text, parse_mode=ParseMode.HTML)
        return

    # ৩. Admin Panel Callback-সমূহ
    if data.startswith("adm:"):
        if not is_admin(user.id):
            await query.answer("শুধুমাত্র Admin এই বাটন ব্যবহার করতে পারবে।", show_alert=True)
            return

        await query.answer()
        action = data.split(":", 1)[1]

        if action == "publish":
            ok, msg = await sync_channel_voting_post(context.bot, force_new=True, admin_id=user.id)
            await query.message.reply_text(msg, reply_markup=build_admin_panel_keyboard())

        elif action == "add_cand":
            context.user_data["admin_awaiting"] = "add_candidate_name"
            await query.message.reply_text("নতুন প্রার্থীর নাম লিখুন:")

        elif action == "del_cand":
            active = db.get_active_candidates()
            if not active:
                await query.message.reply_text(
                    "বর্তমানে বাদ দেওয়ার মতো কোনো সক্রিয় প্রার্থী নেই।",
                    reply_markup=build_admin_panel_keyboard(),
                )
                return
            kb_rows = [
                [InlineKeyboardButton(f"❌ {c['name']} (ID: {c['id']})", callback_data=f"adm_del_id:{c['id']}")]
                for c in active
            ]
            await query.message.reply_text(
                "যে প্রার্থীকে বাদ দিতে চান, তার বাটনে ক্লিক করুন:",
                reply_markup=InlineKeyboardMarkup(kb_rows),
            )

        elif action == "adj_vote":
            active = db.get_active_candidates()
            if not active:
                await query.message.reply_text(
                    "ভোট অ্যাড বা বিয়োগ করার মতো কোনো সক্রিয় প্রার্থী নেই।",
                    reply_markup=build_admin_panel_keyboard(),
                )
                return
            kb_rows = [
                [
                    InlineKeyboardButton(
                        f"🗳️ {c['name']} (ID: {c['id']} | মোট: {c['total_votes']})",
                        callback_data=f"adm_adj_id:{c['id']}",
                    )
                ]
                for c in active
            ]
            await query.message.reply_text(
                "যে প্রার্থীর ভোট পরিবর্তন করতে চান, তার ID/বাটন নির্বাচন করুন:",
                reply_markup=InlineKeyboardMarkup(kb_rows),
            )

        elif action == "results":
            state = db.get_state()
            results = db.get_all_results_sorted()
            msg = format_results_message(results, is_open=bool(state["is_open"]), title=state["voting_title"], detailed=True)
            await query.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=build_admin_panel_keyboard())

        elif action == "close_vote":
            state = db.set_voting_status(False, admin_id=user.id)
            await sync_channel_voting_post(context.bot, force_new=False)
            results = db.get_all_results_sorted()
            msg = (
                "🛑 <b>ভোট গ্রহণ বন্ধ করা হয়েছে।</b> সাধারণ ইউজার আর ভোট দিতে পারবে না।\n\n"
                + format_results_message(results, is_open=False, title=state["voting_title"], detailed=True)
            )
            await query.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=build_admin_panel_keyboard())

        elif action == "open_vote":
            db.set_voting_status(True, admin_id=user.id)
            await sync_channel_voting_post(context.bot, force_new=False)
            await query.message.reply_text(
                "▶️ <b>ভোট গ্রহণ পুনরায় চালু করা হয়েছে!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_admin_panel_keyboard(),
            )

        elif action == "set_title":
            context.user_data["admin_awaiting"] = "voting_title"
            await query.message.reply_text("নতুন ভোটের শিরোনাম লিখুন:")
        return

    # ৪. প্রার্থী বাদ দেওয়ার চূড়ান্ত নির্বাচন
    if data.startswith("adm_del_id:"):
        if not is_admin(user.id):
            await query.answer("অনুমতি নেই।", show_alert=True)
            return
        await query.answer()
        cand_id = int(data.split(":", 1)[1])
        ok, msg = db.deactivate_candidate(cand_id, admin_id=user.id)
        if ok:
            await sync_channel_voting_post(context.bot, force_new=False)
        await query.message.reply_text(msg, reply_markup=build_admin_panel_keyboard())
        return

    # ৫. ভোট অ্যাড/বিয়োগ করার জন্য প্রার্থী নির্বাচন
    if data.startswith("adm_adj_id:"):
        if not is_admin(user.id):
            await query.answer("অনুমতি নেই।", show_alert=True)
            return
        await query.answer()
        cand_id = int(data.split(":", 1)[1])
        context.user_data["admin_awaiting"] = "vote_delta"
        context.user_data["admin_target_candidate_id"] = cand_id
        await query.message.reply_text(
            "কত ভোট যোগ অথবা বিয়োগ করতে হবে তা লিখুন।\n"
            "উদাহরণ: ৫০ বাড়াতে লিখুন 50 এবং ২০ কমাতে লিখুন -20"
        )
        return


async def handle_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if update.effective_chat and update.effective_chat.type != "private":
        return

    user_id = update.effective_user.id
    if not is_admin(user_id):
        return

    awaiting = context.user_data.get("admin_awaiting")
    text = (update.effective_message.text or "").strip()

    if awaiting == "add_candidate_name":
        context.user_data.pop("admin_awaiting", None)
        ok, msg = db.add_candidate(text, admin_id=user_id)
        if ok:
            await sync_channel_voting_post(context.bot, force_new=False)
        await update.effective_message.reply_text(msg, reply_markup=build_admin_panel_keyboard())
        return

    if awaiting == "vote_delta":
        cand_id = context.user_data.get("admin_target_candidate_id")
        try:
            delta = int(text)
        except ValueError:
            await update.effective_message.reply_text(
                "অনুগ্রহ করে একটি বৈধ পূর্ণসংখ্যা লিখুন (যেমন: 50 অথবা -20):"
            )
            return

        context.user_data.pop("admin_awaiting", None)
        context.user_data.pop("admin_target_candidate_id", None)

        if cand_id is None:
            await update.effective_message.reply_text(
                "আবার '➕ ভোট অ্যাড করুন' বাটন থেকে প্রার্থী নির্বাচন করুন।",
                reply_markup=build_admin_panel_keyboard(),
            )
            return

        ok, msg = db.adjust_votes(candidate_id=int(cand_id), delta=delta, admin_id=user_id)
        if ok:
            await sync_channel_voting_post(context.bot, force_new=False)
        await update.effective_message.reply_text(msg, reply_markup=build_admin_panel_keyboard())
        return

    if awaiting == "voting_title":
        context.user_data.pop("admin_awaiting", None)
        if not text:
            await update.effective_message.reply_text(
                "শিরোনাম খালি রাখা যাবে না।",
                reply_markup=build_admin_panel_keyboard(),
            )
            return
        db.set_voting_title(text, admin_id=user_id)
        await sync_channel_voting_post(context.bot, force_new=False)
        await update.effective_message.reply_text(
            f"ভোটের শিরোনাম আপডেট হয়েছে: {text}",
            reply_markup=build_admin_panel_keyboard(),
        )
        return


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN পাওয়া যায়নি। .env অথবা এনভায়রনমেন্ট ভ্যারিয়েবলে BOT_TOKEN দিন।")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_private_text))

    logger.info("Starting Cyber Emonbro Voting Bot...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
