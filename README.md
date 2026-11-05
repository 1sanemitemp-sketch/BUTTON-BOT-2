# Telegram Auto-Post Manager Bot (multi-user)

Anyone who starts this bot can give their own bot token, a source channel and a destination
channel. This server then runs their bot for them: whenever a new post appears in the source
channel, it is posted to the destination channel with a button that links to the original post
(caption formatting such as bold and quotes is preserved).

New users must be approved by an admin before they can use the bot.

## User settings

- **Bot Token / Source channel / Destination channel**
- **Button Text:** defaults to `Click to Watch`, can be changed.
- **Button Color:** Default, Green, Blue or Red (the same for every post). Shown in recent Telegram apps.
- **Keywords:** only posts whose caption contains one of these words are copied
  (several keywords separated by commas, case-insensitive).
  With no keywords, **every message** (files included) is copied.

## Admin control

When a new user sends `/start`, the admin receives a message with the user's name, ID and
@username (tapping the name opens their profile) and **Approve** / **Reject** buttons.
Until approved, the user cannot use the bot.

- **Becoming an admin:** after deploying, send `/admin` to the manager bot and paste the manager
  bot's token (the one from BotFather). Only the owner knows this token, so nobody else can
  become an admin. You can also list user IDs in the `ADMIN_IDS` variable.
- `/admin`, or **🛡 Admin Panel** in Settings, shows four lists: ⏳ Pending, ✅ Approved,
  ❌ Rejected and 🔇 Muted. Tapping a user shows their details and these buttons:
  - Pending → Approve / Reject
  - Approved → Mute / Reject
  - Muted → Unmute / Reject
  - Rejected → Approve
- **Mute:** the user's bot stops and the manager bot silently ignores them (no messages are sent).
- **Reject:** the user's bot stops and the user is told. They can be approved again later
  from the Rejected list.
- Approving a user restarts their bot automatically if it was running before.
- `/stats` (admins only) shows user counts and running bots.

## Deploy on Railway

1. Put this repository on your GitHub.
2. On railway.com choose **New Project → Deploy from GitHub repo** and select it.
3. Under **Variables** add only one variable: `BOT_TOKEN` (the manager bot's token from @BotFather).
4. **Add a Volume** with Mount Path `/data`. Without it, all user data is lost on every redeploy.
5. When the logs show `Resumed 0 user bot(s)`, the bot is running.
6. Send `/admin` to the bot and paste the token to become the admin.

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

1. Send `/start` to the manager bot and wait for approval.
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
