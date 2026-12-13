"""Compound v3 (Comet) engine: `python -m liqbot -c config.arbitrum.toml compound`.

How Compound v3 pays liquidators (research/OTHER_MARKETS.md):
  1. `absorb(accounts)`: anyone may absorb an underwater account. The protocol takes its
     collateral and pays its debt from reserves. No reward by itself.
  2. `buyCollateral(asset, base)`: the protocol sells the collateral it holds at a discount of
     storeFrontPriceFactor x (1 - liquidationFactor), 2-6% on Arbitrum, while its reserves are
     under target.

On Arbitrum over 30 days, about 112k USD of that discount was taken in the same transaction as
the absorb (a race when the price moves), and about 90k USD later, from collateral left with the
protocol and sold in pieces, where choosing the size against DEX slippage matters more than speed.

This engine does both: it tracks every borrower, recomputes health locally on each price, confirms
on-chain, and for every collateral asset sizes a purchase (absorbing first when someone is
underwater), flash-borrows the base asset (Balancer at 0% when it holds enough, else Aave),
sells the collateral on a DEX and books the result: paper trade, or a live transaction.
It also checks prices a few seconds in the future (pre-arming, as on Aave).
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from web3 import Web3

from .chain import ARBITRUM_CHAINS, ARBSYS, SEL_ARB_BLOCK_NUMBER, SEL_BLOCK_NUMBER, Chain, artifact
from .config import Config
from .fast import Notifier
from .routes import Route, build_routes
from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS comet_accounts (
    comet TEXT, address TEXT, debt_usd REAL, coll_usd REAL, health REAL, updated REAL,
    PRIMARY KEY (comet, address));
"""
FACTOR = 10**18
PRICE = 10**8  # Comet prices are USD with 8 decimals
SIZES = (1.0, 0.5, 0.25, 0.1)  # fractions of everything for sale that get simulated
SLICE = 2000  # accounts per refresh step
RETRY_TICKS = 15
DUST_USD = 5.0  # debts smaller than this are not worth the gas of an absorb: not watched
RECEIPT_TIMEOUT = 120


def _topic(sig: str) -> str:
    return Web3.to_hex(Web3.keccak(text=sig))


WITHDRAW = _topic("Withdraw(address,address,uint256)")
# Events that change an account's position, and which topic holds the account.
TOUCH = {
    WITHDRAW: [1],
    _topic("Supply(address,address,uint256)"): [2],
    _topic("SupplyCollateral(address,address,address,uint256)"): [2],
    _topic("WithdrawCollateral(address,address,address,uint256)"): [1],
    _topic("TransferCollateral(address,address,address,uint256)"): [1, 2],
    _topic("AbsorbDebt(address,address,uint256,uint256)"): [2],
}
BUY = _topic("BuyCollateral(address,address,uint256,uint256)")


def _addr(topic) -> str:
    return Web3.to_checksum_address(bytes(topic)[-20:])


@dataclass
class Asset:
    address: str
    symbol: str
    scale: int
    feed: str
    lcf: int  # liquidateCollateralFactor, 1e18 = 100%
    liq_factor: int


@dataclass
class Market:
    address: str
    name: str
    base: str
    base_symbol: str
    base_scale: int
    base_feed: str
    sf: int  # storeFrontPriceFactor
    target: int
    assets: dict[str, Asset]
    # live state, refreshed every tick
    prices: dict[str, int] = field(default_factory=dict)  # feed -> price
    reserves: int = 0
    for_sale: dict[str, int] = field(default_factory=dict)  # asset -> collateral held by the protocol
    usd_rate: float = 1.0  # USD per unit of this market's prices (the WETH market prices in ETH)

    def discount(self, a: Asset) -> int:
        return self.sf * (FACTOR - a.liq_factor) // FACTOR

    def base_for(self, a: Asset, amount: int, prices: dict | None = None) -> int:
        """Base asset needed to buy `amount` of collateral (Comet's quoteCollateral, inverted)."""
        p = prices or self.prices
        discounted = p[a.feed] * (FACTOR - self.discount(a)) // FACTOR
        return amount * discounted * self.base_scale // (p[self.base_feed] * a.scale)

    def usd(self, token: str, amount: int, prices: dict | None = None) -> float:
        p = prices or self.prices
        if token == self.base:
            return amount * p[self.base_feed] / self.base_scale / PRICE * self.usd_rate
        a = self.assets[token]
        return amount * p[a.feed] / a.scale / PRICE * self.usd_rate

    @property
    def selling(self) -> bool:
        return self.reserves < 0 or self.reserves < self.target


