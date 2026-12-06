"""Measure real liquidations on live Aave v3 markets.

For every LiquidationCall in a time window this records:
  * size (debt repaid, collateral seized, in USD at the oracle price of that block)
  * the liquidator's gross reward (collateral value minus debt value)
  * what the winning transaction paid for gas (including the L1 data fee on rollups)
  * head start: how long the position had already been liquidatable when it was taken.
    0 means it became liquidatable in the very block it was liquidated (a pure speed race).
  * who liquidated it

Usage: python research/real_chain.py base arbitrum gnosis linea mantle
Writes research/real/<market>.json. Needs archive RPC access (public endpoints below).
"""
from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from eth_abi import decode, encode
from web3 import Web3

OUT = Path(__file__).parent / "real"
LIQ_TOPIC = "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286"
SEL_ACCOUNT = Web3.keccak(text="getUserAccountData(address)")[:4]
SEL_PRICE = Web3.keccak(text="getAssetPrice(address)")[:4]
SEL_DECIMALS = Web3.keccak(text="decimals()")[:4]
SEL_SYMBOL = Web3.keccak(text="symbol()")[:4]

# Addresses from @bgd-labs/aave-address-book. `logs` = endpoints and the widest block range they accept.
MARKETS = {
    "base": dict(
        pool="0xA238Dd80C259a72e81d7e4664a9801593F98d1c5", oracle="0x2Cc0Fc26eD4563A5ce5e8bdcfe1A2878676Ae156",
        native="0x4200000000000000000000000000000000000006", days=30,
        rpc=["https://base.gateway.tenderly.co", "https://mainnet.base.org", "https://base.drpc.org", "https://1rpc.io/base"],
        logs=[("https://base.gateway.tenderly.co", 1000)]),
    "arbitrum": dict(
        pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD", oracle="0xb56c2F0B653B2e0b10C9b928C8580Ac5Df02C7C7",
        native="0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", days=30,
        rpc=["https://arbitrum.gateway.tenderly.co"],  # the others have no old state
        logs=[("https://arb1.arbitrum.io/rpc", 100_000)]),
    "gnosis": dict(
        pool="0xb50201558B00496A145fE76f7424749556E326D8", oracle="0xeb0a051be10228213BAEb449db63719d6742F7c4",
        native="0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d", days=180,
        rpc=["https://rpc.gnosischain.com"],
        logs=[("https://rpc.gnosischain.com", 100_000)]),
    "linea": dict(
        pool="0xc47b8C00b0f69a36fa203Ffeac0334874574a8Ac", oracle="0xCFDAdA7DCd2e785cF706BaDBC2B8Af5084d595e9",
        native="0xe5D7C2a44FfDDf6b295A15c148167daaAf5Cf34f", days=180,
        rpc=["https://rpc.linea.build", "https://linea.drpc.org"],
        logs=[("https://rpc.linea.build", 10_000)]),
    "mantle": dict(
        pool="0x458F293454fE0d67EC0655f3672301301DD51422", oracle="0x47a063CfDa980532267970d478EC340C0F80E8df",
        native="0x78c1b0C915c4FAA5FffA6CAbf0219DA63d7f4cb8", days=180,
        rpc=["https://rpc.mantle.xyz"],
        logs=[("https://rpc.mantle.xyz", 10_000)]),
}


class RPC:
    """JSON-RPC over several public endpoints: rotates, backs off and retries."""

    def __init__(self, urls: list[str]):
        self.urls, self.bad = urls, {u: 0.0 for u in urls}
        self.lock = threading.Lock()
        self.s = requests.Session()

    def call(self, method, params, urls=None, tries=12):
        urls = urls or self.urls
        err = None
        for attempt in range(tries):
            now = time.time()
            ok = [u for u in urls if self.bad.get(u, 0) < now] or urls
            url = random.choice(ok)
            try:
                r = self.s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=30)
                body = r.json()
                if "error" in body:
                    raise RuntimeError(str(body["error"])[:200])
                return body["result"]
            except Exception as exc:
                err = exc
                with self.lock:
                    self.bad[url] = time.time() + min(2 ** attempt, 30)
                time.sleep(0.2 * (attempt + 1))
        raise RuntimeError(f"{method} failed: {err}")

    def eth_call(self, to, data: bytes, block: int) -> bytes:
        return bytes.fromhex(self.call("eth_call", [{"to": to, "data": "0x" + data.hex()}, hex(block)])[2:])


def addr(word: str) -> str:
    return Web3.to_checksum_address("0x" + word[-40:])


