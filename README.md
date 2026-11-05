# Telegram Auto-Post Manager Bot (multi-user)

Ei bot ke jekeu start kore nijer bot token, source channel ar destination channel
set korle, ei server tar bot diye auto kaj kore dey: source channel e notun post ashle
oi post er link niye button soho destination channel e post kore
(caption er bold/quote formatting soho).

## User settings

- **Bot Token / Source / Dest channel**
- **Button Text:** default `Click to Watch`, bodlano jay.
- **Button Color:** Default, Green, Blue, Red (sob post e same). Notun Telegram app e dekha jay.
- **Keywords:** caption e ei word (ekadhik hole comma diye, capital/small ignore) thakle tobei post nibe.
  Keyword na dile source er **sob message** (files soho) copy hobe.

## Deploy (Railway)

1. Repo ta fork/clone kore nijer GitHub e rakho.
2. railway.com e **New Project → Deploy from GitHub repo**.
3. **Variables** e shudhu ekta dao: `BOT_TOKEN` (@BotFather theke manager bot er token).
4. **Volume add koro** (Mount Path: `/data`). Eta na dile redeploy hole sob user er data muche jabe.
5. Logs e `Resumed 0 user bot(s)` dekhle bot chalu.

Optional variables: `ADMIN_IDS`, `BUTTON_TEXT`, `ENCRYPTION_KEY`, `DB_PATH` (`.env.example` dekho).

> `ENCRYPTION_KEY` na dile `BOT_TOKEN` theke auto toiri hoy. Manager bot er token
> pore bodlale (revoke/new token) purono saved user token gulo decrypt hobe na,
> tokhon users ra abar token dite hobe. Token bodlanor age `ENCRYPTION_KEY` e purono
> key set kore nio na hole.

## Local e chalano

```
pip install -r requirements.txt
BOT_TOKEN=... python bot.py
```

## Users ra kemne use korbe

1. Manager bot ke `/start`.
2. 🔑 Bot Token: nijer bot er token dey.
3. Nijer bot ke duita channel e admin banay.
4. 📥 Source / 📤 Dest channel set kore (post forward ba ID).
5. Chaile 🔘 Button Text, 🎨 Color, 🔎 Keywords set kore.
6. 🔍 Check Setup, tarpor ▶️ Start.

## Security

- Users der token Fernet diye encrypt kore DB te rakha hoy; kono token/key repo te nei.
- Token pathano message bot delete kore dey.
- `.env` ar `data/` kokhono GitHub e upload korbe na (`.gitignore` e ache).
- Server er owner technically sob token decrypt korte pare.