@dataclass
class Position:
    debt: int
    collateral: dict[str, int]


@dataclass
class CometOpp:
    market: Market
    asset: Asset
    absorb: list[str]
    route: Route
    params: tuple
    profit: int  # base units
    profit_usd: float
    gas: int
    gas_price: int
    gas_usd: float
    size: int  # base paid to the protocol
    key: tuple

    @property
    def net_usd(self) -> float:
        return self.profit_usd - self.gas_usd


class CompoundEngine:
    def __init__(self, cfg: Config, chain: Chain, store: Store, notifier: Notifier | None = None):
        self.cfg, self.chain, self.store = cfg, chain, store
        self.w3 = chain.w3
        self.notify = notifier or Notifier(cfg.notify_url)
        store.db.executescript(SCHEMA)
        self.abi = artifact("IComet")["abi"]
        self.comet = self.w3.eth.contract(abi=self.abi)  # encoder only
        self.markets = [self.load_market(a) for a in cfg.comp_comets]
        self.by_address = {m.address: m for m in self.markets}
        self.pos: dict[tuple[str, str], Position] = {}
        self.workers = ThreadPoolExecutor(cfg.workers)
        self.done: set[tuple] = set()
        self.retry_at: dict[tuple, int] = {}
        self.misses: dict[tuple, int] = {}
        self.route_rank: dict[tuple, list[str]] = {}
        self.vault_balance: dict[str, tuple[int, float]] = {}
        self.liquidatable: dict[str, list[str]] = {m.address: [] for m in self.markets}
        self.armed: dict[tuple, dict] = {}
        self.future_signature: tuple = ()
        self.future_tried: set[tuple[str, str]] = set()
        self.pending: list[dict] = []
        self.nonce = None
        self.gas_units = cfg.comp_gas_units
        self.native_usd = (0.0, 0.0)  # (price, fetched at)
        self.tick_no = 0
        self.head = 0
        self.last_logs = self.last_rescan = self.last_hot = self.last_future = 0.0
        self.rescan_cursor = 0
        self.stats = dict(scans=0, evaluated=0, booked=0, rival_buys=0, rivals_after_us=0, pending_prices=0,
                          armed=0, fired=0, taken_first=0, unchecked=0, best_usd=None, best_what="", since=time.time())
        last = store.get("comp_status") or {}  # counters survive restarts
        if last.get("mode") == cfg.mode and "since" in last:
            self.stats.update({k: last[k] for k in self.stats if k in last})
        self.failures = 0

    # --- setup ---------------------------------------------------------------
    def _call(self, target: str, fn: str, *args) -> tuple[str, bytes]:
        return target, bytes.fromhex(self.comet.encode_abi(fn, args=list(args))[2:])

    def mc(self, calls: list[tuple[str, bytes]]) -> list[tuple[bool, bytes]]:
        """Multicall in big batches: Compound's reads are cheap, unlike Aave's account data."""
        out = []
        for i in range(0, len(calls), 500):
            out += self.chain._aggregate([(t, True, d) for t, d in calls[i: i + 500]], "latest")
        return out

    def _decode(self, types, data):
        return self.w3.codec.decode(types, data)

    def load_market(self, address: str) -> Market:
        address = Web3.to_checksum_address(address)
        names = ["baseToken", "baseTokenPriceFeed", "baseScale", "numAssets", "storeFrontPriceFactor", "targetReserves"]
        res = self.chain.multicall([self._call(address, n) for n in names])
        cs = Web3.to_checksum_address
        base = cs(self._decode(["address"], res[0][1])[0])
        base_feed = cs(self._decode(["address"], res[1][1])[0])
        base_scale, n, sf, target = (self._decode(["uint256"], r[1])[0] for r in res[2:])
        infos = self.chain.multicall([self._call(address, "getAssetInfo", i) for i in range(n)])
        erc20 = self.w3.eth.contract(abi=artifact("IERC20")["abi"])
        raw = [self._decode(["(uint8,address,address,uint64,uint64,uint64,uint64,uint128)"], d)[0] for _, d in infos]
        raw = [(r[0], cs(r[1]), cs(r[2]), *r[3:]) for r in raw]
        syms = self.chain.multicall([(r[1], bytes.fromhex(erc20.encode_abi("symbol", args=[])[2:])) for r in raw]
                                    + [(base, bytes.fromhex(erc20.encode_abi("symbol", args=[])[2:]))])

        def sym(ok_data, fallback):
            try:
                return self._decode(["string"], ok_data[1])[0] if ok_data[0] else fallback
            except Exception:
                return fallback

        assets = {}
        for r, s in zip(raw, syms):
            assets[r[1]] = Asset(r[1], sym(s, r[1][:8]), r[3], r[2], r[5], r[6])
        base_symbol = sym(syms[-1], base[:8])
        return Market(address, f"{base_symbol} {address[:6]}", base, base_symbol, base_scale, base_feed, sf, target, assets)

    # --- events ------------------------------------------------------------
    def get_logs(self, start: int, end: int, topics: list[str]) -> list:
        out, chunk = [], self.cfg.log_chunk
        while start <= end:
            stop = min(start + chunk - 1, end)
            try:
                out += self.w3.eth.get_logs({"address": [m.address for m in self.markets], "fromBlock": start,
                                             "toBlock": stop, "topics": [topics]})
            except Exception:
                if chunk <= 10:
                    raise
                chunk //= 2
                continue
            start = stop + 1
        return out

    def add_accounts(self, pairs) -> None:
        """New accounts, or known ones that acted again: marked unchecked (updated = NULL)."""
        self.store.db.executemany("INSERT INTO comet_accounts (comet, address) VALUES (?,?) "
                                  "ON CONFLICT (comet, address) DO UPDATE SET updated=NULL", list(pairs))
        self.store.db.commit()

    def discover(self, head: int) -> None:
        """Every account that ever borrowed (base withdrawn), from the start block. Resumable."""
        start = self.store.get("comp_discovered", self.cfg.comp_start_block)
        if start >= head:
            return
        step = self.cfg.log_chunk * 10
        ranges = [(b, min(b + step - 1, head)) for b in range(start, head + 1, step)]
        self.store.log(f"compound: finding borrowers from block {start} ({len(ranges)} parts)")
        with ThreadPoolExecutor(4) as ex:
            for i, (rng, logs) in enumerate(zip(ranges, ex.map(lambda r: self.get_logs(r[0], r[1], [WITHDRAW]), ranges))):
                self.add_accounts({(Web3.to_checksum_address(l["address"]), _addr(l["topics"][1])) for l in logs})
                self.store.set("comp_discovered", rng[1] + 1)
                if i % 20 == 0:
                    self.write_status(phase=f"finding borrowers {100 * (i + 1) // len(ranges)}%")

    def sync_events(self, head: int) -> set[tuple[str, str]]:
        """Accounts touched since the last call; also notes other buyers of collateral."""
        start = getattr(self, "last_block", head)
        if head <= start:
            return set()
        logs = self.get_logs(start + 1, head, list(TOUCH) + [BUY])
        self.last_block = head
        touched = set()
        for log in logs:
            topic = Web3.to_hex(log["topics"][0])
            comet = Web3.to_checksum_address(log["address"])
            if topic == BUY:
                self.rival_buy(comet, _addr(log["topics"][1]), _addr(log["topics"][2]), log["blockNumber"])
                continue
            for i in TOUCH.get(topic, []):
                if len(log["topics"]) > i:
                    touched.add((comet, _addr(log["topics"][i])))
        if touched:
            self.add_accounts(touched)
        return touched

    def rival_buy(self, comet: str, buyer: str, asset: str, block: int) -> None:
        if buyer == self.chain.liquidator.address:
            return
        self.stats["rival_buys"] += 1
        cur = self.store.db.execute(
            "UPDATE trades SET rival_block=?, lead_blocks=?-block WHERE mode='paper' AND note LIKE 'Compound%' "
            "AND collateral=? AND rival_block IS NULL AND block<=?", (block, block, asset, block))
        self.store.db.commit()
        self.stats["rivals_after_us"] += cur.rowcount

    # --- state -------------------------------------------------------------
    def tick(self) -> int:
        """Head block, every price, the protocol's reserves and collateral for sale: one call."""
        block_call = ((ARBSYS, SEL_ARB_BLOCK_NUMBER) if self.chain.chain_id in ARBITRUM_CHAINS
                      else (self.chain.multicall3.address, SEL_BLOCK_NUMBER))
        calls, layout = [block_call], []
        for m in self.markets:
            feeds = [m.base_feed] + [a.feed for a in m.assets.values()]
            calls += [self._call(m.address, "getPrice", f) for f in feeds]
            calls.append(self._call(m.address, "getReserves"))
            calls += [self._call(m.address, "getCollateralReserves", a) for a in m.assets]
            layout.append((m, feeds))
        res = self.mc(calls)
        head = int.from_bytes(res[0][1], "big")
        i = 1
        for m, feeds in layout:
            for f in feeds:
                ok, data = res[i]
                if ok:
                    m.prices[f] = int.from_bytes(data, "big")
                i += 1
            m.reserves = self._decode(["int256"], res[i][1])[0] if res[i][0] else m.reserves
            i += 1
            for a in m.assets:
                if res[i][0]:
                    m.for_sale[a] = int.from_bytes(res[i][1], "big")
                i += 1
        self.head = head
        return head

    def refresh(self, pairs, held_only: bool = False) -> None:
        """Debt and collateral for (comet, account) pairs; health saved for the monitor.
        held_only: read only the collateral a known borrower already holds (cheap; events catch new ones)."""
        pairs = [p for p in pairs if p[0] in self.by_address]
        for i in range(0, len(pairs), SLICE):
            part = pairs[i: i + SLICE]
            res = self.mc([self._call(c, "borrowBalanceOf", a) for c, a in part])
            borrowers = []
            for (c, a), (ok, data) in zip(part, res):
                debt = int.from_bytes(data, "big") if ok else 0
                if debt:
                    borrowers.append((c, a, debt))
                else:
                    self.pos.pop((c, a), None)
            def wanted(c, a):
                known = self.pos.get((c, a))
                return list(known.collateral) if held_only and known else list(self.by_address[c].assets)

            calls = [self._call(c, "userCollateral", a, asset) for c, a, _ in borrowers for asset in wanted(c, a)]
            res = self.mc(calls)
            k, rows, now = 0, [], time.time()
            for c, a, debt in borrowers:
                m, coll = self.by_address[c], {}
                for asset in wanted(c, a):
                    ok, data = res[k]
                    k += 1
                    bal = self._decode(["uint128", "uint128"], data)[0] if ok else 0
                    if bal:
                        coll[asset] = bal
                self.pos[(c, a)] = p = Position(debt, coll)
                rows.append((m.usd(m.base, debt) if m.prices else None,
                             sum(m.usd(t, v) for t, v in coll.items()) if m.prices else None,
                             self.health(m, p), now, c, a))
            empty = [(None, None, None, now, c, a) for c, a in part if (c, a) not in self.pos]
            self.store.db.executemany(
                "UPDATE comet_accounts SET debt_usd=?, coll_usd=?, health=?, updated=? WHERE comet=? AND address=?",
                rows + empty)
            self.store.db.commit()

    def health(self, m: Market, p: Position, prices: dict | None = None) -> float | None:
        """Collateral value at the liquidation factor over debt value: under 1 = can be absorbed."""
        prices = prices or m.prices
        if not prices or not p.debt:
            return None
        debt = p.debt * prices[m.base_feed] / m.base_scale
        room = sum(v * prices[m.assets[t].feed] / m.assets[t].scale * m.assets[t].lcf / FACTOR
                   for t, v in p.collateral.items() if t in m.assets)
        return room / debt if debt else None

    def check_liquidatable(self, pairs) -> dict[str, list[str]]:
        res = self.mc([self._call(c, "isLiquidatable", a) for c, a in pairs])
        out = {m.address: [] for m in self.markets}
        for (c, a), (ok, data) in zip(pairs, res):
            if ok and int.from_bytes(data, "big"):
                out[c].append(a)
        return out

    # --- evaluating ---------------------------------------------------------
    def flash_lender(self, token: str, amount: int) -> tuple[str, bool]:
        vault = self.cfg.balancer_vault
        if vault:
            balance, at = self.vault_balance.get(token, (0, 0.0))
            if time.time() - at > 60:
                try:
                    balance = self.chain.token_balance(token, vault)
                except Exception:
                    balance = 0
                self.vault_balance[token] = (balance, time.time())
            if balance >= amount:
                return vault, False
        return self.chain.pool.address, True

    def simulate(self, params: tuple, at_time: int | None = None) -> int | None:
        fn = self.chain.liquidator.functions.buyCollateral(params)
        if at_time is None:
            try:
                return fn.call({"from": self.chain.owner}, state_override=self.chain.override)
            except Exception:
                return None
        data = self.chain.liquidator.encode_abi("buyCollateral", args=[params])
        try:
            out = self.chain.call_at(self.chain.liquidator.address, bytes.fromhex(data[2:]), at_time,
                                     self.chain.override, self.chain.owner)
        except Exception:
            return None
        return int.from_bytes(out[:32], "big")

    def native_price(self) -> float:
        """USD price of the gas token; also refreshes each market's USD rate (from the Aave oracle)."""
        price, at = self.native_usd
        if time.time() - at > 60:
            try:
                prices = self.chain.prices()
                price = prices[self.chain.native] / self.chain.base_unit
                for m in self.markets:
                    if m.base in prices and m.prices.get(m.base_feed):
                        m.usd_rate = prices[m.base] / self.chain.base_unit / (m.prices[m.base_feed] / PRICE)
            except Exception:
                pass
            self.native_usd = (price, time.time())
        return price

    def watched(self, below: float):
        """Borrowers (not dust) whose health is under `below`."""
        for k, p in self.pos.items():
            m = self.by_address[k[0]]
            h = self.health(m, p)
            if h is not None and h < below and m.usd(m.base, p.debt) >= DUST_USD:
                yield k, h

    def evaluate(self, m: Market, a: Asset, absorb: list[str], amount: int, key: tuple,
                 at_time: int | None = None, prices: dict | None = None) -> CometOpp | None:
        """Best (size, route) to buy `amount` of collateral `a`, absorbing `absorb` first."""
        self.stats["evaluated"] += 1
        prices = prices or m.prices
        full = m.base_for(a, amount, prices) * 998 // 1000
        if full <= 0:
            return None
        routes = build_routes(self.cfg.dexes, a.address, m.base, self.cfg.hubs)
        rank = self.route_rank.get((a.address, m.base), [])
        routes.sort(key=lambda r: rank.index(r.label) if r.label in rank else len(rank))

        def params(route: Route, size: int) -> tuple:
            lender, aave = self.flash_lender(m.base, size)
            return (lender, aave, m.address, m.base, a.address, absorb, size, route.kind, route.router, route.path, 0)

        def run(jobs):
            futs = [(r, s, self.workers.submit(self.simulate, params(r, s), at_time)) for r, s in jobs]
            return [(f.result(), r, s) for r, s, f in futs if f.result() is not None]

        width = self.cfg.route_width
        found = run([(r, full) for r in routes[:width]]) or run([(r, full) for r in routes[width:]])
        if not found:  # too big for the pools at full size: find a route at a quarter
            found = run([(r, full // 4) for r in routes])
            if not found:
                return None
        best_route = max(found, key=lambda f: f[0])[1]
        tried = {s for _, r, s in found if r is best_route}
        found += run([(best_route, s) for s in {int(full * f) for f in SIZES} - tried if s > 0])
        profit, route, size = max(found, key=lambda f: f[0])
        if route.label in rank:
            rank.remove(route.label)
        self.route_rank.setdefault((a.address, m.base), rank).insert(0, route.label)
        gas_price = int(self.w3.eth.gas_price * self.cfg.gas_price_multiplier)
        gas_usd = self.gas_units * gas_price / 10**18 * self.native_price()
        return CometOpp(m, a, absorb, route, params(route, size), profit, m.usd(m.base, profit, prices),
                        self.gas_units, gas_price, gas_usd, size, key)

    def opportunities(self) -> None:
        """For each market and collateral asset: what can be bought now, absorbing who is underwater."""
        for m in self.markets:
            if not m.prices:
                continue
            under = self.liquidatable.get(m.address, [])
            for asset, a in m.assets.items():
                holders = [u for u in under if self.pos.get((m.address, u), Position(0, {})).collateral.get(asset)]
                amount = m.for_sale.get(asset, 0) + sum(self.pos[(m.address, u)].collateral[asset] for u in holders)
                value = m.usd(asset, amount)
                gross = value * m.discount(a) / FACTOR
                if gross < self.cfg.comp_min_profit:
                    continue
                # Reserves-only offers are keyed by amount, so a partial sale by someone else is a new offer.
                key = (m.address, asset, tuple(sorted(holders)), 0 if holders else amount)
                if key in self.done or self.retry_at.get(key, 0) > self.tick_no:
                    continue
                if not m.selling and not holders:
                    continue  # reserves at target: the protocol is not selling
                opp = self.evaluate(m, a, holders, amount, key)
                # net must clear the minimum with gas counted gas_safety times
                if opp and opp.net_usd >= self.cfg.comp_min_profit + opp.gas_usd * (self.cfg.gas_safety - 1):
                    self.act(opp)
                else:
                    misses = self.misses.get(key, 0)
                    self.misses[key] = misses + 1
                    self.retry_at[key] = self.tick_no + RETRY_TICKS * 2 ** min(misses, 4)
                    if opp and (self.stats["best_usd"] is None or opp.net_usd > self.stats["best_usd"]):
                        self.stats["best_usd"] = round(opp.net_usd, 2)
                        self.stats["best_what"] = f"{a.symbol} in {m.name}: {value:,.0f} USD for sale"
                    if misses == 0:
                        why = "no working route" if opp is None else f"net {opp.net_usd:+.2f} too small"
                        who = f"absorb {len(holders)} + " if holders else ""
                        self.store.log(f"compound {m.name}: {who}{value:,.0f} USD of {a.symbol} for sale, skipped: {why}")

    # --- acting --------------------------------------------------------------
    def describe(self, opp: CometOpp) -> str:
        who = f"absorb {len(opp.absorb)} + " if opp.absorb else ""
        return f"Compound v3 {opp.market.name}: {who}buy {opp.asset.symbol}"

    def act(self, opp: CometOpp, note: str = "") -> None:
        m = opp.market
        row = dict(block=self.head, user=",".join(opp.absorb) or "protocol reserves", collateral=opp.asset.address,
                   debt=m.base, debt_to_cover=str(opp.size), route=opp.route.label, profit_base=opp.profit_usd,
                   gas_base=opp.gas_usd, net_base=opp.net_usd)
        text = self.describe(opp) + (f" ({note})" if note else "")
        self.done.add(opp.key)
        if self.cfg.mode == "paper":
            self.stats["booked"] += 1
            self.store.add_trade(mode="paper", status="paper", note=text, **row)
            self.store.log(f"PAPER {text}: net {opp.net_usd:+.2f} USD via {opp.route.label}", "trade")
            self.notify.send("Paper Compound purchase", f"{text}: net {opp.net_usd:+.2f} USD")
            return
        min_profit = int((opp.gas_usd * self.cfg.gas_safety + self.cfg.comp_min_profit)
                         * PRICE * m.base_scale / (m.prices[m.base_feed] * m.usd_rate))
        params = (*opp.params[:-1], min_profit)
        try:
            if self.nonce is None:
                self.nonce = self.w3.eth.get_transaction_count(self.chain.owner, "pending")
            tx = self.chain.liquidator.functions.buyCollateral(params).build_transaction({
                "from": self.chain.owner, "nonce": self.nonce, "gas": self.cfg.gas_limit,
                "gasPrice": opp.gas_price, "chainId": self.chain.chain_id})
            signed = self.chain.account.sign_transaction(tx)
            tx_hash = Web3.to_hex(self.chain.send_w3.eth.send_raw_transaction(signed.raw_transaction))
            self.nonce += 1
        except Exception as exc:
            self.nonce = None
            self.done.discard(opp.key)
            self.store.log(f"send failed for {text}: {exc}", "error")
            return
        trade_id = self.store.add_trade(mode="live", status="sent", tx_hash=tx_hash, note=text, **row)
        self.pending.append(dict(id=trade_id, tx=tx_hash, opp=opp, sent=time.time()))
        self.store.log(f"LIVE {text} sent: expected net {opp.net_usd:+.2f} USD, tx {tx_hash}", "trade")

    def process_receipts(self) -> None:
        still = []
        for p in self.pending:
            try:
                receipt = self.w3.eth.get_transaction_receipt(p["tx"])
            except Exception:
                receipt = None
            opp = p["opp"]
            if receipt is None:
                if time.time() - p["sent"] > RECEIPT_TIMEOUT:
                    self.store.update_trade(p["id"], status="dropped")
                    self.nonce = None
                    self.done.discard(opp.key)
                else:
                    still.append(p)
                continue
            paid = receipt["gasUsed"] * receipt.get("effectiveGasPrice", opp.gas_price) / 10**18 * self.native_price()
            ok = receipt["status"] == 1
            profit = opp.profit_usd if ok else 0.0
            self.store.update_trade(p["id"], status="success" if ok else "reverted", gas_base=paid,
                                    profit_base=profit, net_base=profit - paid)
            self.gas_units = int(0.7 * self.gas_units + 0.3 * receipt["gasUsed"])
            self.done.discard(opp.key)
            msg = f"{'WON' if ok else 'lost (reverted)'}: net {profit - paid:+.2f} USD, tx {p['tx']}"
            self.store.log(f"LIVE {self.describe(opp)} {msg}", "trade" if ok else "warn")
            self.notify.send("Compound purchase " + ("won" if ok else "reverted"), msg, "high" if ok else "default")
        self.pending = still

    # --- the near future -------------------------------------------------------
    def scan_future(self) -> None:
        """Prices a few seconds ahead (Chainlink feeds that store a price before serving it):
        accounts that will be underwater at the unlock get their purchase prepared now."""
        ahead = int(time.time()) + self.cfg.lookahead_seconds
        calls, feeds = [], []
        for m in self.markets:
            for f in [m.base_feed] + [a.feed for a in m.assets.values()]:
                calls.append((m.address, True, self.comet.encode_abi("getPrice", args=[f])))
                feeds.append((m, f))
        data = self.chain.multicall3.encode_abi("aggregate3", args=[calls])
        try:
            out = self.chain.call_at(self.chain.multicall3.address, bytes.fromhex(data[2:]), ahead)
        except Exception:
            return
        results = self._decode(["(bool,bytes)[]"], out)[0]
        future = {m.address: dict(m.prices) for m in self.markets}
        changed = 0
        for (m, f), (ok, ret) in zip(feeds, results):
            if ok and len(ret) >= 32:
                price = int.from_bytes(ret[:32], "big")
                if m.prices.get(f) and price != m.prices[f]:
                    changed += 1
                future[m.address][f] = price
        self.stats["pending_prices"] = changed
        signature = tuple(sorted((m.address, f, p) for m in self.markets for f, p in future[m.address].items()))
        if signature != self.future_signature:  # new pending prices: everyone may be checked once more
            self.future_signature, self.future_tried = signature, set()
        if not changed:
            return
        for (c, a), p in list(self.pos.items()):
            m = self.by_address[c]
            h = self.health(m, p, future[c])
            if (h is None or h >= 1 or a in self.liquidatable.get(c, []) or (c, a) in self.future_tried
                    or m.usd(m.base, p.debt) < DUST_USD):
                continue
            self.future_tried.add((c, a))
            for asset, bal in p.collateral.items():
                key = (c, asset, (a,), 0)
                if key in self.armed or key in self.done:
                    continue
                opp = self.evaluate(m, m.assets[asset], [a], bal + m.for_sale.get(asset, 0), key, ahead, future[c])
                if opp and opp.net_usd >= self.cfg.comp_min_profit:
                    self.armed[key] = dict(opp=opp, fire_at=self.unlock_time(c, a, ahead), armed_at=time.time(),
                                           block=self.head)
                    self.stats["armed"] += 1
                    self.store.log(f"compound pre-armed: {self.describe(opp)}, net {opp.net_usd:+.2f} USD at unlock", "trade")

    def unlock_time(self, comet: str, account: str, ahead: int) -> int:
        """First second at which the account is liquidatable (binary search on isLiquidatable)."""
        lo, hi = int(time.time()), ahead
        data = bytes.fromhex(self.comet.encode_abi("isLiquidatable", args=[account])[2:])
        while hi - lo > 1:
            mid = (lo + hi) // 2
            try:
                yes = int.from_bytes(self.chain.call_at(comet, data, mid), "big") == 1
            except Exception:
                return hi
            lo, hi = (lo, mid) if yes else (mid, hi)
        return hi

    def still_underwater(self, comet: str, account: str, at_time: int) -> bool | None:
        """None when the chain could not be asked."""
        data = bytes.fromhex(self.comet.encode_abi("isLiquidatable", args=[account])[2:])
        try:
            return int.from_bytes(self.chain.call_at(comet, data, int(at_time)), "big") == 1
        except Exception:
            return None

    def near_miss(self, arm: dict, reason: str, why: str, level: str) -> None:
        opp = arm["opp"]
        self.stats[reason] += 1
        self.store.add_near_miss(engine="compound", mode=self.cfg.mode, armed_block=arm["block"], block=self.head,
                                 user=opp.absorb[0], collateral=opp.asset.symbol, debt=opp.market.base_symbol,
                                 net_usd=opp.net_usd, ahead_s=arm["fire_at"] - arm["armed_at"], reason=reason)
        self.store.log(f"armed {self.describe(opp)} of {opp.absorb[0]} {why}; "
                       f"expected net was {opp.net_usd:+.2f}", level)

    def fire_armed(self) -> None:
        now = time.time()
        for key, arm in list(self.armed.items()):
            if now < arm["fire_at"] + self.cfg.fire_delay:
                if now - arm["armed_at"] > self.cfg.lookahead_seconds + 10:
                    del self.armed[key]
                continue
            del self.armed[key]
            opp = arm["opp"]
            if self.cfg.mode == "paper":
                open_still = self.still_underwater(opp.market.address, opp.absorb[0], arm["fire_at"])
                if open_still is None:
                    self.near_miss(arm, "unchecked", "could not be checked at the unlock", "warn")
                    continue
                if not open_still:
                    self.near_miss(arm, "taken_first", "was gone before the unlock", "trade")
                    continue
            self.stats["fired"] += 1
            wait = arm["fire_at"] - arm["armed_at"]
            self.act(arm["opp"], note=f"pre-armed {wait:.0f} s before the price unlock")

    # --- loop --------------------------------------------------------------------
    def run_once(self) -> None:
        t0 = time.time()
        self.tick_no += 1
        if not hasattr(self, "last_block"):
            head = self.tick()
            self.native_price()
            self.discover(head)
            self.last_block = head
            self.write_status(phase="checking borrowers")
            # borrowers, plus accounts never checked or active while the engine was off
            self.refresh(self.store.db.execute(
                "SELECT comet, address FROM comet_accounts WHERE updated IS NULL OR debt_usd IS NOT NULL").fetchall())
            self.last_rescan = time.time()
        head = self.tick()
        now = time.time()
        if now - self.last_logs >= self.cfg.log_seconds:
            touched = self.sync_events(head)
            if touched:
                self.refresh(touched)
            self.last_logs = now
        if now - self.last_rescan >= self.cfg.full_rescan_seconds / 30:
            # rolling safety-net rescan of borrowers (interest, missed events), a slice at a time;
            # accounts without debt only change through events, which are followed every tick
            keys = sorted(self.pos)
            self.rescan_cursor = self.rescan_cursor if self.rescan_cursor < len(keys) else 0
            self.refresh(keys[self.rescan_cursor: self.rescan_cursor + 200])
            self.rescan_cursor += 200
            self.last_rescan = now
        self.native_price()  # keeps USD rates fresh
        near = [k for k, _ in self.watched(1 + self.cfg.local_margin)]
        if now - self.last_hot >= self.cfg.hot_check_seconds:
            hot = [k for k, _ in self.watched(self.cfg.hot_hf)]
            self.refresh(hot, held_only=True)
            self.last_hot = now
        self.liquidatable = self.check_liquidatable(near) if near else {m.address: [] for m in self.markets}
        self.opportunities()
        if self.cfg.prearm and now - self.last_future >= self.cfg.future_seconds:
            self.scan_future()
            self.last_future = now
        self.fire_armed()
        self.process_receipts()
        self.stats["scans"] += 1
        self.write_status(tick_ms=int((time.time() - t0) * 1000))

    def write_status(self, tick_ms: int | None = None, phase: str = "running") -> None:
        markets = []
        watched = list(self.watched(self.cfg.watch_hf)) if self.markets and self.markets[0].prices else []
        for m in self.markets:
            rows = [p for (c, _), p in self.pos.items() if c == m.address]
            mine = [h for (c, _), h in watched if c == m.address]
            sale = sum(m.usd(t, v) for t, v in m.for_sale.items()) if m.prices else 0
            markets.append(dict(
                name=m.name, address=m.address, borrowers=len(rows),
                debt_usd=round(sum(m.usd(m.base, p.debt) for p in rows)) if m.prices else 0,
                watched=len(mine), liquidatable=len(self.liquidatable.get(m.address, [])),
                selling=m.selling, for_sale_usd=round(sale, 2), lowest=min(mine, default=None),
            ))
        self.store.set("comp_status", dict(
            ts=time.time(), phase=phase, mode=self.cfg.mode, block=self.head, tick_ms=tick_ms, markets=markets,
            accounts=self.store.db.execute("SELECT COUNT(*) FROM comet_accounts").fetchone()[0],
            armed_now=len(self.armed), pending=len(self.pending), **self.stats))

    def run_forever(self) -> None:
        self.store.log(f"compound engine starting in {self.cfg.mode.upper()} mode, "
                       + ", ".join(f"{m.name} ({len(m.assets)} collaterals)" for m in self.markets))
        while True:
            began = time.time()
            try:
                self.run_once()
                self.failures = 0
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                self.failures += 1
                self.store.log(f"compound tick failed: {type(exc).__name__}: {str(exc)[:300]}", "error")
                if self.failures == 10:
                    self.notify.send("Compound engine in trouble", f"10 ticks failed in a row: {str(exc)[:200]}", "high")
                time.sleep(min(30, self.cfg.poll_seconds * 2 ** min(self.failures, 6)))
                continue
            time.sleep(max(0.0, self.cfg.poll_seconds - (time.time() - began)))
