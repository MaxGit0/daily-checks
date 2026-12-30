# Pump.fun KOL alerts

Telegram alert when a followed Solana wallet (Slingoor, Carrot, ...) **buys a coin whose
ticker is 3 letters that mean something**:

- 🔤 the coin name spells the letters out: `$USB` "Universal Serial Bus", `$MIM` "magic internet money"
- 📖 the letters are a known word from [`words.json`](words.json): `$BTC`, `$AMD`, `$CIA`, `$NBA` ...
- 👥 when another followed wallet buys the same coin later, a short "also bought by" alert follows

Runs on GitHub Actions every 10 minutes. The repo is public, so Actions minutes are free and do
not count against the 2000 private minutes used by the other projects.

## How it works

Every run (`scan.py`, standard library only, ~20 s):

1. Reads bot commands (below).
2. Takes a snapshot of the coins each wallet holds: 2 Solana RPC calls per wallet, however much
   airdrop spam the wallet receives.
3. Coins that are new or grew since the last snapshot are candidates. Name and ticker come from
   DexScreener, then Jupiter, then on-chain Token-2022 metadata.
4. A candidate with a meaningful 3-letter ticker is checked once more: the wallet must have signed
   the buy itself in the last 6 hours. Fake airdrops of `$BTC` etc. are ignored this way.

The first snapshot of a new wallet only sets a baseline (no alerts for coins it already holds).
The snapshot is kept in the Actions cache, so there is no commit every 10 minutes.

**Limits:** a coin bought *and fully sold* between two checks is not seen. Alerts arrive
up to ~10 minutes after the buy (more when GitHub starts the schedule late).

## Bot commands

| Command | |
|---|---|
| `/add NAME WALLET` | follow a wallet (Solana address, e.g. from kolscan.io) |
| `/remove NAME` | stop following |
| `/list` | wallets followed |
| `/word ABC meaning` | add a 3-letter word |
| `/unword ABC` | remove a word |
| `/help` | this list |

Commands are read at the next run (max ~10 min). Only your chat can control the bot.
Changes are committed to `wallets.json` / `words.json`; you can also edit those files on GitHub.

## Settings

Repository secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, optional `RPC_URL` (e.g. a free
Helius RPC URL if the public Solana RPC gets slow).

Actions → KOL scan → Run workflow, with *alert on every 3-letter ticker* ticked, is a quick test.

GitHub switches schedules off after 60 days without commits; the scan touches `.keepalive`
once a month to prevent that.
