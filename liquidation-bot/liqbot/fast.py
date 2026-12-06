"""Fast engine: built to be early in the first minute of a crash.

Differences from the simple loop in engine.py:
  * One cheap call per tick (head block + every oracle price), so it can poll every 0.5 s.
  * At-risk borrowers (health under `watch_hf`) are kept in memory with their balances, and
    their health is recomputed locally whenever a price moves. Only borrowers that look
    liquidatable are confirmed on-chain.
  * Pool events (borrow, repay, supply, withdraw, liquidations by others) are followed
    continuously, so the local copy stays current.
  * Candidate routes are simulated in parallel, best-known route first.
  * Live transactions are signed with a locally tracked nonce, sent (optionally straight to
    the sequencer) and their receipts collected later, without blocking the loop.
"""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import requests

from .chain import Chain
from .config import Config
from .engine import MAX_BONUS, RETRY_TICKS, Engine, Opportunity, hf_float
from .planner import BPS, WAD, Candidate, candidates, from_base, to_base
from .routes import Route, build_routes
from .store import Store

GAS_PRICE_TTL = 30  # seconds
RECEIPT_TIMEOUT = 120


SLICE = 500  # borrowers per background rescan call

class Notifier:
    """Phone alerts through an ntfy.sh topic (install the ntfy app and subscribe to the topic).
    Does nothing when no URL is configured; never raises."""

    def __init__(self, url: str):
        self.url = url

    def send(self, title: str, message: str, priority: str = "default") -> None:
        if not self.url:
            return
        threading.Thread(target=self._post, args=(title, message, priority), daemon=True).start()

    def _post(self, title, message, priority):
        try:
            requests.post(self.url, data=message.encode(), timeout=10,
                          headers={"Title": title.encode("ascii", "ignore").decode(), "Priority": priority})
        except Exception:
            pass


