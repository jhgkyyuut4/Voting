import os, sqlite3, logging
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("CyberEmonbroVotingBot")

# Existing project settings. Set BOT_TOKEN in hosting Environment Variables.
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8157936845"))
CHANNEL = os.getenv("CHANNEL_USERNAME", "@cyberemonbro").strip()
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/cyberemonbro").strip()
DB_PATH = os.getenv("DB_PATH", "voting_bot.db")
DEFAULT_TITLE = "🗳️ PUBLIC VOTING COMPETITION"
MEMBER_STATUSES = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}

def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

class DB:
    def __init__(self):
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        with self.con() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS polls(
              id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
              is_open INTEGER NOT NULL DEFAULT 1, message_id INTEGER, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS candidates(
              id INTEGER PRIMARY KEY AUTOINCREMENT, poll_id INTEGER NOT NULL,
              name TEXT NOT NULL COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL, UNIQUE(poll_id,name),
              FOREIGN KEY(poll_id) REFERENCES polls(id));
            CREATE TABLE IF NOT EXISTS votes(
              id INTEGER PRIMARY KEY AUTOINCREMENT, poll_id INTEGER NOT NULL,
              user_id INTEGER NOT NULL, username TEXT, full_name TEXT,
              candidate_id INTEGER NOT NULL, voted_at TEXT NOT NULL,
              UNIQUE(poll_id,user_id),
              FOREIGN KEY(poll_id) REFERENCES polls(id),
              FOREIGN KEY(candidate_id) REFERENCES candidates(id));
            CREATE TABLE IF NOT EXISTS adjustments(
              id INTEGER PRIMARY KEY AUTOINCREMENT, poll_id INTEGER NOT NULL,
              candidate_id INTEGER NOT NULL, delta INTEGER NOT NULL,
              admin_id INTEGER NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS app_state(id INTEGER PRIMARY KEY CHECK(id=1), current_poll INTEGER);
            CREATE TABLE IF NOT EXISTS admin_log(
              id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, action TEXT, details TEXT, created_at TEXT);
            INSERT OR IGNORE INTO app_state(id,current_poll) VALUES(1,NULL);
            """)
            # Migrate the previous version's voting_state/candidates/user_votes
            # into the first poll once, without deleting the old tables.
            if c.execute("SELECT current_poll FROM app_state WHERE id=1").fetchone()[0] is None:
                old = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                title, opened, msgid = DEFAULT_TITLE, 1, None
                if "voting_state" in old:
                    r = c.execute("SELECT * FROM voting_state WHERE id=1").fetchone()
                    if r:
                        keys = [x[1] for x in c.execute("PRAGMA table_info(voting_state)")]
                        d = dict(zip(keys, r))
                        title, opened, msgid = d.get("voting_title", title), d.get("is_open", 1), d.get("channel_message_id")
                pid = c.execute("INSERT INTO polls(title,is_open,message_id,created_at) VALUES(?,?,?,?)",
                                (title or DEFAULT_TITLE, opened, msgid, now())).lastrowid
                c.execute("UPDATE app_state SET current_poll=? WHERE id=1", (pid,))
                if "candidates" in old:
                    cols = [x[1] for x in c.execute("PRAGMA table_info(candidates)")]
                    for row in c.execute("SELECT * FROM candidates").fetchall():
                        d = dict(zip(cols, row))
                        c.execute("INSERT OR IGNORE INTO candidates(poll_id,name,active,created_at) VALUES(?,?,?,?)",
                                  (pid, d["name"], d.get("is_active", d.get("active", 1)), d.get("created_at", now())))
                if "user_votes" in old:
                    cols = [x[1] for x in c.execute("PRAGMA table_info(user_votes)")]
                    for row in c.execute("SELECT * FROM user_votes").fetchall():
                        d = dict(zip(cols, row))
                        oldcand = c.execute("SELECT name FROM candidates WHERE id=?", (d["candidate_id"],)).fetchone()
                        if oldcand:
                            newcand = c.execute("SELECT id FROM candidates WHERE poll_id=? AND name=?",
                                                (pid, oldcand[0])).fetchone()
                            if newcand:
                                c.execute("""INSERT OR IGNORE INTO votes
                                  (poll_id,user_id,username,full_name,candidate_id,voted_at) VALUES(?,?,?,?,?,?)""",
                                  (pid,d["user_id"],d.get("username"),d.get("full_name"),newcand[0],d.get("voted_at",now())))
    def con(self):
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA journal_mode=WAL")
        return c
    def poll(self, c=None):
        own = c is None
        c = c or self.con()
        try:
            return c.execute("SELECT p.* FROM polls p JOIN app_state s ON p.id=s.current_poll WHERE s.id=1").fetchone()
        finally:
            if own: c.close()
    def log(self,c,action,details):
        c.execute("INSERT INTO admin_log(admin_id,action,details,created_at) VALUES(?,?,?,?)",
                  (ADMIN_ID,action,details,now()))
    def new_poll(self,title,names):
        cleaned=[]
        for n in names:
            n=" ".join(n.strip().split())
            if n and n.lower() not in [x.lower() for x in cleaned]:
                if len(n)>50: raise ValueError(f"নাম ৫০ অক্ষরের বেশি: {n}")
                cleaned.append(n)
        if not cleaned: raise ValueError("কমপক্ষে একটি নাম লিখুন।")
        with self.con() as c:
            pid=c.execute("INSERT INTO polls(title,is_open,created_at) VALUES(?,1,?)",
                           (title.strip()[:120] or DEFAULT_TITLE,now())).lastrowid
            for n in cleaned:
                c.execute("INSERT INTO candidates(poll_id,name,created_at) VALUES(?,?,?)",(pid,n,now()))
            c.execute("UPDATE app_state SET current_poll=? WHERE id=1",(pid,))
            self.log(c,"NEW_POLL",f"Poll {pid}: {cleaned}")
            return pid,len(cleaned)
    def candidates(self, active=True):
        with self.con() as c:
            p=self.poll(c)
            if not p: return []
            q="""SELECT x.*,
              (SELECT COUNT(*) FROM votes v WHERE v.candidate_id=x.id) uv,
              COALESCE((SELECT SUM(a.delta) FROM adjustments a WHERE a.candidate_id=x.id),0) av
              FROM candidates x WHERE x.poll_id=?"""
            if active: q+=" AND x.active=1"
            rows=c.execute(q+" ORDER BY x.id",(p["id"],)).fetchall()
            return [self.canddict(r) for r in rows]
    @staticmethod
    def canddict(r):
        uv,av=int(r["uv"]),int(r["av"])
        return dict(id=r["id"],name=r["name"],active=bool(r["active"]),
                    user_votes=uv,admin_votes=av,total=max(0,uv+av))
    def add_candidate(self,name):
        p=self.poll()
        if not p: return False,"আগে New Voting Post তৈরি করুন।"
        name=" ".join(name.strip().split())
        if not name or len(name)>50: return False,"নাম ১-৫০ অক্ষরের মধ্যে দিন।"
        with self.con() as c:
            r=c.execute("SELECT id,active FROM candidates WHERE poll_id=? AND name=? COLLATE NOCASE",(p["id"],name)).fetchone()
            if r:
                if r["active"]: return False,"এই নামটি আগে থেকেই আছে।"
                c.execute("UPDATE candidates SET active=1 WHERE id=?",(r["id"],))
            else: c.execute("INSERT INTO candidates(poll_id,name,created_at) VALUES(?,?,?)",(p["id"],name,now()))
            self.log(c,"ADD_CANDIDATE",name)
        return True,f"{name} যোগ করা হয়েছে।"
    def remove(self,cid):
        p=self.poll()
        with self.con() as c:
            r=c.execute("SELECT name FROM candidates WHERE id=? AND poll_id=? AND active=1",(cid,p["id"] if p else -1)).fetchone()
            if not r: return False,"প্রার্থী পাওয়া যায়নি।"
            c.execute("UPDATE candidates SET active=0 WHERE id=?",(cid,))
            self.log(c,"REMOVE_CANDIDATE",r["name"])
        return True,f"{r['name']} বাদ দেওয়া হয়েছে।"
    def vote(self,user,cid):
        with self.con() as c:
            p=self.poll(c)
            if not p or not p["is_open"]: return "CLOSED","ভোট গ্রহণ বন্ধ আছে।"
            r=c.execute("SELECT name FROM candidates WHERE id=? AND poll_id=? AND active=1",(cid,p["id"])).fetchone()
            if not r: return "INVALID","এই প্রার্থী সক্রিয় নেই।"
            try:
                c.execute("INSERT INTO votes(poll_id,user_id,username,full_name,candidate_id,voted_at) VALUES(?,?,?,?,?,?)",
                          (p["id"],user.id,user.username,user.full_name,cid,now()))
                return "OK",f"{r['name']}-কে আপনার ভোট গ্রহণ করা হয়েছে।"
            except sqlite3.IntegrityError:
                return "DUPLICATE","আপনি এই Voting Post-এ ইতিমধ্যে ভোট দিয়েছেন।"
    def adjust(self,cid,delta):
        p=self.poll()
        with self.con() as c:
            r=c.execute("SELECT name FROM candidates WHERE id=? AND poll_id=?",(cid,p["id"] if p else -1)).fetchone()
            if not r: return False,"প্রার্থী পাওয়া যায়নি।"
            uv=c.execute("SELECT COUNT(*) FROM votes WHERE candidate_id=?",(cid,)).fetchone()[0]
            av=c.execute("SELECT COALESCE(SUM(delta),0) FROM adjustments WHERE candidate_id=?",(cid,)).fetchone()[0]
            applied=max(0,max(0,uv+av)+delta)-max(0,uv+av)
            if not applied: return False,"মোট ভোট শূন্যের নিচে যেতে পারবে না।"
            c.execute("INSERT INTO adjustments(poll_id,candidate_id,delta,admin_id,created_at) VALUES(?,?,?,?,?)",
                      (p["id"],cid,applied,ADMIN_ID,now()))
            self.log(c,"ADJUST",f"{r['name']} {applied:+d}")
            return True,f"{r['name']}-এর ভোট {applied:+d} করা হয়েছে।"
    def status(self,opened):
        p=self.poll()
        if not p: return False,"কোনো Voting Post নেই।"
        with self.con() as c:
            c.execute("UPDATE polls SET is_open=? WHERE id=?",(int(opened),p["id"]))
            self.log(c,"OPEN" if opened else "CLOSE",str(p["id"]))
        return True,"ভোট চালু করা হয়েছে।" if opened else "ভোট বন্ধ করা হয়েছে।"
    def title(self,title):
        p=self.poll()
        if not p: return False,"কোনো Voting Post নেই।"
        with self.con() as c: c.execute("UPDATE polls SET title=? WHERE id=?",(title[:120],p["id"]))
        return True,"শিরোনাম আপডেট হয়েছে।"
    def set_message(self,pid,mid):
        with self.con() as c: c.execute("UPDATE polls SET message_id=? WHERE id=?",(mid,pid))
    def results(self):
        p=self.poll()
        rows=self.candidates(active=False)
        rows.sort(key=lambda x:x["total"],reverse=True)
        return p,rows

db=DB()

def is_admin(uid): return uid==ADMIN_ID

def keyboard_admin():
    return InlineKeyboardMarkup([
      [InlineKeyboardButton("🆕 New Voting Post",callback_data="adm:new")],
      [InlineKeyboardButton("📢 বর্তমান পোস্ট আপডেট",callback_data="adm:update")],
      [InlineKeyboardButton("➕ প্রার্থী যোগ করুন",callback_data="adm:add")],
      [InlineKeyboardButton("➖ প্রার্থী বাদ দিন",callback_data="adm:remove")],
      [InlineKeyboardButton("➕ ভোট অ্যাড/বিয়োগ",callback_data="adm:adjust")],
      [InlineKeyboardButton("📊 ফলাফল দেখুন",callback_data="adm:results")],
      [InlineKeyboardButton("🛑 ভোট বন্ধ",callback_data="adm:close"),InlineKeyboardButton("▶️ ভোট চালু",callback_data="adm:open")],
      [InlineKeyboardButton("✏️ শিরোনাম বদলান",callback_data="adm:title")]
    ])

def post_text(p,cs):
    lines=[p["title"],"🟢 ভোট চলছে" if p["is_open"] else "🔴 ভোট বন্ধ","",
           "আপনার পছন্দের নামের Button-এ ভোট দিন।",""]
    lines += [f"• {x['name']} — {x['total']} ভোট" for x in cs] or ["কোনো সক্রিয় নাম নেই।"]
    return "\n".join(lines)

def vote_keyboard(cs):
    rows=[]; pair=[]
    for x in cs:
        pair.append(InlineKeyboardButton(f"{x['name']} ({x['total']})",callback_data=f"vote:{x['id']}"))
        if len(pair)==2: rows.append(pair); pair=[]
    if pair: rows.append(pair)
    rows += [[InlineKeyboardButton("📊 ফলাফল দেখুন",callback_data="results")],
             [InlineKeyboardButton("➕ Join Channel",url=CHANNEL_LINK)]]
    return InlineKeyboardMarkup(rows)

async def sync_post(bot,force_new=False):
    p=db.poll()
    if not p: return False,"কোনো Voting Post তৈরি করা নেই।"
    cs=db.candidates()
    text=post_text(p,cs); markup=vote_keyboard(cs)
    if p["message_id"] and not force_new:
        try:
            await bot.edit_message_text(chat_id=CHANNEL,message_id=p["message_id"],text=text,reply_markup=markup)
            return True,"আগের পোস্ট আপডেট হয়েছে।"
        except BadRequest as e:
            if "message is not modified" in str(e).lower(): return True,"পোস্ট আগে থেকেই আপডেট আছে।"
            log.exception("Existing post edit failed")
            return False,"পুরোনো পোস্ট এডিট করা যায়নি; নতুন পোস্ট তৈরি করিনি। Bot Admin permission/Message ID পরীক্ষা করুন।"
        except TelegramError as e:
            log.exception("Edit failed"); return False,f"পোস্ট আপডেট ব্যর্থ: {e}"
    try:
        sent=await bot.send_message(chat_id=CHANNEL,text=text,reply_markup=markup)
        db.set_message(p["id"],sent.message_id)
        return True,f"নতুন পোস্ট প্রকাশ হয়েছে। Message ID: {sent.message_id}"
    except TelegramError as e:
        log.exception("Publish failed"); return False,f"পোস্ট প্রকাশ ব্যর্থ: {e}"

async def is_member(bot,uid):
    try: return (await bot.get_chat_member(CHANNEL,uid)).status in MEMBER_STATUSES
    except TelegramError: log.exception("Membership check failed"); return False

async def start(update:Update,context:ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        await update.message.reply_text("Admin Panel: /admin",reply_markup=keyboard_admin())
    else:
        await update.message.reply_text("ভোট দিতে আগে Channel-এ Join করুন।",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Join Channel",url=CHANNEL_LINK)]]))

async def admin_cmd(update:Update,context:ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("শুধু Admin ব্যবহার করতে পারবেন।"); return
    context.user_data.clear()
    await update.message.reply_text("🔐 Cyber Emonbro Admin Panel",reply_markup=keyboard_admin())

async def callback(update:Update,context:ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; u=q.from_user; data=q.data or ""
    if data.startswith("vote:"):
        await q.answer()
        p=db.poll()
        if not p or not p["is_open"]:
            await context.bot.send_message(u.id,"ভোট গ্রহণ বন্ধ আছে।"); return
        if not await is_member(context.bot,u.id):
            await context.bot.send_message(u.id,f"আগে {CHANNEL} Channel-এ Join করুন।",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Join Channel",url=CHANNEL_LINK)]])); return
        try: cid=int(data.split(":")[1])
        except ValueError: return
        status,msg=db.vote(u,cid)
        await context.bot.send_message(u.id,msg)
        if status=="OK": await sync_post(context.bot)
        return
    if data=="results":
        await q.answer()
        p,rs=db.results()
        lines=[f"📊 {p['title']}" if p else "ফলাফল নেই"]
        lines += [f"{i}. {x['name']} — {x['total']} ভোট" for i,x in enumerate(rs,1)]
        await context.bot.send_message(u.id,"\n".join(lines)); return
    if not data.startswith("adm:"): return
    if not is_admin(u.id):
        await q.answer("শুধু Admin ব্যবহার করতে পারবেন।",show_alert=True); return
    await q.answer(); act=data[4:]
    if act=="new":
        context.user_data["await"]="new"
        await q.message.reply_text("নতুন Voting Post-এর নামগুলো আলাদা লাইনে লিখুন।\nউদাহরণ:\nRakib\nSakib\nSabbir\n\nশিরোনাম দিতে প্রথম লাইনে লিখুন TITLE: Contest Name")
    elif act=="update":
        _,m=await sync_post(context.bot); await q.message.reply_text(m,reply_markup=keyboard_admin())
    elif act=="add":
        context.user_data["await"]="add"; await q.message.reply_text("নতুন প্রার্থীর নাম লিখুন:")
    elif act=="remove":
        cs=db.candidates()
        if not cs: await q.message.reply_text("কোনো প্রার্থী নেই।"); return
        await q.message.reply_text("বাদ দেওয়ার নাম নির্বাচন করুন:",reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"{x['name']} (ID {x['id']})",callback_data=f"adm:removeid:{x['id']}")] for x in cs]))
    elif act.startswith("removeid:"):
        ok,m=db.remove(int(act.split(":")[1]))
        if ok: _,m2=await sync_post(context.bot); m+="\n"+m2
        await q.message.reply_text(m,reply_markup=keyboard_admin())
    elif act=="adjust":
        cs=db.candidates()
        if not cs: await q.message.reply_text("কোনো প্রার্থী নেই।"); return
        await q.message.reply_text("প্রার্থী নির্বাচন করুন:",reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"{x['name']} (ID {x['id']})",callback_data=f"adm:adjustid:{x['id']}")] for x in cs]))
    elif act.startswith("adjustid:"):
        context.user_data["await"]="adjust"; context.user_data["cid"]=int(act.split(":")[1])
        await q.message.reply_text("কত ভোট যোগ/বিয়োগ করবেন? যেমন 10 অথবা -5")
    elif act=="results":
        p,rs=db.results()
        lines=[f"📊 {p['title']}" if p else "ফলাফল নেই"]
        lines += [f"{i}. {x['name']} | User: {x['user_votes']} | Admin: {x['admin_votes']} | Total: {x['total']}" for i,x in enumerate(rs,1)]
        await q.message.reply_text("\n".join(lines),reply_markup=keyboard_admin())
    elif act in ("close","open"):
        ok,m=db.status(act=="open")
        if ok: _,m2=await sync_post(context.bot); m+="\n"+m2
        await q.message.reply_text(m,reply_markup=keyboard_admin())
    elif act=="title":
        context.user_data["await"]="title"; await q.message.reply_text("নতুন শিরোনাম লিখুন:")

async def private_text(update:Update,context:ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type!="private" or not is_admin(update.effective_user.id): return
    mode=context.user_data.get("await"); text=(update.message.text or "").strip()
    if mode=="new":
        lines=[x.strip() for x in text.splitlines() if x.strip()]
        title=DEFAULT_TITLE
        if lines and lines[0].upper().startswith("TITLE:"): title=lines.pop(0).split(":",1)[1].strip() or DEFAULT_TITLE
        try:
            pid,count=db.new_poll(title,lines)
        except (ValueError,sqlite3.IntegrityError) as e:
            await update.message.reply_text(f"নতুন পোস্ট তৈরি হয়নি: {e}"); return
        context.user_data.pop("await",None)
        _,m=await sync_post(context.bot,force_new=True)
        await update.message.reply_text(f"নতুন Voting Post তৈরি হয়েছে। Poll ID: {pid}, নাম: {count}\n{m}",reply_markup=keyboard_admin())
    elif mode=="add":
        ok,m=db.add_candidate(text); context.user_data.pop("await",None)
        if ok: _,m2=await sync_post(context.bot); m+="\n"+m2
        await update.message.reply_text(m,reply_markup=keyboard_admin())
    elif mode=="adjust":
        try: delta=int(text)
        except ValueError:
            await update.message.reply_text("পূর্ণসংখ্যা দিন, যেমন 10 অথবা -5।"); return
        cid=context.user_data.get("cid"); context.user_data.pop("await",None); context.user_data.pop("cid",None)
        ok,m=db.adjust(cid,delta)
        if ok: _,m2=await sync_post(context.bot); m+="\n"+m2
        await update.message.reply_text(m,reply_markup=keyboard_admin())
    elif mode=="title":
        ok,m=db.title(text); context.user_data.pop("await",None)
        if ok: _,m2=await sync_post(context.bot); m+="\n"+m2
        await update.message.reply_text(m,reply_markup=keyboard_admin())

def main():
    if not BOT_TOKEN: raise RuntimeError("Hosting Environment Variables-এ BOT_TOKEN সেট করুন।")
    app=Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("admin",admin_cmd))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,private_text))
    log.info("Cyber Emonbro Voting Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__=="__main__": main()
