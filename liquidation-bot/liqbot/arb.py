"""Paper arbitrage scanner: measures whether DEX price loops on this chain stay open long
enough for a bot at our speed to take them. Sends nothing.

Each scan, pinned to one block:
  1. reads the price of every pool (Uniswap-v3-style slot0, Uniswap-v2-style reserves),
  2. finds every loop of 2-4 swaps that starts and ends in the same token and returns more
     than it started with at the pools' current prices, after their fees,
  3. checks each such loop for real with the exchanges' quote contracts at several sizes,
     minus the flash-loan fee and gas,
  4. tracks each profitable loop as a "window" from the first scan it shows up in until it is
     gone: how long it stayed open is the number that decides whether this can work.

Tokens are the lending pool's reserves (so a flash loan exists for every start token and
the oracle gives USD prices).
"""
from __future__ import annotations

import itertools
import json
import math
import time
from dataclasses import dataclass

from web3 import Web3

from .chain import Chain
from .config import Config
from .store import Store

SEL = {name: Web3.keccak(text=sig)[:4] for name, sig in {
    "getPool": "getPool(address,address,uint24)",
    "getPair": "getPair(address,address)",
    "slot0": "slot0()",
    "liquidity": "liquidity()",
    "getReserves": "getReserves()",
    "balanceOf": "balanceOf(address)",
    "quote": "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
}.items()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS arb_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, path TEXT, hops INTEGER,
    first_ts REAL, last_ts REAL, first_block INTEGER, last_block INTEGER, scans INTEGER,
    best_net REAL, best_size REAL, open INTEGER);
