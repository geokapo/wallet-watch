#!/usr/bin/env python3
"""Wallet Watch Bot: Telegram alerts for the NFTs and tokens of public wallets on OpenSea.

Read only. It holds no private keys and cannot make any transaction.
"""
import html
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
import unicodedata
import zlib
from collections import defaultdict, deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.opensea.io/api/v2"
ADDR = re.compile(r"^0x[0-9a-f]{40}$")
ZERO = "0x" + "0" * 40
DEAD = {ZERO, "0x000000000000000000000000000000000000dead"}
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"     # ERC-721
SINGLE = "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"       # ERC-1155
BATCH = "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"
DROP = "0xe90cf9cc0a552cf52ea6ff74ece0f1c8ae8cc9ad630d3181f55ac43ca076b7d6"         # SeaDropMint: price, fee and who gets the fee
ENTRY = {"0x5ff137d4b0fdcd49dca30c7cf57e578a026d2789", "0x0000000071727de22e5e9d8baf0edac6f37da032",   # ERC-4337: one transaction, many people
         "0x4337084d9e255ff0702461cf8895ce9e3b5ff108"}
log = logging.getLogger("watch")
USEROP = "0x49628fd1471006c1482da88028e9ce4dbb080b815c9b0344d39e5a8e6ec1419f"       # a smart wallet's own part of a shared transaction, with its gas
SOLD = "0x9d9af8e38d66c62e2c12f0225249fd9d721c54b83f48d9352c97c6cacdcb6f31"         # Seaport OrderFulfilled: who got which part of the price
DEPOT = "0x4cd00e387622c35bddb9b4c962c136462338bc31"      # Relay takes the money here when OpenSea pays from another chain
LANG = ["en"]


def T(el, en):
    """The same message in the chosen language."""
    return en if LANG[0] == "en" else el


# (command, Greek, English). Buttons simply send their own text.
MAIN = [[("/did", "🕵️ Τι έκανε;", "🕵️ What did they do?")],
        [("/worth", "🔎 Αξίζει;", "🔎 Worth it?"), ("/offers", "🤝 Τα offers μου", "🤝 My offers")],
        [("/advice", "🔥 Τι αγοράζουν τώρα", "🔥 What they buy now"), ("/me", "🙋 Τα δικά μου", "🙋 My NFTs")],
        [("/today", "📅 Σήμερα", "📅 Today"), ("/moves", "👀 Κινήσεις στα δικά μου", "👀 Moves on mine")],
        [("/list", "👥 Ποιους βλέπω", "👥 Who I follow"), ("/notes", "📝 Πήγε καλά;", "📝 Track record")],
        [("/explain", "❓ Τι σημαίνουν", "❓ What it means"), ("/settings", "⚙️ Ρυθμίσεις", "⚙️ Settings")]]
SETTINGS = [[("/add", "➕ Πρόσθεσε trader", "➕ Add trader"), ("/remove", "➖ Βγάλε trader", "➖ Remove trader")],
            [("/mine", "🙋 Δικό μου wallet", "🙋 My own wallet")],
            [("/same", "🔗 Είναι ο ίδιος", "🔗 Same person"), ("/split", "✂️ Χώρισέ τους", "✂️ Split them")],
            [("/find", "🔎 Βρες νέους traders", "🔎 Find traders"), ("/budget", "👛 Όριο χρημάτων", "👛 My budget")],
            [("/sound all", "🔔 Ήχος σε όλα", "🔔 Sound on all"), ("/sound signals", "🔕 Ήχος στα δυνατά", "🔕 Sound on strong")],
            [("/pause 3", "⏸ Παύση 3 ώρες", "⏸ Pause 3 hours"), ("/resume", "▶️ Συνέχισε", "▶️ Resume")],
            [("/status", "🩺 Δουλεύει;", "🩺 Is it working?"), ("/lang", "🌐 English", "🌐 Ελληνικά")],
            [("/menu", "⬅️ Πίσω", "⬅️ Back")]]
BUTTONS = {t: b[0] for page in (MAIN, SETTINGS) for row in page for b in row for t in b[1:]}


def load_env(path=os.path.join(HERE, ".env")):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    os.environ.setdefault(key.strip(), value.strip())


load_env()
CHAINS = os.getenv("CHAINS", "ethereum,robinhood,ink,base,ape_chain,megaeth").replace(" ", "").split(",")
POLL = max(60, int(os.getenv("POLL_SECONDS", "300")))
MAX_PER_HOUR = int(os.getenv("MAX_REQUESTS_PER_HOUR", "1200"))
GAP = float(os.getenv("SECONDS_BETWEEN_CALLS", "5"))
SHARED = os.getenv("SHARED_KEY", "0") == "1"    # 1 if another bot uses the same key: backs off earlier
WINDOW = 72 * 3600      # window for the "loading up" signal
OVERLAP = 1800          # look 30 min back again, for events that arrive late
SWEEP = 3
YOUNG = 7               # days a collection counts as a new project
STALE = 24 * 3600       # older moves (e.g. the Pi was off) are stored without an alert
SETTLE = 600            # transfers wait 10 min, they may be part of a sale
MIN_SWAP = float(os.getenv("MIN_SWAP_USD", "20"))
# Traders to follow on the first run, comma separated (OpenSea names or 0x addresses). Later: the "Add trader" button.
SEED = [(n.strip(), None) for n in os.getenv("TRADERS", "").split(",") if n.strip()]
OWNER = os.getenv("OWNER_NAME", "") or "friend"
ME = os.getenv("MY_PROFILE", "")    # your own OpenSea profile, so it knows what you hold
DIGEST_HOUR = 19
MY_CHAINS = CHAINS + [c for c in ("monad",) if c not in CHAINS]   # your own NFTs are also read here
MOVE = .30              # how much the price of something you hold must move

STABLE = {"USDC", "USDG", "USDT", "USDC.E", "USDT0", "DAI"}
COINS = {"ETH": "ethereum", "WETH": "ethereum", "APE": "apecoin", "WAPE": "apecoin",
         "MON": "monad", "WMON": "monad", "HYPE": "hyperliquid", "WHYPE": "hyperliquid",
         "BNB": "binancecoin", "WBNB": "binancecoin", "POL": "polygon-ecosystem-token",
         "WPOL": "polygon-ecosystem-token"}


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


class OpenSea:
    def __init__(self, key):
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "accept": "application/json"})
        self.lock = threading.Lock()
        self.calls = deque()
        self.last = 0                       # last polling call: other calls must not push the traders back
        self.calm, self.hold = False, 0     # calm: polling in progress, hold: back off until

    def background(self):
        return self.calm and threading.current_thread() is threading.main_thread()

    def make_way(self, r):
        """If the shared limit is running low, polling steps back for a while."""
        now, wait = time.time(), 0
        if r.status_code == 429:
            wait = 600
        else:
            try:
                if int(r.headers["X-RateLimit-Remaining"]) < int(r.headers["X-RateLimit-Limit"]) * (.5 if SHARED else .1):
                    wait = 60
            except (KeyError, ValueError):
                pass
        if wait:
            self.hold = max(self.hold, now + wait)

    def _throttle(self):
        while True:
            with self.lock:
                now = time.time()
                while self.calls and self.calls[0] < now - 3600:
                    self.calls.popleft()
                # Polling leaves 50 calls free, so your commands answer right away.
                room = MAX_PER_HOUR - (50 if threading.current_thread() is threading.main_thread() and MAX_PER_HOUR > 100 else 0)
                if self.background() and now < self.hold:
                    wait = self.hold - now
                elif len(self.calls) >= room:
                    wait = self.calls[len(self.calls) - room] + 3600 - now
                elif self.calls and now - self.calls[-1] < .5:
                    wait = self.calls[-1] + .5 - now
                elif self.background() and now - self.last < GAP:
                    wait = self.last + GAP - now
                else:
                    if self.background():
                        self.last = now
                    self.calls.append(now)
                    return
            time.sleep(max(0.05, min(wait, 30)))

    def get(self, path, params=None):
        last = None
        for attempt in range(4):
            self._throttle()
            try:
                r = self.s.get(API + path, params=params, timeout=25)
            except requests.RequestException as e:
                last = ApiError(0, T("δίκτυο: ", "network: ") + type(e).__name__)
                time.sleep(2 ** attempt)
                continue
            self.make_way(r)
            if r.status_code == 200:
                return r.json()
            last = ApiError(r.status_code, f"OpenSea {r.status_code}")
            if r.status_code != 429 and r.status_code < 500:
                break
            if self.background() and r.status_code == 429:
                continue            # waits for hold, does not hit again
            try:
                pause = float(r.headers.get("Retry-After", ""))
            except ValueError:
                pause = 3 * 2 ** attempt
            time.sleep(min(pause, 60))
        raise last

    def resolve(self, name):
        d = self.get("/accounts/resolve/" + requests.utils.quote(name, safe=""))
        return (d.get("address") or "").lower(), d.get("username") or d.get("ens_name")

    def find(self, name):
        """Like resolve, but if the profile's main wallet is not 0x (e.g. Solana), it takes the profile's 0x one."""
        addr, user = self.resolve(name)
        if ADDR.match(addr):
            return addr, user
        if ADDR.match(name.lower()):
            return name.lower(), user
        try:
            more = self.linked(name)
        except ApiError as e:
            if e.status not in (400, 404):
                raise
            more = []
        return (more[0] if more else addr), user or (name if more else None)

    def events(self, path, params, pages):
        out, cursor = [], None
        for _ in range(pages):
            q = list(params) + ([("next", cursor)] if cursor else [])
            d = self.get(path, q)
            out += d.get("asset_events") or []
            cursor = d.get("next")
            if not cursor:
                return out, False
        return out, True

    def swaps(self, wallet):
        return self.get(f"/account/{wallet}/token-activity", [("type", "swap"), ("limit", 50)]).get("activities") or []

    def x_handle(self, name):
        """The X handle on their own profile, or None."""
        d = self.get("/accounts/" + requests.utils.quote(name, safe=""))
        for a in d.get("social_media_accounts") or []:
            h = (a.get("username") or "").lstrip("@")
            if (a.get("platform") or "").lower() in ("twitter", "x") and re.fullmatch(r"\w{1,15}", h):
                return h
        return None

    def symbol(self, chain, address):
        return self.get(f"/chain/{chain}/token/{address}").get("symbol")

    def collection(self, slug):
        return self.get(f"/collections/{slug}")

    def best_offer(self, slug, prices):
        """The best offer for any item: (in $, currency)"""
        best = (None, "")
        for o in self.get(f"/offers/collection/{slug}", [("limit", 200)]).get("offers") or []:
            crit = o.get("criteria") or {}
            if (o.get("status") or "ACTIVE") != "ACTIVE" or crit.get("traits") or crit.get("numeric_traits") or crit.get("encoded_token_ids") not in (None, "", "*") or (o.get("asset") or {}).get("identifier"):
                continue
            amount, sym = offer_price(o)
            usd = prices.usd(amount, sym)
            if usd and usd > (best[0] or 0):
                best = (usd, sym)
        return best

    def stats(self, slug):
        """floor, currency, 24h sales (None if not given)"""
        d = self.get(f"/collections/{slug}/stats")
        t = d.get("total") or {}
        day = [i.get("sales") for i in d.get("intervals") or [] if i.get("interval") == "one_day"]
        return float(t.get("floor_price") or 0), t.get("floor_price_symbol") or "", day[0] if day else None

    def linked(self, name):
        """All public wallets of the same profile (0x only)."""
        d = self.get("/accounts/" + requests.utils.quote(name, safe=""), [("include", "wallets")])
        got = [(w.get("address") if isinstance(w, dict) else w) or "" for w in d.get("wallets") or []]
        return [w.lower() for w in got if ADDR.match(w.lower())]

    def holdings(self, chain, wallet):
        """{collection: how many}"""
        out, params = defaultdict(int), [("limit", 200)]
        for _ in range(5):
            d = self.get(f"/chain/{chain}/account/{wallet}/nfts", params)
            for n in d.get("nfts") or []:
                out[n.get("collection")] += 1
            if not d.get("next"):
                break
            params = [("limit", 200), ("next", d["next"])]
        return out


class Prices:
    """USD prices from CoinGecko, no key. Unknown token = None, never a guess."""

    def __init__(self):
        self.data, self.at, self.days = {}, 0, {}

    def usd(self, amount, symbol):
        sym = (symbol or "").upper()
        if amount is None:
            return None
        if sym in STABLE:
            return amount
        if sym not in COINS:
            return None
        if time.time() - self.at > 600:
            self.at = time.time()
            try:
                r = requests.get("https://api.coingecko.com/api/v3/simple/price", timeout=15,
                                 params={"ids": ",".join(sorted(set(COINS.values()))), "vs_currencies": "usd"})
                r.raise_for_status()
                self.data = {k: v["usd"] for k, v in r.json().items() if "usd" in v}
            except (requests.RequestException, ValueError) as e:
                self.at = time.time() - 540      # again in a minute
                log.warning("CoinGecko: %s", type(e).__name__)
        p = self.data.get(COINS[sym])
        return amount * p if p else None


    def usd_then(self, amount, symbol, ts):
        """The same with the price of that day, None if CoinGecko does not give it."""
        sym = (symbol or "").upper()
        if amount is None or sym not in STABLE and sym not in COINS:
            return None
        if sym in STABLE or not amount:
            return amount
        key = COINS[sym], time.strftime("%d-%m-%Y", time.gmtime(ts))
        if key not in self.days:
            try:
                r = requests.get(f"https://api.coingecko.com/api/v3/coins/{key[0]}/history", timeout=15, params={"date": key[1], "localization": "false"})
                r.raise_for_status()
                self.days[key] = float(r.json()["market_data"]["current_price"]["usd"])
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                log.info("CoinGecko %s: %s", key[1], type(e).__name__)
                return None
        return amount * self.days[key]


class Chain:
    """Public blockchain data, no key: who is a contract, what a mint cost, how a linked token is doing."""
    RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "base": "https://mainnet.base.org", "ink": "https://rpc-gel.inkonchain.com",
           "robinhood": "https://rpc.mainnet.chain.robinhood.com", "ape_chain": "https://rpc.apechain.com",
           "megaeth": "https://mainnet.megaeth.com/rpc", "monad": "https://rpc.monad.xyz"}
    COIN = {"ape_chain": "APE", "monad": "MON"}      # the rest pay in ETH

    def __init__(self):
        self.s = requests.Session()
        self.kinds, self.gave, self.loops = {}, {}, {}

    def rpc(self, chain, method, params):
        """The answer, or ApiError. A contract that refuses a question gives None."""
        url = os.getenv("RPC_" + chain.upper()) or self.RPC.get(chain)
        if not url:
            raise ApiError(0, "no RPC for " + chain)
        for attempt in range(2):
            try:
                r = self.s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=12)
                if r.status_code == 200:
                    d = r.json()
                    if "result" in d:
                        return d["result"]
                    if method == "eth_call" and "revert" in str(d.get("error")).lower():
                        return None
            except (requests.RequestException, ValueError):
                pass
            time.sleep(1 + attempt)
        raise ApiError(0, "RPC " + chain)

    def ask(self, chain, address, selector):
        got = self.rpc(chain, "eth_call", [{"to": address, "data": selector}, "latest"])
        return got if isinstance(got, str) and len(got) >= 66 else None

    def text(self, chain, address, selector):
        got = self.ask(chain, address, selector)
        try:
            raw = bytes.fromhex(got[2:])
            return raw[64:64 + int.from_bytes(raw[32:64], "big")].decode().strip()[:40]
        except (TypeError, ValueError):
            return ""

    def is_contract(self, chain, address):
        """True for a pool, a vault or a swap desk. Smart wallets have code too, but there is a person behind them."""
        key = (chain, address)
        if key not in self.kinds:
            code = self.rpc(chain, "eth_getCode", [address, "latest"]) or "0x"
            self.kinds[key] = not (code in ("0x", "0x0") or code.startswith("0xef0100")             # plain wallet, or EIP-7702
                                   or self.ask(chain, address, "0xe75235b8")                         # Safe: getThreshold()
                                   or self.ask(chain, address, "0xb0d691fe"))                        # ERC-4337: entryPoint()
        return self.kinds[key]

    def twin(self, chain, address):
        """The token of an NFT that is half token (DN404: baseERC20()), or ''."""
        try:
            got = self.ask(chain, address, "0x97e5311c") if address else None
        except ApiError:
            got = None
        return "0x" + got[26:66].lower() if got and int(got[2:66], 16) else ""

    def paid(self, chain, tx):
        """Coins sent with a transaction, None if not found."""
        t = self.rpc(chain, "eth_getTransactionByHash", [tx])
        return int(t.get("value") or "0x0", 16) / 1e18 if isinstance(t, dict) else None

    def bill(self, chain, tx, mine):
        """What a transaction of yours cost: gas in coins, how many NFTs moved, the part of each price that went to fees.
        None if the network does not have it yet."""
        r = self.rpc(chain, "eth_getTransactionReceipt", [tx])
        if not isinstance(r, dict):
            return None
        num, who = lambda x: int(x or "0x0", 16), lambda x: "0x" + x[-40:].lower()
        gas, own, items, cuts, listed, spent = 0, (r.get("from") or "").lower() in mine, set(), {}, set(), 0
        if own:
            gas = num(r.get("gasUsed")) * num(r.get("effectiveGasPrice")) + num(r.get("l1Fee"))
        for x in r.get("logs") or []:
            top, data = [str(k).lower() for k in x.get("topics") or []], (x.get("data") or "0x")[2:]
            words = [int(data[i:i + 64], 16) for i in range(0, len(data) - 63, 64)]
            if not top:
                continue
            if top[0] == USEROP and len(top) == 4 and who(top[2]) in mine and len(words) > 2:
                if (r.get("from") or "").lower() not in mine:
                    own, gas = True, gas + (0 if int(top[3], 16) else words[2])      # a paymaster means someone else paid
            at = {TRANSFER: 1, SINGLE: 2, BATCH: 2}.get(top[0])
            if at and len(top) == 4 and (who(top[at]) in mine) != (who(top[at + 1]) in mine):
                items.add((x.get("address") or "").lower() + "/" + str(int(top[3], 16) if at == 1 else words[0] if top[0] == SINGLE and words else data))
            if top[0] == SOLD and len(top) > 1 and len(words) > 4:
                try:
                    a, b = words[2] // 32, words[3] // 32
                    give = [words[a + 1 + 4 * i:a + 5 + 4 * i] for i in range(words[a])]
                    take = [words[b + 1 + 5 * i:b + 6 + 5 * i] for i in range(words[b])]
                    nft = [f"0x{i[1]:040x}/{i[2]}" for i in give + take if i[0] > 1]
                    if any(i[0] > 1 for i in give):         # a listing: what did not reach the seller is fees
                        total = sum(i[3] for i in take if i[0] < 2)
                        fees = total - sum(i[3] for i in take if i[0] < 2 and f"0x{i[4]:040x}" == who(top[1]))
                        if total:
                            listed.update(nft)
                            spent += total if all(i[0] == 0 for i in take) and f"0x{words[1]:040x}" in mine else 0
                    else:                                   # an offer that was accepted: the fees come out of it
                        total, fees = sum(i[3] for i in give if i[0] < 2), sum(i[3] for i in take if i[0] < 2)
                    if total and fees < total:
                        for i in nft:
                            cuts[i] = max(cuts.get(i, 0), fees / total)
                except IndexError:
                    pass
        return {"gas": gas / 1e18, "own": own, "items": max(1, len(items)), "cuts": cuts, "listed": listed, "spent": spent / 1e18}

    def block_at(self, chain, ts):
        """(block near that moment, seconds per block)"""
        get = lambda n: (lambda b: (int(b["number"], 16), int(b["timestamp"], 16)))(self.rpc(chain, "eth_getBlockByNumber", [n, False]))
        top, now = get("latest")
        old, then = get(hex(max(1, top - 5000)))
        pace = max(.001, (now - then) / max(1, top - old))
        n = min(top, max(1, int(top - (now - ts) / pace)))
        n1, t1 = get(hex(n))
        return min(top, max(1, int(n1 + (ts - t1) / pace))), pace

    def sent_to_bridge(self, chain, ts, mine):
        """[(amount, currency)] your wallets gave to the bridge on this chain in the 3 minutes before a buy"""
        n, pace = self.block_at(chain, ts)
        span = {"fromBlock": hex(max(1, int(n - 180 / pace))), "toBlock": hex(int(n + 15 / pace))}
        pad, out = lambda a: "0x" + a[2:].rjust(64, "0"), []
        for x in self.rpc(chain, "eth_getLogs", [{**span, "topics": [TRANSFER, [pad(w) for w in mine], pad(DEPOT)]}]) or []:
            if len(x.get("topics") or []) == 3:
                places = self.ask(chain, x["address"], "0x313ce567")        # decimals()
                out.append((int(x["data"], 16) / 10 ** int(places or "0x12", 16), self.text(chain, x["address"], "0x95d89b41") or ""))
        for x in self.rpc(chain, "eth_getLogs", [{**span, "address": DEPOT}]) or []:
            data = (x.get("data") or "0x")[2:]
            if len(data) == 192 and "0x" + data[24:64].lower() in mine:     # coins: (from, amount, id)
                out.append((int(data[64:128], 16) / 1e18, self.COIN.get(chain, "ETH")))
        return out

    def landing(self, chain, tx, wallet, to, token):
        """Where an NFT went: {contract: not a person's wallet, name, burned: destroyed in the same transaction, paid, symbol}."""
        out = {"contract": self.is_contract(chain, to), "name": "", "burned": False, "paid": None, "symbol": ""}
        if not out["contract"]:
            return out
        out["name"] = self.text(chain, to, "0x06fdde03")             # name()
        t = self.rpc(chain, "eth_getTransactionReceipt", [tx]) if tx else None
        if not isinstance(t, dict):
            return out
        contract, item = token.split("/")
        who, coins = lambda x: "0x" + x[-40:].lower(), []
        for x in t.get("logs") or []:
            top, src = [str(k).lower() for k in x.get("topics") or []], (x.get("address") or "").lower()
            if not top or top[0] != TRANSFER:
                continue
            if len(top) == 4 and src == contract and who(top[1]) == to and who(top[2]) in DEAD and str(int(top[3], 16)) == item:
                out["burned"] = True
            if len(top) == 3 and who(top[1]) == to and who(top[2]) == wallet:
                coins.append((src, int(x.get("data") or "0x0", 16)))
        nfts = {(x.get("address"), str(x["topics"][3])) for x in t.get("logs") or [] if len(x.get("topics") or []) == 4
                and x["topics"][0].lower() == TRANSFER and who(x["topics"][1]) == wallet}
        if len(nfts) > 1:           # many at once: cannot tell what each one brought
            return out
        try:
            if len(coins) == 1:
                places = self.ask(chain, coins[0][0], "0x313ce567")  # decimals()
                out["paid"], out["symbol"] = coins[0][1] / 10 ** int(places or "0x12", 16), self.text(chain, coins[0][0], "0x95d89b41")
            elif not coins and (t.get("from") or "").lower() == wallet:
                # Coins leave no log: compare the balance before and after, if this was the wallet's only transaction in the block.
                n = int(t["blockNumber"], 16)
                ask = lambda what, b: int(self.rpc(chain, what, [wallet, hex(b)]), 16)
                if ask("eth_getTransactionCount", n) - ask("eth_getTransactionCount", n - 1) == 1:
                    gas = int(t.get("gasUsed") or "0x0", 16) * int(t.get("effectiveGasPrice") or "0x0", 16) + int(t.get("l1Fee") or "0x0", 16)
                    sent = self.paid(chain, tx)
                    got = ask("eth_getBalance", n) - ask("eth_getBalance", n - 1) + gas
                    if sent == 0 and got > 0:
                        out["paid"], out["symbol"] = got / 1e18, self.COIN.get(chain, "ETH")
        except (ApiError, KeyError, TypeError, ValueError) as e:
            log.warning("what %s paid: %s", to, e)
        return out

    def giver(self, chain, tx, contract, people):
        """Who is behind a mint: (how, by the creator?, how many wallets got one in the same transaction).
        how is 'own' if the trader sent it, 'gift' if someone else gave it to them, '' if it cannot be told."""
        key = (chain, tx, contract)
        if key not in self.gave:
            t = self.rpc(chain, "eth_getTransactionReceipt", [tx])
            if not isinstance(t, dict):
                return "", False, 0
            got = set()
            for x in t.get("logs") or []:
                top = [str(k).lower() for k in x.get("topics") or []]
                at = {TRANSFER: 1, SINGLE: 2, BATCH: 2}.get(top[0] if top else "")
                if at and len(top) == 4 and (x.get("address") or "").lower() == contract and not int(top[at], 16):
                    got.add("0x" + top[at + 1][-40:])
            sender = (t.get("from") or "").lower()
            owner = self.ask(chain, contract, "0x8da5cb5b")          # owner()
            if len(self.gave) > 2000:
                self.gave.clear()
            self.gave[key] = sender, bool(owner) and "0x" + owner[26:66].lower() == sender, len(got), (t.get("to") or "").lower() in ENTRY
        sender, dev, many_, bundled = self.gave[key]
        if sender in people:
            return "own", False, many_
        # Another sender alone proves nothing: mints from another chain and smart wallets look like that too.
        return "gift" if dev or (many_ >= 3 and not bundled) else "", dev, many_

    def loop(self, chain, tx, contract):
        """What the sender paid for the mints of an OpenSea drop, and how much of it went back to the sender. None if it cannot be told."""
        key = (chain, tx, contract)
        if key not in self.loops:
            t = self.rpc(chain, "eth_getTransactionReceipt", [tx])
            if not isinstance(t, dict):
                return None
            sender, cost, back, payout = (t.get("from") or "").lower(), 0, 0, {}
            for x in t.get("logs") or []:
                top, data = [str(k).lower() for k in x.get("topics") or []], (x.get("data") or "")[2:]
                if len(top) != 4 or top[0] != DROP or "0x" + top[1][-40:] != contract or len(data) < 256:
                    continue
                n, price, bps = (int(data[64 * i:64 * i + 64], 16) for i in (1, 2, 3))
                shop = (x.get("address") or "").lower()
                if shop not in payout:
                    got = self.ask(chain, shop, "0x5cb3c4d3" + "0" * 24 + contract[2:])      # getCreatorPayoutAddress(nft)
                    payout[shop] = "0x" + got[26:66].lower() if got else ""
                fee = n * price * bps // 10000
                cost += n * price
                back += (fee if "0x" + top[3][-40:] == sender else 0) + (n * price - fee if payout[shop] == sender else 0)
            sent = self.paid(chain, tx)
            if len(self.loops) > 2000:
                self.loops.clear()
            # Only when the money really came with the sender's own transaction.
            self.loops[key] = (cost / 1e18, back / 1e18) if cost and sent and sent * 1e18 >= cost * .999 else None
        return self.loops[key]

    def token(self, chain, address):
        """The busiest market of a token, from DEX Screener. None if it does not trade."""
        try:
            r = self.s.get(f"https://api.dexscreener.com/latest/dex/tokens/{address}", timeout=12)
            pairs = r.json().get("pairs") or [] if r.status_code == 200 else []
        except (requests.RequestException, ValueError):
            return None
        names = {"ape_chain": "apechain"}
        pairs = [x for x in pairs if ((x.get("baseToken") or {}).get("address") or "").lower() == address and x.get("chainId") == names.get(chain, chain)]
        if not pairs:
            return None
        x = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
        move = x.get("priceChange") or {}
        return {"symbol": (x["baseToken"].get("symbol") or "?")[:15], "price": float(x.get("priceUsd") or 0), "liq": float((x.get("liquidity") or {}).get("usd") or 0),
                "h1": move.get("h1"), "h24": move.get("h24"), "url": x.get("url") or ""}