def scan_logs(rpc: RPC, m: dict, start: int, end: int) -> list[dict]:
    url, span = m["logs"][0]
    ranges = [(b, min(b + span - 1, end)) for b in range(start, end + 1, span)]

    def one(r):
        return rpc.call("eth_getLogs", [{"address": m["pool"], "fromBlock": hex(r[0]), "toBlock": hex(r[1]),
                                         "topics": [LIQ_TOPIC]}], urls=[url])

    logs = []
    with ThreadPoolExecutor(6) as ex:
        for i, chunk in enumerate(ex.map(one, ranges)):
            logs += chunk
            if i % 200 == 0:
                print(f"  logs {i}/{len(ranges)} found {len(logs)}", flush=True)
    return logs


def main(name: str) -> None:
    m = MARKETS[name]
    rpc = RPC(m["rpc"])
    head = int(rpc.call("eth_blockNumber", []), 16)
    t_head = int(rpc.call("eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
    t_old = int(rpc.call("eth_getBlockByNumber", [hex(head - 100_000), False])["timestamp"], 16)
    block_time = (t_head - t_old) / 100_000
    start = head - int(m["days"] * 86400 / block_time)
    print(f"{name}: head {head}, {block_time:.3f}s blocks, scanning {head - start} blocks ({m['days']} days)", flush=True)

    logs = scan_logs(rpc, m, start, head)
    total_logs = len(logs)
    print(f"{name}: {total_logs} liquidations", flush=True)
    sample = int(os.environ.get("SAMPLE", "0"))
    if sample and len(logs) > sample:
        logs = random.Random(42).sample(logs, sample)  # uniform sample; totals are scaled back up in the report
        print(f"{name}: analysing a random sample of {sample}", flush=True)

    tokens: dict[str, tuple[int, str]] = {}

    def token(a):
        if a not in tokens:
            dec = decode(["uint8"], rpc.eth_call(a, SEL_DECIMALS, head))[0]
            try:
                sym = decode(["string"], rpc.eth_call(a, SEL_SYMBOL, head))[0]
            except Exception:
                sym = a[:8]
            tokens[a] = (dec, sym)
        return tokens[a]

    def price(asset, block):
        return decode(["uint256"], rpc.eth_call(m["oracle"], SEL_PRICE + encode(["address"], [asset]), block))[0] / 1e8

    def hf(user, block):
        out = rpc.eth_call(m["pool"], SEL_ACCOUNT + encode(["address"], [user]), block)
        return decode(["uint256"] * 6, out)[5] / 1e18

    def head_start(user, block, cap):
        """Blocks the position was liquidatable before `block` (capped)."""
        if hf(user, block - 1) >= 1:
            return 0
        lo, k = 1, 1  # liquidatable at block - lo
        while k < cap:
            k = min(k * 4, cap)
            if hf(user, block - k) >= 1:
                break
            lo = k
        else:
            return cap
        hi = k  # healthy at block - hi
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if hf(user, block - mid) < 1:
                lo = mid
            else:
                hi = mid
        return lo

    cap = int(86400 / block_time)  # one day

    def analyse(log):
        t = log["topics"]
        coll, debt, user = addr(t[1]), addr(t[2]), addr(t[3])
        cover, seized, _liquidator, _ = decode(["uint256", "uint256", "address", "bool"], bytes.fromhex(log["data"][2:]))
        block = int(log["blockNumber"], 16)
        dd, ds = token(debt)
        cd, cs = token(coll)
        debt_usd = cover / 10**dd * price(debt, block - 1)
        coll_usd = seized / 10**cd * price(coll, block - 1)
        rc = rpc.call("eth_getTransactionReceipt", [log["transactionHash"]])
        gas_native = (int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice", "0x0"), 16)
                      + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18
        gas_usd = gas_native * price(m["native"], block - 1)
        return dict(
            block=block, tx=log["transactionHash"], log_index=int(log["logIndex"], 16), user=user,
            sender=Web3.to_checksum_address(rc["from"]), to=Web3.to_checksum_address(rc["to"]) if rc.get("to") else None,
            tx_index=int(rc["transactionIndex"], 16), debt=ds, collateral=cs,
            debt_usd=debt_usd, coll_usd=coll_usd, gross_usd=coll_usd - debt_usd, gas_usd=gas_usd,
            head_blocks=head_start(user, block, cap),
        )

    rows, failed = [], 0
    with ThreadPoolExecutor(6) as ex:
        futures = [ex.submit(analyse, lg) for lg in logs]
        for i, f in enumerate(futures):
            try:
                rows.append(f.result())
            except Exception as exc:
                failed += 1
                print(f"  event failed: {exc}", flush=True)
            if i % 100 == 0:
                print(f"  analysed {i}/{len(logs)}", flush=True)
    OUT.mkdir(exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(dict(
        market=name, head=head, start=start, days=m["days"], block_time=block_time, failed=failed, events=rows,
        total_events=total_logs, sampled=len(logs),
    ), indent=0))
    print(f"{name}: done, {len(rows)} events, {failed} failed", flush=True)


if __name__ == "__main__":
    for market in sys.argv[1:]:
        main(market)