CREATE INDEX IF NOT EXISTS arb_open ON arb_windows (open, key);
"""

SIZES_USD = (100, 500, 2_000, 10_000, 50_000)


@dataclass(frozen=True)
class Pool:
    address: str
    kind: str  # "v3" or "v2"
    dex: str
    token0: str
    token1: str
    fee: int  # hundredths of a basis point (500 = 0.05%)
    quoter: str = ""


def _word(addr: str) -> bytes:
    return bytes(12) + bytes.fromhex(addr[2:])


def _addr(data: bytes) -> str:
    return Web3.to_checksum_address("0x" + data[-20:].hex())


class ArbScanner:
    def __init__(self, cfg: Config, chain: Chain, store: Store):
        self.cfg, self.chain, self.store = cfg, chain, store
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                store.db.execute(stmt)
        store.db.commit()
        self.tokens = list(chain.reserves)
        self.pools: list[Pool] = []
        self.open: dict[str, dict] = {}  # key -> window row
        self.scans = 0
        self._vault: dict[str, tuple[int, float]] = {}

    # --- pool discovery -----------------------------------------------------
    def discover(self) -> None:
        chain, calls, meta = self.chain, [], []
        pairs = list(itertools.combinations(sorted(self.tokens, key=str.lower), 2))
        for dex in self.cfg.arb_dexes:
            for a, b in pairs:
                if dex["kind"] == "v3":
                    for fee in dex["fees"]:
                        calls.append((dex["factory"], SEL["getPool"] + _word(a) + _word(b) + fee.to_bytes(32, "big")))
                        meta.append((dex, a, b, fee))
                else:
                    calls.append((dex["factory"], SEL["getPair"] + _word(a) + _word(b)))
                    meta.append((dex, a, b, dex.get("fee", 3000)))
        found = []
        for (ok, data), (dex, a, b, fee) in zip(chain.multicall(calls), meta):
            if ok and len(data) >= 32 and int.from_bytes(data[:32], "big"):
                found.append(Pool(_addr(data[:32]), dex["kind"], dex["name"], a, b, fee, dex.get("quoter", "")))
        # keep pools with real money in them: both sides worth at least arb_min_tvl USD
        prices = chain.prices()
        calls = [(t, SEL["balanceOf"] + _word(p.address)) for p in found for t in (p.token0, p.token1)]
        res = chain.multicall(calls)
        keep = []
        for i, p in enumerate(found):
            usd = []
            for j, t in enumerate((p.token0, p.token1)):
                ok, data = res[2 * i + j]
                bal = int.from_bytes(data[:32], "big") if ok and data else 0
                r = chain.reserves[t]
                usd.append(bal / 10**r.decimals * prices.get(t, 0) / chain.base_unit)
            if min(usd) >= self.cfg.arb_min_tvl:
                keep.append(p)
        self.pools = keep
        self.store.log(f"arb: {len(found)} pools found, {len(keep)} with at least "
                       f"{self.cfg.arb_min_tvl:,.0f} USD on each side")

    # --- one scan -----------------------------------------------------------
    def rates(self, block: int) -> dict[tuple[str, str], list[tuple[float, Pool]]]:
        """Marginal exchange rate (raw units out per raw unit in, after fee) per direction."""
        calls = [(p.address, SEL["slot0"] if p.kind == "v3" else SEL["getReserves"]) for p in self.pools]
        edges: dict[tuple[str, str], list[tuple[float, Pool]]] = {}
        for p, (ok, data) in zip(self.pools, self.chain.multicall(calls, block)):
            if not ok or len(data) < 64:
                continue
            if p.kind == "v3":
                sqrt = int.from_bytes(data[:32], "big")
                if not sqrt:
                    continue
                price = (sqrt / 2**96) ** 2  # token1 per token0, raw units
            else:
                r0, r1 = int.from_bytes(data[:32], "big"), int.from_bytes(data[32:64], "big")
                if not r0 or not r1:
                    continue
                price = r1 / r0
            keep = 1 - p.fee / 1e6
            edges.setdefault((p.token0, p.token1), []).append((price * keep, p))
            edges.setdefault((p.token1, p.token0), []).append((keep / price, p))
        return edges

    def cycles(self, edges) -> list[tuple[float, list[tuple[str, str, Pool]]]]:
        """Loops of 2-4 swaps whose marginal rates multiply to more than 1 (best pool per hop,
        and for 2-hop loops the best and second-best pool of the same pair)."""
        best = {k: sorted(v, key=lambda e: -e[0]) for k, v in edges.items()}
        out = []
        threshold = 1 + self.cfg.arb_min_edge
        toks = self.tokens
        nbrs: dict[str, list[str]] = {}
        for a, b in best:
            nbrs.setdefault(a, []).append(b)
        for start in toks:
            for b in nbrs.get(start, ()):
                # 2 hops: there and back through different pools
                back = best.get((b, start), [])
                there = best[(start, b)]
                for r1, p1 in there[:2]:
                    for r2, p2 in back[:2]:
                        if p1 is not p2 and r1 * r2 > threshold:
                            out.append((r1 * r2, [(start, b, p1), (b, start, p2)]))
                r1, p1 = there[0]
                for c in nbrs.get(b, ()):
                    if c == start:
                        continue
                    r2, p2 = best[(b, c)][0]
                    if (c, start) in best:
                        r3, p3 = best[(c, start)][0]
                        if r1 * r2 * r3 > threshold:
                            out.append((r1 * r2 * r3, [(start, b, p1), (b, c, p2), (c, start, p3)]))
                    if self.cfg.arb_max_hops >= 4:
                        for d in nbrs.get(c, ()):
                            if d in (start, b) or (d, start) not in best:
                                continue
                            r3, p3 = best[(c, d)][0]
                            r4, p4 = best[(d, start)][0]
                            if r1 * r2 * r3 * r4 > threshold:
                                out.append((r1 * r2 * r3 * r4, [(start, b, p1), (b, c, p2), (c, d, p3), (d, start, p4)]))
        # the same loop appears once per starting token; keep each start (flash-loan availability differs)
        out.sort(key=lambda c: -c[0])
        return out[: self.cfg.arb_max_candidates]

    def quote(self, legs, amounts: list[int], block: int) -> list[int | None]:
        """Runs `amounts` through every leg with the exchanges' quoters (v3) or the v2 formula."""
        current: list[int | None] = list(amounts)
        for tin, tout, p in legs:
            if p.kind == "v2":
                calls = [(p.address, SEL["getReserves"])]
                ok, data = self.chain.multicall(calls, block)[0]
                r0, r1 = int.from_bytes(data[:32], "big"), int.from_bytes(data[32:64], "big")
                rin, rout = (r0, r1) if tin == p.token0 else (r1, r0)
                keep = 1_000_000 - p.fee
                current = [None if a is None else (a * keep * rout) // (rin * 1_000_000 + a * keep) for a in current]
                continue
            calls = []
            for a in current:
                data = SEL["quote"] + _word(tin) + _word(tout) + (a or 0).to_bytes(32, "big") \
                    + p.fee.to_bytes(32, "big") + bytes(32)
                calls.append((p.quoter, data))
            res = self.chain.multicall(calls, block)
            current = [int.from_bytes(d[:32], "big") if ok and a else None for (ok, d), a in zip(res, current)]
        return current

    def evaluate(self, legs, prices: dict, block: int, gas_usd: float) -> tuple[float, float] | None:
        """Best (net USD, size USD) for a loop, or None if no size is profitable."""
        start = legs[0][0]
        r = self.chain.reserves[start]
        usd_per_unit = prices[start] / self.chain.base_unit / 10**r.decimals
        if not usd_per_unit:
            return None
        amounts = [int(s / usd_per_unit) for s in SIZES_USD]
        outs = self.quote(legs, amounts, block)
        best = None
        for size, a, out in zip(SIZES_USD, amounts, outs):
            if out is None:
                continue
            fee = 0 if self.vault_has(start, a) else a * 5 // 10_000  # Balancer 0%, else Aave 0.05%
            net = (out - a - fee) * usd_per_unit - gas_usd * len(legs)
            if best is None or net > best[0]:
                best = (net, size)
        return best

    def vault_has(self, token: str, amount: int) -> bool:
        if not self.cfg.balancer_vault:
            return False
        bal, at = self._vault.get(token, (0, 0.0))
        if time.time() - at > 120:
            bal = self.chain.token_balance(token, self.cfg.balancer_vault)
            self._vault[token] = (bal, time.time())
        return bal >= amount


    def scan(self) -> dict:
        t0 = time.time()
        block, prices = self.chain.tick()
        edges = self.rates(block)
        cands = self.cycles(edges)
        gas_price = self.chain.gas_price()
        native = prices[self.chain.native] / self.chain.base_unit
        # per hop ~130k gas plus a cushion for the rollup's L1 data fee
        gas_usd = 130_000 * gas_price / 1e18 * native + self.cfg.arb_l1_fee_usd / 4
        seen = {}
        for edge, legs in cands:
            key = "|".join(p.address[-6:] + ("" if t == p.token0 else "r") for t, _, p in legs)
            if key in seen:
                continue
            res = self.evaluate(legs, prices, block, gas_usd)
            if res and res[0] >= self.cfg.arb_min_profit:
                path = " > ".join([self.chain.reserves[legs[0][0]].symbol]
                                  + [f"{self.chain.reserves[t].symbol} ({p.dex} {p.fee / 1e4:g}%)" for _, t, p in legs])
                seen[key] = (res, path, len(legs))
        self.track(seen, block, t0)
        self.scans += 1
        return dict(block=block, candidates=len(cands), profitable=len(seen), ms=int((time.time() - t0) * 1000))

    # --- windows --------------------------------------------------------------
    def track(self, seen: dict, block: int, now: float) -> None:
        db = self.store.db
        for key, ((net, size), path, hops) in seen.items():
            w = self.open.get(key)
            if w is None:
                cur = db.execute(
                    "INSERT INTO arb_windows (key, path, hops, first_ts, last_ts, first_block, last_block, scans,"
                    " best_net, best_size, open) VALUES (?,?,?,?,?,?,?,1,?,?,1)",
                    (key, path, hops, now, now, block, block, net, size))
                self.open[key] = dict(id=cur.lastrowid, best=net)
                self.store.log(f"arb: gap opened {path}: +{net:.2f} USD at {size:,} USD size")
            else:
                w["best"] = max(w["best"], net)
                db.execute("UPDATE arb_windows SET last_ts=?, last_block=?, scans=scans+1, best_net=MAX(best_net, ?),"
                           " best_size=CASE WHEN ? > best_net THEN ? ELSE best_size END WHERE id=?",
                           (now, block, net, net, size, w["id"]))
        for key in [k for k in self.open if k not in seen]:
            w = self.open.pop(key)
            db.execute("UPDATE arb_windows SET open=0 WHERE id=?", (w["id"],))
        db.commit()

    def write_status(self, info: dict) -> None:
        rows = self.store.rows(
            "SELECT COUNT(*) n, SUM(scans >= 2) caught, SUM(CASE WHEN scans >= 2 THEN best_net END) caught_usd,"
            " SUM(best_net) all_usd FROM arb_windows")[0]
        self.store.set("arb_status", {**info, "ts": time.time(), "pools": len(self.pools), "scans": self.scans,
                                      "open": len(self.open), **{k: rows[k] for k in rows}})

    def run_forever(self) -> None:
        self.discover()
        last_discover = time.time()
        while True:
            began = time.time()
            try:
                info = self.scan()
                self.write_status(info)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                self.store.log(f"arb scan failed: {type(exc).__name__}: {str(exc)[:200]}", "error")
                time.sleep(2)
            if time.time() - last_discover > 3600:
                self.discover()
                last_discover = time.time()
            time.sleep(max(0.0, self.cfg.arb_poll_seconds - (time.time() - began)))
