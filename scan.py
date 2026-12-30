#!/usr/bin/env python3
"""Pump.fun KOL alerts: only the wallets you follow.

Every run (GitHub Actions, every 30 min) this script:
  1. reads Telegram commands (/add, /remove, /list, /maxmc, /only3, /word ...),
  2. takes a snapshot of the coins each wallet in wallets.json holds
     (2 cheap RPC calls per wallet, no matter how much spam it receives),
  3. coins that are new or grew since the last snapshot are candidates,
  4. keeps real buys: the wallet signed the transaction itself in the last
     6 hours (airdrop spam ignored), with a 3-letter ticker (/only3 off: any),
  5. computes the market cap AT THE BUY (SOL paid / coins received x supply):
       under $10K (/maxmc) -> 🚨 loud alert, above -> silent alert.
     When the name spells the ticker out ($USB "Universal Serial Bus") or the
     ticker is a known word (words.json) that is shown as a bonus.

Limit: a coin bought AND fully sold between two checks is not seen.
Standard library only, so the GitHub job needs no pip install.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
RPC = os.environ.get("RPC_URL") or PUBLIC_RPC
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
DRY = os.environ.get("DRY_RUN") == "1"            # print instead of sending
ANY = os.environ.get("ANY_TICKER") == "true"      # test: every ticker, every MC, loud
TX_VERSION = 1  # Solana now has v1 transactions; v0/legacy still parse
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",   # SPL Token
                  "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")   # Token-2022

STATE_FILE = "state/state.json"
WALLETS_FILE = "wallets.json"
WORDS_FILE = "words.json"
KEEPALIVE_FILE = ".keepalive"
SETTINGS_FILE = "settings.json"
DEFAULT_SETTINGS = {"max_mc": 10000, "only_3_letters": True}

WSOL = "So11111111111111111111111111111111111111112"
STABLES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
SKIP_MINTS = {WSOL} | STABLES
BASE58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SMALL_WORDS = {"of", "the", "and", "a", "an", "for", "on", "in", "to"}


# ---------------------------------------------------------------- helpers
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")


def http(url, payload=None, tries=5, timeout=30):
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json", "User-Agent": "kol-alerts/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                time.sleep(2 ** attempt + 1)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < tries - 1:
                time.sleep(2 ** attempt + 1)
                continue
            raise


def rpc(method, params):
    for attempt in range(5):
        r = http(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if RPC == PUBLIC_RPC:
            time.sleep(0.12)  # public RPC allows ~100 requests / 10 s
        err = r.get("error")
        if not err:
            return r.get("result")
        if err.get("code") in (429, -32429, -32005) and attempt < 4:
            time.sleep(2 ** attempt + 1)
            continue
        raise RuntimeError(f"{method}: {err}")


def ago(ts):
    m = int((time.time() - ts) // 60)
    if m < 1:
        return "just now"
    return f"{m} min ago" if m < 120 else f"{m // 60} h ago" if m < 2880 else f"{m // 1440} days ago"


def money(x):
    if not x:
        return "?"
    for div, s in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if x >= div:
            return f"${x / div:.1f}{s}"
    return f"${x:.0f}"


# ---------------------------------------------------------------- telegram
def send(text, silent=False):
    if DRY or not TOKEN or not CHAT:
        print("---- TELEGRAM ----\n" + text)
        return
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    data = {"chat_id": CHAT, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True, "disable_notification": silent}
    try:
        http(url, data, tries=3)
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        # HTML refused (odd characters in a coin name): send as plain text
        data.pop("parse_mode")
        data["text"] = re.sub(r"<[^>]+>", "", text)
        http(url, data, tries=3)


HELP = (
    "<b>Pump.fun KOL alerts</b>\n"
    "Checks every 30 min. Alerts when a wallet you follow buys a 3-letter coin.\n"
    "🚨 loud when the market cap at the buy is under your limit, silent above.\n\n"
    "/add NAME WALLET – follow a wallet\n"
    "/remove NAME – stop following\n"
    "/list – wallets followed\n"
    "/maxmc 10000 – loud-alert limit in $ (now: {max_mc})\n"
    "/only3 on|off – only 3-letter tickers (now: {only3})\n"
    "/word ABC meaning – add a known 3-letter word\n"
    "/unword ABC – remove a word\n"
    "Commands are read at the next check (max ~30 min)."
)


def handle_commands(state, wallets, words, cfg):
    """Read Telegram commands. Returns True when wallets/words changed."""
    if not TOKEN or DRY:
        return False
    try:
        r = http(f"https://api.telegram.org/bot{TOKEN}/getUpdates?offset="
                 f"{state.get('tg_offset', 0)}&timeout=0", tries=3)
    except Exception as e:  # never let Telegram block the scan
        print("getUpdates failed:", e)
        return False
    changed = False
    for u in r.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(CHAT):
            continue  # only you can control the bot
        parts = (msg.get("text") or "").strip().split()
        if not parts:
            continue
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        if cmd == "/add" and len(args) >= 2 and BASE58.match(args[-1]):
            name, w = " ".join(args[:-1]), args[-1]
            wallets[name] = w
            changed = True
            send(f"✅ Following <b>{html.escape(name)}</b>\n<code>{w}</code>\n"
                 f"Buys from now on are checked.")
        elif cmd == "/add":
            send("Use: /add NAME WALLET\nExample: /add Carrot 5YRgrP3m...QUzij")
        elif cmd == "/remove" and args:
            name = " ".join(args)
            key = next((k for k in wallets if k.lower() == name.lower()), None)
            if key:
                wallets.pop(key)
                changed = True
                send(f"🗑 Stopped following <b>{html.escape(key)}</b>")
            else:
                send(f"Not found: {html.escape(name)}. /list shows the names.")
        elif cmd == "/list":
            lines = [f"• <b>{html.escape(k)}</b> <code>{v}</code>" for k, v in wallets.items()]
            send("👀 <b>Wallets followed</b>\n" + ("\n".join(lines) or "none"))
        elif cmd == "/word" and len(args) >= 2 and re.fullmatch(r"[A-Za-z]{3}", args[0]):
            words[args[0].upper()] = " ".join(args[1:])
            changed = True
            send(f"✅ Word added: <b>{args[0].upper()}</b> = {html.escape(' '.join(args[1:]))}")
        elif cmd == "/unword" and args and args[0].upper() in words:
            words.pop(args[0].upper())
            changed = True
            send(f"🗑 Word removed: <b>{args[0].upper()}</b>")
        elif cmd == "/maxmc" and args and re.fullmatch(r"\d+(k|K)?", args[0]):
            cfg["max_mc"] = int(args[0].rstrip("kK")) * (1000 if args[0][-1] in "kK" else 1)
            changed = True
            send(f"✅ Loud alerts for buys under <b>{money(cfg['max_mc'])}</b> market cap")
        elif cmd == "/only3" and args and args[0].lower() in ("on", "off"):
            cfg["only_3_letters"] = args[0].lower() == "on"
            changed = True
            send("✅ Only 3-letter tickers" if cfg["only_3_letters"] else "✅ All tickers")
        elif cmd in ("/help", "/start", "/word", "/unword", "/maxmc", "/only3"):
            send(HELP.format(max_mc=money(cfg["max_mc"]),
                             only3="on" if cfg["only_3_letters"] else "off"))
    return changed


# ---------------------------------------------------------------- solana
def keys_of(tx):
    return [k["pubkey"] if isinstance(k, dict) else k
            for k in tx["transaction"]["message"]["accountKeys"]]


def signed_by(tx, wallet):
    for k in tx["transaction"]["message"]["accountKeys"]:
        if isinstance(k, dict) and k.get("pubkey") == wallet:
            return bool(k.get("signer"))
    return False


def buys_in(tx, wallet):
    """[(mint, amount, sol_spent, usd_stable_spent)] for coins bought in this tx."""
    meta = tx.get("meta") or {}
    if meta.get("err") or not signed_by(tx, wallet):
        return []

    def balances(key):
        out = {}
        for b in meta.get(key) or []:
            if b.get("owner") == wallet:
                amt = float(b["uiTokenAmount"].get("uiAmountString") or 0)
                out[b["mint"]] = out.get(b["mint"], 0) + amt
        return out

    pre, post = balances("preTokenBalances"), balances("postTokenBalances")
    keys = keys_of(tx)
    sol = 0.0
    if wallet in keys:
        i = keys.index(wallet)
        sol = (meta["preBalances"][i] - meta["postBalances"][i]) / 1e9
    sol += pre.get(WSOL, 0) - post.get(WSOL, 0)
    usd = sum(pre.get(m, 0) - post.get(m, 0) for m in STABLES)
    return [(m, a - pre.get(m, 0), sol, max(usd, 0)) for m, a in post.items()
            if m not in SKIP_MINTS and a - pre.get(m, 0) > 0]


def holdings(wallet):
    """{mint: [amount, token_account]} for every coin the wallet holds."""
    out = {}
    for prog in TOKEN_PROGRAMS:
        r = rpc("getTokenAccountsByOwner", [wallet, {"programId": prog}, {"encoding": "jsonParsed"}])
        for acc in (r or {}).get("value") or []:
            inf = acc["account"]["data"]["parsed"]["info"]
            amt = float(inf["tokenAmount"].get("uiAmountString") or 0)
            if amt > 0 and inf["mint"] not in SKIP_MINTS:
                old = out.get(inf["mint"], [0, acc["pubkey"]])
                out[inf["mint"]] = [old[0] + amt, old[1]]
    return out


def find_buy(wallet, mint, token_account):
    """Newest transaction on this coin that the wallet signed and that raised
    its balance: (signature, time, sol_spent, usd_spent, amount), or None for airdrop spam."""
    sigs = rpc("getSignaturesForAddress", [token_account, {"limit": 8}]) or []
    for s in sigs:
        if s.get("err"):
            continue
        try:
            tx = rpc("getTransaction", [s["signature"], {
                "encoding": "jsonParsed", "maxSupportedTransactionVersion": TX_VERSION}])
        except RuntimeError as e:
            print("  skip tx", s["signature"][:12], str(e)[:120])
            continue
        for m, amt, sol, usd in buys_in(tx or {"transaction": {"message": {"accountKeys": []}}}, wallet):
            if m == mint:
                return s["signature"], tx.get("blockTime") or s.get("blockTime") or 0, sol, usd, amt
    return None


# ---------------------------------------------------------------- coin info
def jupiter_info(m, info):
    """Jupiter indexes brand-new pump.fun coins quickly."""
    try:
        for t in http("https://lite-api.jup.ag/tokens/v2/search?query=" + m, tries=2) or []:
            if t.get("id") != m:
                continue
            try:
                created = dt.datetime.fromisoformat(
                    (t.get("createdAt") or "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                created = 0
            info[m] = {"symbol": t.get("symbol") or "", "name": t.get("name") or "",
                       "mc": t.get("mcap") or t.get("fdv"), "liq": t.get("liquidity") or 0,
                       "created": created, "dex": t.get("launchpad") or ""}
    except Exception as e:
        print("jupiter failed:", m, e)


def token_info(mints):
    info = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            pairs = http("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk), tries=3)
        except Exception as e:
            print("dexscreener failed:", e)
            pairs = []
        for p in pairs or []:
            b = p.get("baseToken") or {}
            m = b.get("address")
            liq = (p.get("liquidity") or {}).get("usd") or 0
            if m in chunk and (m not in info or liq > info[m]["liq"]):
                info[m] = {"symbol": b.get("symbol") or "", "name": b.get("name") or "",
                           "mc": p.get("marketCap") or p.get("fdv"), "liq": liq,
                           "created": (p.get("pairCreatedAt") or 0) / 1000,
                           "dex": p.get("dexId") or ""}
    jup = 0
    for m in mints:
        if m in info:
            continue
        jup += 1
        if jup <= 25:  # free Jupiter API is rate limited; the rest uses on-chain data
            time.sleep(1.1)
            jupiter_info(m, info)
        if m in info:
            continue
        try:  # last resort: Token-2022 metadata stored on the mint itself
            v = (rpc("getAccountInfo", [m, {"encoding": "jsonParsed"}]) or {}).get("value") or {}
            for ext in (((v.get("data") or {}).get("parsed") or {}).get("info") or {}).get("extensions") or []:
                if ext.get("extension") == "tokenMetadata":
                    st = ext.get("state") or {}
                    info[m] = {"symbol": st.get("symbol") or "", "name": st.get("name") or "",
                               "mc": None, "liq": 0, "created": 0, "dex": ""}
        except Exception as e:
            print("metadata failed:", m, e)
    return info


def ticker(symbol):
    return re.sub(r"[^A-Za-z0-9]", "", symbol or "").upper()


def meaning(symbol, name, words):
    """Explanation when a 3-letter ticker means something, else None."""
    t = ticker(symbol)
    if not re.fullmatch(r"[A-Z]{3}", t):
        return None
    # words of the name, also splitting CamelCase ("UniversalSerialBus")
    ws = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name or "")
    initials = "".join(w[0] for w in ws).upper()
    initials_big = "".join(w[0] for w in ws if w.lower() not in SMALL_WORDS).upper()
    if len(ws) >= 2 and t in (initials, initials_big):
        return f"{t} = {name} (spelled out in the name)"
    if t in words:
        return f"{t} = {words[t]}"
    return None


def sol_usd():
    try:
        r = http("https://lite-api.jup.ag/price/v3?ids=" + WSOL, tries=2)
        return float(r[WSOL]["usdPrice"])
    except Exception as e:
        print("jupiter SOL price failed:", e)
    try:
        pairs = http("https://api.dexscreener.com/tokens/v1/solana/" + WSOL, tries=2)
        best = max((p for p in pairs if (p.get("baseToken") or {}).get("address") == WSOL),
                   key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
        return float(best["priceUsd"])
    except Exception as e:
        print("dexscreener SOL price failed:", e)
    return None


def paid_usd(sol, usd, sol_price):
    """Dollars paid: SOL (minus rough fees/tips/rent) plus USDC/USDT."""
    if sol > 0.01 and sol_price:
        usd += max(sol - 0.0025, sol * 0.97) * sol_price
    return usd


def entry_mc(mint, amount, usd):
    """Market cap at the moment of the buy, from what the wallet paid."""
    if usd < 1 or amount <= 0:
        return None
    try:
        supply = float(rpc("getTokenSupply", [mint])["value"]["uiAmountString"])
    except Exception as e:
        print("supply failed:", mint, e)
        return None
    return usd / amount * supply


# ---------------------------------------------------------------- main
def main():
    state = load(STATE_FILE, {})
    wallets = load(WALLETS_FILE, {})
    words = load(WORDS_FILE, {})
    cfg = {**DEFAULT_SETTINGS, **load(SETTINGS_FILE, {})}
    if handle_commands(state, wallets, words, cfg):
        save(WALLETS_FILE, wallets)
        save(WORDS_FILE, words)
        save(SETTINGS_FILE, cfg)

    held = state.setdefault("holdings", {})     # wallet -> {mint: amount}
    alerted = state.setdefault("alerted", {})   # mint -> {"t": time, "by": [names]}
    cand = {}                                    # mint -> [(name, wallet, token_account)]
    errors = []
    for name, wallet in wallets.items():
        try:
            now = holdings(wallet)
        except Exception as e:
            print(f"{name}: FAILED {e}")
            errors.append(name)
            continue
        before = held.get(wallet)
        if before is not None:  # first snapshot of a wallet only sets the baseline
            for mint, (amt, acc) in now.items():
                if amt > before.get(mint, 0) * 1.0001:
                    cand.setdefault(mint, []).append((name, wallet, acc))
        held[wallet] = {m: a for m, (a, _) in now.items()}
        print(f"{name}: {len(now)} coins held, "
              f"{'baseline' if before is None else sum(1 for c in cand.values() for x in c if x[0] == name)} new/grown")
    for w in list(held):  # forget removed wallets
        if w not in wallets.values():
            held.pop(w)

    info = token_info(list(cand)) if cand else {}
    only3 = cfg["only_3_letters"] and not ANY
    buys = []   # (mint, name, sig, time, sol, usd, amount)
    checks = 0
    for mint, who in cand.items():
        i = info.get(mint) or {}
        if only3 and not re.fullmatch(r"[A-Z]{3}", ticker(i.get("symbol"))):
            continue  # most candidates stop here, before any extra RPC call
        for name, wallet, acc in who:
            checks += 1
            if checks > 60:  # keep one run short; leftovers are rare spam floods
                break
            try:
                buy = find_buy(wallet, mint, acc)
            except Exception as e:
                print(f"  {name} {mint[:6]}: check failed {e}")
                buy = None
            if not buy:
                print(f"  {name} {i.get('symbol')}: not signed by wallet (airdrop?)")
            elif time.time() - buy[1] > 6 * 3600:
                print(f"  {name} {i.get('symbol')}: last own buy is old, balance grew otherwise")
            else:
                buys.append((mint, name) + buy)
    print(f"{len(cand)} new/grown coins, {len(buys)} buys to alert")

    price = sol_usd() if buys else None
    for mint, name, sig, ts, sol, usd, amt in sorted(buys, key=lambda b: b[3]):
        i = info.get(mint) or {}
        prev = alerted.get(mint)
        if prev and name in prev["by"]:
            continue
        spent = paid_usd(sol, usd, price)
        mc = entry_mc(mint, amt, spent)
        under = mc is not None and mc <= cfg["max_mc"]
        loud = under or ANY
        sym = html.escape(ticker(i.get("symbol")) or "?")
        why = meaning(i.get("symbol"), i.get("name"), words)
        mc_txt = f"MC at buy <b>{money(mc)}</b>" if mc else "MC at buy ?"
        now_txt = f" · now {money(i.get('mc'))}" if i.get("mc") else ""
        age = f" · coin {ago(i['created'])[:-4]} old" if i.get("created") else ""
        head = (f"🚨 <b>${sym}</b> UNDER {money(cfg['max_mc'])}" if under
                else f"🧪 <b>${sym}</b> (test)" if ANY else f"🔹 <b>${sym}</b>")
        if prev:
            head = f"👥 <b>${sym}</b> also bought by <b>{html.escape(name)}</b>" + (" 🚨" if under else "")
        lines = [
            head + (f" — {html.escape(i.get('name', ''))}" if not prev else ""),
            f"👤 <b>{html.escape(name)}</b> bought"
            + (f" {sol:.2f} SOL" if sol > 0.01 else f" {money(usd)}" if usd >= 1 else "")
            + (f" (~{money(spent)})" if sol > 0.01 and spent else "")
            + f" · {ago(ts)}",
            f"💰 {mc_txt}{now_txt}" + (f" · {html.escape(i['dex'])}" if i.get("dex") else "") + age,
        ]
        if why and not prev:
            lines.append(f"💡 {html.escape(why)}")
        lines += [
            f"<code>{mint}</code>",
            f'<a href="https://pump.fun/coin/{mint}">pump.fun</a> · '
            f'<a href="https://dexscreener.com/solana/{mint}">DexScreener</a> · '
            f'<a href="https://solscan.io/tx/{sig}">tx</a>',
        ]
        send("\n".join(lines), silent=not loud)
        alerted[mint] = {"t": time.time(), "by": (prev["by"] if prev else []) + [name]}

    # forget coins alerted more than 7 days ago
    week = time.time() - 7 * 86400
    state["alerted"] = {m: v for m, v in alerted.items() if v["t"] > week}

    # one failing wallet is retried next run; warn only when it keeps failing
    fails = state.setdefault("fails", {})
    for name in wallets:
        fails[name] = fails.get(name, 0) + 1 if name in errors else 0
        if fails[name] == 8:  # ~2 hours of failures
            send(f"⚠️ Could not read wallet <b>{html.escape(name)}</b> for 2 hours "
                 f"(Solana RPC busy?). Still trying.")
    for name in list(fails):
        if name not in wallets:
            fails.pop(name)

    # GitHub turns schedules off after 60 days without commits: touch a file monthly
    today = dt.date.today().isoformat()
    if load(KEEPALIVE_FILE, None) is None or (
            dt.date.today() - dt.date.fromisoformat(load(KEEPALIVE_FILE, "2000-01-01"))).days >= 30:
        save(KEEPALIVE_FILE, today)

    state["last_run"] = time.time()
    save(STATE_FILE, state)
    if errors and len(errors) == len(wallets):
        sys.exit("all wallets failed")


if __name__ == "__main__":
    main()
