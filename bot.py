import os
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

# ================= CONFIG =================
# Do NOT put the old token here: it was shared in chat and should be revoked.
# After creating a NEW token with @BotFather, paste it below.
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip() or "8762445241:AAFqpXacHFiz_syanRhviDiLOxbDds9MsqQ"
ADMIN_ID = int(os.getenv("ADMIN_ID", "8157936845"))
CHANNEL = os.getenv("CHANNEL_USERNAME", "@cyberemonbro").strip()
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/cyberemonbro").strip()
DB_PATH = Path(os.getenv("DB_PATH", "voting_bot.db"))
DEFAULT_TITLE = "🗳️ PUBLIC VOTING COMPETITION"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("VotingBot")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Database:
    def __init__(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with self.con() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS polls(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                is_open INTEGER NOT NULL DEFAULT 1,
                message_id INTEGER,
                channel_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidates(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                poll_id INTEGER NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                UNIQUE(poll_id,name),
                FOREIGN KEY(poll_id) REFERENCES polls(id)
            );
            CREATE TABLE IF NOT EXISTS votes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                poll_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                candidate_id INTEGER NOT NULL,
                voted_at TEXT NOT NULL,
                UNIQUE(poll_id,user_id),
                FOREIGN KEY(poll_id) REFERENCES polls(id),
                FOREIGN KEY(candidate_id) REFERENCES candidates(id)
            );
            CREATE TABLE IF NOT EXISTS adjustments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                poll_id INTEGER NOT NULL,
                candidate_id INTEGER NOT NULL,
                delta INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_state(
                id INTEGER PRIMARY KEY CHECK(id=1),
                current_poll INTEGER
            );
            CREATE TABLE IF NOT EXISTS admin_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                action TEXT,
                details TEXT,
                created_at TEXT
            );
            INSERT OR IGNORE INTO app_state(id,current_poll) VALUES(1,NULL);
            """)
            cols = {r[1] for r in c.execute("PRAGMA table_info(polls)")}
            if "channel_id" not in cols:
                c.execute("ALTER TABLE polls ADD COLUMN channel_id TEXT")

    def con(self):
        c = sqlite3.connect(str(DB_PATH), timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def log(self, c, action, details):
        c.execute(
            "INSERT INTO admin_log(admin_id,action,details,created_at) VALUES(?,?,?,?)",
            (ADMIN_ID, action, str(details)[:1000], now()),
        )

    def current_poll(self):
        with self.con() as c:
            return c.execute("""
                SELECT p.* FROM polls p
                JOIN app_state s ON s.current_poll=p.id
                WHERE s.id=1
            """).fetchone()

    def get_poll(self, poll_id):
        with self.con() as c:
            return c.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()

    def new_poll(self, title, names):
        cleaned, seen = [], set()
        for raw in names:
            name = " ".join(raw.strip().split())
            if not name:
                continue
            if len(name) > 50:
                raise ValueError(f"প্রার্থীর নাম ৫০ অক্ষরের বেশি: {name}")
            key = name.casefold()
            if key not in seen:
                seen.add(key)
                cleaned.append(name)
        if not cleaned:
            raise ValueError("কমপক্ষে একজন প্রার্থীর নাম দিন।")

        with self.con() as c:
            pid = c.execute(
                "INSERT INTO polls(title,is_open,channel_id,created_at) VALUES(?,1,?,?)",
                (title.strip()[:120] or DEFAULT_TITLE, CHANNEL, now()),
            ).lastrowid
            c.executemany(
                "INSERT INTO candidates(poll_id,name,created_at) VALUES(?,?,?)",
                [(pid, n, now()) for n in cleaned],
            )
            c.execute("UPDATE app_state SET current_poll=? WHERE id=1", (pid,))
            self.log(c, "NEW_POLL", f"poll={pid}; candidates={len(cleaned)}")
            return pid, len(cleaned)

    def candidate_rows(self, poll_id, active_only=False):
        with self.con() as c:
            sql = """
                SELECT x.*,
                (SELECT COUNT(*) FROM votes v WHERE v.candidate_id=x.id) AS user_votes,
                COALESCE((SELECT SUM(a.delta) FROM adjustments a
                          WHERE a.candidate_id=x.id),0) AS admin_delta
                FROM candidates x WHERE x.poll_id=?
            """
            if active_only:
                sql += " AND x.active=1"
            sql += " ORDER BY x.id"
            out = []
            for r in c.execute(sql, (poll_id,)).fetchall():
                user_votes = int(r["user_votes"])
                admin_delta = int(r["admin_delta"])
                out.append({
                    "id": r["id"], "poll_id": r["poll_id"], "name": r["name"],
                    "active": bool(r["active"]),
                    "total": max(0, user_votes + admin_delta),
                })
            return out

    def candidate(self, candidate_id):
        with self.con() as c:
            return c.execute(
                "SELECT * FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()

    def vote(self, user, candidate_id):
        with self.con() as c:
            cand = c.execute(
                "SELECT * FROM candidates WHERE id=? AND active=1",
                (candidate_id,),
            ).fetchone()
            if not cand:
                return None, "INVALID", "এই প্রার্থী এখন সক্রিয় নেই।"
            poll = c.execute(
                "SELECT * FROM polls WHERE id=?", (cand["poll_id"],)
            ).fetchone()
            if not poll or not poll["is_open"]:
                return cand["poll_id"], "CLOSED", "এই ভোট গ্রহণ বন্ধ আছে।"
            try:
                c.execute("""
                    INSERT INTO votes
                    (poll_id,user_id,username,full_name,candidate_id,voted_at)
                    VALUES(?,?,?,?,?,?)
                """, (
                    poll["id"], user.id, user.username, user.full_name,
                    candidate_id, now()
                ))
                return poll["id"], "OK", f"{cand['name']}-কে আপনার ভোট গ্রহণ করা হয়েছে।"
            except sqlite3.IntegrityError:
                return poll["id"], "DUPLICATE", "আপনি এই Voting Post-এ ইতিমধ্যে ভোট দিয়েছেন।"

    def adjust(self, candidate_id, delta):
        with self.con() as c:
            cand = c.execute(
                "SELECT * FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()
            if not cand:
                return None, False, "প্রার্থী পাওয়া যায়নি।"
            user_votes = c.execute(
                "SELECT COUNT(*) FROM votes WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()[0]
            admin_delta = c.execute(
                "SELECT COALESCE(SUM(delta),0) FROM adjustments WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()[0]
            current = max(0, int(user_votes) + int(admin_delta))
            applied = max(0, current + int(delta)) - current
            if applied == 0:
                return cand["poll_id"], False, "মোট ভোট শূন্যের নিচে যেতে পারবে না।"
            c.execute("""
                INSERT INTO adjustments
                (poll_id,candidate_id,delta,admin_id,created_at)
                VALUES(?,?,?,?,?)
            """, (cand["poll_id"], candidate_id, applied, ADMIN_ID, now()))
            self.log(c, "ADJUST", f"candidate={candidate_id}; delta={applied}")
            return cand["poll_id"], True, "মোট ভোট আপডেট করা হয়েছে।"

    def add_candidates(self, names):
        p = self.current_poll()
        if not p:
            return False, "আগে New Voting Post তৈরি করুন।", None
        added = skipped = 0
        with self.con() as c:
            for raw in names:
                name = " ".join(raw.strip().split())
                if not name:
                    continue
                if len(name) > 50:
                    skipped += 1
                    continue
                old = c.execute("""
                    SELECT id,active FROM candidates
                    WHERE poll_id=? AND name=? COLLATE NOCASE
                """, (p["id"], name)).fetchone()
                if old:
                    if not old["active"]:
                        c.execute(
                            "UPDATE candidates SET active=1 WHERE id=?",
                            (old["id"],),
                        )
                        added += 1
                    else:
                        skipped += 1
                else:
                    c.execute(
                        "INSERT INTO candidates(poll_id,name,created_at) VALUES(?,?,?)",
                        (p["id"], name, now()),
                    )
                    added += 1
            self.log(c, "ADD_CANDIDATES", f"poll={p['id']}; added={added}; skipped={skipped}")
        return True, f"{added} জন প্রার্থী যোগ হয়েছে। {skipped}টি নাম বাদ গেছে।", p["id"]

    def remove_candidate(self, candidate_id):
        with self.con() as c:
            row = c.execute(
                "SELECT * FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()
            if not row or not row["active"]:
                return None, False, "প্রার্থী পাওয়া যায়নি।"
            c.execute(
                "UPDATE candidates SET active=0 WHERE id=?", (candidate_id,)
            )
            self.log(c, "REMOVE_CANDIDATE", row["name"])
            return row["poll_id"], True, f"{row['name']} বাদ দেওয়া হয়েছে।"

    def set_poll_status(self, poll_id, opened):
        with self.con() as c:
            c.execute(
                "UPDATE polls SET is_open=? WHERE id=?",
                (int(opened), poll_id),
            )
            self.log(c, "OPEN" if opened else "CLOSE", f"poll={poll_id}")

    def set_title(self, poll_id, title):
        with self.con() as c:
            c.execute(
                "UPDATE polls SET title=? WHERE id=?",
                (title.strip()[:120] or DEFAULT_TITLE, poll_id),
            )
            self.log(c, "TITLE", f"poll={poll_id}")

    def set_message(self, poll_id, message_id):
        with self.con() as c:
            c.execute(
                "UPDATE polls SET message_id=?,channel_id=? WHERE id=?",
                (message_id, CHANNEL, poll_id),
            )

    def results(self, poll_id):
        p = self.get_poll(poll_id)
        rows = self.candidate_rows(poll_id)
        rows.sort(key=lambda x: x["total"], reverse=True)
        return p, rows


db = Database()


def is_admin(user_id):
    return user_id == ADMIN_ID


def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🆕 New Voting Post", callback_data="adm:new")],
        [InlineKeyboardButton("➕ প্রার্থী যোগ করুন", callback_data="adm:add")],
        [InlineKeyboardButton("➖ প্রার্থী বাদ দিন", callback_data="adm:remove")],
        [InlineKeyboardButton("➕/➖ ভোট বাড়ান-কমান", callback_data="adm:adjust")],
        [InlineKeyboardButton("📊 ফলাফল দেখুন", callback_data="adm:results")],
        [
            InlineKeyboardButton("🛑 ভোট বন্ধ", callback_data="adm:close"),
            InlineKeyboardButton("▶️ ভোট চালু", callback_data="adm:open"),
        ],
        [InlineKeyboardButton("✏️ শিরোনাম বদলান", callback_data="adm:title")],
        [InlineKeyboardButton("🔄 পোস্ট আপডেট", callback_data="adm:update")],
        [InlineKeyboardButton("💾 Database Backup", callback_data="adm:backup")],
    ])


def post_text(poll, candidates):
    active = [x for x in candidates if x["active"]]
    lines = [
        poll["title"],
        "🟢 ভোট চলছে" if poll["is_open"] else "🔴 ভোট বন্ধ",
        "",
        "Channel-এ Join করে একজন সদস্য একজনকেই একবার ভোট দিতে পারবেন।",
        "",
    ]
    if active:
        lines.extend(
            f"{i}. {x['name']} — {x['total']} ভোট"
            for i, x in enumerate(active, 1)
        )
    else:
        lines.append("কোনো সক্রিয় প্রার্থী নেই।")
    return "\n".join(lines)


def admin_candidate_keyboard(candidates, mode):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{x['name']} ({x['total']} ভোট)" if mode == "adjust" else x["name"],
            callback_data=f"adm:{mode}id:{x['id']}",
        )]
        for x in candidates
    ])


def poll_keyboard(candidates, poll_id, is_open=True):
    rows = []
    if is_open:
        for x in candidates:
            if x["active"]:
                rows.append([InlineKeyboardButton(
                    f"🗳️ {x['name']} — {x['total']} ভোট",
                    callback_data=f"vote:{x['id']}",
                )])
    rows.append([InlineKeyboardButton(
        "📊 ফলাফল দেখুন", callback_data=f"results:{poll_id}"
    )])
    rows.append([InlineKeyboardButton("➕ Join Channel", url=CHANNEL_LINK)])
    return InlineKeyboardMarkup(rows)


async def sync_poll(bot, poll_id):
    """Only edit the existing channel post. This function NEVER sends a new post."""
    poll = db.get_poll(poll_id)
    if not poll:
        return False, "Voting Post ডেটাবেজে পাওয়া যায়নি।"
    if not poll["message_id"]:
        return False, "আগের পোস্টের Message ID পাওয়া যায়নি; নিরাপত্তার জন্য নতুন পোস্ট পাঠানো হয়নি।"
    candidates = db.candidate_rows(poll_id, active_only=True)
    text = post_text(poll, candidates)
    markup = poll_keyboard(candidates, poll_id, bool(poll["is_open"]))
    try:
        await bot.edit_message_text(
            chat_id=poll["channel_id"] or CHANNEL,
            message_id=poll["message_id"],
            text=text,
            reply_markup=markup,
        )
        return True, "আগের Channel পোস্টে ভোটের সংখ্যা আপডেট হয়েছে; নতুন পোস্ট করা হয়নি।"
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return True, "পোস্টে কোনো পরিবর্তন দরকার হয়নি।"
        log.error("Could not edit saved post: %s", exc)
        return False, "পুরোনো পোস্ট এডিট হয়নি। নতুন পোস্ট তৈরি করা হয়নি।"
    except TelegramError:
        log.exception("Telegram edit failed")
        return False, "Telegram-এ পুরোনো পোস্ট আপডেট করা যায়নি। নতুন পোস্ট তৈরি করা হয়নি."


async def publish_new_poll(bot, poll_id):
    """Publish one initial channel post only when an admin creates a new poll."""
    poll = db.get_poll(poll_id)
    if not poll:
        return False, "Voting Post ডেটাবেজে পাওয়া যায়নি।"
    if poll["message_id"]:
        return await sync_poll(bot, poll_id)
    candidates = db.candidate_rows(poll_id, active_only=True)
    try:
        sent = await bot.send_message(
            chat_id=CHANNEL,
            text=post_text(poll, candidates),
            reply_markup=poll_keyboard(candidates, poll_id, bool(poll["is_open"])),
        )
        db.set_message(poll_id, sent.message_id)
        return True, "নতুন Voting Post একবার প্রকাশ হয়েছে।"
    except TelegramError:
        log.exception("Could not publish new poll")
        return False, "পোস্ট প্রকাশ হয়নি। Bot-কে Channel Admin করে Post Messages permission দিন।"


async def is_channel_member(bot, user_id):
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
        status = str(member.status).lower()
        if status in {"member", "administrator", "creator", "owner"}:
            return True
        if status == "restricted":
            return bool(getattr(member, "is_member", False))
        return False
    except TelegramError:
        log.exception("Membership check failed")
        return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        await update.message.reply_text(
            "🔐 Admin Panel", reply_markup=admin_keyboard()
        )
    else:
        await update.message.reply_text(
            "ভোট দিতে হলে আগে Channel-এ Join করুন।",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Join Channel", url=CHANNEL_LINK)
            ]]),
        )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("শুধু Admin ব্যবহার করতে পারবেন।")
        return
    context.user_data.clear()
    await update.message.reply_text(
        "🔐 Admin Panel", reply_markup=admin_keyboard()
    )


async def send_results(target, poll_id):
    poll, rows = db.results(poll_id)
    if not poll:
        await target.reply_text("এই ভোটিংয়ের ফলাফল পাওয়া যায়নি।")
        return
    lines = [f"📊 {poll['title']}", ""]
    for i, row in enumerate(rows, 1):
        if row["active"]:
            # Never reveal user-vote/admin-adjustment breakdown.
            lines.append(f"{i}. {row['name']} — {row['total']} ভোট")
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3800:
            await target.reply_text(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await target.reply_text(chunk)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    data = q.data or ""

    if data.startswith("vote:"):
        try:
            cid = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("ভুল বাটন।", show_alert=True)
            return
        cand = db.candidate(cid)
        if not cand or not cand["active"]:
            await q.answer("এই প্রার্থী এখন সক্রিয় নেই।", show_alert=True)
            return
        poll = db.get_poll(cand["poll_id"])
        if not poll or not poll["is_open"]:
            await q.answer("এই ভোট বন্ধ আছে।", show_alert=True)
            return
        if not await is_channel_member(context.bot, user.id):
            await q.answer(
                "ভোট দিতে আগে Channel-এ Join করুন।",
                show_alert=True,
            )
            return
        poll_id, status, message = db.vote(user, cid)
        await q.answer(message, show_alert=(status != "OK"))
        if status == "OK":
            await sync_poll(context.bot, poll_id)
        return

    if data.startswith("results:"):
        try:
            pid = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("ভুল বাটন।", show_alert=True)
            return
        await q.answer()
        await send_results(q.message, pid)
        return

    if not data.startswith("adm:"):
        return
    if not is_admin(user.id):
        await q.answer("শুধু Admin ব্যবহার করতে পারবেন।", show_alert=True)
        return

    await q.answer()
    action = data[4:]
    current = db.current_poll()

    if action == "new":
        context.user_data["await"] = "new"
        await q.message.reply_text(
            "প্রতিটি প্রার্থীর নাম আলাদা লাইনে লিখুন।\n"
            "প্রথম লাইনে চাইলে TITLE: প্রতিযোগিতার নাম লিখুন।"
        )
    elif action == "add":
        if not current:
            await q.message.reply_text("আগে New Voting Post তৈরি করুন।")
            return
        context.user_data["await"] = "add"
        await q.message.reply_text("নতুন প্রার্থীদের নাম আলাদা লাইনে লিখুন।")
    elif action == "remove":
        if not current:
            await q.message.reply_text("কোনো Voting Post নেই।")
            return
        candidates = db.candidate_rows(current["id"], active_only=True)
        if candidates:
            await q.message.reply_text(
                "যাকে বাদ দেবেন নির্বাচন করুন:",
                reply_markup=admin_candidate_keyboard(candidates, "remove"),
            )
        else:
            await q.message.reply_text("সক্রিয় প্রার্থী নেই।")
    elif action.startswith("removeid:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        pid, ok, msg = db.remove_candidate(cid)
        if ok:
            _, update_msg = await sync_poll(context.bot, pid)
            msg += "\n" + update_msg
        await q.message.reply_text(msg, reply_markup=admin_keyboard())
    elif action == "adjust":
        if not current:
            await q.message.reply_text("কোনো Voting Post নেই।")
            return
        candidates = db.candidate_rows(current["id"], active_only=True)
        if candidates:
            await q.message.reply_text(
                "যার মোট ভোট বাড়াবেন/কমানো হবে তাকে নির্বাচন করুন:",
                reply_markup=admin_candidate_keyboard(candidates, "adjust"),
            )
        else:
            await q.message.reply_text("সক্রিয় প্রার্থী নেই।")
    elif action.startswith("adjustid:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            return
        context.user_data["await"] = "adjust"
        context.user_data["candidate_id"] = cid
        await q.message.reply_text("কত ভোট যোগ/বিয়োগ করবেন? যেমন 500 অথবা -25")
    elif action == "results":
        if current:
            await send_results(q.message, current["id"])
        else:
            await q.message.reply_text("এখনো কোনো Voting Post নেই।")
    elif action in ("close", "open"):
        if not current:
            await q.message.reply_text("কোনো Voting Post নেই।")
            return
        db.set_poll_status(current["id"], action == "open")
        _, msg = await sync_poll(context.bot, current["id"])
        await q.message.reply_text(msg, reply_markup=admin_keyboard())
    elif action == "title":
        if not current:
            await q.message.reply_text("কোনো Voting Post নেই।")
            return
        context.user_data["await"] = "title"
        await q.message.reply_text("নতুন শিরোনাম লিখুন:")
    elif action == "update":
        if not current:
            await q.message.reply_text("কোনো Voting Post নেই।")
        else:
            _, msg = await sync_poll(context.bot, current["id"])
            await q.message.reply_text(msg, reply_markup=admin_keyboard())
    elif action == "backup":
        backup_path = DB_PATH.with_name(DB_PATH.stem + "_backup.sqlite3")
        try:
            source = db.con()
            destination = sqlite3.connect(str(backup_path))
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            with open(backup_path, "rb") as f:
                await q.message.reply_document(
                    document=f,
                    filename=backup_path.name,
                    caption="Voting database backup",
                )
        except Exception:
            log.exception("Database backup failed")
            await q.message.reply_text("Database Backup তৈরি করা যায়নি।")


async def private_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    if not is_admin(update.effective_user.id):
        return

    mode = context.user_data.get("await")
    body = (update.message.text or "").strip()
    if not mode:
        return

    if mode == "new":
        lines = [x.strip() for x in body.splitlines() if x.strip()]
        title = DEFAULT_TITLE
        if lines and lines[0].upper().startswith("TITLE:"):
            title = lines.pop(0).split(":", 1)[1].strip() or DEFAULT_TITLE
        try:
            pid, count = db.new_poll(title, lines)
        except (ValueError, sqlite3.IntegrityError) as exc:
            await update.message.reply_text(f"Voting Post তৈরি হয়নি: {exc}")
            return
        context.user_data.pop("await", None)
        _, msg = await publish_new_poll(context.bot, pid)
        await update.message.reply_text(
            f"Poll ID: {pid}\nপ্রার্থী: {count} জন\n{msg}",
            reply_markup=admin_keyboard(),
        )
    elif mode == "add":
        ok, msg, pid = db.add_candidates(body.splitlines())
        context.user_data.pop("await", None)
        if ok and pid:
            _, update_msg = await sync_poll(context.bot, pid)
            msg += "\n" + update_msg
        await update.message.reply_text(msg, reply_markup=admin_keyboard())
    elif mode == "adjust":
        try:
            delta = int(body)
            if abs(delta) > 2_000_000_000:
                raise ValueError
        except ValueError:
            await update.message.reply_text("সঠিক সংখ্যা দিন, যেমন 500 অথবা -25।")
            return
        cid = context.user_data.get("candidate_id")
        context.user_data.pop("await", None)
        context.user_data.pop("candidate_id", None)
        pid, ok, msg = db.adjust(cid, delta)
        if ok and pid:
            _, update_msg = await sync_poll(context.bot, pid)
            msg += "\n" + update_msg
        await update.message.reply_text(msg, reply_markup=admin_keyboard())
    elif mode == "title":
        p = db.current_poll()
        context.user_data.pop("await", None)
        if not p:
            await update.message.reply_text("কোনো Voting Post নেই।")
            return
        db.set_title(p["id"], body)
        _, msg = await sync_poll(context.bot, p["id"])
        await update.message.reply_text(msg, reply_markup=admin_keyboard())


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled bot error", exc_info=context.error)


def main():
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_NEW_BOT_TOKEN_HERE":
        raise RuntimeError(
            "নতুন BotFather token bot.py-তে বসান অথবা BOT_TOKEN environment variable দিন।"
        )
    log.info("Database file: %s", DB_PATH.resolve())
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
        private_text,
    ))
    app.add_error_handler(error_handler)
    # No repeating job or automatic post creation is configured.
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