class FastEngine(Engine):
    def __init__(self, cfg: Config, chain: Chain, store: Store, notifier: Notifier | None = None):
        super().__init__(cfg, chain, store)
        self.notify = notifier or Notifier(cfg.notify_url)
        self.book: dict[str, list] = {}  # watched borrower -> [UserReserve]
        self.scale: dict[str, float] = {}  # on-chain health / locally computed health, per watched user
        self.misses: dict[str, int] = {}  # consecutive unprofitable evaluations per borrower
        self.prices: dict[str, int] = {}
        self.head = 0
        self.started = False
        self.last_events = self.last_rescan = self.last_hot = self.last_status = 0.0
        self.rescan_queue: list[str] = []
        self.rescan_total = 0
        self.rescan_began = self.next_slice = 0.0
        self.bg = None  # the background check in flight
        self.bg_chain = chain
        self._gas_price = (0, 0.0)
        self.gas_units = cfg.gas_fallback
        self.route_rank: dict[tuple[str, str], list[str]] = {}
        self.workers = ThreadPoolExecutor(cfg.workers)
        self.pending: list[dict] = []  # live transactions waiting for a receipt
        self.nonce: int | None = None
        self.last_reaction_ms: int | None = None
        self.failures = 0

    # --- local health ------------------------------------------------------
    def local_hf(self, user: str) -> float:
        """Health from cached balances and the latest prices, scaled by the user's calibration against
        the on-chain value (covers e-mode thresholds and other rules the plain formula misses)."""
        return self._raw_hf(user) * self.scale.get(user, 1.0)

    def _raw_hf(self, user: str) -> float:
        coll = debt = 0
        for p in self.book.get(user, ()):
            r = self.chain.reserves.get(p.asset)
            price = self.prices.get(p.asset, 0)
            if r is None or not price:
                continue
            if p.collateral:
                coll += p.collateral * price * r.lt_bps // (10**r.decimals * BPS)
            if p.debt:
                debt += p.debt * price // 10**r.decimals
        return coll / debt if debt else math.inf

    def load_positions(self, users) -> None:
        users = list(users)
        for i in range(0, len(users), 500):
            batch = users[i : i + 500]
            self.book.update(self.chain.positions_many(self.chain.user_assets(batch)))

    def fetch(self, users, reload=(), chain: Chain | None = None):
        """The RPC half of a check: on-chain health, plus balances for users new to the watch list or in
        `reload`. Touches no engine state, so it can run on the background thread with its own chain."""
        chain = chain or self.chain
        users, reload = list(users), set(reload)
        if not users:
            return {}, {}
        health = chain.health(users)
        unit, watch_wad = chain.base_unit, int(self.cfg.watch_hf * WAD)
        need = [u for u, (coll, debt, hf) in health.items()
                if debt and hf < watch_wad and min(coll, debt) / unit * MAX_BONUS >= self.cfg.min_profit
                and (u not in self.book or u in reload)]
        positions = {}
        for i in range(0, len(need), 500):
            positions.update(chain.positions_many(chain.user_assets(need[i : i + 500])))
        return health, positions

    def apply(self, health, positions) -> list[tuple[str, int, int]]:
        """The state half of a check: updates the watch list, calibration and store.
        Returns the liquidatable (user, hf, debt)."""
        unit = self.chain.base_unit
        watch_wad = int(self.cfg.watch_hf * WAD)
        self.book.update(positions)
        rows, gone, under = [], [], []
        for user, (coll, debt, hf) in health.items():
            if debt == 0:
                gone.append(user)
                self.book.pop(user, None)
                self.scale.pop(user, None)
                continue
            rows.append((user, hf_float(hf), coll / unit, debt / unit))
            if min(coll, debt) / unit * MAX_BONUS < self.cfg.min_profit or hf >= watch_wad:
                self.book.pop(user, None)  # healthy, or dust that even a full liquidation could not pay
                self.scale.pop(user, None)
            else:
                raw = self._raw_hf(user)  # calibrate the local estimate against the chain
                self.scale[user] = hf_float(hf) / raw if 0 < raw < math.inf else 1.0
                if hf < WAD:
                    under.append((user, hf, debt))
            if hf >= WAD:
                self.paper_done.discard(user)
        self.store.add_borrowers([r[0] for r in rows])
        self.store.update_health(rows)
        self.store.remove_borrowers(gone)
        return under

    def check(self, users, reload=()) -> list[tuple[str, int, int]]:
        """Confirms health on-chain right now (main thread). Returns the liquidatable (user, hf, debt)."""
        return self.apply(*self.fetch(users, reload))

    # --- events and periodic work ------------------------------------------
    def sync_events(self, head: int) -> set[str]:
        last = self.store.get("last_block")
        if last is None or head <= last:
            return set()
        users, logs = self.chain.position_events(last + 1, head)
        borrowers = set()
        for log in logs:
            event = self.chain.decode_log(log)
            kind = event.pop("type")
            if kind == "borrow":
                borrowers.add(event["user"])
            elif kind == "liquidation":
                self.store.add_market_liq(**event)
        self.store.add_borrowers(borrowers)
        self.store.set("last_block", head)
        return users

    def background_job(self, now: float):
        """Next safety-net check, or None. Two kinds, kept off the main loop so it only ever waits on
        prices and the positions that matter: every borrower near liquidation every hot_check_seconds
        (catches anything the local estimate misses), and the whole borrower list once per
        full_rescan_seconds in slices (finds positions drifting toward liquidation; refreshes balances)."""
        if now - self.last_hot >= self.cfg.hot_check_seconds:
            self.last_hot = now
            hot = [u for u in self.book if self.local_hf(u) < self.cfg.hot_hf]
            if hot:
                return hot, ()
        if now < self.next_slice:
            return None
        if not self.rescan_queue:
            if self.rescan_began:
                self.store.log(f"rescan cycle done in {now - self.rescan_began:.0f}s: {len(self.book)} watched")
            self.rescan_queue = self.store.borrowers()
            self.rescan_total = len(self.rescan_queue)
            self.rescan_began = now
        batch, self.rescan_queue = self.rescan_queue[:SLICE], self.rescan_queue[SLICE:]
        self.next_slice = now + self.cfg.full_rescan_seconds * SLICE / max(self.rescan_total, SLICE)
        return batch, batch

    def run_background(self, now: float) -> None:
        if self.bg is not None:
            if not self.bg.done():
                return
            job, self.bg = self.bg, None
            try:
                self.handle(self.apply(*job.result()), now)
            except Exception as exc:
                self.store.log(f"background check failed: {type(exc).__name__}: {str(exc)[:200]}", "warn")
        job = self.background_job(now)
        if job is None:
            return
        if self.cfg.background:
            self.bg = self.workers.submit(self.fetch, *job, self.bg_chain)
        else:
            self.handle(self.check(*job), now)

    def discover(self, head: int) -> None:
        """First run: find every borrower in the pool's history, saving progress as it goes
        so a restart resumes where it stopped instead of starting over."""
        last = self.store.get("discovered")
        if last is None:
            if self.store.get("last_block") is not None:
                return  # discovered before this field existed
            last = (self.cfg.start_block or max(head - 100_000, 0)) - 1
            self.store.log(f"first run: discovering borrowers from block {last + 1} (takes a while, resumable)")
        first = self.cfg.start_block or last + 1
        segment = max(self.cfg.log_chunk * 40, 1)
        while last < head:
            end = min(last + segment, head)
            self.store.set("last_block", last)
            self.sync_logs(end)
            last = end
            self.store.set("discovered", last)
            pct = 100 * (last - first) / max(head - first, 1)
            self.store.set("status", {
                "ts": time.time(), "mode": self.cfg.mode, "engine": "fast", "chain_id": self.chain.chain_id,
                "block": last, "borrowers": len(self.store.borrowers()), "phase": f"discovering borrowers {pct:.0f}%",
                "start_balance": self.cfg.paper_start_balance,
            })
        self.store.log(f"discovery done: {len(self.store.borrowers())} borrowers")

    def start(self) -> None:
        if self.cfg.background and self.cfg.rpc_urls:  # safety-net checks use a different endpoint
            urls = self.cfg.rpc_urls
            self.bg_chain = Chain(replace(self.cfg, rpc_url=urls[0], rpc_urls=[*urls[1:], self.cfg.rpc_url]))
        self.head = self.chain.w3.eth.block_number
        self.discover(self.head)
        self.head, self.prices = self.chain.tick()
        self.handle(self.full_rescan(), time.time())
        self.started = True

    def full_rescan(self) -> list[tuple[str, int, int]]:
        """Startup check. Borrowers last seen healthy or as dust wait for the background sweep, so a
        restart is back to trading in seconds; only a first run checks everyone up front."""
        min_size = self.cfg.min_profit / MAX_BONUS
        users = [r["address"] for r in self.store.rows(
            "SELECT address FROM borrowers WHERE hf IS NULL OR (hf < ? AND MIN(coll_base, debt_base) >= ?)",
            (self.cfg.watch_hf * 1.05, min_size))]
        started = time.time()
        under = self.check(users)
        self.store.log(f"checked {len(users)} borrowers in {time.time() - started:.1f}s: "
                       f"{len(self.book)} watched, {len(under)} liquidatable")
        return under

    def gas_price(self) -> int:
        price, at = self._gas_price
        if time.time() - at > GAS_PRICE_TTL:
            price = self.chain.gas_price()
            self._gas_price = (price, time.time())
        return price

    # --- evaluation --------------------------------------------------------
    def _ranked_routes(self, cand: Candidate) -> list[Route]:
        hubs = [self.chain.native, *self.cfg.hubs]
        routes = build_routes(self.cfg.dexes, cand.collateral, cand.debt, hubs)
        rank = self.route_rank.get((cand.collateral, cand.debt), [])
        return sorted(routes, key=lambda r: rank.index(r.label) if r.label in rank else len(rank))

    def evaluate(self, user: str, hf: int, block="latest", block_number: int = 0) -> Opportunity | None:
        if block != "latest":  # backtests use the simple path
            return super().evaluate(user, hf, block, block_number)
        chain = self.chain
        prices = self.prices or chain.prices()
        pool = chain.pool.address
        cands = candidates(chain.positions(user), chain.reserves, prices, hf)
        if not cands:
            return None
        plans = [(c, self._ranked_routes(c)) for c in cands]

        def run(jobs):
            futures = []
            for cand, route in jobs:
                params = (pool, pool, cand.collateral, cand.debt, user, cand.debt_to_cover,
                          route.kind, route.router, route.path, 0)
                futures.append((cand, route, params, self.workers.submit(chain.simulate, params)))
            found = []
            for cand, route, params, fut in futures:
                profit = fut.result()
                if profit is not None:
                    r = chain.reserves[cand.debt]
                    found.append((to_base(profit, prices[cand.debt], r.decimals), cand, route, params, profit))
            return found

        width = self.cfg.route_width
        found = run([(c, r) for c, routes in plans for r in routes[:width]])
        if not found:
            found = run([(c, r) for c, routes in plans for r in routes[width:]])
        if not found:
            return None
        value, cand, route, params, profit = max(found, key=lambda f: f[0])
        rank = self.route_rank.setdefault((cand.collateral, cand.debt), [])
        if route.label in rank:
            rank.remove(route.label)
        rank.insert(0, route.label)

        gas_price = self.gas_price()
        gas_base = self.gas_units * gas_price * prices[chain.native] / 10**18 / chain.base_unit
        return Opportunity(user, self.head, cand, route, params, profit, value / chain.base_unit,
                           self.gas_units, gas_price, gas_base)

    # --- acting ------------------------------------------------------------
    def handle(self, under, t0: float) -> None:
        for user, hf, debt in sorted(under, key=lambda u: -u[2]):
            if user in self.paper_done or self.retry_at.get(user, 0) > self.tick:
                continue
            if debt / self.chain.base_unit * MAX_BONUS < self.cfg.min_profit:
                self.retry_at[user] = self.tick + 10 * RETRY_TICKS
                continue
            opp = self.evaluate(user, hf)
            reaction = int((time.time() - t0) * 1000)
            if opp and self.is_profitable(opp):
                self.last_reaction_ms = reaction
                self.act(opp)
            else:
                # back off on positions that stay unprofitable: 15 ticks, then 30, 60 ... up to ~8 minutes
                misses = self.misses.get(user, 0)
                self.misses[user] = misses + 1
                self.retry_at[user] = self.tick + RETRY_TICKS * 2 ** min(misses, 6)
                if misses == 0:
                    why = "no working swap route" if opp is None else f"net {opp.net_base:+.2f} too small"
                    self.store.log(f"skip {user} (HF {hf_float(hf):.3f}): {why}")

    def act(self, opp: Opportunity) -> None:
        row = self.trade_row(opp)
        note = f"decided in {self.last_reaction_ms} ms"
        if self.cfg.mode == "paper":
            self.paper_done.add(opp.user)
            self.store.add_trade(mode="paper", status="paper", note=note, **row)
            self.store.log(f"PAPER liquidation of {opp.user}: net {opp.net_base:+.2f} "
                           f"({row['collateral']}->{row['debt']}, {opp.route.label}, {note})", "trade")
            self.notify.send("Paper liquidation", f"{row['collateral']}->{row['debt']} net {opp.net_base:+.2f} USD ({note})")
            # measure the real gas use off the critical path, to price the next opportunity better
            self.workers.submit(self._learn_gas, opp.params)
            return

        chain, debt = self.chain, opp.candidate.debt
        need_base = int((opp.gas_base * self.cfg.gas_safety + self.cfg.min_profit) * chain.base_unit)
        min_profit = from_base(need_base, self.prices[debt], chain.reserves[debt].decimals)
        params = (*opp.params[:-1], min_profit)
        try:
            if self.nonce is None:
                self.nonce = chain.w3.eth.get_transaction_count(chain.owner, "pending")
            tx_hash = chain.send_fast(params, self.cfg.gas_limit, opp.gas_price, self.nonce)
            self.nonce += 1
        except Exception as exc:
            self.nonce = None
            self.store.log(f"send failed for {opp.user}: {exc}", "error")
            return
        trade_id = self.store.add_trade(mode="live", status="sent", tx_hash=tx_hash, note=note, **row)
        self.pending.append(dict(id=trade_id, tx=tx_hash, opp=opp, sent=time.time()))
        self.paper_done.add(opp.user)  # do not send twice while the first is pending
        self.store.log(f"LIVE liquidation of {opp.user} sent: expected net {opp.net_base:+.2f}, tx {tx_hash} ({note})", "trade")

    def _learn_gas(self, params) -> None:
        units = self.chain.estimate_gas(params)
        if units and units != self.cfg.gas_fallback:
            self.gas_units = int(0.7 * self.gas_units + 0.3 * units)

    def process_receipts(self) -> None:
        still = []
        for p in self.pending:
            try:
                receipt = self.chain.w3.eth.get_transaction_receipt(p["tx"])
            except Exception:
                receipt = None
            if receipt is None:
                if time.time() - p["sent"] > RECEIPT_TIMEOUT:
                    self.store.update_trade(p["id"], status="dropped")
                    self.store.log(f"tx {p['tx']} not mined after {RECEIPT_TIMEOUT}s, marked dropped", "warn")
                    self.nonce = None
                    self.paper_done.discard(p["opp"].user)
                else:
                    still.append(p)
                continue
            opp = p["opp"]
            paid = receipt["gasUsed"] * receipt.get("effectiveGasPrice", opp.gas_price)
            gas_base = paid * self.prices.get(self.chain.native, 0) / 10**18 / self.chain.base_unit
            ok = receipt["status"] == 1
            profit = opp.profit_base if ok else 0.0
            self.store.update_trade(p["id"], status="success" if ok else "reverted", gas_base=gas_base,
                                    profit_base=profit, net_base=profit - gas_base)
            self.gas_units = int(0.7 * self.gas_units + 0.3 * receipt["gasUsed"])
            self.paper_done.discard(opp.user)
            msg = f"{'WON' if ok else 'lost (reverted)'}: net {profit - gas_base:+.2f} USD, tx {p['tx']}"
            self.store.log(f"LIVE liquidation of {opp.user} {msg}", "trade" if ok else "warn")
            self.notify.send("Liquidation " + ("won" if ok else "reverted"), msg, "high" if ok else "default")
        self.pending = still

    # --- main loop ---------------------------------------------------------
    def run_once(self) -> None:
        if not self.started:
            self.start()
        t0 = time.time()
        block, prices = self.chain.tick()
        moved = prices != self.prices
        self.prices = prices
        suspects: set[str] = set()

        changed: set[str] = set()
        if block > self.head and t0 - self.last_events >= self.cfg.log_seconds:
            changed = self.sync_events(block)
            suspects |= changed
            self.last_events = t0
        self.head = max(self.head, block)

        if moved:
            limit = 1 + self.cfg.local_margin
            suspects |= {u for u in self.book if self.local_hf(u) < limit}
        if suspects:
            self.handle(self.check(suspects, reload=changed), t0)
        self.run_background(t0)
        if self.pending:
            self.process_receipts()

        tick_ms = int((time.time() - t0) * 1000)
        if time.time() - self.last_status >= 2:
            self.write_status(block, tick_ms)
        self.tick += 1

    def write_status(self, block: int, tick_ms: int) -> None:
        lowest = self.store.rows("SELECT MIN(hf) hf FROM borrowers WHERE hf IS NOT NULL AND MIN(coll_base, debt_base) >= ?", (self.cfg.min_profit / MAX_BONUS,))[0]["hf"]
        endpoint = getattr(self.chain.w3.provider, "endpoint", "")
        self.store.set("status", {
            "ts": time.time(), "mode": self.cfg.mode, "engine": "fast", "chain_id": self.chain.chain_id,
            "block": block, "borrowers": self.store.rows("SELECT COUNT(*) n FROM borrowers")[0]["n"],
            "watched": len(self.book),
            "hot": sum(1 for u in self.book if self.local_hf(u) < self.cfg.hot_hf),
            "liquidatable": sum(1 for u in self.book if self.local_hf(u) < 1),
            "lowest_hf": lowest, "tick_ms": tick_ms, "reaction_ms": self.last_reaction_ms,
            "rpc": endpoint.split("//")[-1].split("/")[0], "pending": len(self.pending),
            "start_balance": self.cfg.paper_start_balance,
        })
        self.last_status = time.time()

    def run_forever(self) -> None:
        self.store.log(f"fast engine starting in {self.cfg.mode.upper()} mode on chain {self.chain.chain_id}, "
                       f"{len(self.chain.reserves)} reserves, owner {self.chain.owner}")
        self.notify.send("Liquidation bot started", f"{self.cfg.mode} mode on chain {self.chain.chain_id}")
        while True:
            began = time.time()
            try:
                self.run_once()
                if self.failures >= 10:
                    self.notify.send("Liquidation bot recovered", "ticks are succeeding again")
                self.failures = 0
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # RPC hiccups must not kill the bot
                self.failures += 1
                self.store.log(f"tick failed: {type(exc).__name__}: {str(exc)[:300]}", "error")
                if self.failures == 10:
                    self.notify.send("Liquidation bot in trouble", f"10 ticks failed in a row: {str(exc)[:200]}", "high")
                time.sleep(min(30, self.cfg.poll_seconds * 2 ** min(self.failures, 6)))
                continue
            time.sleep(max(0.0, self.cfg.poll_seconds - (time.time() - began)))
