# Telegram Auto-Post Manager Bot (multi-user)

Anyone who starts this bot can give their own bot token, a source channel and a destination
channel. This server then runs their bot for them: whenever a new post appears in the source
channel, it is posted to the destination channel with a button that links to the original post
(caption formatting such as bold and quotes is preserved).

Everyone can use the bot right away, no approval needed. Admins can see every user, check their
settings, mute or ban them.

## User settings

- **Bot Token**, up to **5 source channels** and up to **5 destination channels**. Every matching post
  from any source is posted to **all** destination channels. Add channels by forwarding a post from each,
  or send IDs / @usernames separated by commas (or spaces, new lines).
- **Button Text:** defaults to `Click to Watch`, can be changed.
- **Button Color:** Default, Green, Blue or Red (the same for every post). Shown in recent Telegram apps.
  The color choices in the settings menu are shown in their own colors too.
- **Keywords:** only posts whose caption contains one of these words are copied
  (several keywords separated by commas, case-insensitive).
  With no keywords, **every message** (files included) is copied.
- **📰 Only Posts (ON/OFF):** ON = only photo posts and text posts are copied (no videos, files, stickers);
  keywords still apply. OFF = everything that matches the keywords is copied.
- **🔄 Edit Sync (ON/OFF):** ON = a caption/text edit in the source channel is applied to the destination
  posts, and a post deleted in the source channel is deleted from the destination too. A copy of the
  deleted post is sent to the user's own bot (they must open it and press Start once); if that is not
  possible the manager bot sends a notice. Telegram does not tell bots about deleted channel posts, so
  deletions are found by checking the newest 40 copied posts (last 3 days) about once a minute.

## Admin control

Admins have full control. Open the panel with `/admin` (or **🛡 Admin Panel** in Settings).

- **Lists:** 👥 All users, ✅ Active, 🔇 Muted, 🚫 Banned. Tap a user to open their details.
- **User details** show the name (tap it to open the profile), ID, @username, status and all of
  their settings: bot, source channel, destination channel, button text and color, keywords, whether
  their bot is running and when they joined. Tokens are never shown.
- **Actions:** Mute / Ban (Active), Unmute / Ban (Muted), Unban (Banned), and **⏹ Stop their bot**.
- **Mute:** the user's bot stops and the manager bot silently ignores them (no messages are sent).
- **Ban:** the user's bot stops and they are told they are banned. **Unban** restores access.
- Unmuting or unbanning restarts their bot automatically if it was running before.
- Admins cannot be muted or banned.
- `/panel` opens the panel (`/admin` also works, it is just not shown in the command menu). `/user <telegram id>` opens one user directly.
  `/stats` shows user counts and running bots.
- The command menu (the `/` button in Telegram) is set automatically at startup, no BotFather step
  needed. Everyone sees `/start` and `/cancel`; admins also see `/panel`, `/stats`, `/user`.
- **Becoming an admin:** set `ADMIN_IDS` (your Telegram user ID) on Railway, then send `/start`
  once and `/admin`. Or, without any variable: send `/admin` and paste the manager bot's token
  (only the owner knows it).

## Deploy on Railway

1. Put this repository on your GitHub.
2. On railway.com choose **New Project → Deploy from GitHub repo** and select it.
3. Under **Variables** add `BOT_TOKEN` (the manager bot's token from @BotFather) and
   `ADMIN_IDS` (your Telegram user ID, so you are the admin).
4. **Add a Volume** with Mount Path `/data`. Without it, all user data is lost on every redeploy.
5. When the logs show `Resumed 0 user bot(s)`, the bot is running.
6. Open the manager bot, send `/start`, then `/admin`.

Optional variables: `ADMIN_IDS`, `BUTTON_TEXT`, `ENCRYPTION_KEY`, `DB_PATH` (see `.env.example`).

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
