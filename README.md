# Daily checks

Telegram alert when **a wallet you follow** (Slingoor, Carrot, ...) buys a coin with a
**3-letter ticker**. Only the wallets in [`wallets.json`](wallets.json) are watched.

- 🚨 **loud** when the market cap *at the moment of the buy* is under $10K (`/maxmc`)
- 🔹 silent (no sound) when it was bought at a higher market cap
- 👥 when another followed wallet buys the same coin later, an "also bought by" alert follows
- 💡 bonus line when the name spells the ticker out (`$USB` "Ultra Small Boobs") or the ticker is a
  known word from [`words.json`](words.json) (`$BTC`, `$AMD`, `$CIA` ...). Not required for an alert.

Runs on GitHub Actions every 30 minutes. The repo is public, so Actions minutes are free and do
not count against the 2000 private minutes used by the other projects.

## How it works

Every run (`scan.py`, standard library only, ~10 s):

1. Reads bot commands (below).
2. Takes a snapshot of the coins each wallet holds: 2 Solana RPC calls per wallet, however much
   airdrop spam the wallet receives.
3. Coins that are new or grew since the last snapshot are candidates. Name and ticker come from
   DexScreener, then Jupiter, then on-chain Token-2022 metadata.
4. A 3-letter candidate is checked once more: the wallet must have signed the buy itself in the
   last 6 hours. Fake airdrops of `$BTC` etc. are ignored this way.
5. Market cap at the buy = dollars paid (SOL × SOL price, or USDC/USDT) ÷ coins received × supply.
   When that can't be worked out (paid with another coin), the alert is silent and shows `MC at buy ?`.

The first snapshot of a new wallet only sets a baseline (no alerts for coins it already holds).
The snapshot is kept in the Actions cache, so there is no commit every 30 minutes.

**Limits:** a coin bought *and fully sold* between two checks is not seen. Alerts arrive
up to ~30 minutes after the buy (more when GitHub starts the schedule late).

## Bot commands

| Command | |
|---|---|
| `/add NAME WALLET` | follow a wallet (Solana address, e.g. from kolscan.io) |
| `/remove NAME` | stop following |
| `/list` | wallets followed |
| `/maxmc 10000` or `/maxmc 10k` | loud-alert limit for the market cap at the buy |
| `/only3 on` / `off` | only 3-letter tickers (on) or every coin the wallets buy (off) |
| `/word ABC meaning` / `/unword ABC` | add / remove a known 3-letter word (bonus line only) |
| `/help` | this list |

Commands are read at the next run (max ~30 min). Only your chat can control the bot.
Changes are committed to `wallets.json` / `settings.json` / `words.json`; you can also edit those on GitHub.

## Settings

Repository secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, optional `RPC_URL` (e.g. a free
Helius RPC URL if the public Solana RPC gets slow).

Actions → checks → Run workflow, with *alert loudly on every buy* ticked, is a quick test.

GitHub switches schedules off after 60 days without commits; the scan touches `.keepalive`
once a month to prevent that.
