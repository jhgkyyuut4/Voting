# Cyber Emonbro Voting Bot

- Admin panel: `/admin`
- `🆕 New Voting Post`: enter multiple names on separate lines (e.g. Rakib, Sakib, Sabbir).
- Every new post has its own candidates, votes, open/closed status and channel message ID.
- One vote per Telegram user per voting post; users may vote again in a later post.
- Candidate add/remove, admin vote adjustments, results, stop/start and post refresh.
- Legacy `voting_state`, `candidates`, and `user_votes` data is imported into the first poll where possible.

Set hosting environment variables: `BOT_TOKEN`, `ADMIN_ID=8157936845`, `CHANNEL_USERNAME=@cyberemonbro`, `CHANNEL_LINK=https://t.me/cyberemonbro`, `DB_PATH` (use persistent disk path).

Install: `pip install -r requirements.txt`
Run: `python bot.py`

Add bot as channel admin with permission to post and edit messages. Membership checks also require admin access. Keep BOT_TOKEN secret; do not commit it to GitHub.
