# Telegram Auto-Post Manager Bot (multi-user)

Anyone who starts this bot can add one or more bots of their own (each with its own token, up to
`MAX_BOTS`, default 5) and set source and destination channels for every bot. This server then runs
those bots for them: whenever a new post appears in a source channel, it is posted to the destination
channels with a button that links to the original post (caption formatting such as bold and quotes
is preserved).

Everyone can use the bot right away, no approval needed. Admins can see every user, check their
settings, mute or ban them.

## User settings

- **Several bots:** every user can add more bots with different tokens (➕ Add Bot) and set up each one
  separately. Each bot has its own channels, button, keywords and switches below.
- Per bot: up to **5 source channels** and up to **5 destination channels**. Every matching post
  from any source is posted to **all** destination channels. Add channels by forwarding a post from each,
  or send IDs / @usernames separated by commas (or spaces, new lines). Channel names are shown in
  **bold** with the ID next to them as tap-to-copy code.
- **Button Text:** defaults to `Click to Watch`, can be changed.
- **Button Color:** Default, Green, Blue or Red (the same for every post). Shown in recent Telegram apps.
  The color choices in the settings menu are shown in their own colors too.
- **Keywords:** only posts whose caption contains one of these words are copied
  (several keywords separated by commas, case-insensitive).
  With no keywords, **every message** (files included) is copied.
- **📰 Only Posts (ON/OFF):** ON = only photo posts and text posts are copied (no videos, files, stickers);
  keywords still apply. OFF = everything that matches the keywords is copied.
- **🔄 Edit Sync (ON/OFF):** ON = a caption or text edit in a source channel is applied to the copies in
  the destination channels (posts copied in the last 3 days). Source deletions are not synced.

## Admin control

Admins have full control. Open the panel with `/panel` (or **🛡 Admin Panel** in Settings).

- **Lists:** 👥 All users, ✅ Active, 🔇 Muted, 🚫 Banned. Tap a user to open their details.
- **User details** show the name (tap it to open the profile), ID, @username, status and all of
  number of bots and when they joined. Tap one of their bots to see its settings (channels, button text
  and color, keywords, Edit Sync, Only Posts, running or not). Tokens are never shown.
- **Actions:** Mute / Ban (Active), Unmute / Ban (Muted), Unban (Banned), and **⏹ Stop all their bots** (or one bot).
- **Mute:** all the user's bots stop and the manager bot silently ignores them (no messages are sent).
- **Ban:** all the user's bots stop and they are told they are banned. **Unban** restores access.
- Unmuting or unbanning restarts their bots automatically if they were running before.
- Admins cannot be muted or banned.
- `/panel` opens the panel (`/admin` also works, it is just not shown in the command menu). `/user <telegram id>` opens one user directly.
  `/stats` shows user counts and running bots.
- The command menu (the `/` button in Telegram) is set automatically at startup, no BotFather step
  needed. Everyone sees `/start`, `/help` and `/cancel`; admins also see `/panel`, `/stats`, `/user`.
- **Becoming an admin:** set `OWNER_ID` (your Telegram user ID) on Railway, then send `/start`
  once and `/admin`. Or, without any variable: send `/admin` and paste the manager bot's token
  (only the owner knows it).

## Deploy on Railway

1. Put this repository on your GitHub.
2. On railway.com choose **New Project → Deploy from GitHub repo** and select it.
3. Under **Variables** add `BOT_TOKEN` (the manager bot's token from @BotFather) and
   `OWNER_ID` (your Telegram user ID, so you are the owner/admin).
4. **Add a Volume** with Mount Path `/data`. Without it, all user data is lost on every redeploy.
5. When the logs show `Resumed 0 user bot(s)`, the bot is running.
6. Open the manager bot, send `/start`, then `/admin`.

Optional variables: `OWNER_ID` (the older name `ADMIN_IDS` still works), `MAX_BOTS`, `BUTTON_TEXT`,
`ENCRYPTION_KEY`, `DB_PATH`, `MONGO_URL` (see `.env.example`).

> If `ENCRYPTION_KEY` is not set, it is derived from `BOT_TOKEN`. If you later change the manager
> bot's token, the saved user tokens can no longer be decrypted and users must send their tokens
> again. To avoid that, set `ENCRYPTION_KEY` to a fixed key before changing the token.

## Run locally

```
pip install -r requirements.txt
BOT_TOKEN=... python bot.py
```

## How users set it up

1. Send `/start` to the manager bot.
2. **🔑 Bot Token:** send the token of their own bot (created with @BotFather).
3. Add their bot as an admin to both channels.
4. **📥 Source / 📤 Dest channel:** forward a post from each channel (or send the ID or @username).
5. Optionally set the button text, color and keywords.
6. Tap **🔍 Check Setup**, then **▶️ Start**.

## Security

- Users' bot tokens are encrypted with Fernet in the database. No token or key is stored in the repository.
- The bot deletes the messages in which users paste tokens.
- Never upload `.env` or `data/` to GitHub (they are listed in `.gitignore`).
- As the server owner you can technically decrypt every saved token, so keep your keys safe.

## Many posts at once

Posts are handled one after another in the order they arrived, and each post is sent to all destination
channels at the same time. Telegram limits how fast a bot can post into one channel (about 20 messages
per minute), so a big batch can take a while; the bot waits when Telegram asks it to slow down and
retries, it does not drop posts.

## Keeping data safe: Volume or MongoDB

User data must survive redeploys. Use **one** of these:

- **Railway Volume** mounted at `/data` (automatic, nothing else to set), or
- **MongoDB**: set the variable `MONGO_URL` (MongoDB Atlas connection string). The bot keeps working
  with its fast local database and saves every change to MongoDB in the background. On startup it
  restores everything from MongoDB, so no Volume is needed. Optional: `MONGO_DB` (database name).

Only users, settings (tokens stay encrypted) and admins are saved to MongoDB. The short list of recently
copied posts (used by Edit Sync) is local only, so after a redeploy without a Volume, edits of posts
copied before the redeploy are not synced. Never commit `MONGO_URL` to the repo.