class Telegram:
    def __init__(self, token, chat):
        self.base, self.chat = f"https://api.telegram.org/bot{token}/", str(chat)

    def call(self, method, timeout=20, **data):
        # The URL holds the token, so the error text is never logged.
        for attempt in range(3):
            try:
                r = requests.post(self.base + method, json=data, timeout=timeout)
                body = r.json()
            except (requests.RequestException, ValueError) as e:
                log.warning("Telegram %s: %s", method, type(e).__name__)
                time.sleep(2 ** attempt)
                continue
            if body.get("ok"):
                return body["result"]
            log.warning("Telegram %s: %s", method, body.get("description"))
            if r.status_code == 429:
                time.sleep(min(60, body.get("parameters", {}).get("retry_after", 5)))
            elif r.status_code < 500:
                return False        # rejected, no point in retrying
        return None

    def send(self, text, silent=False, kb=None):
        if len(text) > 4000:        # too long: sent in parts, cut at a line break so no link is left half
            cut = text.rfind("\n", 0, 4000)
            cut = cut if cut > 0 else 4000
            return self.send(text[:cut], silent, kb) and self.send(text[cut:].strip("\n"), silent, kb)
        data = dict(chat_id=self.chat, disable_notification=silent, link_preview_options={"is_disabled": True})
        if kb:
            data["reply_markup"] = kb
        got = self.call("sendMessage", text=text, parse_mode="HTML", **data)
        if got is False:            # formatting broke: plain text is better than nothing
            got = self.call("sendMessage", text=html.unescape(re.sub(r"<[^>]+>", "", text)), **data)
        return bool(got)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS wallets(address TEXT PRIMARY KEY, label TEXT);
        CREATE TABLE IF NOT EXISTS cursors(address TEXT, chain TEXT, ts INTEGER, PRIMARY KEY(address, chain));
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, address TEXT, kind TEXT, chain TEXT, slug TEXT,
            token TEXT, name TEXT, qty INTEGER, amount REAL, symbol TEXT, usd REAL, ts INTEGER, tx TEXT);
        CREATE INDEX IF NOT EXISTS ix ON events(address, slug, ts);
        CREATE TABLE IF NOT EXISTS sweeps(address TEXT, chain TEXT, slug TEXT, ts INTEGER,
            PRIMARY KEY(address, chain, slug));
        CREATE TABLE IF NOT EXISTS agreed(k TEXT PRIMARY KEY, n INTEGER, ts INTEGER);
        CREATE TABLE IF NOT EXISTS swaps(id TEXT PRIMARY KEY, address TEXT);
        CREATE TABLE IF NOT EXISTS mine(slug TEXT PRIMARY KEY, n INTEGER);
        CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, ts INTEGER, chain TEXT, slug TEXT, address TEXT,
            label TEXT, icon TEXT, floor REAL, fee REAL, d1 REAL, d3 REAL, d7 REAL);
        CREATE TABLE IF NOT EXISTS trades(id TEXT PRIMARY KEY, ts INTEGER, chain TEXT, slug TEXT, token TEXT,
            side TEXT, usd REAL, note INTEGER);
        CREATE TABLE IF NOT EXISTS costs(id TEXT PRIMARY KEY, gas REAL, cut REAL);
        CREATE TABLE IF NOT EXISTS past(id TEXT PRIMARY KEY, ts INTEGER, chain TEXT, slug TEXT, token TEXT, amount REAL, symbol TEXT,
            tx TEXT, usd REAL, gas REAL, tries INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS prices(slug TEXT PRIMARY KEY, low REAL, bid REAL, ts INTEGER);
        CREATE TABLE IF NOT EXISTS floors(slug TEXT PRIMARY KEY, usd REAL, ts INTEGER);
        CREATE TABLE IF NOT EXISTS offers(hash TEXT PRIMARY KEY, wallet TEXT, chain TEXT, slug TEXT, item TEXT, usd REAL,
            n INTEGER, ends INTEGER, whole INTEGER, live INTEGER, told INTEGER);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        """)
        have = {c[1] for c in self.db.execute("PRAGMA table_info(wallets)")}
        for col in ("grp", "x", "main"):
            if col not in have:
                self.db.execute(f"ALTER TABLE wallets ADD COLUMN {col} TEXT")
        self.db.commit()

    def q(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).fetchall()

    def setting(self, k, default=None):
        r = self.q("SELECT v FROM settings WHERE k=?", (k,))
        return r[0][0] if r else default

    def set(self, k, v):
        self.q("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

    def save(self, events):
        with self.lock, self.db:
            self.db.executemany("INSERT OR IGNORE INTO events VALUES(:id,:address,:kind,:chain,:slug,:token,"
                                ":name,:qty,:amount,:symbol,:usd,:ts,:tx)", events)


def payment(ev):
    p = ev.get("payment") or {}
    try:
        return int(p["quantity"]) / 10 ** int(p.get("decimals", 18)), p.get("symbol") or ""
    except (KeyError, TypeError, ValueError):
        return None, ""


def offer_price(o):
    """Price for one item."""
    p = o.get("price_per_item") or o.get("price") or {}
    p = p.get("current") or p
    try:
        return int(p["value"]) / 10 ** int(p.get("decimals", 18)), p.get("currency") or ""
    except (KeyError, TypeError, ValueError):
        return None, ""


def is_mint(ev):
    """OpenSea sends a mint as a transfer from the wallet to itself, with transfer_type mint."""
    return "mint" in (ev.get("event_type"), ev.get("transfer_type")) or (ev.get("event_type") == "transfer" and (ev.get("from_address") or "").lower() == ZERO)


def parse(ev, wallet, chain, prices):
    """OpenSea event -> our record, or None if not relevant."""
    nft = ev.get("nft") or ev.get("asset") or {}
    kind = ev.get("event_type")
    if kind == "order":
        kind = ev.get("order_type")
    slug = nft.get("collection")
    if not slug:
        return None
    if kind == "sale":
        buyer, seller = (ev.get("buyer") or "").lower(), (ev.get("seller") or "").lower()
        if buyer == seller or wallet not in (buyer, seller):
            return None
        side = "buy" if buyer == wallet else "sell"
    elif is_mint(ev):
        if (ev.get("to_address") or wallet).lower() != wallet:
            return None
        side = "mint"
    elif kind == "transfer":
        # Only what they send themselves. Incoming is mostly spam airdrops.
        to = (ev.get("to_address") or "").lower()
        if (ev.get("from_address") or "").lower() != wallet or to in ("", wallet, ZERO):
            return None
        side = "send"
    elif kind == "listing":
        if (ev.get("maker") or "").lower() != wallet or not nft.get("identifier"):
            return None
        side = "list"
    else:
        return None
    amount, symbol = payment(ev)
    tx = ev.get("transaction") or ""
    if isinstance(tx, dict):
        tx = tx.get("hash") or tx.get("transaction_hash") or ""
    token = f"{(nft.get('contract') or '').lower()}/{nft.get('identifier')}"
    return {"id": "|".join([wallet, side, chain, tx, token, ev.get("order_hash") or ""]),
            "address": wallet, "kind": side, "chain": chain, "slug": slug, "token": token,
            "name": nft.get("name") or f"#{nft.get('identifier')}", "qty": int(ev.get("quantity") or 1),
            "amount": amount, "symbol": symbol, "usd": prices.usd(amount, symbol),
            "ts": int(ev.get("event_timestamp") or 0), "tx": tx,
            "to": (ev.get("to_address") or "").lower()}


def plain(text):
    """Lower case without accents, to compare what you type."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(c)).replace("ς", "σ")


def period(q):
    """'yesterday', '5 days', 'week' -> (from, to, how to say it). Three days if you do not say."""
    now = int(time.time())
    d = datetime.now()
    midnight = int(datetime(d.year, d.month, d.day).timestamp())
    if re.search(r"\bχθεσ|\bχτεσ|\bεχθεσ|yesterday", q):
        y = d - timedelta(days=1)
        return int(datetime(y.year, y.month, y.day).timestamp()), midnight, T("χθες", "yesterday")
    if re.search(r"\bσημερα|\btoday", q):
        return midnight, now, T("σήμερα", "today")
    m = re.search(r"\b(\d{1,3}) ?(ωρ|hour|h\b|μερ|ημερ|day|d\b|εβδομ|week)", q)
    if m:
        n, unit = max(1, int(m[1])), m[2]
        if unit[0] in "ωh":
            n = min(n, 720)
            return now - n * 3600, now, T("την τελευταία ώρα" if n == 1 else f"τις τελευταίες {n} ώρες", "last hour" if n == 1 else f"last {n} hours")
        n = min(30, n * 7 if unit in ("εβδομ", "week") else n)
        return now - n * 86400, now, T("το τελευταίο 24ωρο" if n == 1 else f"τις τελευταίες {n} μέρες", "last 24 hours" if n == 1 else f"last {n} days")
    if re.search(r"εβδομαδα|\bweek", q):
        return now - 7 * 86400, now, T("τις τελευταίες 7 μέρες", "last 7 days")
    if re.search(r"\bμηνα|\bmonth", q):
        return now - 30 * 86400, now, T("τις τελευταίες 30 μέρες", "last 30 days")
    return now - 3 * 86400, now, T("τις τελευταίες 3 μέρες", "last 3 days")


def ago(ts):
    m = max(0, int((time.time() - ts) / 60))
    if m == 0:
        return T("μόλις τώρα", "just now")
    if m >= 2880:
        return T(f"πριν {m // 1440} μέρες", f"{m // 1440} days ago")
    return T("πριν 1 λεπτό" if m == 1 else f"πριν {m} λεπτά", f"{m} min ago") if m < 90 else T(f"πριν {m / 60:.0f} ώρες", f"{m / 60:.0f} hours ago")


def many(n, one, more):
    """1 buy, 2 buys"""
    return f"{n:,.0f} {one if round(n) == 1 else more}"


def amount(x):
    """13400 -> 13,400 and 0.0841234 -> 0.08412"""
    x = float(x or 0)
    return f"{x:,.0f}" if abs(x) >= 1000 else f"{x:.4g}"


def money(usd):
    return "?" if usd is None else (f"${usd:,.0f}" if abs(usd) >= 100 else f"${usd:,.2f}")


def esc(x):
    return html.escape(str(x))


def x_of(c):
    return (c.get("twitter_username") or "").strip().lstrip("@")


def coll_link(slug):
    return f'<a href="https://opensea.io/collection/{esc(slug)}">{esc(slug)}</a>'


def match_flips(events, wallet, prices):
    """Buy then sell of the same NFT by the same wallet. Counts losses too."""
    held, flips = {}, []
    for ev in sorted(events, key=lambda e: e.get("event_timestamp") or 0):
        nft, usd = ev.get("nft") or {}, prices.usd(*payment(ev))
        buyer, seller = (ev.get("buyer") or "").lower(), (ev.get("seller") or "").lower()
        if usd is None or buyer == seller or int(ev.get("quantity") or 1) != 1:
            continue
        token = (ev.get("chain"), nft.get("contract"), nft.get("identifier"))
        if buyer == wallet:
            held[token] = usd
        elif seller == wallet and token in held:
            flips.append((held.pop(token), usd))
    return flips, len(held)


def find_flippers(events, prices, budget, min_flips=3):
    """Finds wallets that bought AND sold the same NFT within the sales sample."""
    held, flips, bought = {}, defaultdict(list), defaultdict(int)
    for ev in sorted(events, key=lambda e: e.get("event_timestamp") or 0):
        nft, qty = ev.get("nft") or {}, int(ev.get("quantity") or 1)
        buyer, seller = (ev.get("buyer") or "").lower(), (ev.get("seller") or "").lower()
        usd = prices.usd(*payment(ev))
        if usd is None or qty != 1 or not buyer or buyer == seller:
            continue
        token = (ev.get("chain"), nft.get("contract"), nft.get("identifier"))
        prev = held.pop((seller, token), None)
        # Sold back to whoever sold it to them looks like wash trading: not counted.
        if prev and prev[1] != buyer:
            flips[seller].append((prev[0], usd))
        held[(buyer, token)] = (usd, seller)
        bought[buyer] += 1
    rows = []
    for w, fl in flips.items():
        med = statistics.median(b for b, _ in fl)
        profit = sum(s - b for b, s in fl)
        if len(fl) >= min_flips and med <= budget and profit > 0:
            rows.append({"address": w, "flips": len(fl), "wins": sum(s > b for b, s in fl),
                         "profit": profit, "median": med, "open": bought[w] - len(fl)})
    return sorted(rows, key=lambda r: -r["profit"])


class Bot:
    def __init__(self, sea, tg, store, prices):
        self.past_at = 0
        self.bills = {}         # transactions already read
        self.x_seen = {}        # X accounts asked about in the last minutes
        self.sea, self.tg, self.db, self.prices = sea, tg, store, prices
        self.chain = Chain()
        self.fails, self.warned, self.last_ok, self.errors, self.symbols = 0, False, 0, [], {}
        self.icon, self.lookups = "", 0      # last verdict, for the journal
        self.page, self.waiting, self.mine_lock = MAIN, None, threading.Lock()
        LANG[0] = store.setting("lang", os.getenv("BOT_LANG", "en"))
        self.plain_moves = set()            # my transactions that are not a buy, a sell or a mint
        self.off, self.told = {}, set()     # (wallet, chain) OpenSea rejects, and what we already reported

    @property
    def budget(self):
        return float(self.db.setting("budget", os.getenv("BUDGET_USD", "25")))

    def wallets(self):
        return self.db.q("SELECT address, label FROM wallets ORDER BY rowid")

    # ---------- polling ----------
    def poll_one(self, wallet, label, chain):
        """The new moves of a wallet on one chain, or on all of them with one call when chain is '*'."""
        now, every = int(time.time()), chain == "*"
        row = self.db.q("SELECT ts FROM cursors WHERE address=? AND chain=?", (wallet, chain))
        if not row and every:       # known wallet, first time with one call: go on from where each chain was
            row = [r for r in self.db.q("SELECT MIN(ts) FROM cursors WHERE address=? AND chain<>'swaps'", (wallet,)) if r[0]]
        first = not row
        after = now - WINDOW if first else row[0][0] - OVERLAP
        raw, cut = self.sea.events(f"/events/accounts/{wallet}", ([] if every else [("chain", chain)]) + [
            ("event_type", "sale"), ("event_type", "mint"),
            ("event_type", "transfer"), ("event_type", "listing"),
            ("after", after), ("limit", 200)], pages=5)
        if cut:
            log.warning("%s/%s: too many events, some were not read", label, chain)
        if every:
            raw = [ev for ev in raw if ev.get("chain") in CHAINS]
        fresh = {}
        def tx_token(e):
            return e["tx"], e["token"]
        sold = set()
        known_tx = {ev.get("transaction") for ev in raw if ev.get("event_type") == "sale"}
        people = {a for (a,) in self.db.q("SELECT address FROM wallets WHERE COALESCE(grp, address)="
                                          "(SELECT COALESCE(grp, address) FROM wallets WHERE address=?)", (wallet,))}
        for ev in raw:
            # Left the wallet with no sale listed: look at the NFT itself in case it was sold.
            if (not first and ev.get("event_type") == "transfer" and not is_mint(ev) and (ev.get("from_address") or "").lower() == wallet
                    and ev.get("transaction") not in known_tx):
                if self.db.q("SELECT 1 FROM events WHERE address=? AND kind='sell' AND tx=? LIMIT 1", (wallet, ev.get("transaction"))):
                    continue
                ev = self.sale_behind(ev, wallet, ev["chain"] if every else chain, people) or ev
            e = parse(ev, wallet, ev.get("chain") or chain if every else chain, self.prices)
            if e and not self.db.q("SELECT 1 FROM events WHERE id=?", (e["id"],)):
                fresh[e["id"]] = e
            if e and e["kind"] == "sell":
                sold.add(tx_token(e))
        # A transfer that belongs to a sale is not a move of its own. Very fresh ones are checked again soon.
        fresh = {k: e for k, e in fresh.items() if e["kind"] != "send"
                 or (tx_token(e) not in sold and (first or e["ts"] < now - SETTLE))}
        if first:       # history goes in silently, or dozens of old alerts would fire
            self.db.save(list(fresh.values()))
        else:
            groups, hush, listed = defaultdict(list), [], set()
            self.judge([e for e in fresh.values() if e["ts"] >= now - STALE])
            self.follow([e for e in fresh.values() if e["kind"] == "send" and e["ts"] >= now - STALE and e["to"] not in people])
            family = {a for (a,) in self.db.q("SELECT address FROM wallets WHERE COALESCE(grp, address)="
                                              "(SELECT COALESCE(grp, address) FROM wallets WHERE address=?)", (wallet,))}
            for e in sorted(fresh.values(), key=lambda e: e["ts"]):
                again = e["kind"] == "list" and (e["token"] in listed or self.db.q(
                    "SELECT 1 FROM events WHERE address=? AND chain=? AND token=? AND kind='list' AND ts>?",
                    (wallet, e["chain"], e["token"], now - WINDOW))) or e["kind"] in ("mint", "gift") and self.db.q(     # a long mint: told once
                    "SELECT 1 FROM events WHERE address=? AND chain=? AND slug=? AND kind=? AND ts>?", (wallet, e["chain"], e["slug"], e["kind"], now - 1800))
                if e["kind"] == "list":
                    listed.add(e["token"])
                # No alert: old, second listing of the same NFT, transfer to their own other wallet.
                if e["ts"] < now - STALE or again or (e["kind"] == "send" and e["to"] in family):
                    hush.append(e)
                else:
                    groups[(e["chain"], e["kind"], e["slug"], e.get("land", ""))].append(e)
            self.db.save(hush)
            for (where, kind, slug, _), evs in groups.items():
                if not self.alert(label, where, kind, slug, evs):
                    raise ApiError(-1, "Telegram: message not sent")
                self.db.save(evs)
        if self.db.q("SELECT 1 FROM wallets WHERE address=?", (wallet,)):
            self.db.q("INSERT OR REPLACE INTO cursors VALUES(?,?,?)", (wallet, chain, now))

    def family(self, wallet):
        return {a for (a,) in self.db.q("SELECT address FROM wallets WHERE COALESCE(grp, address)="
                                        "(SELECT COALESCE(grp, address) FROM wallets WHERE address=?)", (wallet,))} | {wallet}

    def judge(self, evs, most=6):
        """Marks each mint: did the trader make it, or did someone send it to them? A gift gets its own kind."""
        seen = set()
        for e in evs:
            if e["kind"] != "mint" or not e["tx"] or (e["tx"] not in seen and len(seen) >= most):
                continue
            seen.add(e["tx"])
            try:
                e["how"], e["dev"], e["wide"] = self.chain.giver(e["chain"], e["tx"], e["token"].split("/")[0], self.family(e["address"]))
            except ApiError as x:
                log.warning("who paid %s: %s", e["tx"], x)
                continue
            if e["how"] == "gift":
                e["kind"] = "gift"
                try:
                    e["loop"] = self.chain.loop(e["chain"], e["tx"], e["token"].split("/")[0])
                except ApiError as x:
                    log.warning("where the money went %s: %s", e["tx"], x)
        return evs

    def follow(self, evs, most=6):
        """Marks where each NFT went: a wallet, a contract, or destroyed. If a contract paid for it, it is a sale."""
        for e in evs:
            if e["to"] in DEAD:
                e["land"] = "burn"
                continue
            if most <= 0:
                e["land"] = "unsure"
                continue
            most -= 1
            try:
                got = self.chain.landing(e["chain"], e["tx"], e["address"], e["to"], e["token"])
            except ApiError as x:
                log.warning("where %s went: %s", e["tx"], x)
                e["land"] = "unsure"
                continue
            e["spot"] = got["name"]
            e["land"] = "burn" if got["burned"] else "contract" if got["contract"] else "wallet"
            if got["paid"]:
                # The id stays as it was, so the same transfer is not read again.
                e["kind"], e["amount"], e["symbol"], e["land"] = "sell", got["paid"], got["symbol"], "sold " + e["land"]
                e["usd"] = self.prices.usd(got["paid"], got["symbol"])

    def newcomer(self, wallet, label, chain, to, slug):
        """A wallet that got an NFT from a trader: who it is, if it is worth following, and the buttons to add it."""
        short = to[:6] + "…" + to[-4:]
        if to in self.my_addresses():
            return [T("➡️ Πήγε σε δικό σου wallet!", "➡️ Went to one of your own wallets!")], []
        known = self.db.q("SELECT label FROM wallets WHERE address=?", (to,))
        if known:
            return [T("➡️ Πήγε στον ", "➡️ Went to ") + self.who(to, known[0][0]) + T(", που τον βλέπεις ήδη.", ", already on my list.")], []
        name = None
        try:
            name = self.sea.resolve(to)[1]
        except ApiError as e:
            log.warning("name of %s: %s", to, e)
        title = f'<a href="https://opensea.io/{to}">{esc(name or short)}</a>' + (f" ({short})" if name else "")
        lines = [T("➡️ Πήγε στο ", "➡️ Went to ") + title]
        if self.db.setting("new|" + to) == "no":        # you said no once: no more questions about it
            return lines, []
        try:
            evs, _ = self.sea.events(f"/events/accounts/{to}", [("event_type", "sale"), ("event_type", "transfer"),
                                     ("after", int(time.time()) - 30 * 86400), ("limit", 200)], pages=1)
            held = self.sea.holdings(chain, to)
        except ApiError as e:
            log.warning("new wallet %s: %s", to, e)
            lines.append(T("Δεν μπόρεσα να δω τι κάνει.", "Could not read what it does."))
        else:
            us, low = self.family(wallet), lambda e, k: (e.get(k) or "").lower()
            sales = [e for e in evs if e.get("event_type") == "sale"]
            traded = {e.get("transaction") for e in sales}
            plain_ = [e for e in evs if e.get("event_type") == "transfer" and not is_mint(e) and e.get("transaction") not in traded]
            buys, sells = sum(low(e, "buyer") == to for e in sales), sum(low(e, "seller") == to for e in sales)
            got = sum(low(e, "from_address") in us and low(e, "to_address") == to for e in plain_)
            back = sum(low(e, "from_address") == to and low(e, "to_address") in us for e in plain_)
            total = sum(held.values())
            lines.append(T(f"Κρατάει {total} NFT στο {esc(chain)}, τα {held.get(slug, 0)} από αυτή τη συλλογή", f"Holds {many(total, 'NFT', 'NFTs')} on {esc(chain)}, {held.get(slug, 0)} from this collection"))
            lines.append(T(f"Σε 30 μέρες: {many(buys, 'αγορά', 'αγορές')}, {many(sells, 'πώληση', 'πωλήσεις')}, πήρε {got} από τον {esc(label)}", f"Last 30 days: {many(buys, 'buy', 'buys')}, {many(sells, 'sale', 'sales')}, got {got} from {esc(label)}"))
            lines.append(T("🔗 Έχει στείλει και πίσω σε αυτόν, άρα μάλλον είναι δικό του", "🔗 It also sent NFTs back to them, so probably theirs") if back else
                         T("❔ Δεν φαίνεται αν είναι δικό του ή άλλου", "❔ Cannot tell if it is theirs or someone else's"))
            if sells and got >= 2:
                lines.append(T("👍 <b>Αξίζει να το βλέπεις:</b> παίρνει NFT από αυτόν και πουλάει", "👍 <b>Worth following:</b> gets NFTs from them and sells"))
            elif buys + sells >= 5:
                lines.append(T("👍 <b>Αξίζει να το βλέπεις:</b> κάνει δικές του αγορές και πωλήσεις", "👍 <b>Worth following:</b> it trades on its own"))
            elif got >= 3:
                lines.append(T("👀 <b>Μοιάζει με αποθήκη:</b> μόνο μαζεύει. Αν το βάλεις, θα δεις πότε βγάζει κάτι", "👀 <b>Looks like storage:</b> it only collects. Add it to see when something leaves"))
            else:
                lines.append(T("✋ <b>Δεν αξίζει ακόμη:</b> έχει πολύ λίγη κίνηση", "✋ <b>Not worth it yet:</b> very little activity"))
        self.db.set("new|" + to, wallet)
        return lines, [[{"text": T(f"➕ Είναι του {label}", f"➕ It is {label}'s"), "callback_data": "own:" + to}],
                       [{"text": T("👤 Άλλος, βάλ' τον", "👤 Someone else, add"), "callback_data": "add:" + to},
                        {"text": T("✖️ Όχι", "✖️ No"), "callback_data": "no:" + to}]]

    def press(self, data):
        """A button under a message was tapped: add the new wallet, or never ask about it again."""
        what, _, to = (data or "").partition(":")
        sender = self.db.setting("new|" + to) if ADDR.match(to) else None
        if what not in ("own", "add", "no") or not sender:
            return T("Αυτό το κουμπί δεν ισχύει πια.", "This button no longer works.")
        if self.db.q("SELECT 1 FROM wallets WHERE address=?", (to,)):
            return T("Τον βλέπω ήδη.", "Already watching.")
        if what == "no":
            self.db.set("new|" + to, "no")
            return T("👌 Εντάξει, δεν θα σε ξαναρωτήσω γι' αυτό.", "👌 OK, I will not ask about it again.")
        boss = self.db.q("SELECT label FROM wallets WHERE address=?", (sender,))
        if what == "own" and not boss:
            return T("Δεν βλέπω πια αυτόν που το έστειλε. Πάτα «Άλλος» για να το βάλεις μόνο του.", "I no longer follow the sender. Tap \"Someone else\" to add it alone.")
        try:
            name = self.sea.resolve(to)[1]
        except ApiError:
            name = None
        base = name or (boss[0][0] if what == "own" else to[:6] + "…" + to[-4:])
        label, n = base, 2
        while self.pick(label):
            label, n = f"{base} {n}", n + 1
        self.track(to, label, self.group(sender) if what == "own" else None)
        return T("✅ Βλέπω πλέον και το ", "✅ Now also watching ") + self.who(to, label) + (
            T(f", σαν ίδιο άτομο με τον {esc(boss[0][0])}. Αν έκανες λάθος: ⚙️ Ρυθμίσεις, ✂️ Χώρισέ τους.", f", as the same person as {esc(boss[0][0])}. Wrong? ⚙️ Settings, ✂️ Split them.") if what == "own" else ".")

    def story(self, chain, loop, wide, dev):
        """Who paid for a gift and where the money went, step by step. Only what the blockchain shows."""
        who = T("Ο creator", "The creator") if dev else T("Κάποιος άλλος", "Someone else")
        him = T("στον creator", "the creator") if dev else T("σε αυτόν που το έστειλε", "the sender")
        cost, back = [self.prices.usd(x, self.chain.COIN.get(chain, "ETH")) for x in loop] if loop else (None, None)
        to = many(wide, "wallet", "wallets") if wide else T("αυτό το wallet", "this wallet")
        if not cost:
            return [T(f"{who} το έστειλε σε {to}.", f"{who} sent it to {to}.")]
        out = [T(f"1️⃣ {who} πλήρωσε {money(cost)}", f"1️⃣ {who} paid {money(cost)}"),
               T(f"2️⃣ Τα NFT πήγαν σε {to}, και μοιάζουν με αγοραστές", f"2️⃣ The NFTs went to {to}, so they look like buyers")]
        share = loop[1] / loop[0]
        if share >= .99:
            out += [T(f"3️⃣ Τα {money(cost)} γύρισαν {him}, στην ίδια συναλλαγή", f"3️⃣ The {money(cost)} went straight back to {him}, in the same transaction"),
                    T("💸 Του κόστισε μόνο το gas", "💸 Real cost: just gas")]
        elif share > 0:
            out.append(T(f"3️⃣ Από αυτά, {money(back)} γύρισαν {him}", f"3️⃣ {money(back)} of it went back to {him}"))
        return out

    def gifts(self, slug, given):
        """The same story for the answer about a collection, from the newest gift."""
        out = [T(f"🎁 <b>{many(given, 'trader', 'traders')} σου ΔΕΝ πλήρωσαν γι' αυτό. Τους το έστειλαν.</b>" if given > 1 else "🎁 <b>Ένας trader σου ΔΕΝ πλήρωσε γι' αυτό. Του το έστειλαν.</b>",
                 f"🎁 <b>{many(given, 'trader', 'traders')} I follow did NOT pay for this. {'They were' if given > 1 else 'It was'} sent {'one' if given > 1 else 'to them'}.</b>")]
        row = self.db.q("SELECT chain, tx, token, address FROM events WHERE kind='gift' AND slug=? AND tx<>'' ORDER BY ts DESC LIMIT 1", (slug,))
        try:
            chain, tx, token, wallet = row[0]
            _, dev, wide = self.chain.giver(chain, tx, token.split("/")[0], self.family(wallet))
            out += self.story(chain, self.chain.loop(chain, tx, token.split("/")[0]), wide, dev)
        except (ApiError, IndexError) as x:
            log.warning("gift story %s: %s", slug, x)
        return out

    def rejudge(self, slug):
        """Mints of a collection that were stored before anyone looked who paid."""
        cols = ("id", "address", "kind", "chain", "token", "tx")
        rows = [dict(zip(cols, x)) for x in self.db.q("SELECT id, address, kind, chain, token, tx FROM events WHERE kind='mint' AND slug=? ORDER BY ts DESC LIMIT 20", (slug,))]
        for e in self.judge(rows, 10):
            if e["kind"] == "gift":
                self.db.q("UPDATE events SET kind='gift' WHERE id=?", (e["id"],))

    def alert(self, label, chain, kind, slug, evs):
        low, high = None, False
        if kind == "list":
            try:
                floor, sym, _ = self.sea.stats(slug)
                low = self.prices.usd(floor, sym)
            except ApiError as e:
                log.warning("floor %s: %s", slug, e)
        wallet, n = evs[0]["address"], sum(e["qty"] for e in evs)
        known = all(e["usd"] is not None for e in evs)
        total = sum(e["usd"] for e in evs) if known else None
        own = kind == "mint" and all(e.get("how") == "own" for e in evs)
        verb = {"buy": T("αγόρασε", "bought"), "sell": T("πούλησε", "sold"), "mint": T("έκανε mint", "minted") if own else T("πήρε (mint ή δώρο)", "minted or got"),
                "gift": T("ΔΕΝ το πλήρωσε. Του το έστειλαν:", "did NOT pay. Was sent:"),
                "send": T("έστειλε σε άλλο wallet", "moved to another wallet"), "list": T("έβαλε προς πώληση", "listed for sale")}[kind]
        icon = {"buy": "🟢", "sell": "🔴", "mint": "✨", "gift": "🎁", "send": "📤", "list": "🏷"}[kind]
        land, spot, kb = evs[0].get("land", ""), next((e["spot"] for e in evs if e.get("spot")), ""), []
        if kind == "send" and land in ("burn", "contract"):
            icon, verb = ("🔥", T("έκαψε", "burned")) if land == "burn" else ("📥", T("έβαλε σε συμβόλαιο", "put in a contract"))
        lines = [f"{icon} {self.who(wallet, label)} <b>{verb}</b> {n}× {coll_link(slug)}", f"{esc(chain)} · {ago(evs[-1]['ts'])}"]
        if kind == "gift":
            wide, dev = max(e.get("wide") or 0 for e in evs), any(e.get("dev") for e in evs)
            lines += self.story(chain, next((e["loop"] for e in evs if e.get("loop")), None), wide, dev)
            got = self.people(chain, slug, "gift", wallet)
            if got > 1:
                lines.append(T(f"Το ίδιο έγινε με {got} από τους traders σου.", f"Same for {got} of my traders."))
            lines.append(T("⚠️ Δεν είναι αγορά. Έτσι μια συλλογή δείχνει πιο δημοφιλής απ' ό,τι είναι.",
                           "⚠️ This is not a buy. It makes a collection look more popular than it is."))
        elif kind == "mint" and not own and any(e.get("how") == "" for e in evs):
            lines.append(T("Δεν φαίνεται ποιος το πλήρωσε: μπορεί να είναι δώρο, ή δικό του mint από άλλη αλυσίδα.",
                           "Cannot tell who paid: a gift, or their own mint from another chain."))
        if kind == "send":
            places = list(dict.fromkeys(e["to"] for e in evs))
            at = ", ".join(f'<a href="https://opensea.io/{a}">{esc(spot or a[:6] + "…" + a[-4:])}</a>' for a in places[:2])
            if land == "burn":
                lines.append(T("Το NFT δεν υπάρχει πια. Δεν είδα να πληρώθηκε γι' αυτό.", "The NFT is gone. I did not see any payment for it."))
            elif land == "contract":
                lines.append(T(f"Δεν είναι wallet ανθρώπου: {at}. Μπορεί να είναι staking, swap ή bridge.", f"Not a person's wallet: {at}. Could be staking, a swap or a bridge."))
            elif land == "unsure":
                lines.append(f"➡️ {at}\n" + T("Δεν μπόρεσα να δω αν είναι wallet ή συμβόλαιο.", "Could not check if it is a wallet or a contract."))
            elif len(places) > 2:
                lines.append(T(f"Σε {len(places)} διαφορετικά wallets, άρα μάλλον τα μοίρασε.", f"To {len(places)} different wallets, so probably a giveaway."))
            else:
                try:
                    floor, sym, sales = self.sea.stats(slug)
                    fl = self.prices.usd(floor, sym)
                    if fl:
                        lines.append(T("Το φθηνότερο τώρα", "Cheapest now") + f": {money(fl)}" + ("" if sales is None else T(f" · {many(sales, 'πώληση', 'πωλήσεις')} το 24ωρο", f" · {many(sales, 'sale', 'sales')} in 24h")))
                except ApiError as e:
                    log.warning("floor %s: %s", slug, e)
                for a in places:
                    text, rows = self.newcomer(wallet, label, chain, a, slug)
                    lines += [""] + text
                    if len(places) > 1 and rows:
                        rows = [[{**b, "text": b["text"] + " " + a[-4:]} for b in row] for row in rows]
                    kb += rows
        if kind == "sell" and land.startswith("sold"):
            lines.append((T("🔥 Το πήρε το συμβόλαιο", "🔥 Bought by the contract") if land == "sold burn" else T("Το πήρε το συμβόλαιο", "Bought by the contract")) + (f" {esc(spot)}" if spot else "")
                         + (T(" και το έκαψε.", " and burned.") if land == "sold burn" else "."))
        if kind not in ("mint", "gift", "send") and known:
            each = T(" το ένα", " each") if n > 1 else ""
            lines.append({"buy": T("Πλήρωσε", "Paid"), "sell": T("Το έδωσε", "Sold for"), "list": T("Ζητάει", "Asking")}[kind]
                         + f": {money(total / n)}{each}")
        if low:
            lines.append(T("Το φθηνότερο τώρα", "Cheapest now") + f": {money(low)}")
            # Asking over twice that: worth telling, but not a sign of leaving.
            high = known and total / n > 2 * low
            if high:
                lines.append(T(f"😌 Ζητάει {total / n / low:.0f} φορές το φθηνότερο, δεν δείχνει να βιάζεται.", f"😌 Asking {total / n / low:.0f}x that, in no hurry to sell."))
        sweep, fl, sales, info, top, stop, small = False, None, None, {}, [], [], False
        if kind == "buy":
            try:
                floor, sym, sales = self.sea.stats(slug)
                fl = self.prices.usd(floor, sym)
                if fl:
                    lines.append(T("Το φθηνότερο τώρα", "Cheapest now") + f": {money(fl)}")
            except ApiError as e:
                log.warning("floor %s: %s", slug, e)
            since = int(time.time()) - WINDOW
            old = self.db.q("SELECT COALESCE(SUM(qty),0) FROM events WHERE address=? AND chain=? AND slug=? "
                            "AND kind='buy' AND ts>=?", (wallet, chain, slug, since))[0][0]
            told = self.db.q("SELECT 1 FROM sweeps WHERE address=? AND chain=? AND slug=? AND ts>=?",
                             (wallet, chain, slug, since))
            text, info = self.about(slug)
            lines += text
            before = self.db.q("SELECT SUM(usd), COUNT(*)-COUNT(usd) FROM events WHERE address=? AND chain=? AND slug=? AND kind='buy' AND ts>=?", (wallet, chain, slug, since))[0]
            spent = (before[0] or 0) + total if known and total and not before[1] else None
            line, small = self.weight(wallet, spent, old + n)
            lines += [line] if line else []
            try:
                bid = self.sea.best_offer(slug, self.prices)[0]
            except ApiError as e:
                log.warning("offers %s: %s", slug, e)
                bid = -1
            top, stop = self.alarms(slug, chain, info.get("days"), info.get("owner"), info.get("fee", 0), fl, bid, info["x"]) if info else ([], [])
            if old + n >= SWEEP and not told:
                sweep = True
                lines.insert(0, (T(f"🎟 {old + n} αγορές σε 3 μέρες, αλλά με λίγα λεφτά", f"🎟 {old + n} buys in 3 days, but little money") if small else
                                 T(f"🚨 <b>Μαζεύει πολλά:</b> {old + n} αγορές σε 3 μέρες", f"🚨 <b>Loading up:</b> {old + n} buys in 3 days")))
        if kind == "sell":
            gain, count = 0.0, 0
            for e in evs:
                b = self.db.q("SELECT usd, qty FROM events WHERE address=? AND chain=? AND token=? AND kind='buy' "
                              "AND ts<=? ORDER BY ts DESC LIMIT 1", (wallet, chain, e["token"], e["ts"]))
                if b and b[0][0] is not None and e["usd"] is not None and b[0][1] == e["qty"]:
                    gain, count = gain + e["usd"] - b[0][0], count + 1
            if count:
                amount = money(abs(gain))
                lines.append(T(f"📈 Κέρδισε {amount} από όταν το αγόρασε", f"📈 Made {amount} since buying") if gain >= 0 else
                             T(f"📉 Έχασε {amount} από όταν το αγόρασε", f"📉 Lost {amount} since buying"))
        loud = (sweep and not small) or (kind == "gift" and self.db.setting(f"gift|{chain}|{slug}") is None)      # rings once per collection
        if kind == "list" and n >= SWEEP and not high:
            loud = True
            lines.insert(0, T(f"⚠️ <b>Ίσως φεύγει από τη συλλογή:</b> έβαλε {n} μαζί προς πώληση", f"⚠️ <b>May be getting out:</b> listed {n} at once"))
        agree = None
        if kind in ("buy", "sell"):
            agree = self.agreement(wallet, chain, kind, slug)
            if agree:
                loud = True
                lines.insert(0, T(f"🔥 <b>{agree[1]} από τους traders σου αγοράζουν το ίδιο</b>", f"🔥 <b>{agree[1]} of my traders are buying this</b>") if kind == "buy" else
                             T(f"🚨 <b>{agree[1]} από τους traders σου πουλάνε το ίδιο</b>", f"🚨 <b>{agree[1]} of my traders are selling this</b>"))
                others = self.doers(chain, slug, kind, skip=wallet)
                if others:
                    lines += ["", T("<b>Οι άλλοι:</b>", "<b>The others:</b>")] + others
        if kind == "buy":
            lines += self.advice(wallet, chain, slug, total / n if known and total else None, fl, sales, info,
                                 agree[1] if agree else self.people(chain, slug, "buy", wallet), sweep and not small, stop)
            if top:         # the warnings always come first
                lines = top + [""] + lines
        mine = self.db.q("SELECT n FROM mine WHERE slug=?", (slug,))
        if mine and kind not in ("mint", "gift"):
            # Advice only when many people or many items are leaving, not for a single one.
            leaving = (kind == "list" and n >= SWEEP and not high) or (kind == "sell" and self.people(chain, slug, "sell", wallet) >= 2)
            lines += ["", T(f"📌 {OWNER}, έχεις κι εσύ {mine[0][0]}.", f"📌 {OWNER}, you hold {mine[0][0]} too.") + (
                T(" <b>Φεύγουν, κοίτα αν θέλεις να πουλήσεις.</b>", " <b>They are leaving, check if you want to sell.</b>") if leaving else "")]
            loud = loud or leaving or kind == "sell"
        ok = self.tg.send("\n".join(lines), silent=not loud and (
            kind in ("mint", "gift") or self.db.setting("sound", "signals") != "all"), kb={"inline_keyboard": kb} if kb else None)
        if ok and kind == "gift":
            self.db.set(f"gift|{chain}|{slug}", 1)
        if ok and kind == "buy" and fl:
            self.note(chain, slug, wallet, label, fl, info.get("fee", 0))
        if ok and agree:
            self.db.q("INSERT OR REPLACE INTO agreed VALUES(?,?,?)", (*agree, int(time.time())))
        if ok and sweep:
            self.db.q("INSERT OR REPLACE INTO sweeps VALUES(?,?,?,?)", (wallet, chain, slug, int(time.time())))
        return ok

    def who(self, wallet, label):
        x = self.db.q("SELECT x FROM wallets WHERE address=?", (wallet,))
        out = f'<a href="https://opensea.io/{wallet}">{esc(label)}</a>'
        return out + (f' (<a href="https://x.com/{x[0][0]}">X</a>)' if x and x[0][0] else "")

    def about(self, slug):
        """Who is behind the collection: X, site and age."""
        try:
            c = self.sea.collection(slug)
        except ApiError as e:
            log.warning("collection %s: %s", slug, e)
            return [], {}
        info = {"fee": sum(float(f.get("fee") or 0) for f in c.get("fees") or []), "owner": (c.get("owner") or "").lower(), "x": x_of(c)}
        bits, x, site = [], c.get("twitter_username") or "", c.get("project_url") or ""
        if re.fullmatch(r"\w{1,15}", x):
            bits.append(f'<a href="https://x.com/{x}">' + T("X της συλλογής", "collection X") + "</a>")
        if site.startswith("https://"):
            bits.append(f'<a href="{esc(site)}">site</a>')
        try:
            info["days"] = days = int((time.time() - time.mktime(time.strptime((c.get("created_date") or "")[:10], "%Y-%m-%d"))) / 86400)
            bits.append(("🆕 " if days <= 14 else "") + T(many(max(days, 0), "ημέρας", "ημερών"), many(max(days, 0), "day old", "days old")))
        except ValueError:
            pass
        return ([" · ".join(bits)] if bits else []), info

    def origin(self, slug, chain, owner):
        """Of a new collection: was the mint free, and how many did the creator hand out? Read once in 6 hours."""
        key, now = f"origin|{slug}", time.time()
        try:
            old = json.loads(self.db.setting(key) or "{}")
        except ValueError:
            old = {}
        if now - old.get("ts", 0) < 6 * 3600:
            return old
        out = {"ts": int(now), "free": False, "gave": 0, "to": 0, "kept": None}
        try:
            cost = self.mint_cost(self.sea.events(f"/events/collection/{slug}", [("event_type", "mint"), ("limit", 50)], pages=1)[0], chain, 6)
            out["free"] = bool(cost) and max(cost) == 0
        except ApiError as e:
            log.warning("mint of %s: %s", slug, e)
        if ADDR.match(owner or ""):
            try:
                evs = [e for e in self.sea.events(f"/events/accounts/{owner}", [("collection", slug), ("event_type", "transfer"), ("event_type", "sale"), ("limit", 200)], pages=3)[0]
                       if (e.get("nft") or {}).get("collection") == slug]
                sold = {(e.get("transaction"), (e.get("nft") or {}).get("identifier")) for e in evs if e.get("event_type") == "sale"}
                sent = {(e.get("transaction"), (e.get("nft") or {}).get("identifier")): (e.get("to_address") or "").lower() for e in evs
                        if e.get("event_type") == "transfer" and not is_mint(e) and (e.get("from_address") or "").lower() == owner
                        and (e.get("to_address") or "").lower() not in DEAD | {owner, ""}}
                sent = {k: to for k, to in sent.items() if k not in sold}
                out["gave"], out["to"] = len(sent), len(set(sent.values()))
                own = self.sea.get(f"/collections/{slug}/holders", [("owned_by", owner), ("limit", 1)]).get("holders") or []
                out["kept"] = sum(int(h.get("quantity") or 0) for h in own if (h.get("address") or "").lower() == owner)
            except ApiError as e:
                log.warning("creator of %s: %s", slug, e)
        self.db.set(key, json.dumps(out))
        return out

    def alarms(self, slug, chain, days, owner, fee, floor, bid, x):
        """What to know first. Returns (lines for the top, why it cannot be a thumbs up). bid: None means no offers, -1 not known."""
        top, stop = [], []
        young = days is not None and days <= YOUNG
        if young:
            age = T("σήμερα", "today") if days <= 0 else T("πριν " + many(days, "μέρα", "μέρες"), many(days, "day", "days") + " ago")
            top.append(T(f"⚠️ <b>ΝΕΟ PROJECT</b>, φτιάχτηκε {age}", f"⚠️ <b>NEW PROJECT</b>, created {age}"))
            stop.append(T("νέο project", "new project"))
        text, why = self.x_notes(x, days)
        top, stop = top + text, stop + why
        if young:
            if fee >= 5:
                top.append(T(f"⚠️ Ο creator παίρνει {fee:g}% σε κάθε πώληση", f"⚠️ The creator takes {fee:g}% of every sale"))
        if bid is None or bid == 0:
            top.append(T("⚠️ <b>Καμία προσφορά:</b> αν το πάρεις, δεν έχεις σε ποιον να το πουλήσεις τώρα", "⚠️ <b>No offers:</b> if I buy, nobody is there to sell to right now"))
            stop.append(T("καμία προσφορά", "no offers"))
        elif young and floor and bid > 0 and bid <= floor * .7:
            top.append(T(f"⚠️ Η καλύτερη προσφορά είναι {money(bid)}, {1 - bid / floor:.0%} κάτω από το φθηνότερο", f"⚠️ Best offer is {money(bid)}, {1 - bid / floor:.0%} below the cheapest"))
        if days is not None and days <= 30:
            o = self.origin(slug, chain, owner)
            if o.get("free"):
                top.append(T("🆓 <b>Το mint ήταν δωρεάν:</b> όσοι πουλάνε πλήρωσαν μόνο gas", "🆓 <b>The mint was free:</b> sellers paid only gas"))
            if o.get("gave", 0) >= 10:
                kept = o.get("kept")
                top.append(T(f"🎁 <b>Ο creator μοίρασε {o['gave']} δωρεάν</b> σε {many(o['to'], 'wallet', 'wallets')}" + (f" και κρατάει {kept}" if kept else "") + ". Δεν είναι αγορές.",
                             f"🎁 <b>The creator gave away {o['gave']}</b> to {many(o['to'], 'wallet', 'wallets')}" + (f" and keeps {kept}" if kept else "") + ". Those are not buys."))
                stop.append(T("ο creator μοίρασε πολλά", "many were given away"))
        return top, stop

    def weight(self, wallet, spent, n):
        """Is this much money for this trader? (line, small bet?)"""
        if not spent:
            return "", False
        key = "worth|" + wallet
        old = (self.db.setting(key) or "0|0").split("|")
        worth = float(old[0])
        if time.time() - float(old[1]) > 6 * 3600:
            try:
                worth = float(self.sea.get(f"/account/{wallet}/portfolio").get("total_value_usd") or 0)
                self.db.set(key, f"{worth}|{int(time.time())}")
            except (ApiError, TypeError, ValueError) as e:
                log.info("worth of %s: %s", wallet, e)
        small = spent < 100 or bool(worth and spent / worth < .01 and spent < 500)
        line = T(f"💰 Έδωσε {money(spent)} συνολικά για {n}", f"💰 Spent {money(spent)} in total for {n}") if n > 1 else ""
        if worth > spent:
            part = spent / worth
            share = T("κάτω από 1%", "under 1%") if part < .01 else f"{part:.0%}"
            line = (line or T(f"💰 Έδωσε {money(spent)}", f"💰 Spent {money(spent)}")) + T(f", {share} από όσα έχει αυτό το wallet", f", {share} of what this wallet holds")
        return line + (T(". Μικρό ποντάρισμα για εκείνον.", ". A small bet for them.") if line and small else ""), small

    def people(self, chain, slug, kind, plus=None):
        """How many different people made this move in 72 hours."""
        rows = self.db.q("SELECT DISTINCT COALESCE(w.grp, w.address) FROM events e JOIN wallets w ON w.address=e.address "
                         "WHERE e.kind=? AND e.slug=? AND e.chain=? AND e.ts>=?",
                         (kind, slug, chain, int(time.time()) - WINDOW))
        me = self.db.q("SELECT COALESCE(grp, address) FROM wallets WHERE address=?", (plus,)) if plus else []
        return len({x[0] for x in rows} | {x[0] for x in me})

    def doers(self, chain, slug, kind, skip=None):
        """Who made this move in 72 hours: name, how many, average price and when."""
        rows = self.db.q("SELECT MIN(w.address), MIN(w.label), SUM(e.qty), SUM(e.usd), COUNT(*)-COUNT(e.usd), MAX(e.ts) "
                         "FROM events e JOIN wallets w ON w.address=e.address WHERE e.kind=? AND e.slug=? AND e.chain=? AND e.ts>=? "
                         "AND COALESCE(w.grp, w.address) IS NOT (SELECT COALESCE(grp, address) FROM wallets WHERE address=?) "
                         "GROUP BY COALESCE(w.grp, w.address) ORDER BY MAX(e.ts) DESC",
                         (kind, slug, chain, int(time.time()) - WINDOW, skip or ""))
        out = []
        for addr, label, n, usd, unknown, ts in rows[:5]:
            did = T(f"αγόρασε {n}", f"bought {n}") if kind == "buy" else T(f"πούλησε {n}", f"sold {n}")
            price = "" if unknown or not n else T(" για ", " for ") + money(usd / n) + (T(" το ένα", " each") if n > 1 else "")
            out.append(f"{'🟢' if kind == 'buy' else '🔴'} {self.who(addr, label)} {did}{price}, {ago(ts)}")
        return out

    def record(self, wallet):
        """Of the round trips we saw from this person: (won, total)."""
        rows = self.db.q("SELECT s.usd, (SELECT b.usd FROM events b WHERE b.address=s.address AND b.chain=s.chain "
                         "AND b.token=s.token AND b.kind='buy' AND b.ts<=s.ts AND b.qty=s.qty ORDER BY b.ts DESC LIMIT 1) "
                         "FROM events s JOIN wallets w ON w.address=s.address WHERE s.kind='sell' AND "
                         "COALESCE(w.grp, w.address)=(SELECT COALESCE(grp, address) FROM wallets WHERE address=?)", (wallet,))
        done = [(a, b) for a, b in rows if a is not None and b is not None]
        return sum(a > b for a, b in done), len(done)

    def advice(self, wallet, chain, slug, paid, floor, sales, info, buyers, sweep, stop=()):
        """Fixed rules, not a prediction. Always says why."""
        good, bad, score = [], [], 0
        if buyers >= 2:
            good.append(T(f"το αγοράζουν {buyers} από τους traders σου", f"{buyers} of my traders are buying")); score += 2
        if sweep and info.get("days", 99) > YOUNG:
            good.append(T("αγοράζει πολλά, όχι ένα", "buying many, not just one")); score += 1
        if paid and floor:
            gap = floor / paid - 1
            if gap > .25:
                bad.append(T(f"έχει ήδη ανέβει {gap:.0%}, θα το πάρεις πιο ακριβά από αυτόν", f"already up {gap:.0%}, you would pay more than they did")); score -= 2
            elif gap <= .05:
                good.append(T("το βρίσκεις στην τιμή που το πήρε ή φθηνότερα", "you can get it at their price or lower")); score += 1
        if sales is not None:
            if sales >= 20:
                good.append(T(f"πουλιέται εύκολα ({many(sales, 'πώληση', 'πωλήσεις')} το 24ωρο)", f"easy to sell ({many(sales, 'sale', 'sales')} in 24h)")); score += 1
            elif sales < 5:
                bad.append(T(f"δύσκολα θα το πουλήσεις ({many(sales, 'πώληση', 'πωλήσεις')} το 24ωρο)", f"hard to sell ({many(sales, 'sale', 'sales')} in 24h)")); score -= 2
        out = self.people(chain, slug, "sell")
        if out:
            bad.append(T(f"{out} traders ήδη πουλάνε", f"{out} traders already selling") if out > 1 else T("ένας trader ήδη πουλάει", "one trader is already selling")); score -= 1 + (out > 1)
        won, total = self.record(wallet)
        if total >= 5:
            if won / total >= .6:
                good.append(T(f"κέρδισε στις {won} από τις {total} πωλήσεις του που είδα", f"won {won} of the {total} trades I saw")); score += 1
            elif won / total < .45:
                bad.append(T(f"κέρδισε μόνο στις {won} από τις {total} πωλήσεις του που είδα", f"won only {won} of the {total} trades I saw")); score -= 1
        if stop:            # never a thumbs up, whatever else looks good
            bad += stop
            score = min(score, 2)
        if floor and floor > self.budget:
            head = T("👛 Πιο ακριβό από το όριό σου, απλώς να το ξέρεις", "👛 Over my budget, just so I know")
        elif not floor:
            head = T("❔ Δεν βρήκα τιμή, δεν μπορώ να πω", "❔ No price found, cannot say")
        else:
            head = T("👍 Αξίζει να το δεις", "👍 Worth a look") if score >= 3 else T("👀 Περίμενε και κοίτα", "👀 Wait and watch") if score >= 1 else T("✋ Άσ' το προς το παρόν", "✋ Skip for now")
        self.icon = head[0]
        lines = ["", f"💡 <b>{head}</b>"]
        if good:
            lines.append(T("Καλό: ", "Good: ") + ", ".join(good))
        if bad:
            lines.append(T("Πρόσεξε: ", "Careful: ") + ", ".join(bad))
        if floor and floor <= self.budget and 0 <= info.get("fee", 0) < 50:
            even = money(floor / (1 - info.get("fee", 0) / 100))
            lines.append(T(f"Αν πάρεις το φθηνότερο ({money(floor)}), για να μη χάσεις πρέπει να πουληθεί πάνω από {even}, συν gas.",
                           f"Buying the cheapest ({money(floor)}) breaks even above {even}, plus gas."))
        return lines

    def ideas(self):
        """What most of them are buying now."""
        since, rows = int(time.time()) - WINDOW, []
        for chain, slug, last in self.db.q("SELECT chain, slug, MAX(ts) FROM events WHERE kind='buy' AND ts>=? "
                                           "GROUP BY chain, slug", (since,)):
            buy, sell = self.people(chain, slug, "buy"), self.people(chain, slug, "sell")
            n = self.db.q("SELECT SUM(qty) FROM events WHERE kind='buy' AND chain=? AND slug=? AND ts>=?", (chain, slug, since))[0][0]
            if buy > sell or n >= SWEEP:
                rows.append((buy - sell, n, last, chain, slug, buy, sell))
        out = []
        for _, n, _, chain, slug, buy, sell in sorted(rows, reverse=True)[:12]:
            try:
                floor, sym, sales = self.sea.stats(slug)
            except ApiError:
                continue
            fl = self.prices.usd(floor, sym)
            if not fl or fl > self.budget:
                continue
            mine = self.db.q("SELECT n FROM mine WHERE slug=?", (slug,))
            if buy > 1 and not sell:
                verdict = T("🔥 Δυνατό σήμα: συμφωνούν πάνω από ένας και κανείς τους δεν πουλάει.", "🔥 Strong signal: more than one agrees and none of them is selling.")
            elif sell:
                verdict = T("⚠️ Πρόσεχε: κάποιος από αυτούς ήδη πουλάει.", "⚠️ Careful: one of them is already selling.")
            else:
                verdict = T("👀 Μόνο ένας το αγοράζει. Δες το πριν βιαστείς.", "👀 Only one is buying. Look before you jump.")
            who = T(f"{buy} από τους traders σου έκαναν" if buy > 1 else "Ένας trader σου έκανε", f"{buy} of my traders made" if buy > 1 else "One trader made")
            out.append(f"<b>{len(out) + 1}. {coll_link(slug)}</b> ({esc(chain)})\n{who} " + T(many(n, "αγορά", "αγορές") + " σε 3 μέρες.", many(n, "buy", "buys") + " in 3 days.")
                       + "\n" + T(f"Το φθηνότερο κάνει {money(fl)}.", f"Cheapest one is {money(fl)}.")
                       + (T(f" Πουλήθηκαν {sales:,.0f} το τελευταίο 24ωρο.", f" {sales:,.0f} sold in the last 24h.") if sales is not None else "")
                       + "".join("\n   " + x for x in self.doers(chain, slug, "buy") + self.doers(chain, slug, "sell"))
                       + f"\n{verdict}" + (T(f"\n📌 Έχεις ήδη {mine[0][0]}.", f"\n📌 I already hold {mine[0][0]}.") if mine else ""))
            if len(out) == 5:
                break
        if not out:
            return T("Τίποτα αξιόλογο στα λεφτά σου τώρα. Και το να μη βάλεις λεφτά σήμερα είναι κίνηση.",
                     "Nothing worth it in my budget right now. Not spending today is also a move.")
        return (T(f"🔥 <b>Τι αγοράζουν τώρα οι traders σου</b>\nΜόνο όσα κάνουν έως {money(self.budget)}", f"🔥 <b>What the traders I follow are buying</b>\nOnly things up to {money(self.budget)}")
                + "\n\n" + "\n\n".join(out) + "\n\n" + T("Σου δείχνω τι κάνουν άλλοι. Δεν σημαίνει ότι θα βγάλεις κέρδος.", "This is what others do, not a promise of profit."))

    def tell_move(self, slug, n, old, usd, secs):
        up, hours = usd > old, round(secs / 3600)
        time_ = T("την τελευταία ώρα" if hours < 2 else f"σε {hours} ώρες", "in the last hour" if hours < 2 else f"in {hours}h")
        known, cost = self.positions().get(slug, (0, 0))
        paid = T("Έδωσες: δεν το βρίσκω στο OpenSea", "Paid: not found on OpenSea") if not known else (
            T("Έδωσες: ", "Paid: ") + money(cost / known) + (T(" το ένα με τα fees", " each with fees") if known > 1 else T(" με τα fees", " with fees")) + (T(f" (για {known} από τα {n})", f" (for {known} of {n})") if known < n else ""))
        lines = [("📈 " if up else "📉 ") + f"<b>{coll_link(slug)} {usd / old - 1:+.0%}</b> {time_}", paid,
                 T("Πριν: ", "Before: ") + money(old), T("Τώρα: ", "Now: ") + f"<b>{money(usd)}</b>", T(f"Έχεις {n}.", f"You hold {n}.")]
        try:
            lines += self.if_sold(slug, known or n, cost if known else None, 60)
        except ApiError as e:
            log.warning("move %s: %s", slug, e)
        return self.tg.send("\n".join(lines))

    def watch_best(self):
        """The things you hold that are worth something: price every 10 minutes, and a second look before it pings."""
        now = int(time.time())
        rows = self.db.q("SELECT m.slug, m.n, f.usd, f.ts FROM mine m JOIN floors f ON f.slug=m.slug WHERE f.usd*m.n>=5 ORDER BY f.usd*m.n DESC LIMIT 40")
        for slug, n, old, ts in [r for r in rows if now >= int(self.db.setting(f"look|{r[0]}", 0))][:1]:
            self.db.set(f"look|{slug}", now + 600)
            floor, sym, _ = self.sea.stats(slug)
            usd, seen = self.prices.usd(floor, sym) if floor else None, self.db.setting(f"moved?|{slug}") == "1"
            if not usd:
                continue
            if abs(usd / old - 1) < MOVE:
                if seen:
                    self.db.set(f"moved?|{slug}", 0)
            elif not seen:
                self.db.set(f"moved?|{slug}", 1)
                self.db.set(f"look|{slug}", now + 60)
            elif self.tell_move(slug, n, old, usd, now - ts):
                self.db.set(f"moved?|{slug}", 0)
                self.db.q("INSERT OR REPLACE INTO floors VALUES(?,?,?)", (slug, usd, now))

    def watch_floors(self):
        """Checks the price of everything you hold once a day, a few at a time."""
        now = int(time.time())
        rows = self.db.q("SELECT m.slug, m.n, f.usd, f.ts FROM mine m LEFT JOIN floors f ON f.slug=m.slug "
                         "WHERE f.ts IS NULL OR f.ts<? ORDER BY COALESCE(f.ts, 0) LIMIT 4", (now - 86400,))
        for slug, n, old, ts in rows:
            try:
                floor, sym, _ = self.sea.stats(slug)
            except ApiError as e:
                if e.status not in (400, 404):
                    raise
                floor, sym = 0, ""
            usd = self.prices.usd(floor, sym) if floor else 0
            if usd is None and sym.upper() in COINS:    # CoinGecko did not answer, later
                continue
            usd = usd or 0
            # Only when comparing yesterday with today, and only for real money.
            if old and usd and now - ts < 3 * 86400 and max(old, usd) * n >= 5 and abs(usd / old - 1) >= MOVE:
                if not self.tell_move(slug, n, old, usd, now - ts):
                    return
            self.db.q("INSERT OR REPLACE INTO floors VALUES(?,?,?)", (slug, usd, now))

    def refresh_mine(self):
        """What your own public wallets hold, every 6 hours."""
        if time.time() - float(self.db.setting("mine_at", 0)) < 6 * 3600:
            return
        self.db.set("mine_at", int(time.time() - 5.5 * 3600))     # if it fails, again in half an hour
        name = self.db.setting("me", ME)
        if not name:
            return
        addr, _ = self.sea.resolve(name)
        have = defaultdict(int)
        every = {addr, *self.sea.linked(name), *self.my_extra()}
        for w in every:
            for chain in MY_CHAINS if ADDR.match(w) else []:
                try:
                    for slug, n in self.sea.holdings(chain, w).items():
                        have[slug] += n
                except ApiError as e:
                    if e.status not in (400, 404):
                        raise
                    log.warning("your NFTs on %s: %s", chain, e)
        self.db.set("my_wallets", ",".join(sorted(w for w in every | set(self.my_extra()) if ADDR.match(w))))
        self.db.q("DELETE FROM mine")
        for slug, n in have.items():
            self.db.q("INSERT INTO mine VALUES(?,?)", (slug, n))
        self.db.set("mine_at", int(time.time()))

    # ---------- journal ----------
    def note(self, chain, slug, wallet, label, floor, fee):
        """Saves the verdict and the floor at that moment. Same verdict, same collection: once in 24 hours."""
        now = int(time.time())
        if not self.db.q("SELECT 1 FROM notes WHERE chain=? AND slug=? AND icon=? AND ts>?", (chain, slug, self.icon, now - 86400)):
            self.db.q("INSERT INTO notes(ts, chain, slug, address, label, icon, floor, fee) VALUES(?,?,?,?,?,?,?,?)",
                      (now, chain, slug, wallet, label, self.icon, floor, fee))

    def follow_up(self):
        """Checks the floor again after 1, 3 and 7 days. -1 = missed it, not counted."""
        now, floors = time.time(), {}
        for days in (1, 3, 7):
            for i, ts, slug in self.db.q(f"SELECT id, ts, slug FROM notes WHERE d{days} IS NULL AND ts<=? ORDER BY ts LIMIT 10",
                                         (int(now) - days * 86400,)):
                if now - ts - days * 86400 > 12 * 3600:     # the Pi was off, the price is no longer from that day
                    value = -1
                else:
                    if slug not in floors:
                        try:
                            floor, sym, _ = self.sea.stats(slug)
                        except ApiError as e:
                            if e.status not in (400, 404):
                                raise
                            floor, sym = 0, ""
                        floors[slug] = (self.prices.usd(floor, sym) if floor else -1)
                    value = floors[slug]
                    if value is None:       # no exchange rate now, next round
                        continue
                self.db.q(f"UPDATE notes SET d{days}=? WHERE id=?", (value, i))

    @staticmethod
    def tally(rows):
        """[(floor then, fee, floor after)] -> (count, in profit, median result after fees)"""
        got = [after * (1 - fee / 100) / then - 1 for then, fee, after in rows if then and after is not None and after >= 0]
        return (len(got), sum(g > 0 for g in got), statistics.median(got)) if got else (0, 0, 0)

    def c_notes(self, _=""):
        notes = self.db.q("SELECT icon, label, slug, ts, floor, fee, d1, d3, d7 FROM notes ORDER BY ts DESC")
        if not notes:
            return T("📝 Δεν έχω αποτελέσματα ακόμη. Κάθε φορά που σου λέω 👍 👀 ή ✋, κρατάω την τιμή και μετά κοιτάω αν είχα δίκιο.", "📝 No results yet. Every time I say 👍 👀 or ✋ I save the price, then check if I was right.")
        out = [T("📝 <b>Είχα δίκιο;</b>", "📝 <b>Was I right?</b>"), T(f"Κράτησα {len(notes)} συμβουλές. Αν αγόραζες κάθε φορά το φθηνότερο:", f"{len(notes)} calls saved. If you had bought the cheapest each time:"), ""]
        names, counted = {"👍": T("Αξίζει να το δεις", "Worth a look"), "👀": T("Περίμενε", "Wait"), "✋": T("Άσ' το", "Skip"), "👛": T("Ακριβό για σένα", "Over budget")}, 0
        for icon, name in names.items():
            bits = []
            for col, d in ((6, 1), (7, 3), (8, 7)):
                n, won, mid = self.tally([(x[4], x[5], x[col]) for x in notes if x[0] == icon])
                if n:
                    bits.append(T(f"μετά από {d} μέρες: {won} στις {n} με κέρδος, συνήθως {mid:+.0%}", f"after {d} days: {won} of {n} in profit, typically {mid:+.0%}"))
                counted += n if d == 3 else 0
            if any(x[0] == icon for x in notes):
                out.append(f"{icon} {name}\n   " + ("\n   ".join(bits) or T("περιμένω να περάσει 1 μέρα", "waiting for 1 day to pass")))
        people = defaultdict(list)
        for x in notes:
            people[x[1]].append((x[4], x[5], x[7]))
        rank = sorted(((self.tally(v), k) for k, v in people.items()), key=lambda t: -t[0][2])
        rank = [(t, k) for t, k in rank if t[0] >= 3]
        if rank:
            out += ["", T("<b>Ποιος trader τα πάει καλά (σε 3 μέρες)</b>", "<b>Best traders to follow (3 days)</b>")]
            out += [f"{'🟢' if t[2] > 0 else '🔴'} {esc(k)}: " + T(f"{t[1]} στις {t[0]} με κέρδος, συνήθως {t[2]:+.0%}", f"{t[1]} of {t[0]} in profit, typically {t[2]:+.0%}") for t, k in rank[:10]]
        out += ["", T("<b>Οι τελευταίες συμβουλές</b>", "<b>Latest calls</b>")]
        for icon, label, slug, ts, floor, fee, d1, d3, d7 in notes[:6]:
            now = next((v for v in (d7, d3, d1) if v is not None and v >= 0), None)
            out.append(f"{icon} {time.strftime('%d/%m', time.localtime(ts))} {coll_link(slug)} ({esc(label)}): {money(floor)}"
                       + (f" → {money(now)}" if now is not None else ""))
        out += ["", T("<b>Οι δικές σου αγορές</b>", "<b>My own trades</b>")] + self.my_result()
        if counted < 20:
            out += ["", T(f"Μόνο {counted} έχουν κλείσει 3 μέρες. Κάτω από 20 μπορεί να είναι τύχη.", f"Only {counted} are 3 days old. Under 20 it can be luck.")]
        out += ["", T("Χωρίς gas. Η τιμή δεν είναι σίγουρη πώληση, μπορεί να μη βρεις αγοραστή.", "Gas not included. A listed price is not a guaranteed sale.")]
        return "\n".join(out)

    def bridge_cost(self, chain, ts, price, mine):
        """OpenSea can pay for an NFT with money you have on another chain. Gives back what that added, None if not found."""
        found = []
        for other in self.chain.RPC:
            if other == chain:
                continue
            try:
                found += [self.prices.usd(n, sym) for n, sym in self.chain.sent_to_bridge(other, ts, mine)]
            except (ApiError, KeyError, TypeError, ValueError) as e:
                log.info("bridge on %s: %s", other, e)
        fits = [p - price for p in found if p and price * .98 <= p <= price * 1.6 + 3]
        return max(0, min(fits)) if fits else None

    def cost(self, i, chain, slug, token, side, usd, ts):
        """(gas, fees) in $ for one trade. None if it cannot be told yet."""
        tx, mine = next((x for x in i.split("|") if re.fullmatch(r"0x[0-9a-fA-F]{64}", x)), ""), set(self.my_addresses())
        if not tx or chain not in self.chain.RPC:
            return None
        if (chain, tx) not in self.bills:
            if len(self.bills) > 50:
                self.bills.clear()
            got = self.chain.bill(chain, tx, mine)
            if not got:
                return None
            self.bills[(chain, tx)] = got
        b = self.bills[(chain, tx)]
        gas = self.prices.usd(b["gas"], self.chain.COIN.get(chain, "ETH")) if b else None
        if gas is None:
            return None
        if side == "buy" and not b["own"] and token in b["listed"]:       # bought for you by a bridge
            if b.get("bridge") is None:
                b["bridge"] = self.bridge_cost(chain, ts, self.prices.usd(b["spent"], self.chain.COIN.get(chain, "ETH")) or (usd or 0) * b["items"], mine)
            gas = b["bridge"]
            if gas is None:
                return None
        cut = 0
        if side == "sell" and usd:
            through_token = i.count("|") == 4       # sold as a token, no marketplace in between
            cut = usd * (b["cuts"][token] if token in b["cuts"] else 0 if through_token else self.all_fees(slug))
        return gas / b["items"], cut

    def fill_costs(self):
        """Reads the gas and fees of trades that do not have them yet, a few at a time."""
        now = int(time.time())
        rows = self.db.q("SELECT t.id, t.chain, t.slug, t.token, t.side, t.usd, t.ts FROM trades t LEFT JOIN costs c ON c.id=t.id WHERE c.id IS NULL ORDER BY t.ts DESC")
        left = 6
        for i, chain, slug, token, side, usd, ts in rows:
            tries, at = (int(x) for x in (self.db.setting(f"cost|{i}") or "0,0").split(","))
            if left == 0 or tries >= 5 or now - at < 600 * tries:
                continue
            left -= 1
            self.db.set(f"cost|{i}", f"{tries + 1},{now}")
            try:
                got = self.cost(i, chain, slug, token, side, usd, ts)
                if side == "buy" and self.db.setting(f"fee|{slug}") is None:
                    self.db.set(f"fee|{slug}", self.all_fees(slug))
            except ApiError as e:
                log.warning("cost of %s: %s", slug, e)
                continue
            if got:
                self.db.q("INSERT OR REPLACE INTO costs VALUES(?,?,?)", (i, *got))

    def read_past(self):
        """Once: what you bought before this bot started and have not sold, from your OpenSea history."""
        mine = self.my_addresses()
        if self.db.setting("past") or not mine or self.db.setting("one_call") is None or time.time() < float(self.db.setting("past_at", 0)):
            return
        self.db.set("past_at", int(time.time() + 1800))         # if it fails, again in half an hour
        known, held, found = {i for (i,) in self.db.q("SELECT id FROM trades")}, defaultdict(list), {}
        for w in mine:
            for c in [""] if self.db.setting("one_call") == "1" else MY_CHAINS:
                try:
                    evs, _ = self.sea.events(f"/events/accounts/{w}", ([("chain", c)] if c else []) + [("event_type", "sale"), ("limit", 200)], pages=25)
                except ApiError as e:
                    if e.status not in (400, 404):
                        raise
                    continue
                for ev in evs:
                    e = parse(ev, w, ev.get("chain") or c or "ethereum", self.prices)
                    if e and e["kind"] in ("buy", "sell") and e["id"] not in known:
                        found[e["id"]] = e
        for e in sorted(found.values(), key=lambda e: e["ts"]):
            if e["kind"] == "buy":
                held[(e["chain"], e["token"])].append(e)
            elif held[(e["chain"], e["token"])]:
                held[(e["chain"], e["token"])].pop(0)
        for e in (e for h in held.values() for e in h):
            self.db.q("INSERT OR IGNORE INTO past(id, ts, chain, slug, token, amount, symbol, tx) VALUES(?,?,?,?,?,?,?,?)",
                      (e["id"], e["ts"], e["chain"], e["slug"], e["token"], e["amount"], e["symbol"], e["tx"]))
        self.db.set("past", 1)

    def fill_past(self):
        """Puts a dollar price on one old buy at a time, the collections worth most first."""
        r = self.db.q("SELECT p.id, p.ts, p.chain, p.slug, p.amount, p.symbol, p.tx, p.tries FROM past p JOIN mine m ON m.slug=p.slug LEFT JOIN floors f ON f.slug=p.slug "
                      "WHERE p.usd IS NULL AND p.tries<4 ORDER BY p.tries, COALESCE(f.usd, 0)*m.n DESC LIMIT 1")
        if not r or time.time() - self.past_at < 15:
            return
        self.past_at = time.time()
        i, ts, chain, _, amount, sym, tx, tries = r[0]
        self.db.q("UPDATE past SET tries=? WHERE id=?", (tries + 1, i))
        usd, gas = self.prices.usd_then(amount, sym, ts), 0
        if usd is None:
            return
        try:
            b = self.chain.bill(chain, tx, set(self.my_addresses())) if chain in self.chain.RPC else None
            gas = (self.prices.usd_then(b["gas"], self.chain.COIN.get(chain, "ETH"), ts) or 0) / b["items"] if b else 0
        except ApiError as e:
            log.info("old gas on %s: %s", chain, e)
        self.db.q("UPDATE past SET usd=?, gas=? WHERE id=?", (usd, gas, i))

    def old_buys(self):
        return self.db.q("SELECT id, chain, slug, token, 'buy', usd, ts, NULL, gas, NULL FROM past WHERE usd IS NOT NULL ORDER BY ts")

    def price(self, slug, fresh=1800):
        """(cheapest price, best offer, fees) in $, read again only if older than `fresh` seconds"""
        r = self.db.q("SELECT low, bid, ts FROM prices WHERE slug=?", (slug,))
        if self.db.setting(f"fee|{slug}") is None:
            self.db.set(f"fee|{slug}", self.all_fees(slug))
        fee = float(self.db.setting(f"fee|{slug}"))
        if r and time.time() - r[0][2] < fresh:
            return r[0][0], r[0][1], fee
        floor, sym, _ = self.sea.stats(slug)
        low, bid = self.prices.usd(floor, sym) if floor else None, self.sea.best_offer(slug, self.prices)[0]
        self.db.q("INSERT OR REPLACE INTO prices VALUES(?,?,?,?)", (slug, low, bid, int(time.time())))
        return low, bid, fee

    def positions(self):
        """{collection: (how many you hold with a known cost, what they cost with gas)}"""
        rows, _, held = self.book()
        rows = rows + self.old_buys()[::-1]
        have, out = dict(self.db.q("SELECT slug, n FROM mine")), {}
        for r in rows:
            if r[0] in held and r[5] is not None and have.get(r[2]):
                n, paid = out.get(r[2], (0, 0))
                if n < have[r[2]]:
                    out[r[2]] = n + 1, paid + r[5] + (r[8] or 0)
        return out

    def if_sold(self, slug, n, paid=None, fresh=1800):
        """What you would get now, after fees: lines for the best offer and for the cheapest price"""
        low, bid, fee = self.price(slug, fresh)
        out = []
        for usd, name in ((bid, T("Καλύτερη προσφορά", "Best offer")), (low, T("Φθηνότερο προς πώληση", "Cheapest on sale"))):
            if usd:
                net = usd * (1 - fee)
                out.append(f"{name} {money(usd)}: " + T("παίρνεις", "you get") + f" {money(net)}" + (T(" το ένα", " each") if n > 1 else "") + (f", {self.signed(net * n - paid)}" if paid is not None else ""))
        return out if bid else [T("Καμία προσφορά τώρα.", "No offers right now.")] + out

    def c_today(self, _):
        """What you bought and sold today, and where everything stands right now."""
        if not self.my_addresses():
            return self.c_me("")
        try:
            self.scan_mine(now_please=True)
            self.fill_costs()
        except ApiError as e:
            log.warning("today: %s", e)
        rows, paid, _ = self.book()
        d = datetime.now()
        since = int(datetime(d.year, d.month, d.day).timestamp())
        day, pos = [r for r in rows if r[6] >= since], self.positions()
        out = [T("📅 <b>Σήμερα</b>", "📅 <b>Today</b>")]
        for side in ("buy", "sell"):
            by = defaultdict(list)
            for r in day:
                if r[4] == side:
                    by[r[2]].append(r)
            if not by:
                out.append(T("Δεν αγόρασες τίποτα.", "You bought nothing.") if side == "buy" else T("Δεν πούλησες τίποτα.", "You sold nothing."))
                continue
            total = gain = 0
            lines = []
            for slug, rs in by.items():
                usd, gas, fees = (sum(r[k] or 0 for r in rs) for k in (5, 8, 9))
                net = usd + gas if side == "buy" else usd - fees - gas
                total += net
                lines.append(f"{'🟢' if side == 'buy' else '🔴'} {coll_link(slug)} ×{len(rs)}: {money(net)}" + (T(" (λείπουν fees)", " (some fees missing)") if any(r[8] is None for r in rs) else ""))
                if side == "sell":
                    if all(paid.get(r[0]) is not None for r in rs):
                        won = net - sum(paid[r[0]] for r in rs)
                        gain += won
                        lines[-1] += f", {self.signed(won)}"
                    else:
                        lines[-1] += T(", δεν ξέρω τι είχες δώσει", ", cost unknown")
            out += lines + [T(f"<b>Έδωσες {money(total)}</b> με τα fees", f"<b>You spent {money(total)}</b> with fees") if side == "buy" else
                            T(f"<b>Πήρες {money(total)}</b> μετά τα fees", f"<b>You got {money(total)}</b> after fees") + f", {self.signed(gain)}"]
        now, sums, none, old = [], [0, 0, 0], 0, 0
        for slug, (n, cost) in sorted(pos.items(), key=lambda x: -x[1][1])[:15]:
            try:
                low, bid, fee = self.price(slug, 600 if any(r[2] == slug for r in day) else 3600)
            except ApiError as e:
                log.warning("today %s: %s", slug, e)
                old += 1
                continue
            sums[0], none = sums[0] + cost, none + (not bid)
            sums[1] += (bid or 0) * (1 - fee) * n
            sums[2] += (low or 0) * (1 - fee) * n
            if any(r[2] == slug and r[4] == "buy" for r in day):
                now += ["", f"<b>{esc(slug)}</b> ×{n}, " + T("έδωσες", "you paid") + f" {money(cost)}"] + ["   " + x for x in self.if_sold(slug, n, cost, 3600)]
        if now:
            out += ["", T("<b>Αν πουλούσες τώρα τα σημερινά</b>", "<b>If you sold today's buys now</b>")] + now[1:]
        if sums[0]:
            out += ["", T(f"<b>Όλα όσα έχεις και ξέρω τι έδωσες</b> ({money(sums[0])})", f"<b>Everything you hold that I know the cost of</b> ({money(sums[0])})"),
                    T("Στις καλύτερες προσφορές", "At the best offers") + f": {money(sums[1])}, {self.signed(sums[1] - sums[0])}" + (T(f" ({none} χωρίς προσφορά)", f" ({none} with no offer)") if none else ""),
                    T("Στις φθηνότερες τιμές", "At the cheapest prices") + f": {money(sums[2])}, {self.signed(sums[2] - sums[0])}",
                    "", T("Οι προσφορές είναι λεφτά που παίρνεις αμέσως, αλλά μία προσφορά μπορεί να μην καλύπτει όλα σου τα NFT. Στη φθηνότερη τιμή θέλει να βρεθεί αγοραστής.",
                          "An offer is money you can take now, but one offer may not cover all your NFTs. At the cheapest price you still need a buyer.")]
        if old:
            out.append(T(f"Δεν μπόρεσα να διαβάσω τιμή σε {old}.", f"Could not read the price of {old}."))
        return "\n".join(out)

    def c_moves(self, _):
        """Everything your traders did in 3 days with collections you hold."""
        moves = []
        for slug, chain in self.db.q("SELECT DISTINCT e.slug, e.chain FROM events e JOIN mine m ON m.slug=e.slug "
                                     "WHERE e.ts>=? AND e.kind IN ('buy','sell')", (int(time.time()) - WINDOW,)):
            buy, sell = self.people(chain, slug, "buy"), self.people(chain, slug, "sell")
            moves.append((sell, buy, "\n   ".join([("⚠️ " if sell else "• ") + coll_link(slug)] + self.doers(chain, slug, "sell") + self.doers(chain, slug, "buy"))))
        return "\n".join([T("👀 <b>Τι κάνουν οι traders σου σε όσα έχεις (3 μέρες)</b>", "👀 <b>What my traders do with what I hold (3 days)</b>")]
                         + ([t for _, _, t in sorted(moves, reverse=True)[:12]] or [T("Τίποτα.", "Nothing.")]))

    def book(self):
        """Every trade with its costs, newest first, and {sale: what you had paid for it, gas included}"""
        rows = self.db.q("SELECT t.id, t.chain, t.slug, t.token, t.side, t.usd, t.ts, t.note, c.gas, c.cut FROM trades t LEFT JOIN costs c ON c.id=t.id ORDER BY t.ts")
        held, paid = defaultdict(list), {}
        for i, chain, _, token, _, usd, _, _, gas, _ in self.old_buys():
            held[(chain, token)].append((i, usd + (gas or 0)))
        for i, chain, _, token, side, usd, _, _, gas, _ in rows:
            if side == "buy":
                held[(chain, token)].append((i, None if usd is None else usd + (gas or 0)))
            elif held[(chain, token)]:
                paid[i] = held[(chain, token)].pop(0)[1]
        return rows[::-1], paid, {i for h in held.values() for i, _ in h}

    @staticmethod
    def signed(x):
        return ("📈 +" if x >= 0 else "📉 -") + money(abs(x))

    def my_last(self):
        """Your last moves. Many of the same collection within a day are one line."""
        rows, paid, held = self.book()
        groups = []
        for r in rows:
            g = next((g for g in groups if (g[0][2], g[0][4]) == (r[2], r[4]) and g[0][6] - r[6] < 86400), None)
            if g:
                g.append(r)
            elif len(groups) < 6:
                groups.append([r])
        out = []
        for g in groups:
            _, _, slug, token, side, _, ts, _, _, _ = g[0]
            usd, gas, cut = sum(r[5] or 0 for r in g), sum(r[8] or 0 for r in g), sum(r[9] or 0 for r in g)
            blank = any(r[8] is None for r in g)
            burnt = "?" if all(r[8] is None for r in g) else money(gas)
            name = coll_link(slug) + (f" ×{len(g)}" if len(g) > 1 else f" #{esc(token.split('/')[-1])}")
            wait = T(" (δεν έχω διαβάσει όλα τα fees)", " (some fees not read yet)") if blank else ""
            if side == "buy":
                out.append(f"🟢 {name}: <b>{money(usd + gas)}</b> " + (T("πριν τα fees", "before fees") if burnt == "?" else T("με τα fees", "with fees")) + f", {ago(ts)}\n   {money(usd)} + {burnt} gas" + wait)
                fee = self.db.setting(f"fee|{slug}")
                if fee is not None and all(r[0] in held and r[5] is not None for r in g):
                    each = money((usd + gas) / len(g) / (1 - float(fee)))
                    out[-1] += T(f"\n   Στα ίσα αν πουλήσεις πάνω από {each}" + (" το ένα" if len(g) > 1 else ""), f"\n   Break even above {each}" + (" each" if len(g) > 1 else ""))
            else:
                net = usd - cut - gas
                out.append(f"🔴 {name}: " + T("πήρες", "you got") + f" <b>{money(net)}</b>, {ago(ts)}\n   {money(usd)} - {'?' if burnt == '?' else money(cut)} fees - {burnt} gas" + wait)
                if all(paid.get(r[0]) is not None and r[5] is not None for r in g):
                    was = sum(paid[r[0]] for r in g)
                    out[-1] += "\n   " + T("Είχες δώσει", "You had paid") + f" {money(was)}: <b>{self.signed(net - was)}</b>"
        return out

    def my_result(self):
        rows, paid, _ = self.book()
        buys = [r for r in rows if r[4] == "buy"]
        if not buys:
            return [T("Καμία αγορά σου από τότε που ξεκίνησα. Θα τις βλέπω μόνος μου.", "No buys since I started. I will spot them on my own.")]
        noted, spent = sum(r[7] is not None for r in buys), sum((r[5] or 0) + (r[8] or 0) for r in buys)
        out = [T(many(len(buys), "αγορά", "αγορές") + f", {money(spent)} με τα fees, {'η' if noted == 1 else 'οι'} {noted} αφού σου είχα γράψει για τη συλλογή",
                 many(len(buys), "buy", "buys") + f", {money(spent)} with fees, {noted} after a call from me")]
        gains = [r[5] - (r[9] or 0) - (r[8] or 0) - paid[r[0]] for r in rows if r[5] is not None and paid.get(r[0]) is not None]
        if gains:
            wins, gain = sum(g > 0 for g in gains), sum(gains)
            out.append(T(f"Πούλησες {len(gains)}, τα {wins} με κέρδος. Σύνολο", f"Sold {len(gains)}, {wins} in profit. Total") + f" {self.signed(gain)}" + T(" μετά τα fees", " after fees"))
        blank = sum(r[8] is None for r in rows)
        if blank:
            out.append(T(f"Σε {blank} κινήσεις δεν ξέρω ακόμη τα fees, οπότε το σύνολο θα αλλάξει λίγο.", f"I do not have the fees of {blank} trades yet, so the total will change a little."))
        return out

    def digest(self):
        try:
            now = datetime.now(ZoneInfo("Europe/Athens"))
        except Exception:
            now = datetime.now()
        day = now.strftime("%Y-%m-%d")
        if now.hour >= DIGEST_HOUR and self.db.setting("digest") != day and self.tg.send(self.ideas(), silent=True):
            self.db.set("digest", day)
            if now.weekday() == 6:      # Sunday: the week's results too
                self.tg.send(self.c_notes(), silent=True)

    def agreement(self, wallet, chain, kind, slug):
        """How many people made the same move in 72 hours. Speaks only when the number grows."""
        since = int(time.time()) - WINDOW
        rows = self.db.q("SELECT DISTINCT COALESCE(w.grp, w.address) FROM events e JOIN wallets w ON w.address=e.address "
                         "WHERE e.kind=? AND e.slug=? AND e.chain=? AND e.ts>=?", (kind, slug, chain, since))
        me = self.db.q("SELECT COALESCE(grp, address) FROM wallets WHERE address=?", (wallet,))
        n = len({x[0] for x in rows} | {x[0] for x in me})
        key = f"{kind}|{chain}|{slug}"
        told = self.db.q("SELECT n FROM agreed WHERE k=? AND ts>=?", (key, since))
        return (key, n) if n >= 2 and n > (told[0][0] if told else 1) else None

    def track(self, addr, label, grp=None):
        try:
            x = self.sea.x_handle(addr)
        except ApiError as e:
            log.warning("X %s: %s", label, e)
            x = None
        self.db.q("INSERT OR IGNORE INTO wallets(address, label, grp, x) VALUES(?,?,?,?)", (addr, label, grp, x))
        # If it was already in as someone's second wallet, it gets its own name.
        self.db.q("UPDATE wallets SET label=?, main=NULL, x=COALESCE(?, x), grp=COALESCE(?, grp) WHERE address=?", (label, x, grp, addr))
        self.link(addr, label)
        return x

    def link(self, addr, label):
        """Adds the other public wallets of the same profile, as one person."""
        try:
            more = [w for w in self.sea.linked(addr) if w != addr]
        except ApiError as e:
            log.warning("wallets of %s: %s", label, e)
            return
        grp, x = self.db.q("SELECT COALESCE(grp, address), x FROM wallets WHERE address=?", (addr,))[0]
        for w in more:
            self.db.q("INSERT OR IGNORE INTO wallets(address, label, grp, x, main) VALUES(?,?,?,?,?)", (w, label, grp, x, addr))

    def poll_swaps(self, wallet, label):
        acts, new = self.sea.swaps(wallet), []
        first = not self.db.q("SELECT 1 FROM cursors WHERE address=? AND chain='swaps'", (wallet,))
        for a in acts:
            src, dst = a.get("from_token") or {}, a.get("to_token") or {}
            if a.get("type") != "swap" or not src or not dst:
                continue
            key = "|".join([wallet, a.get("chain") or "", a.get("transaction_hash") or "",
                            src.get("address") or "", dst.get("address") or ""])
            if not self.db.q("SELECT 1 FROM swaps WHERE id=?", (key,)):
                new.append((key, a, src, dst))
        for key, a, src, dst in reversed(new):
            when = float(a.get("timestamp") or 0)
            when = when / 1000 if when > 1e11 else when     # seconds or milliseconds
            if not first and not (when and when < time.time() - STALE):
                text = self.swap_text(wallet, label, a, src, dst)
                if text and not self.tg.send(text, silent=self.db.setting("sound", "signals") != "all"):
                    raise ApiError(-1, "Telegram: message not sent")
            self.db.q("INSERT OR IGNORE INTO swaps VALUES(?,?)", (key, wallet))
        self.db.q("INSERT OR REPLACE INTO cursors VALUES(?,'swaps',?)", (wallet, int(time.time())))

    def swap_text(self, wallet, label, a, src, dst):
        try:
            usd = max(float(src.get("amount_usd") or 0), float(dst.get("amount_usd") or 0))
        except ValueError:
            usd = 0
        if usd < MIN_SWAP:
            return None
        s1, s2 = self.token_name(src, a), self.token_name(dst, a)
        base = STABLE | set(COINS)
        in1, in2 = s1.upper() in base, s2.upper() in base
        if in1 and in2:          # ETH <-> USDC says nothing
            return None
        head = T("🟢 Αγόρασε token", "🟢 Bought a token") if in1 else T("🔴 Πούλησε token", "🔴 Sold a token") if in2 else T("🔄 Άλλαξε token", "🔄 Swapped tokens")
        main = src if in2 else dst
        chain = main.get("chain") or a.get("chain") or ""
        return (f"<b>{head}</b>: {self.who(wallet, label)}\n{amount(src.get('amount_token'))} {esc(s1)} → "
                f"{amount(dst.get('amount_token'))} {esc(s2)} ({esc(chain)})\n💵 {money(usd)} · "
                f'<a href="https://opensea.io/token/{esc(chain)}/{esc(main.get("address") or "")}">token</a>')

    def token_name(self, t, a):
        addr, chain = (t.get("address") or "").lower(), t.get("chain") or a.get("chain") or ""
        if addr in ("", ZERO, "0x" + "e" * 40):
            return {"ape_chain": "APE", "hyperevm": "HYPE", "monad": "MON", "bsc": "BNB", "polygon": "POL"}.get(chain, "ETH")
        if (chain, addr) not in self.symbols:
            try:
                self.symbols[(chain, addr)] = self.sea.symbol(chain, addr) or addr[:8]
            except ApiError:
                return addr[:8]
        return self.symbols[(chain, addr)]

    def due(self, wallet, chain):
        """Active ones are checked every time, quiet ones less often, depending on how many wallets there are."""
        c = self.db.q("SELECT ts FROM cursors WHERE address=? AND chain=?", (wallet, chain))
        if not c:
            return True
        age, recent = time.time() - c[0][0], int(time.time() - 3 * 86400)
        if chain == "swaps":
            live = self.db.q("SELECT 1 FROM events WHERE address=? AND ts>? LIMIT 1", (wallet, recent))
            wait = 2 * POLL
        elif chain == "*":
            return age >= self.fast() - 10
        elif self.off.get((wallet, "*"), 0) < time.time():
            return age >= 7200      # one call covers every chain, this only double checks
        else:
            live = self.db.q("SELECT 1 FROM events WHERE address=? AND chain=? AND ts>? LIMIT 1", (wallet, chain, recent))
            wait = POLL
        return age >= (wait if live else self.quiet()) - 30

    def fast(self):
        """Seconds between two looks at the same wallet: a minute, more when you follow many."""
        return max(60, len(self.wallets()) * 3600 / (MAX_PER_HOUR * .6))

    def quiet(self):
        return max(900, len(self.wallets()) * (len(CHAINS) + 1) * 3600 / (MAX_PER_HOUR * .45))

    def seed(self):
        if self.db.setting("seeded5"):
            return
        for name, grp in SEED:
            try:
                addr, user = self.sea.find(name)
                boss = self.sea.find(grp)[0] if grp else None
            except ApiError as e:
                if e.status != 404:
                    raise
                log.warning("no longer exists: %s", name)     # changed name, does not block the others
                continue
            if ADDR.match(addr):
                self.track(addr, user if user and not ADDR.match(user.lower()) else name[:10], boss)
        self.relink()
        self.db.set("seeded5", 1)
        if not self.wallets():
            self.tg.send(T("Ξεκίνησα! Πάτα ⚙️ Ρυθμίσεις και ➕ για να μου πεις ποιους να βλέπω.", "Started! Tap ⚙️ Settings, then ➕ to tell me who to watch."), kb=self.keyboard())
            return
        self.tg.send(T("Ξεκίνησα! Βλέπω: ", "Started! Watching: ") + ", ".join(esc(l) for l in dict.fromkeys(l for _, l in self.wallets()))
                     , kb=self.keyboard())

    def drop(self, main):
        for (addr,) in self.db.q("SELECT address FROM wallets WHERE address=? OR main=?", (main, main)):
            for t in ("wallets", "cursors", "events", "sweeps", "swaps"):
                self.db.q(f"DELETE FROM {t} WHERE address=?", (addr,))

    def relink(self):
        """Once a day, in case they linked a new wallet."""
        if time.time() - float(self.db.setting("linked_at", 0)) < 86400:
            return
        self.db.set("linked_at", int(time.time()))
        for addr, label in self.db.q("SELECT address, label FROM wallets WHERE main IS NULL"):
            self.link(addr, label)

    def paused(self):
        return float(self.db.setting("pause", 0)) > time.time()

    def cycle(self):
        if self.paused():
            return
        errors = []
        try:
            self.seed()
        except ApiError as e:
            errors.append(str(e))
        extra = 0
        for look in (["*"], ["swaps"] + CHAINS):        # everybody's moves first, the slow checks a few at a time
            for wallet, label, chain in [(w, l, c) for w, l in self.wallets() for c in look]:
                if self.paused():
                    return
                try:
                    if self.off.get((wallet, chain), 0) > time.time() or not self.due(wallet, chain):
                        continue
                    if chain != "*" and self.off.get((wallet, "*"), 0) < time.time():
                        extra += 1
                        if extra > 4:
                            break
                    if chain == "swaps":
                        self.poll_swaps(wallet, label)
                    else:
                        self.poll_one(wallet, label, chain)
                except ApiError as e:
                    log.warning("%s/%s: %s", label, chain, e)
                    if e.status in (400, 404):      # not accepted: again tomorrow, without affecting the rest
                        self.off[(wallet, chain)] = time.time() + (3600 if chain == "*" else 86400)
                        if chain == "*":
                            continue
                        if chain not in self.told and self.tg.send(
                                T(f"ℹ️ Το OpenSea δεν μου δίνει κινήσεις του {esc(label)} στο {esc(chain)} ({e.status}). Ξαναδοκιμάζω αύριο.", f"ℹ️ OpenSea has no {esc(chain)} activity for {esc(label)} ({e.status}). Trying again tomorrow."), silent=True):
                            self.told.add(chain)
                        continue
                    errors.append(f"{chain}: {e}")
                except Exception:
                    log.exception("%s/%s", label, chain)
                    errors.append(f"{chain}: unexpected error (see the log)")
        for job in (self.relink, self.watch_floors, self.follow_up, self.digest, self.prune):
            try:
                job()
            except Exception as e:      # does not stop the polling
                log.warning("%s: %s", job.__name__, e)
        self.errors = sorted(set(errors))
        if errors:
            self.fails += 1
            if self.fails >= 3 and not self.warned:
                hint = T("\nΤο OpenSea key δεν ισχύει ή έληξε.", "\nThe OpenSea key is invalid or expired.") if any("401" in e or "403" in e for e in errors) else ""
                self.warned = self.tg.send(T("⚠️ Χάνω κινήσεις: ", "⚠️ Missing activity: ") + esc("; ".join(self.errors[:5])) + hint)
        else:
            if self.warned:
                self.tg.send(T("✅ Όλα δουλεύουν πάλι.", "✅ All working again."))
            self.fails, self.warned, self.last_ok = 0, False, time.time()

    def prune(self):
        """Keep 6 months, so the SD card does not fill up."""
        if time.time() - float(self.db.setting("pruned", 0)) > 86400:
            self.db.q("DELETE FROM events WHERE ts<?", (int(time.time()) - 180 * 86400,))
            self.db.set("pruned", int(time.time()))

    def watch(self):
        self.sea.calm = True
        while True:
            start = time.time()
            try:
                self.cycle()
            except Exception:
                log.exception("cycle")
            time.sleep(max(5, self.fast() - (time.time() - start)))

    # ---------- your own moves, right away ----------
    def mine_loop(self):
        """A thread of its own: it does not wait for the traders to be polled."""
        while True:
            try:
                if not self.paused() and self.db.setting("me", ME):
                    self.refresh_mine()
                    self.not_traders()
                    self.scan_mine()
                    self.fill_costs()
                    self.read_past()
                    self.fill_past()
                    self.scan_offers()
                    self.watch_buys()
                    self.watch_best()
                    self.watch_names()
            except ApiError as e:
                log.warning("mine: %s", e)
                time.sleep(45)
            except Exception:
                log.exception("mine")
                time.sleep(45)
            time.sleep(10)

    def my_addresses(self):
        return [w for w in (self.db.setting("my_wallets") or "").split(",") if w]

    def my_extra(self):
        """Wallets you said are yours, on top of your OpenSea profile."""
        return [w for w in (self.db.setting("my_extra") or "").split(",") if w]

    def not_traders(self):
        """Your own wallets do not belong on the traders list."""
        mine = set(self.my_addresses())
        rows = [(a, l) for a, l, m in self.db.q("SELECT address, label, main FROM wallets") if a in mine and (m is None or m in mine)]
        for a, _ in rows:
            self.drop(a)
        if rows:
            self.tg.send(T("🙋 Έβγαλα από τους traders τα δικά σου wallets", "🙋 Took your own wallets off the traders list") + f" ({esc(', '.join(dict.fromkeys(l for _, l in rows)))}, {len(rows)}). "
                         + T("Τα βλέπω στα «Τα δικά μου».", "They are in My NFTs."), silent=True)

    def c_mine(self, arg):
        """This wallet is yours: watched like the rest of your own, not as a trader."""
        name = arg.split()[0].rstrip("/").split("/")[-1]
        hit = self.pick(arg) or self.pick(name)
        if hit:
            addr = self.db.q("SELECT COALESCE(main, address) FROM wallets WHERE address=?", (hit[0],))[0][0]
        else:
            try:
                addr, _ = self.sea.find(name)
            except ApiError as e:
                if not ADDR.match(name.lower()) or e.status not in (400, 404):
                    return T(f"Δεν το βρήκα ({esc(e)}).", f"Not found ({esc(e)}).")
                addr = name.lower()
        if not ADDR.match(addr):
            return T("Βλέπω μόνο διευθύνσεις 0x.", "I can only watch 0x addresses.")
        new = {addr, *(w for (w,) in self.db.q("SELECT address FROM wallets WHERE main=?", (addr,)))}
        try:
            new |= set(self.sea.linked(addr))
        except ApiError as e:
            log.warning("your wallets: %s", e)
        was = [w for w in new if self.db.q("SELECT 1 FROM wallets WHERE address=?", (w,))]
        for w in was:
            self.drop(w)            # its moves no longer count as a trader's
        add = new - set(self.my_addresses())
        if not add:
            return T("🙋 Το ξέρω ήδη ότι είναι δικό σου", "🙋 I already know it is yours") + (T(", και το έβγαλα από τους traders.", ", and I took it off the traders list.") if was else ".")
        now = int(time.time())
        for w in add:
            for c in [""] + MY_CHAINS:      # only moves from now on ring, the older ones are read silently
                self.db.set(f"moves|{w}|{c}", now)
        self.db.set("my_extra", ",".join(sorted({*self.my_extra(), *add})))
        self.db.set("my_wallets", ",".join(sorted({*self.my_addresses(), *add})))
        if not self.db.setting("me", ME):
            self.db.set("me", addr)
        for k in ("mine_at", "past_at"):
            self.db.set(k, 0)
        self.db.q("DELETE FROM settings WHERE k='past'")
        return T("🙋 Εντάξει, αυτό είναι <b>δικό σου</b>", "🙋 OK, this one is <b>yours</b>") + f"\n<code>{addr}</code>\n" + (
            T("Το έβγαλα από τους traders. ", "Took it off the traders list. ") if was else "") + T("Σε λίγα λεπτά θα φαίνεται στα «🙋 Τα δικά μου».", "It will show in 🙋 My NFTs in a few minutes.")

    def scan_mine(self, now_please=False):
        """Your buys and sells. Every minute where you are active, less often elsewhere."""
        with self.mine_lock:
            mine = self.my_addresses()
            if not mine:
                return
            if self.db.setting("one_call") is None:     # does one call cover all chains? tested on your own wallets
                got = [e.get("chain") for w in mine for e in self.sea.events(f"/events/accounts/{w}", [("event_type", "sale"), ("limit", 50)], pages=1)[0]]
                if got:
                    self.db.set("one_call", int(any(c and c != "ethereum" for c in got)))
            chains = [""] if self.db.setting("one_call") == "1" else MY_CHAINS
            now, pairs = int(time.time()), [(w, c) for w in mine for c in chains]
            hot = [(w, c) for w, c in pairs if self.db.q("SELECT 1 FROM trades WHERE id LIKE ? AND (?='' OR chain=?) AND ts>? LIMIT 1",
                                                         (w + "|%", c, c, now - 14 * 86400)) or self.db.q("SELECT 1 FROM offers WHERE wallet=? AND live=1 AND (?='' OR chain=?)", (w, c, c))]
            fast, slow = max(60, len(hot) * 24), 90 if len(pairs) <= 8 else max(600, (len(pairs) - len(hot)) * 60)
            for w, c in pairs:
                key = f"moves|{w}|{c}"
                last = int(self.db.setting(key, 0))
                if now - last < (20 if now_please and (w, c) in hot else fast if (w, c) in hot else slow):
                    continue
                try:
                    evs, _ = self.sea.events(f"/events/accounts/{w}", ([("chain", c)] if c else []) + [
                        ("event_type", "sale"), ("event_type", "transfer"), ("after", (last or now - 86400) - OVERLAP), ("limit", 200)], pages=3)
                except ApiError as e:
                    if e.status not in (400, 404):
                        raise
                    evs = []
                evs = sorted(evs, key=lambda e: e.get("event_timestamp") or 0)
                done = self.my_other(evs, w, c, mine)
                if done is None:
                    return
                seen, groups = set(), {}
                for ev in sorted(evs, key=lambda e: e.get("event_type") == "transfer"):       # sales first, their transfers say nothing new
                    chain, nft = ev.get("chain") or c or "ethereum", ev.get("nft") or {}
                    item = str(ev.get("transaction")), (nft.get("contract") or "").lower(), str(nft.get("identifier"))
                    if ev.get("transaction") in done or (ev.get("event_type") == "transfer" and item in seen):
                        continue
                    if ev.get("event_type") == "transfer":
                        ev = self.sale_behind(ev, w, chain, mine)
                    if ev:
                        seen.add(item)
                        groups.setdefault((chain, item[0], (ev.get("nft") or {}).get("collection"), (ev.get("buyer") or "").lower() == w), []).append(ev)
                for (chain, *_), group in sorted(groups.items(), key=lambda g: min(int(e.get("event_timestamp") or 0) for e in g[1])):
                    if not self.my_move(group, w, chain):
                        return
                self.db.set(key, now)

    def my_other(self, evs, w, c, mine):
        """What OpenSea does not call a sale: your own mints, an NFT that came with a token you swapped for, and one NFT turned into another.
        Gives back the transactions it dealt with, or None if Telegram did not answer."""
        txs, done, swaps, base = {}, set(), None, STABLE | set(COINS)
        sales = {e.get("transaction") for e in evs if e.get("event_type") == "sale"}
        for ev in evs:
            tx, nft = ev.get("transaction") or "", ev.get("nft") or {}
            if ev.get("event_type") not in ("transfer", "mint") or not isinstance(tx, str) or not tx or tx in sales or not nft.get("contract") or nft.get("identifier") is None:
                continue
            src, dst, mint = (ev.get("from_address") or "").lower(), (ev.get("to_address") or "").lower(), is_mint(ev)
            if not mint and src in mine and dst in mine:
                continue
            t = txs.setdefault(tx, {"chain": ev.get("chain") or c or "ethereum", "ts": int(ev.get("event_timestamp") or 0), "in": {}, "out": {}, "mint": False})
            item = f"{nft['contract'].lower()}/{nft['identifier']}", nft.get("collection") or "", nft.get("name") or f"#{nft['identifier']}", int(ev.get("quantity") or 1)
            if mint or dst == w:
                t["in"][item[0]] = item
                t["mint"] = t["mint"] or mint
            elif src == w:
                t["out"][item[0]] = item
        for tx, t in txs.items():
            key, age, chain = f"did|{w}|{tx}", time.time() - t["ts"], t["chain"]
            if self.db.setting(key):
                done.add(tx)
                continue
            if key in self.plain_moves:
                continue
            r = self.chain.rpc(chain, "eth_getTransactionReceipt", [tx]) if chain in self.chain.RPC else None
            if not isinstance(r, dict) or (r.get("from") or "").lower() not in mine:      # sent by somebody else: gifts, spam, sales
                if age > 900:
                    self.plain_moves.add(key)
                continue
            if swaps is None:
                swaps = {}
                for a in self.sea.swaps(w):
                    if a.get("type") == "swap":
                        swaps[a.get("transaction_hash")] = a
            a, got, gone = swaps.get(tx), list(t["in"].values()), list(t["out"].values())
            what, usd = "", None
            if a:
                x, y = a.get("from_token") or {}, a.get("to_token") or {}
                try:
                    usd = float((x if got else y).get("amount_usd") or 0) or None
                except ValueError:
                    pass
                if got and self.token_name(x, a).upper() in base:
                    what = "buy"
                elif gone and not got and self.token_name(y, a).upper() in base:
                    what = "sell"
            elif got and len(got) == len(gone):
                what = "turn"
            elif got and not gone and t["mint"]:
                coin = any(len(l.get("topics") or []) == 3 and l["topics"][0].lower() == TRANSFER and "0x" + l["topics"][2][-40:].lower() == w for l in r.get("logs") or [])
                if coin and age < 900:          # came with a token, the swap is not listed yet
                    done.add(tx)
                    continue
                what, paid = "mint", self.chain.paid(chain, tx)
                usd = None if paid is None else self.prices.usd(paid, self.chain.COIN.get(chain, "ETH"))
            if not what:
                if age > 900:
                    self.plain_moves.add(key)
                continue
            side, items = "sell" if what == "sell" else "buy", gone if what == "sell" else got
            each = usd / len(items) if usd is not None else None
            names = ", ".join(f"{esc(i[2])}" for i in items[:4]) + (f" +{len(items) - 4}" if len(items) > 4 else "")
            slug = items[0][1]
            if what == "turn":
                text = T("🔄 <b>Άλλαξες NFT</b> ", "🔄 <b>You turned one NFT into another</b> ") + f"{coll_link(gone[0][1])} → {coll_link(slug)}, {names}"
            else:
                text = {"buy": T("⚡ <b>Αγόρασες</b> ", "⚡ <b>You bought</b> "), "sell": T("💸 <b>Πούλησες</b> ", "💸 <b>You sold</b> "), "mint": T("✨ <b>Έκανες mint</b> ", "✨ <b>You minted</b> ")}[what]
                text += f"{names}, {coll_link(slug)}\n{esc(chain)} · {ago(t['ts'])} · " + (T("δωρεάν", "free") if usd == 0 else money(usd))
                if a:
                    text += T(f"\nΜέσω του token {esc(self.token_name(y if what == 'buy' else x, a))}", f"\nThrough the {esc(self.token_name(y if what == 'buy' else x, a))} token")
            if age < 3600 and not self.tg.send(text):
                return None
            if what == "turn":          # what you paid goes along with the new one
                for old, new in zip(sorted(gone), sorted(got)):
                    self.db.q("UPDATE trades SET slug=?, token=? WHERE id=(SELECT id FROM trades WHERE side='buy' AND chain=? AND token=? ORDER BY ts DESC LIMIT 1)", (new[1], new[0], chain, old[0]))
            else:
                for token, g, _, _ in items:
                    self.db.q("INSERT OR IGNORE INTO trades VALUES(?,?,?,?,?,?,?,?)", (f"{w}|{side}|{tx}|{token}|", t["ts"], chain, g, token, side, each, None))
            if t["ts"] > float(self.db.setting("mine_at", 0)):
                for n, group in ((1, got), (-1, gone)):
                    for _, g, _, q in group:
                        self.db.q("INSERT OR IGNORE INTO mine VALUES(?,0)", (g,))
                        self.db.q("UPDATE mine SET n=MAX(0, n+?) WHERE slug=?", (n * q, g))
                self.db.q("DELETE FROM mine WHERE n=0")
            self.db.set(key, 1)
            done.add(tx)
        return done

    def sale_behind(self, ev, w, chain, mine):
        """OpenSea leaves some buys out of the wallet's sales and shows only the transfer. The sale is there on the NFT itself."""
        nft, tx = ev.get("nft") or {}, ev.get("transaction") or ""
        src, dst = (ev.get("from_address") or "").lower(), (ev.get("to_address") or "").lower()
        contract, item = (nft.get("contract") or "").lower(), nft.get("identifier")
        if not isinstance(tx, str) or not tx or not contract or item is None or ZERO in (src, dst) or (src in mine and dst in mine):
            return None
        key = f"moved|{w}|{tx}|{contract}/{item}"
        if self.db.setting(key) or self.db.q("SELECT 1 FROM trades WHERE id LIKE ? LIMIT 1", (f"{w}|%|{tx}|{contract}/{item}|%",)):
            return None
        try:
            sales = self.sea.get(f"/events/chain/{chain}/contract/{contract}/nfts/{item}", [("event_type", "sale"), ("limit", 10)]).get("asset_events") or []
        except ApiError as e:
            if e.status not in (400, 404):
                raise
            sales = []
        hit = next((x for x in sales if x.get("transaction") == tx and w in ((x.get("buyer") or "").lower(), (x.get("seller") or "").lower())), None)
        if not hit and time.time() - int(ev.get("event_timestamp") or 0) > 900:     # a gift or a plain transfer, not checked again
            self.db.set(key, 1)
        return {**hit, "nft": {**nft, **{k: v for k, v in (hit.get("nft") or {}).items() if v}}} if hit else None

    def my_move(self, evs, w, chain):
        """One message for everything you bought or sold in one transaction."""
        es = {}
        for ev in evs:
            e = parse(ev, w, chain, self.prices)
            if e and e["kind"] in ("buy", "sell") and not self.db.q("SELECT 1 FROM trades WHERE id=?", (e["id"],)):
                es[e["id"]] = {**e, "order": ev.get("order_hash")}
        es = list(es.values())
        if not es:
            return True
        e, count = es[0], len(es)
        buy, slug = e["kind"] == "buy", e["slug"]
        usd = None if any(x["usd"] is None for x in es) else sum(x["usd"] for x in es)
        n = self.db.q("SELECT id, icon, label, ts FROM notes WHERE chain=? AND slug=? AND ts<=? AND ts>? "
                      "ORDER BY ts DESC LIMIT 1", (chain, slug, e["ts"], e["ts"] - 7 * 86400)) if buy else []
        names = esc(e["name"]) if count == 1 else f"{count}× " + ", ".join("#" + esc(x["token"].split("/")[-1]) for x in es[:8]) + (f" +{count - 8}" if count > 8 else "")
        lines = [("⚡ " if buy else "💸 ") + (T("<b>Αγόρασες</b> ", "<b>You bought</b> ") if buy else T("<b>Πούλησες</b> ", "<b>You sold</b> "))
                 + f"{names}, {coll_link(slug)}", f"{esc(chain)} · {ago(e['ts'])} · {money(usd)}"]
        offer = buy and any(x["order"] and self.db.q("SELECT 1 FROM offers WHERE hash=?", (x["order"],)) for x in es)
        if offer:
            lines.append(T("🤝 Δέχτηκαν το offer σου.", "🤝 Your offer was accepted."))
        try:
            bills = [self.cost(x["id"], chain, slug, x["token"], x["kind"], x["usd"], x["ts"]) for x in es]
        except ApiError as err:
            log.warning("cost %s: %s", slug, err)
            bills = [None] * count
        known = all(bills)
        gas, cut = (sum(b[k] for b in bills) if known else 0 for k in (0, 1))
        each = T(" το ένα", " each") if count > 1 else ""
        if known and usd is not None:
            lines.append(f"{money(usd)} + {money(gas)} gas = " + T(f"<b>{money(usd + gas)}</b> σου κόστισε", f"<b>{money(usd + gas)}</b> in total") if buy else
                         f"{money(usd)} - {money(cut)} fees - {money(gas)} gas = " + T(f"<b>{money(usd - cut - gas)}</b> στην τσέπη", f"<b>{money(usd - cut - gas)}</b> in your pocket"))
        else:
            lines.append(T("Τα fees δεν τα βρήκα ακόμη, θα μπουν στο «Τα δικά μου».", "Fees not found yet, they will show in My NFTs."))
        if buy and usd:
            try:
                _, bid, fee = self.price(slug, 60)
                if bid:
                    lines.append(T(f"Αν πουλούσες αμέσως στην καλύτερη προσφορά ({money(bid)}), θα έπαιρνες {money(bid * (1 - fee))}{each}.",
                                   f"Selling right now to the best offer ({money(bid)}) would give you {money(bid * (1 - fee))}{each}."))
                even = money((usd + gas) / count / (1 - fee))
                lines.append(T(f"Βγαίνεις στα ίσα πάνω από <b>{even}</b>{each} ({fee:.1%} fees). Θα σου χτυπήσω όταν το φτάσει.",
                               f"You break even above <b>{even}</b>{each} ({fee:.1%} fees). I will ping you when it gets there."))
            except ApiError as err:
                log.warning("buy info %s: %s", slug, err)
        elif not buy and usd:
            was = [self.db.q("SELECT t.usd + COALESCE(c.gas, 0) FROM trades t LEFT JOIN costs c ON c.id=t.id WHERE t.chain=? AND t.token=? AND t.side='buy' AND t.ts<=? ORDER BY t.ts DESC LIMIT 1",
                             (chain, x["token"], x["ts"])) or self.db.q("SELECT usd + COALESCE(gas, 0) FROM past WHERE chain=? AND token=? AND usd IS NOT NULL ORDER BY ts DESC LIMIT 1", (chain, x["token"])) for x in es]
            if all(x and x[0][0] is not None for x in was):
                paid = sum(x[0][0] for x in was)
                lines.append(T("Σου είχε κοστίσει", "It had cost you") + f" {money(paid)}: <b>{self.signed(usd - cut - gas - paid)}</b>"
                             + (T(" μετά τα fees", " after fees") if known else T(" πριν τα fees", " before fees")))
        if n:
            lines.append(T(f"Όταν το πήρε ο {esc(n[0][2])}, σου είχα γράψει {n[0][1]}", f"When {esc(n[0][2])} bought it, I said {n[0][1]}"))
        if not self.tg.send("\n".join(lines), silent=buy and not offer):
            return False
        for x, b in zip(es, bills):
            self.db.q("INSERT OR IGNORE INTO trades VALUES(?,?,?,?,?,?,?,?)", (x["id"], x["ts"], chain, slug, x["token"], x["kind"], x["usd"], n[0][0] if n else None))
            if b:
                self.db.q("INSERT OR REPLACE INTO costs VALUES(?,?,?)", (x["id"], *b))
            if x["ts"] > float(self.db.setting("mine_at", 0)):
                if buy:         # shows at once in "My NFTs" too
                    self.db.q("INSERT OR IGNORE INTO mine VALUES(?,0)", (slug,))
                self.db.q("UPDATE mine SET n=MAX(0, n+?) WHERE slug=?", (x["qty"] if buy else -x["qty"], slug))
                self.db.q("DELETE FROM mine WHERE n=0")
        return True

    def all_fees(self, slug):
        """Every fee of the collection, optional ones too: better to expect the worst."""
        return min(.5, sum(float(f.get("fee") or 0) for f in self.sea.collection(slug).get("fees") or []) / 100)

    def watch_buys(self):
        """Pings once when a buy of yours breaks even, at the listing price and at the best offer."""
        now = int(time.time())
        rows = self.db.q("SELECT b.slug, b.token, b.usd + COALESCE((SELECT gas FROM costs WHERE id=b.id), 0), b.id FROM trades b WHERE b.side='buy' AND b.usd>0 AND b.ts>? AND NOT EXISTS "
                         "(SELECT 1 FROM trades s WHERE s.side='sell' AND s.chain=b.chain AND s.token=b.token AND s.ts>=b.ts)", (now - 60 * 86400,))
        due = [g for g in dict.fromkeys(r[0] for r in rows) if now - int(self.db.setting(f"goal|{g}", 0)) > 1800][:2]
        for slug in due:
            self.db.set(f"goal|{slug}", now)
            low, bid, fee = self.price(slug, 900)
            own = [(token, paid, i) for g, token, paid, i in rows if g == slug]
            for what, usd in (("offer", bid), ("floor", low)):
                net = (usd or 0) * (1 - fee)
                fine = [r for r in own if net >= r[1]]
                new = [r for r in fine if not self.db.setting(f"told|{what}|{r[2]}")]
                # The cheapest price is only what others ask: at most once a day and without sound.
                if not usd or not new or (what == "floor" and now - int(self.db.setting(f"floor_at|{slug}", 0)) < 86400):
                    continue
                n, cost = len(fine), sum(r[1] for r in fine)
                late = [f"#{esc(r[0].split('/')[-1])}" for r in own if r not in fine]
                each = T(" το ένα", " each") if n > 1 else ""
                text = [f"🎯 <b>{coll_link(slug)}</b>: " + (T(f"{n} από τα {len(own)} σου βγήκαν στα ίσα", f"{n} of your {len(own)} are above break even") if len(own) > 1 else T("βγήκε στα ίσα", "above break even")),
                        (T(f"Υπάρχει προσφορά {money(usd)}: παίρνεις {money(net)}", f"There is an offer of {money(usd)}: you get {money(net)}") if what == "offer" else
                         T(f"Το φθηνότερο κάνει {money(usd)}: εκεί παίρνεις {money(net)}", f"The cheapest one is {money(usd)}: selling there gives you {money(net)}")) + each,
                        (f"{n} × {money(net)} = {money(net * n)}, " if n > 1 else "") + T("είχες δώσει", "you paid") + f" {money(cost)}: <b>{self.signed(net * n - cost)}</b>"]
                if late:
                    text.append(T("Όχι ακόμη: ", "Not yet: ") + ", ".join(late[:8]) + (f" +{len(late) - 8}" if len(late) > 8 else ""))
                text.append(T("Θέλει να βρεθεί αγοραστής.", "You still need a buyer.") if what == "floor" else
                            T("Μία προσφορά μπορεί να μην τα καλύπτει όλα.", "One offer may not cover all of them.") if n > 1 else "")
                if self.tg.send("\n".join(x for x in text if x), silent=what == "floor"):
                    for r in new:
                        self.db.set(f"told|{what}|{r[2]}", now)
                    if what == "floor":
                        self.db.set(f"floor_at|{slug}", now)

    def x_gone(self, handle):
        """True if the X account does not exist any more, False if it does, None if X does not say. Asks X's own embed service."""
        def look(h):
            try:
                return requests.get("https://publish.x.com/oembed", params={"url": "https://x.com/" + h}, timeout=15).status_code
            except requests.RequestException:
                return 0
        old = self.x_seen.get(handle.lower())
        if old and time.time() - old[0] < 600:
            return old[1]
        code = look(handle)
        # A 404 counts only if an account that surely exists is found at the same moment.
        gone = False if code == 200 else True if code == 404 and look("opensea") == 200 else None
        if len(self.x_seen) > 500:
            self.x_seen.clear()
        self.x_seen[handle.lower()] = time.time(), gone
        return gone

    def x_card(self, handle):
        """(days old, followers, posts) of an X account from a free public mirror, or None. Nice to have: it often does not answer."""
        key = "xcard|" + handle.lower()
        try:
            old = json.loads(self.db.setting(key) or "null")
            if old and time.time() - old[3] < 86400:
                return old[:3]
            r = requests.get("https://api.vxtwitter.com/" + handle, timeout=15, headers={"User-Agent": "wallet-watch (personal bot)"})
            d = r.json() if r.status_code == 200 else {}
            if (d.get("screen_name") or "").lower() != handle.lower():
                return None
            born = datetime.strptime(d["created_at"], "%a %b %d %H:%M:%S %z %Y").timestamp()
            card = [max(0, int((time.time() - born) / 86400)), int(d["followers_count"]), int(d["tweet_count"])]
        except (requests.RequestException, KeyError, TypeError, ValueError):
            return None
        self.db.set(key, json.dumps(card + [int(time.time())]))
        return card

    def x_notes(self, handle, days):
        """What X says about a collection: (lines for the top, why it cannot be a thumbs up)."""
        handle, fresh = handle or "", days is not None and days <= 30
        if not re.fullmatch(r"\w{1,15}", handle):
            return ([T("⚠️ <b>Δεν δηλώνει X</b>", "⚠️ <b>No X account listed</b>")], [T("δεν δηλώνει X", "no X")]) if fresh else ([], [])
        if self.x_gone(handle):
            return [T(f"⛔ <b>Το X της, @{handle}, δεν υπάρχει πια.</b> Έτσι μοιάζει ένα rug.", f"⛔ <b>Its X, @{handle}, no longer exists.</b> This is what a rug looks like.")], [T("το X έσβησε", "its X is gone")]
        card = self.x_card(handle) if fresh else None
        if card and (card[0] <= 30 or card[1] < 100):
            age, fans, posts = card
            return [T(f"🐣 Το X της είναι {many(age, 'ημέρας', 'ημερών')}, με {fans:,} followers και {many(posts, 'post', 'posts')}", f"🐣 Its X is {many(age, 'day', 'days')} old, with {many(fans, 'follower', 'followers')} and {many(posts, 'post', 'posts')}")], \
                   [T("το X της είναι καινούργιο ή άδειο", "its X is new or empty")]
        return [], []

    def watch_names(self):
        """Collections you hold: pings when one changes its name or drops its X, often the first sign of a rug."""
        now = int(time.time())
        hot = {g for (g,) in self.db.q("SELECT DISTINCT slug FROM trades WHERE side='buy' AND ts>?", (now - 30 * 86400,))}
        seen = {k[5:]: int(v) for k, v in self.db.q("SELECT k, v FROM settings WHERE k LIKE 'card|%'")}
        due = sorted((seen.get(g, 0), g) for (g,) in self.db.q("SELECT slug FROM mine") if now - seen.get(g, 0) > (1800 if g in hot else 86400))
        for _, slug in due[:1]:
            self.db.set("card|" + slug, now)
            try:
                c = self.sea.collection(slug)
            except ApiError as e:
                if e.status not in (400, 404):
                    raise
                c = None
            try:
                old = json.loads(self.db.setting("card2|" + slug) or "null")
            except ValueError:
                old = None
            new = {"name": (c or {}).get("name") or "", "x": (c or {}).get("twitter_username") or "", "lost": 0} if c else None
            first = old is None
            old = old or {"name": "", "x": "", "lost": 0}
            what = []
            if new is None:
                if first or old.get("out"):
                    continue
                new = {**old, "out": 1}
                what.append(T("δεν υπάρχει πια στο OpenSea", "it is no longer on OpenSea"))
            else:
                if old["name"] and new["name"] and new["name"] != old["name"]:
                    what.append(T(f"άλλαξε όνομα, από «{esc(old['name'])}» σε «{esc(new['name'])}»", f"it changed its name from \"{esc(old['name'])}\" to \"{esc(new['name'])}\""))
                if old["x"] and not new["x"]:
                    what.append(T(f"έβγαλε το X της (@{esc(old['x'])})", f"it removed its X (@{esc(old['x'])})"))
                new["lost"] = old.get("lost", 0) if new["x"] == old["x"] else 0
                if re.fullmatch(r"\w{1,15}", new["x"]) and new["lost"] < 2:
                    gone = self.x_gone(new["x"])
                    if gone:            # seen twice before it is told
                        new["lost"] = 2 if first and slug not in hot else new["lost"] + 1       # old and already gone: nothing new to tell
                        if new["lost"] == 2 and not (first and slug not in hot):
                            what.append(T(f"το X της, @{esc(new['x'])}, δεν υπάρχει πια", f"its X, @{esc(new['x'])}, no longer exists"))
                    elif gone is False:
                        new["lost"] = 0
            if what:
                n = self.db.q("SELECT n FROM mine WHERE slug=?", (slug,))
                text = [T("🚩 <b>Πρόσεξε, κάτι άλλαξε</b> στο ", "🚩 <b>Careful, something changed</b> at ") + coll_link(slug)] + ["• " + w for w in what]
                text += [T("Έτσι αρχίζουν πολλά rug. Μπορεί όμως να είναι και απλή αλλαγή.", "Many rugs start like this. It can also be a plain rebrand."), T(f"Έχεις {n[0][0]}.", f"I hold {n[0][0]}.") if n else ""]
                if not self.tg.send("\n".join(x for x in text if x)):
                    self.db.set("card|" + slug, 0)
                    return
            self.db.set("card2|" + slug, json.dumps(new))

    def slug_of(self, chain, contract):
        key = f"slug|{chain}|{contract}"
        if not self.db.setting(key):
            self.db.set(key, self.sea.get(f"/chain/{chain}/contract/{contract}").get("collection") or contract[:10])
        return self.db.setting(key)

    def scan_offers(self, now_please=False):
        """Your open offers. Pings on a new one and when someone outbids you."""
        now = int(time.time())
        if now - int(self.db.setting("offers_at", 0)) < (15 if now_please else 480):
            return
        with self.mine_lock:
            first, seen, fresh = self.db.setting("offers_at") is None, [], []
            for w in self.my_addresses():
                try:
                    raw = self.sea.get(f"/account/{w}/offers", [("limit", 50)]).get("offers") or []
                except ApiError as e:
                    if e.status not in (400, 404):
                        raise
                    continue
                for o in raw:
                    amount, sym = offer_price(o)
                    left, chain = int(o.get("remaining_quantity") or 1), o.get("chain") or ""
                    if (o.get("status") or "ACTIVE") != "ACTIVE" or amount is None or not o.get("order_hash"):
                        continue
                    crit, asset = o.get("criteria") or {}, o.get("asset") or {}
                    slug = (crit.get("collection") or {}).get("slug") or self.slug_of(chain, asset.get("contract") or (crit.get("contract") or {}).get("address") or "?")
                    end = int(((o.get("protocol_data") or {}).get("parameters") or {}).get("endTime") or 0)
                    whole = int(not asset.get("identifier") and not crit.get("traits"))
                    seen.append(o["order_hash"])
                    if not self.db.q("SELECT 1 FROM offers WHERE hash=?", (o["order_hash"],)):
                        fresh.append(f"• {coll_link(slug)}" + (f" #{esc(asset['identifier'])}" if asset.get("identifier") else "") + f": {money(self.prices.usd(amount, sym))}" + (f" ×{left}" if left > 1 else ""))
                    self.db.q("INSERT INTO offers(hash, wallet, chain, slug, item, usd, n, ends, whole, live) VALUES(?,?,?,?,?,?,?,?,?,1) "
                              "ON CONFLICT(hash) DO UPDATE SET usd=excluded.usd, n=excluded.n, live=1",
                              (o["order_hash"], w, chain, slug, asset.get("identifier"), self.prices.usd(amount, sym), left, end, whole))
            for (h,) in self.db.q("SELECT hash FROM offers WHERE live=1"):      # filled, expired or cancelled
                if h not in seen:
                    self.db.q("UPDATE offers SET live=0 WHERE hash=?", (h,))
            self.db.set("offers_at", now)
            if fresh and not now_please:
                self.tg.send(T("🤝 <b>Είδα offers σου</b>\n", "🤝 <b>I see your offers</b>\n") + "\n".join(fresh[:10])
                             + T("\nΘα σου πω αν γίνουν δεκτά ή αν σε ξεπεράσουν.", "\nI will tell you if they are accepted or outbid."), silent=True)
            for slug, usd, h in self.db.q("SELECT slug, MAX(usd), hash FROM offers WHERE live=1 AND whole=1 AND usd>0 AND told IS NULL GROUP BY slug LIMIT 5"):
                try:
                    bid, _ = self.sea.best_offer(slug, self.prices)
                except ApiError:
                    continue
                if bid and bid > usd * 1.005 and (first or self.tg.send(
                        T(f"⬆️ <b>Σε ξεπέρασαν</b> στο {coll_link(slug)}\nΕσύ δίνεις {money(usd)}, κάποιος άλλος {money(bid)}. Θα πάρει εκείνος πρώτος.",
                          f"⬆️ <b>Outbid</b> on {coll_link(slug)}\nYou offer {money(usd)}, someone else {money(bid)}. They are first in line."), silent=True)):
                    self.db.q("UPDATE offers SET told=1 WHERE slug=? AND live=1", (slug,))

    def c_offers(self, _):
        if not self.my_addresses():
            return self.c_me("")
        self.scan_offers(now_please=True)
        rows = self.db.q("SELECT slug, item, chain, usd, n, ends, whole FROM offers WHERE live=1 ORDER BY usd*n DESC")
        if not rows:
            return T("🤝 Δεν βλέπω ανοιχτά offers στα δημόσια wallets σου.", "🤝 No open offers on your public wallets.")
        out, bids = [T("🤝 <b>Τα ανοιχτά offers σου</b>", "🤝 <b>Your open offers</b>")], {}
        for slug, item, chain, usd, n, ends, whole in rows[:15]:
            if slug not in bids and len(bids) < 8:
                try:
                    bids[slug] = self.sea.best_offer(slug, self.prices)[0]
                except ApiError:
                    bids[slug] = None
            bid, left = bids.get(slug), (ends - time.time()) / 3600
            place = "" if not (whole and bid and usd) else T(f"\n   ⬆️ άλλος δίνει {money(bid)}", f"\n   ⬆️ someone offers {money(bid)}") if bid > usd * 1.005 else T("\n   🥇 είσαι η καλύτερη", "\n   🥇 you are the best offer")
            out.append(f"• {coll_link(slug)}" + (f" #{esc(item)}" if item else "") + f" ({esc(chain)}): {money(usd)}" + (f" ×{n}" if n > 1 else "")
                       + (T(", λήγει σε " + many(left, "ώρα", "ώρες") if left < 48 else f", λήγει σε {left / 24:.0f} μέρες", ", ends in " + many(left, "hour", "hours") if left < 48 else f", ends in {left / 24:.0f} days") if 0 < left < 9000 else "") + place)
        total = money(sum((usd or 0) * n for _, _, _, usd, n, _, _ in rows))
        return "\n".join(out) + T(f"\n\nΑν τα δεχτούν όλα, πληρώνεις <b>{total}</b>. Ακυρώνεις από το OpenSea, όχι από εδώ.",
                                  f"\n\nIf all are accepted you pay <b>{total}</b>. Cancel on OpenSea, not here.")

    # ---------- worth it? ----------
    def dev(self, slug, who):
        """Who made it, from their OpenSea profile: how old it is, what else they made, what they hold and sold."""
        who, facts, good, bad, score = (who or "").lower(), [], [], [], 0
        if not ADDR.match(who):
            return "", [T("Δεν βρήκα ποιος το έφτιαξε.", "Could not find who made it.")], good, bad, score
        try:
            a = self.sea.get(f"/accounts/{who}")
        except ApiError:
            a = {}
        name, since = a.get("username") or "", str(a.get("joined_date") or "")[:10]
        facts.append(f'<a href="https://opensea.io/{who}">{esc(name or who[:8] + "…")}</a>')
        for x in a.get("social_media_accounts") or []:
            h = (x.get("username") or "").lstrip("@")
            if (x.get("platform") or "").lower() in ("twitter", "x") and re.fullmatch(r"\w{1,15}", h):
                facts.append(T("Το δικό του X: ", "Their own X: ") + f'<a href="https://x.com/{h}">@{h}</a>')
                break
        else:
            facts.append(T("Δεν δηλώνει προσωπικό X", "No personal X listed"))
        try:
            days = max(0, int((time.time() - time.mktime(time.strptime(since, "%Y-%m-%d"))) / 86400))
            facts.append(T(f"Στο OpenSea από {since[8:]}/{since[5:7]}/{since[:4]}", f"On OpenSea since {since}"))
            if days < 30:
                bad.append(T(f"ο dev εμφανίστηκε πριν {many(days, 'μέρα', 'μέρες')}, δεν φαίνεται τι έκανε πριν", f"the dev showed up {many(days, 'day', 'days')} ago, no visible past")); score -= 1
            elif days > 365:
                good.append(T("ο dev έχει προφίλ πάνω από χρόνο", "the dev's profile is over a year old")); score += 1
        except ValueError:
            pass
        try:
            made = [x["collection"] for x in self.sea.get("/collections", [("creator_username", name), ("limit", 50)]).get("collections") or [] if x.get("collection") and x["collection"] != slug] if name else []
            facts.append(T("Άλλες συλλογές του: ", "Other collections: ") + ", ".join(coll_link(g) for g in made[:4]) + (f" +{len(made) - 4}" if len(made) > 4 else "") if made
                         else T("Δεν βρήκα άλλη συλλογή του", "Found no other collection by them"))
        except ApiError:
            pass
        try:
            own = self.sea.get(f"/collections/{slug}/holders", [("owned_by", who), ("limit", 1)]).get("holders") or []
            n = sum(int(h.get("quantity") or 0) for h in own if (h.get("address") or "").lower() == who)
            facts.append(T(f"Κρατάει {n} από τη συλλογή του", f"Holds {n} of their own collection") if n else T("Δεν κρατάει κανένα σε αυτό το wallet", "Holds none in this wallet"))
        except ApiError:
            pass
        try:
            sold = [e for e in self.sea.events(f"/events/accounts/{who}", [("collection", slug), ("event_type", "sale"), ("limit", 200)], pages=1)[0]
                    if (e.get("seller") or "").lower() == who and (e.get("nft") or {}).get("collection") == slug]
            if sold:
                facts.append(T("Έχει πουλήσει ", "Has sold ") + f"{len(sold)}{'+' if len(sold) >= 200 else ''}, {money(sum(self.prices.usd(*payment(e)) or 0 for e in sold))}")
                if len(sold) >= 5:
                    bad.append(T("ο dev πουλάει τα δικά του", "the dev is selling their own")); score -= 1
        except ApiError:
            pass
        return who, facts, good, bad, score

    def top_wallets(self, chain, holders, supply):
        """Share of the 10 biggest wallets, and what sits in contracts: [(address, how many, name)]. Third value: could it check?"""
        people, places, burned, sure = [], [], 0, True
        for h in holders[:30]:
            a, n = (h.get("address") or "").lower(), int(h.get("quantity") or 0)
            if len(people) >= 10:
                break
            if a in (ZERO, "0x" + "0" * 36 + "dead"):
                burned += n
                continue
            try:
                if sure and self.chain.is_contract(chain, a):
                    places.append((a, n, self.chain.text(chain, a, "0x06fdde03")))
                    continue
            except ApiError:
                sure = False
            people.append(n)
        free = supply - burned - sum(n for _, n, _ in places)
        return (sum(people) / free if people and free > 0 else None), places, sure

    def mint_cost(self, evs, chain, most=30):
        """What the mints of these events cost per item, in $, one number per transaction. None when nothing could be read."""
        txs = defaultdict(int)
        for e in evs:
            tx = e.get("transaction") or ""
            tx = (tx.get("hash") or tx.get("transaction_hash") or "") if isinstance(tx, dict) else tx
            if tx and is_mint(e):
                txs[tx] += int(e.get("quantity") or 1)
        out, step = [], max(1, len(txs) // most)
        try:
            for tx in list(txs)[::step][:most]:
                got = self.prices.usd(self.chain.paid(chain, tx), self.chain.COIN.get(chain, "ETH"))
                if got is not None:
                    out.append(got / txs[tx])
        except ApiError:
            pass
        if len(out) < 1:
            return None
        paid = [x for x in out if x > 0]
        # A zero can also be a mint paid through a smart wallet, so zeros count only when nearly all are zero.
        return paid if len(paid) > len(out) * .2 else [0.0] * len(out)

    def mint_sample(self, slug, chain, created):
        """Mints from five moments between the start and the last one, so that an auction is not judged by its end."""
        def page(extra):
            return self.sea.events(f"/events/collection/{slug}", [("event_type", "mint"), ("limit", 50)] + extra, pages=1)[0]
        try:
            evs = page([])
            stamps = [e.get("event_timestamp") or 0 for e in evs]
            if len(evs) >= 50 and created and max(stamps) > created:
                span = max(stamps) - created
                for i in range(1, 5):
                    evs += page([("before", int(created + span * i / 5))])
        except ApiError:
            return None
        return self.mint_cost({str(e.get("transaction")) + str((e.get("nft") or {}).get("identifier")): e for e in evs}.values(), chain)

    def entry(self, address, slug, chain):
        """What a trader paid for this collection: ', bought 5 at about $12, minted 15 at about $3'"""
        try:
            evs = self.sea.events(f"/events/accounts/{address}", [("collection", slug), ("event_type", "sale"), ("event_type", "mint"), ("limit", 200)], pages=1)[0]
        except ApiError:
            return ""
        evs = [e for e in evs if (e.get("nft") or {}).get("collection") == slug]
        bought = [(self.prices.usd(*payment(e)), int(e.get("quantity") or 1)) for e in evs if e.get("event_type") == "sale" and (e.get("buyer") or "").lower() == address]
        minted = [e for e in evs if is_mint(e) and (e.get("to_address") or address).lower() == address]
        ours = self.judge([x for x in (parse(e, address, chain, self.prices) for e in minted) if x and x["kind"] == "mint"], 5)
        gifts = {(x["tx"], x["token"]) for x in ours if x["kind"] == "gift"}
        given = sum(x["qty"] for x in ours if x["kind"] == "gift")
        if gifts:
            minted = [e for e in minted if (lambda x: not x or (x["tx"], x["token"]) not in gifts)(parse(e, address, chain, self.prices))]
        out = ""
        if bought and all(u is not None for u, _ in bought):
            n = sum(q for _, q in bought)
            each = money(sum(u for u, _ in bought) / n)
            out += T(f", αγόρασε {n} γύρω στα {each}", f", bought {n} at about {each}")
        if minted:
            n, cost = sum(int(e.get("quantity") or 1) for e in minted), self.mint_cost(minted, chain, 10)
            each = "" if not cost or not any(cost) else T(" γύρω στα ", " at about ") + money(statistics.mean(cost))
            out += T(f", έκανε mint {n}{each}", f", minted {n}{each}")
        if given:
            out += T(f", του έστειλαν {given} (δεν το αγόρασε)", f", was sent {given} (not a buy)")
        return out

    def past(self, who, slug):
        """How the dev's latest collections sell today: [(slug, floor in $, sales in 30 days)]"""
        out = []
        try:
            name = self.sea.get(f"/accounts/{who}").get("username") if ADDR.match(who) else ""
            made = self.sea.get("/collections", [("creator_username", name), ("limit", 20)]).get("collections") or [] if name else []
            for g in [x["collection"] for x in made if x.get("collection") and x["collection"] != slug][:5]:
                d = self.sea.get(f"/collections/{g}/stats")
                t = d.get("total") or {}
                month = next((i.get("sales") for i in d.get("intervals") or [] if i.get("interval") == "thirty_day"), 0)
                out.append((g, self.prices.usd(float(t.get("floor_price") or 0), t.get("floor_price_symbol")), int(month or 0)))
        except ApiError:
            pass
        return out

    def drop_of(self, slug):
        """The mint on OpenSea if it is open or still to come, else None."""
        try:
            d = self.sea.get(f"/drops/{slug}")
        except ApiError:
            return None
        left = int(d.get("max_supply") or 0) - int(d.get("total_supply") or 0)
        return d if (d.get("active_stage") or d.get("next_stage")) and (left > 0 or not d.get("max_supply")) else None

    def minters(self, slug):
        """How many of the traders minted it themselves, and how many were only sent one."""
        self.rejudge(slug)
        return [self.db.q("SELECT COUNT(DISTINCT COALESCE(w.grp, w.address)) FROM events e JOIN wallets w ON w.address=e.address WHERE e.kind=? AND e.slug=?", (k, slug))[0][0]
                for k in ("mint", "gift")]

    def c_mint(self, slug, d, c, floor):
        """A mint that is open or coming, free or paid. Measured facts and fixed rules, not a prediction."""
        chain, now, coin = d.get("chain") or "", time.time(), self.chain.COIN.get(d.get("chain"), "ETH")
        supply, done = int(d.get("max_supply") or 0), int(d.get("total_supply") or 0)
        stages = []
        for g in d.get("stages") or []:
            try:
                start, end = (datetime.fromisoformat(g[k].replace("Z", "+00:00")).timestamp() for k in ("start_time", "end_time"))
            except (KeyError, AttributeError, ValueError):
                continue
            if end > now:
                native = int(g.get("price_currency_address") or "0x0", 16) == 0
                price = 0 if int(g.get("price") or 0) == 0 else self.prices.usd(int(g["price"]) / 1e18, coin) if native else None
                stages.append((start, g.get("stage_type") == "public_sale", str(g.get("label") or "?")[:50], price, int(g.get("max_per_wallet") or 0), int(g.get("allowlist_wallet_count") or 0)))
        stages.sort()
        def when(ts):
            t = datetime.fromtimestamp(ts)
            day = (t.date() - datetime.now().date()).days
            return T("τώρα", "now") if ts <= now else (T("σήμερα", "today") if day == 0 else T("αύριο", "tomorrow") if day == 1 else t.strftime("%d/%m")) + t.strftime(" %H:%M")
        def cost(price):
            return T("σε άλλο token", "in another token") if price is None else money(price) if price else T("δωρεάν", "free")
        free, paid = any(g[3] == 0 for g in stages), [g[3] for g in stages if g[3] != 0]
        ask = max((x for x in paid if x), default=None)
        good, bad, score = [], [], 0            # bad: (how serious, text), only the worst are shown

        lists, public = sum(g[5] for g in stages if not g[1]), next((g for g in stages if g[1]), None)
        if supply and lists > supply - done:
            bad.append((5, T(f"{lists:,} wallets είναι στις λίστες για {supply - done:,} NFT" + (", μπορεί να τελειώσει πριν το public" if public else ", δεν φτάνουν για όλους"),
                         f"{lists:,} wallets are on the lists for {supply - done:,} NFTs" + (", it may sell out before the public" if public else ", not enough for everyone"))))
        if not public:
            bad.append((5, T("μόνο για όσους είναι σε λίστα", "only for wallets on a list")))
        elif public[4] >= 10:
            bad.append((3, T(f"στο public παίρνει ο καθένας έως {public[4]}, λίγοι μπορεί να μαζέψουν πολλά", f"up to {public[4]} each in the public, a few can take many"))); score -= 1
        if supply >= 5000:
            bad.append((4, T(f"πολλά κομμάτια ({supply:,}), θέλει πολλούς αγοραστές για να κρατηθεί η τιμή", f"large supply ({supply:,}), it needs many buyers to hold a price"))); score -= 1
        if ask and supply and not free:
            bad.append((2, T(f"αν πουληθούν όλα, μαζεύει έως {money(ask * supply)}", f"if it sells out it takes in up to {money(ask * supply)}")))
        # What people paid, not what somebody asks: anyone can list at any price.
        try:
            paid_now = [u / int(e.get("quantity") or 1) for e in self.sea.events(f"/events/collection/{slug}", [("event_type", "sale"), ("limit", 50)], pages=1)[0]
                        for u in [self.prices.usd(*payment(e))] if u]
        except ApiError:
            paid_now = []
        real, top = statistics.median(paid_now[:20]) if len(paid_now) >= 5 else None, ask or 0
        if ask or free:
            if floor and floor <= top:
                bad.append((9, T(f"πουλιέται ένα στα {money(floor)}, πιο φθηνά από το mint", f"one is for sale at {money(floor)}, cheaper than minting"))); score -= 3
            elif real and real <= top:
                bad.append((9, T(f"πουλιέται γύρω στα {money(real)}, δεν συμφέρει το mint", f"it sells for about {money(real)}, minting makes no sense"))); score -= 3
            elif real and real > top * 1.2:
                good.append(T(f"αγοράζεται γύρω στα {money(real)}, πάνω από το mint", f"people pay about {money(real)}, above the mint price")); score += 2
            elif floor and floor > top * 1.2 and not real:
                bad.append((7, T(f"κάποιος ζητάει {money(floor)}, αλλά {'είδα ' + many(len(paid_now), 'πώληση', 'πωλήσεις') if paid_now else 'δεν είδα πωλήσεις'}. Μην το υπολογίζεις", f"someone asks {money(floor)}, but I see {many(len(paid_now), 'sale', 'sales') if paid_now else 'no sales'}. Do not count on it")))
        who = (c.get("owner") or "").lower()
        old = self.past(who, slug)
        alive = [x for x in old if x[2] >= 10]
        if old and not alive:
            bad.append((8, T(f"οι προηγούμενες συλλογές του δεν πουλάνε, {many(sum(x[2] for x in old), 'πώληση', 'πωλήσεις')} σε 30 μέρες στις {len(old)} τελευταίες", f"their earlier collections do not sell, {many(sum(x[2] for x in old), 'sale', 'sales')} in 30 days over the last {len(old)}"))); score -= 2
        elif old:
            good.append(T(f"{len(alive)} από τις {len(old)} τελευταίες συλλογές του πουλάνε ακόμη", f"{len(alive)} of their last {len(old)} collections still sell")); score += 2 if len(alive) * 2 >= len(old) else 1
        fee = sum(float(f.get("fee") or 0) for f in c.get("fees") or []) / 100
        if fee >= .08:
            bad.append((6, T(f"υψηλά fees όταν πουλήσεις, {fee:.1%}", f"high fees when you sell, {fee:.1%}"))); score -= 1
        if not c.get("twitter_username"):
            bad.append((6, T("δεν δηλώνει X", "no X account listed"))); score -= 1
        took, given = self.minters(slug)
        if given:
            score -= 2
        if took:
            good.append(T(f"έκαναν mint {many(took, 'trader', 'traders')} σου", f"{many(took, 'trader', 'traders')} I follow minted")); score += min(took, 2)
        o = self.origin(slug, chain, who)
        gave = o.get("gave", 0) >= 10
        text, _ = self.x_notes(x_of(c), 0)
        if text and x_of(c):            # a missing X is already listed
            bad.append((11, re.sub(r"</?b>|^\S+ ", "", text[0]))); score -= 5 if text[0].startswith("⛔") else 1
        if gave:
            kept = o.get("kept")
            bad.append((10, T(f"ο creator μοίρασε {o['gave']} δωρεάν σε {many(o['to'], 'wallet', 'wallets')}" + (f" και κρατάει {kept}" if kept else "") + ". Τα γνωστά ονόματα μπορεί να μην το αγόρασαν",
                              f"the creator gave away {o['gave']} to {many(o['to'], 'wallet', 'wallets')}" + (f" and keeps {kept}" if kept else "") + ". Known names may not have bought it"))); score -= 2
        who, facts, plus, minus, extra = self.dev(slug, who)
        good, bad, score = good + plus, sorted(bad + [(7, x) for x in minus], key=lambda x: -x[0]), score + extra

        yes, wait, no = T("👍 αξίζει να το δεις", "👍 worth a look"), T("👀 περίμενε να δεις τιμή μετά το mint", "👀 wait and see the price after the mint"), T("✋ άσ' το", "✋ skip")
        score = min(score, 1) if gave else score
        head = []
        if free:
            head.append(T("🆓 Δωρεάν φάση: ", "🆓 Free phase: ") + (T("αξίζει αν είσαι στη λίστα, ρισκάρεις μόνο gas", "worth it if you can, you only risk gas") if score >= 0 else T("αν μπορείς πάρε, αλλά μην περιμένεις πολλά", "take it if you can, but do not expect much")))
        if paid:
            head.append(T("💵 Με πληρωμή: ", "💵 Paid phase: ") + (T("👛 πάνω από το όριό σου", "👛 over my budget") if ask and ask > self.budget else yes if score >= 2 else wait if score >= 0 else no))
        out = [f"🔎 <b>{coll_link(slug)}</b> ({esc(chain)})"] + [f"<b>{x}</b>" for x in head]
        if given:
            out += [""] + self.gifts(slug, given)
        if bad:
            out += ["", T("<b>Πρόσεξε</b>", "<b>Careful</b>")] + ["⚠️ " + x for _, x in bad[:3 if given else 5]]
        if good:
            out += ["", T("<b>Καλά</b>", "<b>Good</b>")] + ["✅ " + x for x in good[:3]]
        out += ["", T("<b>📅 Mint</b>, ώρα του bot", "<b>📅 Mint</b>, my time")]
        for start, _, label, price, most, n in stages:
            out.append(f"• {when(start)}: {esc(label)}, <b>{cost(price)}</b>" + (T(f", έως {most}", f", max {most}") if most else "") + (T(f", {n:,} wallets στη λίστα", f", {n:,} wallets listed") if n else ""))
        gas = ""
        try:
            usd = self.prices.usd(int(self.chain.rpc(chain, "eth_gasPrice", []), 16) * 150000 / 1e18, coin)
            gas = T(" · gas ", " · gas ") + (T("σχεδόν τίποτα", "almost nothing") if usd < .02 else T(f"γύρω στα {money(usd)}", f"about {money(usd)}"))
        except (ApiError, TypeError, ValueError):
            pass
        out.append(T(f"Έχουν βγει {done:,}" + (f" από {supply:,}" if supply else ""), f"Minted {done:,}" + (f" of {supply:,}" if supply else "")) + gas)
        if lists:
            out.append(T("Αν είσαι σε λίστα δεν το βλέπω, δες το στη σελίδα του OpenSea.", "I cannot see if you are on a list, check the OpenSea page."))
        if old:
            out += ["", T("<b>Οι προηγούμενές του σήμερα</b>", "<b>Their earlier ones today</b>")] + [f"• {coll_link(g)}: " + (money(f) if f else T("χωρίς τιμή", "no price")) + ", " + T(many(n, "πώληση", "πωλήσεις") + " σε 30 μέρες", many(n, "sale", "sales") + " in 30 days") for g, f, n in old]
        x = c.get("twitter_username") or ""
        x = x if re.fullmatch(r"\w{1,15}", x) else ""
        links = [f"👤 {facts[0]}"] if who and facts else []
        links += ([f'<a href="https://x.com/{x}">X</a>'] if x else []) + ([f'<a href="{esc(c["project_url"])}">site</a>'] if (c.get("project_url") or "").startswith("https://") else [])
        links.append(f'<a href="{esc(self.ask_grok(slug, x, who))}">' + T("Ρώτα το Grok", "Ask Grok") + "</a>")
        return "\n".join(out + ["", " · ".join(links), T("Βγαίνει από κανόνες, δεν ξέρω αν θα ανέβει.", "Fixed rules, not a prediction.")])

    def ask_grok(self, slug, x, who):
        """X cannot be read by a bot for free. Grok sees it, so the question is handed over ready."""
        text = (f"Research this NFT project before I decide. X account: @{x}. " if x else "Research this NFT project before I decide. ") + (
            f"Collection: https://opensea.io/collection/{slug} . " + (f"Creator wallet: {who} . " if who else "")
            + "Search X and answer short and in plain words: 1) When was the account made, how many followers, do the replies look like real people or bots? "
              "2) Who is behind it, what did they build before, any rug or scam complaints? 3) What did they post the last 7 days: token, staking, promises, dates? "
              "4) What do others say, good and bad? 5) Red flags. Link the posts you used and say what you could not verify. Do not tell me to buy or sell. ")
        return "https://grok.com/?q=" + requests.utils.quote(text + T("Answer in Greek.", "Answer in English."), safe="")

    def find_slug(self, arg):
        arg = arg.split()[0].split("?")[0].rstrip("/")
        m = re.search(r"/(?:item|assets)/([a-z_]+)/(0x[0-9a-fA-F]{40})", arg)
        if m:
            return self.slug_of(m[1], m[2].lower())
        m = re.search(r"/collection/([a-z0-9_-]+)", arg.lower())
        slug = m[1] if m else arg.lower()
        return slug if re.fullmatch(r"[a-z0-9_-]+", slug) else None

    def c_worth(self, arg):
        """A look before you buy. Measured facts and fixed rules, not a prediction."""
        slug = self.find_slug(arg)
        if not slug:
            return T("Στείλε μου ένα link συλλογής από το OpenSea.", "Send me a collection link from OpenSea.")
        self.tg.send(T(f"🔎 Κοιτάω το {esc(slug)}…", f"🔎 Looking at {esc(slug)}…"), silent=True)
        try:
            c, st = self.sea.collection(slug), self.sea.get(f"/collections/{slug}/stats")
            bid, _ = self.sea.best_offer(slug, self.prices)
        except ApiError as e:
            return T(f"Δεν το βρήκα ({esc(e)}).", f"Not found ({esc(e)}).")
        def sales_of(extra):
            try:
                return self.sea.events(f"/events/collection/{slug}", [("event_type", "sale")] + extra, pages=1)[0]
            except ApiError:
                return []
        now, total = time.time(), st.get("total") or {}
        day = next((i for i in st.get("intervals") or [] if i.get("interval") == "one_day"), {})
        floor = self.prices.usd(float(total.get("floor_price") or 0), total.get("floor_price_symbol"))
        d = self.drop_of(slug)
        if d:
            return self.c_mint(slug, d, c, floor)
        fee = min(.5, sum(float(f.get("fee") or 0) for f in c.get("fees") or []) / 100)
        supply, owners, sales = int(c.get("total_supply") or 0), int(total.get("num_owners") or 0), day.get("sales")
        chain = next((x.get("chain") for x in c.get("contracts") or [] if x.get("chain")), "")
        def middle(evs):
            p = [u / int(e.get("quantity") or 1) for e in evs for u in [self.prices.usd(*payment(e))] if u]
            return statistics.median(p) if len(p) >= 5 else None
        recent = sales_of([("limit", 200)])
        was, is_now = middle(sales_of([("before", int(now - 86400)), ("limit", 20)])), middle(sorted(recent, key=lambda e: -(e.get("event_timestamp") or 0))[:20])
        move = is_now / was - 1 if was and is_now else None
        try:
            holders = self.sea.get(f"/collections/{slug}/holders", [("limit", 100)]).get("holders") or []
        except ApiError:
            holders = []
        top, places, sure = self.top_wallets(chain, holders, supply) if supply and holders else (None, [], True)
        base = next(((x.get("address") or "").lower() for x in c.get("contracts") or [] if x.get("address")), "")
        coins = [k for k in (self.chain.token(chain, a) for a in dict.fromkeys([base, self.chain.twin(chain, base)] + [a for a, _, _ in places[:3]]) if a) if k]
        names = dict(self.db.q("SELECT address, label FROM wallets"))
        hold, where = defaultdict(int), {}
        for h in holders:
            if (h.get("address") or "").lower() in names:
                hold[names[h["address"].lower()]] += int(h.get("quantity") or 0)
                where.setdefault(names[h["address"].lower()], h["address"].lower())
        # Whoever sold as many as they bought is already out: not counted as a buyer.
        net = self.db.q("SELECT COALESCE(w.grp, w.address), SUM(CASE e.kind WHEN 'buy' THEN e.qty ELSE -e.qty END), SUM(e.kind='sell') FROM events e JOIN wallets w "
                        "ON w.address=e.address WHERE e.kind IN ('buy','sell') AND e.slug=? AND e.chain=? AND e.ts>=? GROUP BY 1", (slug, chain, int(now) - WINDOW))
        buy, sell = sum(n > 0 for _, n, _ in net), sum(bool(k) for _, _, k in net)
        buyers = len({e.get("buyer") for e in recent})
        try:
            age = max(0, int((now - time.mktime(time.strptime((c.get("created_date") or "")[:10], "%Y-%m-%d"))) / 86400))
        except ValueError:
            age = None

        try:
            born = time.mktime(time.strptime((c.get("created_date") or "")[:10], "%Y-%m-%d"))
        except ValueError:
            born = 0
        cost = self.mint_sample(slug, chain, born) if chain else None
        mint = statistics.mean(cost) if cost else None

        given = self.minters(slug)[1]
        good, bad, score = [], [], -2 if given else 0
        if sales is not None and sales >= 20 and age is not None and age <= 2:
            bad.append(T(f"{sales:,.0f} πωλήσεις το 24ωρο, αλλά μόλις βγήκε, η κίνηση μπορεί να σβήσει", f"{sales:,.0f} sales in 24h, but it just launched, this can fade"))
        elif sales is not None and sales >= 20:
            good.append(T(f"πουλιέται εύκολα, {sales:,.0f} πωλήσεις το 24ωρο", f"easy to sell, {sales:,.0f} sales in 24h")); score += 1
        elif not supply:
            bad.append(T("δεν έχει βγει ακόμη κανένα NFT, δεν μπορώ να κρίνω πωλήσεις", "no NFT is out yet, I cannot judge sales"))
        elif sales is not None and sales < 5:
            bad.append(T(f"δύσκολα θα το πουλήσεις, {many(sales, 'πώληση', 'πωλήσεις')} το 24ωρο", f"hard to sell, {many(sales, 'sale', 'sales')} in 24h")); score -= 2
        if move is not None and move > .4:
            bad.append(T(f"έχει ήδη ανέβει {move:.0%} σε μια μέρα, μπαίνεις μετά την άνοδο", f"already up {move:.0%} in a day, you would be late")); score -= 2
        elif move is not None and move < -.3:
            bad.append(T(f"πέφτει, {move:.0%} σε μια μέρα", f"falling, {move:.0%} in a day")); score -= 1
        elif move is not None and move > .15:
            bad.append(T(f"ανεβαίνει, {move:+.0%} σε μια μέρα", f"rising, {move:+.0%} in a day"))
        elif move is not None and move < -.15:
            bad.append(T(f"πέφτει λίγο, {move:+.0%} σε μια μέρα", f"slipping, {move:+.0%} in a day"))
        elif move is not None:
            good.append(T(f"η τιμή είναι ήρεμη, {move:+.0%} σε μια μέρα", f"calm price, {move:+.0%} in a day")); score += 1
        if age is not None and age <= 14:
            bad.append(T(f"πολύ νέα συλλογή, {many(age, 'ημέρας', 'ημερών')}", f"very new, {many(age, 'day', 'days')} old")); score -= 1
        if supply and owners and owners / supply >= .4 and not given:
            good.append(T(f"μοιρασμένη σε πολλούς, {owners:,} κάτοχοι", f"well spread, {owners:,} holders")); score += 1
        elif supply and owners and owners / supply < .2:
            bad.append(T(f"την κρατάνε λίγοι, {owners:,} κάτοχοι για {supply:,}", f"few holders, {owners:,} for {supply:,}")); score -= 1
        if top and top > .3:
            bad.append(T(f"οι 10 μεγαλύτεροι έχουν το {top:.0%}, μπορούν να ρίξουν την τιμή", f"the top 10 hold {top:.0%}, they can sink the price")
                       + ("" if sure else T(" (ίσως μετράω και συμβόλαια, δεν μπόρεσα να το ελέγξω)", " (may include contracts, I could not check)"))); score -= 1
        if mint and floor and floor / mint >= 1.5:
            bad.append(T(f"όσοι έκαναν mint πλήρωσαν γύρω στα {money(mint)}, τώρα κάνει {floor / mint:.1f}x, έχουν λόγο να πουλήσουν", f"minters paid about {money(mint)}, it now costs {floor / mint:.1f}x that, they have a reason to sell")); score -= 1
        elif mint == 0 and floor and (age is None or age > 30):
            bad.append(T("το mint ήταν μάλλον δωρεάν, ό,τι πουλήσουν είναι κέρδος", "the mint looks free, any sale is profit for them"))
        for k in coins:
            drop = [T(f"{k[h]:+.0f}% σε {t}", f"{k[h]:+.0f}% in {t}") for h, t, low in (("h1", T("1 ώρα", "1h"), -15), ("h24", T("24 ώρες", "24h"), -30)) if isinstance(k[h], (int, float)) and k[h] <= low]
            if drop:
                bad.append(T(f"το ${esc(k['symbol'])} πέφτει, {', '.join(drop)}", f"${esc(k['symbol'])} is falling, {', '.join(drop)}")); score -= 1
        if len(recent) >= 50 and buyers / len(recent) < .25:
            bad.append(T(f"ύποπτη κίνηση, μόνο {many(buyers, 'αγοραστής', 'αγοραστές')} στις {len(recent)} τελευταίες πωλήσεις", f"odd activity, only {many(buyers, 'buyer', 'buyers')} in the last {len(recent)} sales")); score -= 2
        if not c.get("twitter_username"):
            bad.append(T("δεν δηλώνει X", "no X account listed")); score -= 1
        if fee >= .08:
            bad.append(T(f"υψηλά fees, {fee:.1%}", f"high fees, {fee:.1%}")); score -= 1
        if buy:
            good.append(T(f"το αγοράζουν {buy} από τους traders σου", f"{buy} of my traders are buying") if buy > 1 else T("το αγοράζει ένας trader σου", "one of my traders is buying")); score += min(buy, 2)
        if sell:
            bad.append(T(f"πουλάνε {sell} από τους traders σου", f"{sell} of my traders are selling") if sell > 1 else T("ένας trader σου πουλάει", "one of my traders is selling")); score -= min(sell, 2)
        who, facts, plus, minus, extra = self.dev(slug, c.get("owner"))
        if mint and supply and not coins:      # with a token the price keeps moving, a total would be wrong
            facts.append(T(f"Το mint μάζεψε το πολύ γύρω στα {money(mint * supply)} (από δείγμα {len(cost)} mints). Δεν βλέπω πόσα πήρε ο dev.",
                           f"The mint took in at most about {money(mint * supply)} (from a sample of {len(cost)} mints). I cannot see how much the dev got."))
        good, bad, score = good + plus, bad + minus, score + extra
        first, stop = self.alarms(slug, chain, age, (c.get("owner") or "").lower(), fee * 100, floor, bid, x_of(c))
        if stop:
            score = min(score, 2)
        if not floor:
            head = T("❔ Δεν πουλιέται κανένα τώρα", "❔ None for sale right now")
        elif floor > self.budget:
            head = T("👛 Πιο ακριβό από το όριό σου", "👛 Over my budget")
        else:
            head = T("👍 Αξίζει να το δεις", "👍 Worth a look") if score >= 3 else T("👀 Περίμενε και κοίτα", "👀 Wait and watch") if score >= 1 else T("✋ Άσ' το προς το παρόν", "✋ Skip for now")
        out = [f"🔎 <b>{coll_link(slug)}</b> ({esc(chain)})", f"<b>{head}</b>", ""] + (first + [""] if first else []) + (self.gifts(slug, given) + [""] if given else [])
        if floor:
            out.append(T(f"Το φθηνότερο: {money(floor)}", f"Cheapest: {money(floor)}"))
        out.append(T("Καλύτερη προσφορά: ", "Best offer: ") + (money(bid) if bid else T("καμία", "none")))
        if floor and bid:
            lose = floor - bid * (1 - fee)
            out.append(T(f"Αν το πάρεις και το μετανιώσεις αμέσως, χάνεις <b>{money(max(0, lose))}</b> ({max(0, lose) / floor:.0%})", f"Buy it and regret it right away, you lose <b>{money(max(0, lose))}</b> ({max(0, lose) / floor:.0%})"))
        if floor:
            out.append(T(f"Στα ίσα πάνω από {money(floor / (1 - fee))}, συν gas", f"Break even above {money(floor / (1 - fee))}, plus gas"))
        if good:
            out += ["", T("<b>Καλά</b>", "<b>Good</b>")] + ["✅ " + x for x in good]
        if bad:
            out += ["", T("<b>Πρόσεξε</b>", "<b>Careful</b>")] + ["⚠️ " + x for x in bad]
        tied = [T(f"{n / supply:.0%} είναι μέσα σε συμβόλαιο" + (f" ({esc(name)})" if name else "") + ": swap, staking ή pool, όχι φάλαινα",
                  f"{n / supply:.0%} sits in a contract" + (f" ({esc(name)})" if name else "") + ": swap, staking or pool, not a whale") for _, n, name in places if n / supply >= .02]
        tied += [T("Δένεται με το ", "Linked to ") + (f'<a href="{esc(k["url"])}">${esc(k["symbol"])}</a>' if k["url"].startswith("https://") else f"${esc(k['symbol'])}")
                 + T(f", {money(k['price'])}, ρευστότητα {money(k['liq'])}. Αν πέσει αυτό, μπορεί να πέσει και το NFT", f", {money(k['price'])}, liquidity {money(k['liq'])}. If it drops, the NFT can drop too") for k in coins]
        if tied:
            out += ["", T("<b>Τι κρύβεται από πίσω</b>", "<b>Behind it</b>")] + ["🔗 " + x for x in tied]
        out += ["", T("<b>👤 Ποιος το έφτιαξε</b>", "<b>👤 Who made it</b>")] + facts
        people = self.doers(chain, slug, "buy") + self.doers(chain, slug, "sell") + [f"🎒 {esc(k)} " + T(f"κρατάει {v}", f"holds {v}") + (self.entry(where[k], slug, chain) if i < 3 else "") for i, (k, v) in enumerate(sorted(hold.items(), key=lambda x: -x[1])[:5])]
        if people:
            out += ["", T("<b>Οι traders σου</b>", "<b>My traders</b>")] + people
        mine = self.db.q("SELECT n FROM mine WHERE slug=?", (slug,))
        if mine:
            out += ["", T(f"📌 Έχεις ήδη {mine[0][0]}.", f"📌 I already hold {mine[0][0]}.")]
        x = c.get("twitter_username") or ""
        links = ([f'<a href="https://x.com/{x}">X</a>'] if re.fullmatch(r"\w{1,15}", x) else []) + ([f'<a href="{esc(c["project_url"])}">site</a>'] if (c.get("project_url") or "").startswith("https://") else [])
        out += ["", T("Κοίτα και μόνη σου: ", "Look for yourself: ") + " · ".join(links)] if links else []
        ok = x if re.fullmatch(r"\w{1,15}", x) else ""
        out += ["", f'🧠 <a href="{esc(self.ask_grok(slug, ok, who))}">' + T("Ρώτα το Grok για το X και τον dev", "Ask Grok about their X and the dev") + "</a>"]
        return "\n".join(out) + T("\n\nΒγαίνει από κανόνες, δεν ξέρω αν θα ανέβει. Εσύ αποφασίζεις.", "\n\nThis comes from fixed rules, I cannot know if it will go up. I decide.")

    # ---------- commands ----------
    def handle(self, text):
        text = text.strip()
        asked, self.waiting = self.waiting, None
        if text in BUTTONS:
            text = BUTTONS[text]
        elif asked and not text.startswith("/"):
            text = f"{asked} {text}"        # answer to what a button asked
        elif re.search(r"opensea\.io/(\w\w(-\w\w)?/)?(collection|item|assets)/", text) and not text.startswith("/"):
            text = "/worth " + text         # just a link: analyse it
        elif text.startswith("👤 "):
            text = "/did " + text[2:]
        elif not text.startswith("/") and (self.asked_about(text) or re.search(r"\bτι (εκαν|πηρ|αγορ|πουλ|εχει κανει)|what (did|has)", plain(text))):
            text = "/did " + text           # a plain question
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()
        if cmd in ("/add", "/remove", "/same", "/split", "/find", "/budget", "/worth", "/mine") and not arg:
            self.waiting = cmd
            return {"/worth": T("Στείλε μου το link μιας συλλογής ή ενός NFT από το OpenSea και θα σου πω τι βλέπω πριν αγοράσεις.", "Send me an OpenSea link of a collection or an NFT and I will tell you what I see before you buy."),
                    "/add": T("Στείλε μου το όνομα, το link ή τη διεύθυνση 0x του trader.", "Send me the trader's name, link or 0x address."),
                    "/mine": T("Στείλε μου τη διεύθυνση 0x ή το όνομα του δικού σου wallet. Αν το έχεις βάλει στους traders, θα το μεταφέρω.", "Send me the 0x address or name of your own wallet. If it is on the traders list, I will move it."),
                    "/remove": T("Ποιον να βγάλω; Στείλε μου το όνομά του.", "Who should I remove? Send me the name."),
                    "/same": T("Στείλε μου τα δύο ονόματα με ένα κενό ανάμεσα και θα τους μετράω σαν έναν.", "Send me the two names with a space between them and I will count them as one."),
                    "/split": T("Ποιον να χωρίσω; Στείλε μου ένα από τα ονόματά του.", "Who should I split? Send me one of the names."),
                    "/find": T("Στείλε μου το link μιας συλλογής στο OpenSea και θα βρω ποιοι κερδίζουν εκεί.", "Send me an OpenSea collection link and I will find who wins there."),
                    "/budget": T(f"Τώρα σου δείχνω πράγματα έως {money(self.budget)}. Στείλε μου το νέο ποσό, π.χ. 30", f"Showing things up to {money(self.budget)}. Send me the new amount, e.g. 30")}[cmd]
        fn = {"/worth": self.c_worth, "/offers": self.c_offers, "/start": self.c_help, "/help": self.c_help, "/menu": self.c_menu, "/settings": self.c_settings, "/lang": self.c_lang,
              "/explain": self.c_explain, "/about": self.c_about, "/list": self.c_list, "/add": self.c_add, "/mine": self.c_mine,
              "/remove": self.c_remove, "/did": self.c_did, "/same": self.c_same, "/split": self.c_split, "/last": self.c_last, "/find": self.c_find, "/budget": self.c_budget,
              "/advice": lambda _: self.ideas(), "/me": self.c_me, "/today": self.c_today, "/moves": self.c_moves, "/rate": self.c_rate, "/sound": self.c_sound, "/status": self.c_status,
              "/test": self.c_test, "/check": self.c_check, "/notes": self.c_notes,
              "/pause": self.c_pause, "/resume": self.c_resume}.get(cmd)
        return fn(arg) if fn else T("Πάτα ένα από τα κουμπιά κάτω 👇", "Tap one of the buttons below 👇")

    def keyboard(self):
        i = 2 if LANG[0] == "en" else 1
        return {"keyboard": [[{"text": b[i]} for b in row] for row in self.page], "resize_keyboard": True, "is_persistent": True}

    def c_menu(self, _):
        self.page = MAIN
        return T("Τι θέλεις να δεις;", "What do you want to see?")

    def c_settings(self, _):
        self.page = SETTINGS
        return T("⚙️ Τι θέλεις να αλλάξεις;", "⚙️ What do you want to change?")

    def c_lang(self, arg):
        LANG[0] = arg if arg in ("el", "en") else ("el" if LANG[0] == "en" else "en")
        self.db.set("lang", LANG[0])
        self.menu_commands()
        self.page = MAIN
        return T("🇬🇷 Από εδώ και πέρα ελληνικά.", "🇬🇧 English from now on.")

    def menu_commands(self):
        """Telegram's blue Menu button."""
        rows = [("did", "Τι έκανε ένας trader;", "What did a trader do?"), ("worth", "Αξίζει να το πάρω;", "Is it worth it?"), ("offers", "Τα offers μου", "My offers"),
                ("advice", "Τι αγοράζουν τώρα", "What they buy now"), ("me", "Τα δικά μου", "My NFTs"),
                ("today", "Σήμερα και κέρδος τώρα", "Today and profit right now"), ("moves", "Τι κάνουν οι traders σε όσα έχω", "What traders do with what I hold"),
                ("list", "Ποιους βλέπω", "Who I follow"), ("notes", "Πήγε καλά;", "Track record"),
                ("explain", "Τι σημαίνουν τα μηνύματα", "What the messages mean"), ("settings", "Ρυθμίσεις", "Settings"),
                ("check", "Έλεγχος σύνδεσης", "Connection check"), ("about", "Πώς φτιάχτηκε", "How it was made")]
        self.tg.call("setMyCommands", commands=[{"command": c, "description": T(el, en)} for c, el, en in rows])

    def hello(self):
        """Once every time the buttons change, so the new ones appear."""
        menu = str(zlib.crc32(repr((MAIN, SETTINGS)).encode()))
        if self.db.setting("version") != menu:
            self.menu_commands()
            if self.tg.send(self.c_help(""), kb=self.keyboard()):
                self.db.set("version", menu)

    def c_explain(self, _):
        return T("❓ <b>Τι σημαίνουν όσα σου γράφω</b>\n\n"
                 "<b>Trader σου</b>: κάποιος από τη λίστα «Ποιους βλέπω».\n"
                 "<b>Το φθηνότερο</b> (floor): η χαμηλότερη τιμή που ζητάει κάποιος τώρα στη συλλογή.\n"
                 "<b>Πουλήθηκαν 1.339 το 24ωρο</b>: έχει κίνηση, βρίσκεις εύκολα αγοραστή. Κάτω από 5, μπορεί να σου μείνει.\n\n"
                 "🔥 Αγοράζουν το ίδιο πάνω από ένας\n🚨 Κάτι μεγάλο: μαζεύει πολλά ή πουλάνε πολλοί\n📌 Το έχεις κι εσύ\n\n"
                 "👍 Αξίζει να το δεις\n👀 Περίμενε και κοίτα\n✋ Άσ' το\n👛 Πιο ακριβό από το όριό σου\n\n"
                 "Το 👍 βγαίνει από κανόνες: πόσοι αγοράζουν, πόσο ανέβηκε, αν πουλιέται εύκολα. Δεν είναι πρόβλεψη. Δεν αγοράζω ποτέ εγώ, αποφασίζεις εσύ.",
                 "❓ <b>What the messages mean</b>\n\n"
                 "<b>My traders</b>: the wallets on the list I follow.\n<b>Cheapest</b> (floor): the lowest asking price in the collection.\n"
                 "<b>1,339 sold in 24h</b>: active, easy to find a buyer. Under 5, you may get stuck with it.\n\n"
                 "🔥 More than one is buying it\n🚨 Something big: loading up, or many selling\n📌 I hold it too\n\n"
                 "👍 Worth a look\n👀 Wait and watch\n✋ Skip\n👛 Over my budget\n\n"
                 "The 👍 comes from fixed rules: how many buy, how much it already moved, how easily it sells. Not a prediction. The bot never buys, I decide.")

    def c_about(self, _):
        return T("🛠 <b>Πώς φτιάχτηκε</b>\nΤο έφτιαξε η Tzo (@tzogirl) μαζί με τον Claude. Τρέχει όλη μέρα σε ένα παλιό Raspberry Pi 3. Το στήσιμο της πήρε 45 λεπτά, από την κάρτα SD μέχρι να τρέξει.\n\n"
                 "Διαβάζει δημόσια στοιχεία από το OpenSea, μου λέει τι αγοράζουν και τι πουλάνε οι traders που βλέπω, προσέχει τα δικά μου NFT και κρατάει σκορ αν είχε δίκιο.\n\n"
                 "Δεν έχει private keys και δεν μπορεί να αγοράσει ή να πουλήσει.",
                 f"🛠 <b>How it was made</b>\nBuilt by Tzo (@tzogirl) with Claude. Made to run all day on an old Raspberry Pi 3. Her setup took 45 minutes, from SD card to running bot.\n\n"
                 "It reads public OpenSea data, tells me what the traders I follow buy and sell, keeps an eye on my own NFTs and scores its own calls.\n\n"
                 "It holds no private keys and cannot buy or sell.")

    def c_help(self, _):
        self.page = MAIN
        return T(f"👋 <b>Γεια σου {OWNER}!</b>\nΒλέπω τι κάνουν οι traders που διάλεξες και σου γράφω όταν γίνει κάτι. Βλέπω και τα δικά σου NFT.\n\n"
                 "🔎 Πριν αγοράσεις κάτι, στείλε μου το link του από το OpenSea.\n⚡ Μόλις αγοράσεις, θα στο δείξω μόνος μου.\n\nΠάτα τα κουμπιά κάτω 👇",
                 f"👋 <b>Hi {OWNER}!</b>\nI watch the traders you picked and message you when something happens. I watch your own NFTs too.\n\n"
                 "🔎 Before you buy, send me the OpenSea link.\n⚡ Once you buy, I show it on my own.\n\nJust tap the buttons 👇")

    def c_list(self, _):
        out = []
        for a, l in self.db.q("SELECT address, label FROM wallets WHERE main IS NULL ORDER BY label"):
            n = self.db.q("SELECT COUNT(*) FROM wallets WHERE main=?", (a,))[0][0]
            twins = [x for (x,) in self.db.q("SELECT label FROM wallets WHERE main IS NULL AND address<>? AND COALESCE(grp, address)=? ORDER BY label", (a, self.group(a)))]
            out.append(f'• {self.who(a, l)}' + (" +" + many(n, "wallet", "wallets") if n else "") + (T(" 🔗 ίδιος με ", " 🔗 same as ") + ", ".join(esc(x) for x in twins) if twins else "") + f"\n<code>{a}</code>")
            for w, name in self.db.q("SELECT address, label FROM wallets WHERE main=? ORDER BY label, address", (a,)):
                shown = name if name != l else w[:6] + "…" + w[-4:]
                out.append(f'   ↳ <a href="https://opensea.io/{w}">{esc(shown)}</a>')
        return (T("👥 <b>Αυτούς βλέπω</b>\nΓράψε /last και το όνομα για τις κινήσεις του.\n\n", "👥 <b>Who I follow</b>\n\n") if out else "") + "\n".join(out) or T("Κανέναν ακόμη.", "Nobody yet.")

    def pick(self, arg):
        for a, l in self.db.q("SELECT address, label FROM wallets ORDER BY main IS NOT NULL"):
            if arg.lower() in (a, l.lower()):
                return a, l
        return None

    def c_add(self, arg):
        if not arg:
            return T("Γράψε: /add όνομα ή /add 0x...", "Type: /add name or /add 0x...")
        name = arg.split()[0].rstrip("/").split("/")[-1]
        try:
            addr, user = self.sea.find(name)
        except ApiError as e:
            if not ADDR.match(name.lower()) or e.status not in (400, 404):
                return T(f"Δεν το βρήκα ({esc(e)}).", f"Not found ({esc(e)}).")
            addr, user = name.lower(), None
        if not ADDR.match(addr):
            return T("Αυτό το προφίλ έχει μόνο Solana. Εγώ βλέπω μόνο διευθύνσεις 0x.", "This profile only has Solana. I can only watch 0x addresses.")
        if addr in self.my_addresses():
            return T("🙋 Αυτό είναι δικό σου, το βλέπω ήδη στα «Τα δικά μου».", "🙋 This one is yours, already in My NFTs.")
        if self.pick(addr):
            return T("Τον βλέπω ήδη.", "Already watching.")
        label = user or addr[:6] + "…" + addr[-4:]
        x = self.track(addr, label)
        extra = self.db.q("SELECT COUNT(*) FROM wallets WHERE main=?", (addr,))[0][0]
        note = T(f"\nΜαζί με {'άλλο 1 δικό του wallet' if extra == 1 else f'άλλα {extra} δικά του wallets'}.", f"\nPlus {many(extra, 'more wallet', 'more wallets')} of theirs.") if extra else ""
        note += T("\n⚠️ Πολλά wallets για το όριο του key, τα ήσυχα θα τα βλέπω αραιά.", "\n⚠️ Many wallets for one key, quiet ones are checked less often.") if self.quiet() > 3600 else ""
        found = f"X: https://x.com/{x}" if x else T("Δεν δηλώνει X στο OpenSea.", "No X on their OpenSea profile.")
        return T("✅ Βλέπω πλέον τον ", "✅ Now watching ") + f"{esc(label)}\n<code>{addr}</code>\n{found}{note}" + T("\n🙋 Είναι δικό σου; ⚙️ Ρυθμίσεις, «Δικό μου wallet».", "\n🙋 Is it yours? ⚙️ Settings, My own wallet.")

    def c_remove(self, arg):
        hit, own = self.pick(arg), arg.strip().lower()
        if not hit and own in self.my_extra():
            self.db.set("my_extra", ",".join(w for w in self.my_extra() if w != own))
            self.db.set("my_wallets", ",".join(w for w in self.my_addresses() if w != own))
            self.db.set("mine_at", 0)
            return T("🗑 Δεν το μετράω πια για δικό σου.", "🗑 No longer counted as yours.")
        if not hit:
            return T("Δεν είναι στη λίστα.", "Not on the list.")
        main = self.db.q("SELECT main FROM wallets WHERE address=?", (hit[0],))[0][0]
        self.drop(main or hit[0])       # or the second wallet would come back tomorrow
        return T(f"🗑 Δεν βλέπω πια τον {esc(hit[1])}", f"🗑 Stopped watching {esc(hit[1])}")

    def group(self, addr):
        return self.db.q("SELECT COALESCE(grp, address) FROM wallets WHERE address=?", (addr,))[0][0]

    def c_same(self, arg):
        """Two OpenSea profiles that belong to the same person count as one."""
        names = [n.rstrip("/").split("/")[-1] for n in arg.replace(",", " ").split()]
        if len(names) != 2:
            return T("Θέλω δύο ονόματα: /same όνομα1 όνομα2", "I need two names: /same name1 name2")
        hits = [self.pick(n) for n in names]
        for n, hit in zip(names, hits):
            if not hit:
                return T(f"Τον {esc(n)} δεν τον έχω στη λίστα. Πρόσθεσέ τον πρώτα με το ➕.", f"{esc(n)} is not on the list. Add them first with ➕.")
        (a, la), (b, lb) = hits
        one, two = self.group(a), self.group(b)
        if one == two:
            return T("Τους μετράω ήδη σαν έναν.", "Already counted as one.")
        self.db.q("UPDATE wallets SET grp=? WHERE COALESCE(grp, address)=?", (one, two))
        return T(f"🔗 Εντάξει, {esc(la)} και {esc(lb)} μετράνε πλέον σαν ένας.", f"🔗 Done, {esc(la)} and {esc(lb)} now count as one person.")

    def c_split(self, arg):
        hit = self.pick(arg.split()[0].rstrip("/").split("/")[-1]) if arg else None
        if not hit:
            return T("Δεν είναι στη λίστα.", "Not on the list.")
        one = self.group(hit[0])
        if self.db.q("SELECT COUNT(*) FROM wallets WHERE main IS NULL AND COALESCE(grp, address)=?", (one,))[0][0] < 2:
            return T("Δεν είναι ενωμένος με άλλον.", "Not joined with anyone.")
        self.db.q("UPDATE wallets SET grp=main WHERE COALESCE(grp, address)=?", (one,))
        return T("✂️ Εντάξει, μετράνε πάλι χωριστά.", "✂️ Done, they count separately again.")

    def asked_about(self, text):
        """The trader named in a question: (address, name as typed), or None."""
        q = plain(text)
        rows = self.db.q("SELECT address, label FROM wallets ORDER BY main IS NOT NULL")
        for a, l in sorted(rows, key=lambda r: -len(r[1])):
            for name in (plain(l), a):
                if re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])", q):
                    return a, name
        return None

    def bought_for(self, e, group, seen):
        """What this person paid for the NFT they sold, or None."""
        old = [b["usd"] for b in seen if b["kind"] == "buy" and (b["chain"], b["token"]) == (e["chain"], e["token"]) and b["ts"] <= e["ts"] and b["qty"] == e["qty"]]
        if old:
            return old[-1]
        marks = ",".join("?" * len(group))
        row = self.db.q(f"SELECT usd FROM events WHERE kind='buy' AND chain=? AND token=? AND ts<=? AND qty=? AND address IN ({marks}) ORDER BY ts DESC LIMIT 1",
                        (e["chain"], e["token"], e["ts"], e["qty"], *group))
        if row:
            return row[0][0]
        if self.lookups <= 0 or e["qty"] != 1:
            return None
        self.lookups -= 1
        try:
            evs = self.sea.get(f"/events/chain/{e['chain']}/contract/{e['token'].replace('/', '/nfts/', 1)}", [("event_type", "sale"), ("limit", 20)]).get("asset_events") or []
        except ApiError:
            return None
        for ev in sorted(evs, key=lambda x: -int(x.get("event_timestamp") or 0)):
            if (ev.get("buyer") or "").lower() in group and int(ev.get("event_timestamp") or 0) <= e["ts"]:
                return self.prices.usd(*payment(ev))
        return None

    def c_did(self, arg):
        """What exactly did this trader do? Reads OpenSea now, and adds what was already seen."""
        hit = self.asked_about(arg) if arg else None
        if not hit:
            names = [l for (l,) in self.db.q("SELECT label FROM wallets WHERE main IS NULL ORDER BY label")][:40]
            if not names:
                return T("Δεν βλέπω κανέναν ακόμη. Πρόσθεσε έναν trader από τις ⚙️ Ρυθμίσεις.", "I follow nobody yet. Add a trader in ⚙️ Settings.")
            b = [("/did", "👤 " + n, "👤 " + n) for n in names]
            self.page = [b[i:i + 2] for i in range(0, len(b), 2)] + [[("/menu", "⬅️ Πίσω", "⬅️ Back")]]
            return (T("Αυτόν δεν τον βρήκα στη λίστα σου. ", "I did not find that name on your list. ") if arg else "") + T(
                "Για ποιον θέλεις να μάθεις; Πάτα το όνομα, ή γράψε μου π.χ. «τι έκανε ο " + names[0] + " χθες».",
                "Who do you want to know about? Tap a name, or type e.g. \"what did " + names[0] + " do yesterday\".").replace(names[0], esc(names[0]))
        self.page = MAIN
        addr, typed = hit
        q = plain(arg).replace(typed, " ", 1)
        since, until, when = period(q)
        one = self.group(addr)
        rows = self.db.q("SELECT address, label, main FROM wallets WHERE COALESCE(grp, address)=? ORDER BY main IS NOT NULL", (one,))
        group = [a for a, _, _ in rows]
        titles = " + ".join(self.who(a, l) for a, l, m in rows if m is None) or self.who(addr, typed)
        found, missed, cut = {}, set(), False
        for e in self.db.q("SELECT id, address, kind, chain, slug, token, name, qty, usd, ts, tx FROM events WHERE ts>=? AND ts<=? AND address IN (%s)"
                           % ",".join("?" * len(group)), (since, until, *group)):
            found[e[0]] = dict(zip(("id", "address", "kind", "chain", "slug", "token", "name", "qty", "usd", "ts", "tx"), e))
        whole = self.db.setting("one_call") == "1"
        for w in group:
            for chain in [""] if whole else CHAINS:
                try:
                    evs, more = self.sea.events(f"/events/accounts/{w}", ([("chain", chain)] if chain else []) + [
                        ("event_type", "sale"), ("event_type", "mint"), ("event_type", "listing"),
                        ("after", since), ("before", until), ("limit", 200)], pages=3)
                except ApiError as e:
                    if e.status not in (400, 404):
                        missed.add(chain or "OpenSea")
                    continue
                cut = cut or more
                for ev in evs:
                    e = parse(ev, w, ev.get("chain") or chain or "ethereum", self.prices)
                    if e and since <= e["ts"] <= until:
                        if found.get(e["id"], {}).get("kind") == "gift":      # already looked at
                            e["kind"] = "gift"
                        found[e["id"]] = e
        evs = sorted(found.values(), key=lambda e: e["ts"])
        self.judge(evs[::-1], 8)
        sold = {(e["chain"], e["token"], e["tx"]) for e in evs if e["kind"] == "sell"}
        gone = {(e["chain"], e["token"]): e["ts"] for e in evs if e["kind"] == "sell"}
        asks = {(e["chain"], e["token"]): e["id"] for e in evs if e["kind"] == "list"}
        evs = [e for e in evs if not (e["kind"] == "send" and (e["chain"], e["token"], e["tx"]) in sold)
               and not (e["kind"] == "list" and (asks[(e["chain"], e["token"])] != e["id"] or gone.get((e["chain"], e["token"]), 0) >= e["ts"]))]
        everything = evs
        # Only one collection, or only buys or sells, if that is what you asked.
        words = {re.sub(r"\W|_", "", t) for t in q.split()}
        slugs = {e["slug"] for e in evs if any(len(t) >= 4 and re.sub(r"\W|_", "", plain(e["slug"])).startswith(t) for t in words)}
        if slugs:
            evs = [e for e in evs if e["slug"] in slugs]
        buys, sells = bool(re.search(r"αγορ|\bπηρ|bought|\bbuy", q)), bool(re.search(r"πουλ|\bsold|\bsell", q))
        only = buys != sells
        if only:
            evs = [e for e in evs if e["kind"] in (("buy", "mint") if buys else ("sell",))]
        out = [f"🕵️ {titles}\n<b>" + T("Τι έκανε ", "What they did, ") + when + "</b>"]
        nfts = [e for e in evs if e["kind"] in ("buy", "sell")]
        total = []
        for kind, el, en in (("buy", "Αγόρασε", "Bought"), ("sell", "Πούλησε", "Sold")):
            part = [e for e in nfts if e["kind"] == kind]
            if part:
                known = [e["usd"] for e in part if e["usd"] is not None]
                total.append(T(el, en) + f" {sum(e['qty'] for e in part)} NFT, {money(sum(known)) if known else '?'}"
                             + (T(" (μερικές τιμές λείπουν)", " (some prices missing)") if len(known) < len(part) else ""))
        out += [" · ".join(total)] if total else []
        self.lookups = 8
        packs = defaultdict(list)
        for e in evs:
            packs[(e["kind"], e["chain"], e["slug"])].append(e)
        verb = {"buy": T("🟢 <b>Αγόρασε</b>", "🟢 <b>Bought</b>"), "sell": T("🔴 <b>Πούλησε</b>", "🔴 <b>Sold</b>"), "mint": T("✨ <b>Πήρε (mint ή δώρο)</b>", "✨ <b>Minted or got</b>"),
                "gift": T("🎁 <b>Του έστειλαν, δεν το αγόρασε</b>", "🎁 <b>Was sent, not bought</b>"),
                "list": T("🏷 <b>Έβαλε προς πώληση</b>", "🏷 <b>Listed</b>"), "send": T("📤 <b>Έστειλε αλλού</b>", "📤 <b>Sent elsewhere</b>")}
        order = sorted(packs.items(), key=lambda p: (p[0][0] not in ("buy", "sell"), -p[1][-1]["ts"]))
        for (kind, chain, slug), pack in order[:15]:
            out += ["", f"{verb[kind]} {sum(e['qty'] for e in pack)}× {coll_link(slug)} ({esc(chain)})"]
            for e in pack[::-1][:6]:
                item = f'<a href="https://opensea.io/item/{esc(chain)}/{esc(e["token"])}">{esc(e["name"])}</a>' + (f" ×{e['qty']}" if e["qty"] > 1 else "")
                line = f"• {time.strftime('%d/%m %H:%M', time.localtime(e['ts']))} {item}"
                if kind in ("buy", "sell", "list"):
                    line += ", " + (T("ζητάει ", "asking ") if kind == "list" else "") + money(e["usd"])
                if kind == "sell":
                    paid = self.bought_for(e, group, everything)
                    if paid is not None and e["usd"] is not None:
                        gain = e["usd"] - paid
                        line += T(f" (το είχε πάρει {money(paid)}, {'📈 +' if gain >= 0 else '📉 -'}{money(abs(gain))})", f" (paid {money(paid)}, {'📈 +' if gain >= 0 else '📉 -'}{money(abs(gain))})")
                out.append(line)
            if len(pack) > 6:
                out.append(T(f"…και άλλα {len(pack) - 6}", f"…and {len(pack) - 6} more"))
        if len(order) > 15:
            out += ["", T(f"…και κινήσεις σε {'άλλη 1 συλλογή' if len(order) == 16 else f'άλλες {len(order) - 15} συλλογές'}. Ρώτα με για μία μέρα ή μία συλλογή.", f"…and moves in {many(len(order) - 15, 'more collection', 'more collections')}. Ask me for one day or one collection.")]
        coins = []
        if not only and not slugs:
            for w in group:
                try:
                    acts = self.sea.swaps(w)
                except ApiError as e:
                    if e.status not in (400, 404):
                        missed.add("tokens")
                    continue
                for a in acts:
                    ts = float(a.get("timestamp") or 0)
                    ts = ts / 1000 if ts > 1e11 else ts
                    src, dst = a.get("from_token") or {}, a.get("to_token") or {}
                    if a.get("type") == "swap" and src and dst and since <= ts <= until:
                        coins.append((ts, a, src, dst))
        lines = []
        for ts, a, src, dst in sorted(coins, key=lambda c: -c[0])[:8]:
            try:
                usd = max(float(src.get("amount_usd") or 0), float(dst.get("amount_usd") or 0))
                lines.append(f"• {time.strftime('%d/%m %H:%M', time.localtime(ts))} {amount(src.get('amount_token'))} {esc(self.token_name(src, a))} → "
                             f"{amount(dst.get('amount_token'))} {esc(self.token_name(dst, a))}" + (f", {money(usd)}" if usd else ""))
            except ValueError:
                continue
        if lines:
            out += ["", T("🔄 <b>Άλλαξε tokens</b>", "🔄 <b>Swapped tokens</b>")] + lines
        if not packs and not lines:
            out.append(T("Δεν βρήκα καμία τέτοια κίνηση.", "I found no such move."))
        if missed:
            out += ["", T("⚠️ Δεν μπόρεσα να διαβάσω: ", "⚠️ Could not read: ") + esc(", ".join(sorted(missed))) + T(". Μπορεί να λείπει κάτι.", ". Something may be missing.")]
        if cut:
            out += ["", T("⚠️ Έκανε πάρα πολλά και δεν τα διάβασα όλα. Ρώτα με για λιγότερες μέρες.", "⚠️ Too many moves, I did not read them all. Ask for fewer days.")]
        return "\n".join(out)

    def c_last(self, arg):
        ws = self.wallets()
        hit = self.pick(arg) if arg else (ws[0] if ws else None)
        if not hit:
            return T("Δεν είναι στη λίστα.", "Not on the list.")
        rows = self.db.q("SELECT kind, slug, name, usd, ts FROM events WHERE address IN "
                         "(SELECT address FROM wallets WHERE COALESCE(grp, address)=?) AND kind IN ('buy','sell','mint','gift') "
                         "ORDER BY ts DESC LIMIT 12", (self.group(hit[0]),))
        icon = {"buy": "🟢", "sell": "🔴", "mint": "✨", "gift": "🎁"}
        return f"<b>{esc(hit[1])}</b>\n" + ("\n".join(
            f"{icon[k]} {time.strftime('%d/%m %H:%M', time.localtime(t))} {coll_link(s)} {esc(n)} {'' if k in ('mint', 'gift') else money(u)}"
            for k, s, n, u, t in rows) or T("Καμία κίνηση από τότε που τον βλέπω (και 3 μέρες πριν).", "No activity since I started watching (and 3 days before)."))

    def c_find(self, arg):
        slug = arg.split("?")[0].rstrip("/").split("/")[-1].lower()
        if not re.fullmatch(r"[a-z0-9_-]+", slug):
            return T("Γράψε: /find και το όνομα από το link της συλλογής", "Type: /find and the name from the collection link")
        self.tg.send(T(f"🔎 Ψάχνω στις πωλήσεις του {esc(slug)}…", f"🔎 Searching {esc(slug)} sales…"), silent=True)
        try:
            evs, _ = self.sea.events(f"/events/collection/{slug}", [("event_type", "sale"), ("limit", 200)], pages=10)
        except ApiError as e:
            return T(f"Δεν τα κατάφερα ({esc(e)}).", f"Did not work ({esc(e)}).")
        rows = find_flippers(evs, self.prices, self.budget)[:5]
        if not rows:
            return T(f"Σε {len(evs)} πωλήσεις δεν βρήκα κανέναν που να κερδίζει συχνά αγοράζοντας έως {money(self.budget)}. Δοκίμασε άλλη συλλογή.",
                     f"In {len(evs)} sales I found nobody who wins often buying up to {money(self.budget)}. Try another collection.")
        out = [f"<b>{esc(slug)}</b>: {len(evs)} " + T("πωλήσεις", "sales")]
        for r in rows:
            out.append(f'\n<a href="https://opensea.io/{r["address"]}">{r["address"][:8]}…</a> '
                       f'+{money(r["profit"])}, ' + T(f'{r["wins"]} στις {r["flips"]} με κέρδος, αγοράζει κοντά στα {money(r["median"])}, κρατάει ακόμη {r["open"]}',
                                                       f'{r["wins"]} of {r["flips"]} in profit, buys around {money(r["median"])}, still holds {r["open"]}') + f'\n<code>/add {r["address"]}</code>')
        out.append(T("\nΠριν τα fees, με σημερινή τιμή ETH. Δες το προφίλ πριν τον προσθέσεις.", "\nBefore fees, at today's ETH price. Check the profile before adding."))
        return "\n".join(out)

    def c_rate(self, arg):
        names = arg.replace(",", " ").split()[:10]
        if not names:
            return T("Γράψε: /rate όνομα1 όνομα2 (έως 10 τη φορά)", "Type: /rate name1 name2 (up to 10)")
        self.tg.send(T(f"🔎 Κοιτάω {len(names)}, θέλει λίγα λεπτά…", f"🔎 Rating {len(names)}, takes a few minutes…"), silent=True)
        out, since = [], int(time.time()) - 90 * 86400
        for raw in names:
            name = raw.rstrip("/").split("/")[-1]
            try:
                addr, user = self.sea.find(name)
                if not ADDR.match(addr):
                    raise ApiError(0, T("όχι διεύθυνση 0x", "not a 0x address"))
                evs = []
                for chain in CHAINS:
                    evs += self.sea.events(f"/events/accounts/{addr}", [
                        ("chain", chain), ("event_type", "sale"), ("after", since), ("limit", 200)], pages=3)[0]
                try:
                    x = self.sea.x_handle(addr)
                except ApiError:
                    x = None
            except ApiError as e:
                out.append((-1e9, f"❔ {esc(name)}: {esc(e)}"))
                continue
            flips, still = match_flips(evs, addr, self.prices)
            link = f'<a href="https://opensea.io/{addr}">{esc(user or name)}</a>' + (
                f' (<a href="https://x.com/{x}">X</a>)' if x else "")
            if len(flips) < 5:
                out.append((-1e8, T(f"➖ {link}: μόνο {many(len(flips), 'αγοραπωλησία', 'αγοραπωλησίες')}, λίγες για συμπέρασμα", f"➖ {link}: only {many(len(flips), 'trade', 'trades')}, too few to judge")))
                continue
            wins, profit = sum(b < s for b, s in flips), sum(s - b for b, s in flips)
            med = statistics.median(b for b, _ in flips)
            good = profit > 0 and wins / len(flips) >= .55
            mark = "⭐" if good and med <= self.budget else "💰" if good else "❌"
            sign = "+" if profit >= 0 else "-"
            out.append((profit if good else profit - 1e6,
                        f"{mark} {link}: {sign}{money(abs(profit))}, " + T(f"{wins} στις {len(flips)} με κέρδος, αγοράζει κοντά στα {money(med)}, κρατάει ακόμη {still}",
                                f"{wins} of {len(flips)} in profit, buys around {money(med)}, still holds {still}")))
        out.sort(key=lambda t: -t[0])
        return ("\n".join(t for _, t in out) + "\n\n" + T("⭐ κερδίζει με ποσά σαν τα δικά σου · 💰 κερδίζει αλλά με ακριβά · ❌ δεν κερδίζει\n90 μέρες, πριν τα fees. Όσα κρατάει ακόμη δεν μετράνε σαν χασούρα.",
                "⭐ wins in my budget · 💰 wins but expensive · ❌ does not win\n90 days, before fees. Unsold items are not counted as losses."))

    def mine_now(self):
        """[(collection, how many, price)], best first. The ones worth most get a fresh price."""
        def rows():
            old = self.db.q("SELECT m.slug, m.n, f.usd FROM mine m LEFT JOIN floors f ON f.slug=m.slug")
            fresh = {k[4:]: float(v) for k, v in self.db.q("SELECT k, v FROM settings WHERE k LIKE 'now|%'")}
            got = [(g, n, fresh.get(g, usd)) for g, n, usd in old]
            return sorted([r for r in got if r[2] is not None], key=lambda r: -r[1] * r[2])
        lately = [g for (g,) in self.db.q("SELECT DISTINCT t.slug FROM trades t JOIN mine m ON m.slug=t.slug WHERE t.ts>?", (int(time.time()) - 3 * 86400,))]
        for slug in list(dict.fromkeys([r[0] for r in rows()[:8]] + lately[:4])):
            try:
                floor, sym, _ = self.sea.stats(slug)
            except ApiError as e:
                log.warning("price %s: %s", slug, e)
                continue
            usd = self.prices.usd(floor, sym) if floor else None
            if usd:
                self.db.set(f"now|{slug}", usd)
        return rows()

    def c_me(self, arg):
        if arg:
            name = arg.split()[0].rstrip("/").split("/")[-1]
            try:
                self.sea.resolve(name)
            except ApiError as e:
                return T(f"Δεν το βρήκα ({esc(e)}).", f"Not found ({esc(e)}).")
            self.db.set("me", name)
            self.db.set("mine_at", 0)
            return T(f"🙋 Εντάξει, εσύ είσαι η {esc(name)}. Διαβάζω τι έχεις σε λίγα λεπτά.", f"🙋 OK, you are {esc(name)}. Reading what you hold in a few minutes.")
        me = esc(self.db.setting("me", ME))
        if not me:
            self.waiting = "/me"
            return T("Στείλε μου το όνομά σου στο OpenSea ή τη διεύθυνση 0x, για να βλέπω τι έχεις.", "Send me your OpenSea name or 0x address, so I can see what you hold.")
        try:
            self.scan_mine(now_please=True)
        except ApiError as e:
            log.warning("mine: %s", e)
        kinds, total = self.db.q("SELECT COUNT(*), COALESCE(SUM(n),0) FROM mine")[0]
        if not total:
            return T(f"🙋 {OWNER}, σε ξέρω ως {me} στο OpenSea, αλλά δεν έχω διαβάσει ακόμη τι έχεις. Δοκίμασε σε λίγα λεπτά.",
                     f"🙋 {OWNER}, I know you as {me} on OpenSea but have not read your NFTs yet. Try in a few minutes.")
        wallets = len([w for w in (self.db.setting("my_wallets") or "").split(",") if w])
        out = [T(f"🙋 <b>{OWNER}, αυτά είναι τα δικά σου</b>", f"🙋 <b>{OWNER}'s NFTs</b>"),
               T(f"Προφίλ {me}: {total} NFT σε {kinds} συλλογές, από {wallets} wallets", f"Profile {me}: {total} NFTs in {kinds} collections, from {wallets} wallets")]
        rows = self.mine_now()
        if rows:
            worth = money(sum(n * (usd or 0) for _, n, usd in rows))
            out.append(T(f"Αξία περίπου {worth}, αν πουλιόταν το καθένα στη φθηνότερη τιμή του", f"Worth about {worth} at the lowest asking prices"))
            if len(rows) < kinds:
                out.append(T(f"(έχω δει τιμές σε {len(rows)} από τις {kinds}, συνεχίζω)", f"(prices for {len(rows)} of {kinds} so far)"))
            out += ["", T("<b>Τα πιο ακριβά σου</b>", "<b>Most valuable</b>")]
            pos, was = self.positions(), {g: (u, t) for g, u, t in self.db.q("SELECT slug, usd, ts FROM floors")}
            for g, n, usd in [r for r in rows[:6] if r[2]]:
                old, ts = was.get(g) or (None, 0)
                line = f"• {coll_link(g)} ×{n}: <b>{money(usd)}</b>" + (T(" το ένα", " each") if n > 1 else "")
                if old and abs(usd / old - 1) >= .01:
                    line += T(f", πριν {money(old)}", f", was {money(old)}") + f" ({usd / old - 1:+.0%}, {ago(ts)})"
                known, cost = pos.get(g, (0, 0))
                line += "\n   " + (T("Έδωσες", "Paid") + f" {money(cost / known)}" + (T(" το ένα", " each") if known > 1 else "") + (T(f" για {known}", f" for {known}") if known < n else "") if known else
                                   T("Δεν ξέρω τι έδωσες", "Cost unknown"))
                try:
                    _, bid, fee = self.price(g, 3600)
                    line += T(", καλύτερη προσφορά δίνει ", ", best offer gives ") + money(bid * (1 - fee)) if bid else T(", καμία προσφορά", ", no offers")
                except ApiError as e:
                    log.warning("offer %s: %s", g, e)
                out.append(line)
        gone = self.db.q("SELECT e.slug, COUNT(DISTINCT COALESCE(w.grp, w.address)), MAX(e.ts), e.usd FROM events e JOIN mine m ON m.slug=e.slug JOIN wallets w ON w.address=e.address "
                         "WHERE e.ts>=? AND e.kind='sell' GROUP BY e.slug ORDER BY 2 DESC, 3 DESC LIMIT 6", (int(time.time()) - WINDOW,))
        if gone:
            out += ["", T("<b>Οι traders σου πούλησαν (3 μέρες)</b>", "<b>My traders sold (3 days)</b>")]
            out += [f"⚠️ {coll_link(g)}: " + T(many(n, "trader", "traders") + f", τελευταία {money(usd)}, {ago(ts)}", many(n, "trader", "traders") + f", last at {money(usd)}, {ago(ts)}") for g, n, ts, usd in gone]
        return "\n".join(out + ["", T("<b>Οι κινήσεις σου</b>", "<b>My trades</b>")] + self.my_last() + self.my_result())

    def c_sound(self, arg):
        if arg not in ("all", "signals"):
            return T("Γράψε /sound all ή /sound signals", "Type /sound all or /sound signals")
        self.db.set("sound", arg)
        return T("🔔 Θα χτυπάω σε όλα", "🔔 Sound on everything") if arg == "all" else T("🔕 Θα χτυπάω μόνο στα δυνατά, τα άλλα έρχονται αθόρυβα", "🔕 Sound only on strong signals, the rest arrive silently")

    def c_budget(self, arg):
        try:
            v = float(arg.replace("$", "").replace(",", "."))
            if not 0 < v < 1e6:
                raise ValueError
        except ValueError:
            return T(f"Δεν κατάλαβα το ποσό. Τώρα είναι {money(self.budget)}.", f"Did not get the amount. It is {money(self.budget)} now.")
        self.db.set("budget", v)
        return T(f"👛 Εντάξει, σου δείχνω πράγματα έως {money(v)}", f"👛 OK, showing things up to {money(v)}")

    def c_pause(self, arg):
        try:
            hours = float(arg.replace(",", ".")) if arg else 3
            if not 0 < hours <= 72:
                raise ValueError
        except ValueError:
            return T("Γράψε /pause 3 (ώρες, έως 72)", "Type /pause 3 (hours, up to 72)")
        until = time.time() + hours * 3600
        self.db.set("pause", until)
        when = time.strftime("%d/%m %H:%M", time.localtime(until))
        return T(f"⏸ Σταμάτησα ως τις {when}. Ό,τι γίνει στο μεταξύ θα το δω μετά. Για πιο νωρίς, πάτα ▶️ Συνέχισε.",
                 f"⏸ Paused until {when}. I will catch up afterwards. Tap ▶️ Resume to start sooner.")

    def c_resume(self, _):
        self.db.set("pause", 0)
        return T("▶️ Συνεχίζω, ξανακοιτάω σε λίγα λεπτά.", "▶️ Back on, next check in a few minutes.")

    def c_status(self, _):
        if self.paused():
            head = T("⏸ Είμαι σε παύση. Πάτα ▶️ Συνέχισε.", "⏸ Paused. Tap ▶️ Resume.")
        elif self.errors:
            head = T("⚠️ Κάτι δεν απαντάει: ", "⚠️ Something is not answering: ") + esc("; ".join(self.errors[:5]))
        elif self.last_ok:
            head = T("✅ Δουλεύω κανονικά. Κοίταξα ", "✅ Working fine. Last check ") + ago(self.last_ok) + "."
        else:
            head = T("⏳ Κάνω τον πρώτο έλεγχο, θέλει λίγη ώρα.", "⏳ Doing the first check, takes a while.")
        if getattr(self.sea, "hold", 0) > time.time():
            head += T("\n🐢 Πάω πιο αργά τώρα, για να μη χτυπήσω στο όριο του OpenSea.", "\n🐢 Going slower now to stay under the OpenSea limit.")
        return head + "\n" + T(f"Βλέπω {len(self.wallets())} wallets σε {len(CHAINS)} αλυσίδες.", f"Watching {len(self.wallets())} wallets on {len(CHAINS)} chains.")

    def c_check(self, _):
        """Real calls, one of each kind. Says what each part answered."""
        out, seen, slug = [], 0, None

        def step(name, fn):
            try:
                ok, note = fn()
            except ApiError as e:
                ok, note = False, str(e) + (T(", το key δεν ισχύει ή έληξε", ", invalid or expired key") if e.status in (401, 403) else "")
            except Exception as e:
                log.exception("check")
                ok, note = False, T("απρόσμενη απάντηση: ", "unexpected answer: ") + type(e).__name__
            out.append(f"{'✅' if ok else '❌'} {name}: {esc(note)}")
            return ok

        me, who = self.db.setting("me", ME), {}

        def profile():
            who["me"] = self.sea.resolve(me)[0] if me else self.sea.stats("boredapeyachtclub") and ""
            if not me:
                return True, T("απαντάει", "answers")
            return bool(ADDR.match(who["me"])), T(f"βρήκα το προφίλ {me}", f"found profile {me}")

        def boss():
            ws = self.wallets()
            who["him"], label = ws[0] if ws else (self.sea.resolve(SEED[0][0])[0], SEED[0][0])
            return True, f"{label}, {len(self.sea.linked(who['him']))} " + T("δημόσια wallets", "public wallets")

        def moves(chain):
            nonlocal seen, slug
            evs, _ = self.sea.events(f"/events/accounts/{who['him']}", [
                ("chain", chain), ("event_type", "sale"), ("event_type", "mint"), ("event_type", "transfer"),
                ("event_type", "listing"), ("limit", 50)], pages=1)
            good = 0
            for ev in evs:
                nft = ev.get("nft") or ev.get("asset") or {}
                kind = ev.get("order_type") if ev.get("event_type") == "order" else ev.get("event_type")
                if kind in ("sale", "mint", "transfer", "listing") and nft.get("collection") and ev.get("event_timestamp"):
                    good, slug = good + 1, slug or nft["collection"]
            seen += len(evs)
            return good >= len(evs) * .8, T(f"{len(evs)} κινήσεις, κατάλαβα {good}", f"{len(evs)} events, understood {good}")

        def swaps():
            a = self.sea.swaps(who["him"])
            return True, T(f"{len(a)} ανταλλαγές token", f"{len(a)} token swaps")

        def floor():
            f, sym, day = self.sea.stats(slug)
            return True, f"{slug}, floor {f:g} {sym}, {day} " + T("πωλήσεις 24ώρου", "sales in 24h")

        def nfts():
            return True, str(sum(self.sea.holdings("ethereum", who["me"]).values())) + T(" NFT σου στο ethereum", " of my NFTs on ethereum")

        def price():
            p = self.prices.usd(1, "ETH")
            return bool(p), f"ETH {money(p)}"

        if step("OpenSea key", profile):
            if me:
                step(T("Τα NFT σου", "My NFTs"), nfts)
            if (self.wallets() or SEED) and step("Trader", boss):
                for chain in CHAINS:
                    step(T("Κινήσεις ", "Activity ") + chain, lambda: moves(chain))
                step("Tokens", swaps)
                if slug:
                    step("Floor", floor)
        step(T("Τιμές", "Prices"), price)
        bad = sum(t.startswith("❌") for t in out)
        end = (T(f"⚠️ {bad} θέλουν διόρθωση. Δες το log.", f"⚠️ {bad} need fixing, see the log.") if bad else
               T("Όλα απαντάνε σωστά.", "Everything works.") if seen or not (self.wallets() or SEED) else T("⚠️ Απαντάνε όλα, αλλά δεν ήρθε καμία κίνηση για να ελέγξω ότι τις διαβάζω.", "⚠️ All answer, but there was no activity to test reading."))
        return T("<b>Έλεγχος</b>\n", "<b>Check</b>\n") + "\n".join(out) + "\n\n" + end

    def c_test(self, _):
        return T("🚨 <b>Δοκιμή</b>\nΑν το άκουσες, οι ειδοποιήσεις δουλεύουν.", "🚨 <b>Test</b>\nIf you heard this, alerts work.")

    def commands(self):
        offset = None
        while True:
            try:
                ups = self.updates(offset)
                for u in ups or []:
                    offset = u["update_id"] + 1
                    if u.get("callback_query"):
                        self.tapped(u["callback_query"])
                        continue
                    m = u.get("message") or {}
                    # Answers only in your own chat.
                    if str((m.get("chat") or {}).get("id")) != self.tg.chat or not m.get("text"):
                        continue
                    try:
                        self.tg.send(self.handle(m["text"]), kb=self.keyboard())
                    except Exception:
                        log.exception("command")
                        self.tg.send(T("Κάτι στράβωσε, δοκίμασε ξανά.", "Something went wrong, try again."))
                if ups is None:
                    time.sleep(5)
            except Exception:
                log.exception("commands")
                time.sleep(5)

    def tapped(self, q):
        m = q.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != self.tg.chat:
            return
        self.tg.call("answerCallbackQuery", callback_query_id=q["id"])
        try:
            self.tg.send(self.press(q.get("data")), silent=True)
        except Exception:           # the buttons stay, so you can tap again
            log.exception("button")
            self.tg.send(T("Κάτι στράβωσε, δοκίμασε ξανά.", "Something went wrong, try again."))
            return
        rows = ((m.get("reply_markup") or {}).get("inline_keyboard")) or []
        to = (q.get("data") or "").partition(":")[2]
        left = [row for row in rows if not any((b.get("callback_data") or "").endswith(to) for b in row)]
        self.tg.call("editMessageReplyMarkup", chat_id=self.tg.chat, message_id=m.get("message_id"), reply_markup={"inline_keyboard": left})

    def updates(self, offset):
        try:
            r = requests.post(self.tg.base + "getUpdates", timeout=60,
                              json={"offset": offset, "timeout": 45, "allowed_updates": ["message", "callback_query"]})
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            log.warning("getUpdates: %s", type(e).__name__)
            return None
        if not body.get("ok"):
            log.warning("getUpdates: %s", body.get("description"))
            return None
        return body["result"]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    missing = [k for k in ("TELEGRAM_TOKEN", "CHAT_ID", "OPENSEA_API_KEY") if not os.getenv(k)]
    if missing:
        raise SystemExit("Missing from .env: " + ", ".join(missing))
    bot = Bot(OpenSea(os.environ["OPENSEA_API_KEY"]), Telegram(os.environ["TELEGRAM_TOKEN"], os.environ["CHAT_ID"]),
              Store(os.path.join(HERE, "watch.db")), Prices())
    if "--check" in sys.argv:       # setup.sh calls this before starting the service
        logging.disable(logging.CRITICAL)
        if not bot.tg.send(T("Το Telegram συνδέθηκε. Ελέγχω και το OpenSea…", "Telegram connected. Checking OpenSea…")):
            raise SystemExit("❌ Telegram: wrong token or chat ID, or you have not pressed Start in the bot.")
        report = bot.c_check("")
        bot.tg.send(report)
        print(html.unescape(re.sub(r"<[^>]+>", "", report)))
        raise SystemExit(1 if "❌ OpenSea key" in report else 0)
    bot.hello()
    threading.Thread(target=bot.commands, daemon=True).start()
    threading.Thread(target=bot.mine_loop, daemon=True).start()
    bot.watch()


if __name__ == "__main__":
    main()
