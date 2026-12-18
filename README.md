# CyberEmonbro Voting Bot

## Features
- Create multiple voting posts, with no fixed candidate-count limit in the database.
- All candidates appear together in one channel post; there are no Next/Previous buttons. Forty candidates fit in one post.
- Candidate vote totals are displayed beside names and updated after each accepted vote.
- A Telegram user can vote for only one candidate once per poll. The restriction is stored in SQLite and survives bot restarts.
- Channel membership is checked when a user presses a vote button. Non-members cannot vote.
- Admin can add/remove candidates, add or subtract any practical integer number of votes, open/close voting, change the title, view results, and download a safe SQLite backup.
- Old post vote/result callbacks continue to work after restart while the database and bot remain available.

## Setup
1. Create a bot with `@BotFather` and copy its NEW token.
2. Open `bot.py` and replace `PASTE_YOUR_NEW_BOT_TOKEN_HERE` with the new token. Never share this file or publish it publicly.
3. Check `ADMIN_ID`, `CHANNEL`, and `CHANNEL_LINK` near the top of `bot.py`.
4. Add the bot to your Telegram channel as an administrator. It needs permission to post and edit messages. Telegram's `getChatMember` membership check is reliable for other users when the bot is an administrator in the channel.
5. Upload `bot.py` and `requirements.txt` to your Python hosting app and start the bot.
6. Send `/start` to the bot as admin, then use the Admin Panel.

## Creating a poll
Choose **New Voting Post**. Send one candidate name per line. Optionally put a title on the first line like:

`TITLE: My Competition`

Then list names below it.

## Important hosting note
Keep `voting_bot.db` on persistent storage. If the hosting provider deletes its workspace or resets files, vote history will be lost unless you restore a downloaded database backup. A free hosting timer may stop the bot; this project cannot override hosting-provider limits.

## Token security
If a bot token has ever been posted in a chat, screenshot, public repository, or shared file, revoke it with `@BotFather` and use a fresh token. Do not commit `bot.py` with a real token to a public GitHub repository.


**Telegram limit:** Inline keyboards have a maximum of 100 buttons per message. With one vote button per candidate plus Results and Join Channel, up to 98 candidates fit in one post. The requested 40 candidates fit together on one page. Very long combined names can also hit Telegram’s 4,096-character message limit.
