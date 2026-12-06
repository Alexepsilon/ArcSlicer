"""30 days of liquidations on Arbitrum's other big lending markets: Morpho Blue, Fluid,
Compound v3. Counts, size, estimated liquidator reward, competition.

Rewards are estimated from each protocol's own incentive rules (no archive state needed):
  Morpho Blue: repaid x (LIF - 1), LIF = min(1.15, 1 / (1 - 0.3 (1 - LLTV)))
  Compound v3: collateral bought at a discount of storeFrontPriceFactor x (1 - liquidationFactor)
  Fluid:       collateral value minus debt value, at today's prices
Usage: python research/other_markets.py   -> research/real/other_markets.json
"""
from __future__ import annotations

import collections
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from eth_abi import decode
from web3 import Web3

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
from liqbot import config  # noqa: E402
from liqbot.chain import Chain  # noqa: E402

RPC = "https://arb1.arbitrum.io/rpc"
MORPHO = "0x6c247b1F6182318877311737BaC0844bAa518F5e"
T = {name: Web3.keccak(text=sig).to_0x_hex() for name, sig in {
    "morpho": "Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)",
    "comet_buy": "BuyCollateral(address,address,uint256,uint256)",
    "comet_absorb": "AbsorbDebt(address,address,uint256,uint256)",
    "fluid": "LogLiquidate(address,uint256,uint256,address)",
}.items()}
s = requests.Session()


def rpc(method, params, tries=15):
    for i in range(tries):
        try:
            r = s.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=60).json()
            if "result" in r:
                return r["result"]
        except Exception:
            pass
        time.sleep(min(2 + 2 * i, 20))
    raise RuntimeError(method)


def call(to, sig, args=b""):
    data = Web3.keccak(text=sig)[:4] + args
    return bytes.fromhex(rpc("eth_call", [{"to": to, "data": Web3.to_hex(data)}, "latest"])[2:])


def main():
    cfg = config.load(str(HERE.parent / "config.arbitrum.toml"))
    chain = Chain(cfg)
    prices = chain.prices()
    usd = lambda token, amount: (amount / 10 ** chain.reserves[token].decimals * prices[token] / 1e8
                                 if token in chain.reserves else None)
    head = int(rpc("eth_blockNumber", []), 16)
    start = head - int(30 * 86400 / 0.25)
    span = 30_000  # the public endpoint allows 30k blocks for queries without an address filter
    ranges = [(b, min(b + span - 1, head)) for b in range(start, head + 1, span)]

    def scan(r):
        return rpc("eth_getLogs", [{"fromBlock": hex(r[0]), "toBlock": hex(r[1]), "topics": [list(T.values())]}])

    cache = HERE / "real" / "other_markets_logs.json"
    if cache.exists():
        logs = json.loads(cache.read_text())
    else:
        logs = []
        with ThreadPoolExecutor(3) as ex:  # the public endpoint rate-limits harder than this
            for chunk in ex.map(scan, ranges):
                logs += chunk
        cache.write_text(json.dumps(logs))
    print(f"{len(logs)} logs in {len(ranges)} ranges", flush=True)

    senders = {}

    def sender(txh):
        if txh not in senders:
            senders[txh] = rpc("eth_getTransactionByHash", [txh])["from"]
        return senders[txh]

    out = collections.defaultdict(list)
    market_params, comet_info = {}, {}
    for lg in logs:
        topic, addr = lg["topics"][0], Web3.to_checksum_address(lg["address"])
        data = bytes.fromhex(lg["data"][2:])
        if topic == T["morpho"] and addr == Web3.to_checksum_address(MORPHO):
            mid = lg["topics"][1]
            if mid not in market_params:
                loan, coll, _, _, lltv = decode(["address", "address", "address", "address", "uint256"],
                                                call(MORPHO, "idToMarketParams(bytes32)", bytes.fromhex(mid[2:])))
                market_params[mid] = (Web3.to_checksum_address(loan), Web3.to_checksum_address(coll), lltv / 1e18)
            loan, coll, lltv = market_params[mid]
            repaid, _, seized, bad, _ = decode(["uint256"] * 5, data)
            lif = min(1.15, 1 / (1 - 0.3 * (1 - lltv)))
            v = usd(loan, repaid)
            out["Morpho Blue"].append(dict(block=int(lg["blockNumber"], 16), tx=lg["transactionHash"],
                                           liquidator=Web3.to_checksum_address("0x" + lg["topics"][2][-40:]),
                                           size=v, reward=None if v is None else v * (lif - 1)))
        elif topic == T["comet_buy"]:
            asset = Web3.to_checksum_address("0x" + lg["topics"][2][-40:])
            key = (addr, asset)
            if key not in comet_info:
                try:
                    base = Web3.to_checksum_address("0x" + call(addr, "baseToken()")[-20:].hex())
                    sf = int.from_bytes(call(addr, "storeFrontPriceFactor()"), "big") / 1e18
                    info = call(addr, "getAssetInfoByAddress(address)", bytes(12) + bytes.fromhex(asset[2:]))
                    liq_factor = int.from_bytes(info[6 * 32:7 * 32], "big") / 1e18  # AssetInfo.liquidationFactor
                    comet_info[key] = (base, sf * (1 - liq_factor))
                except Exception:
                    comet_info[key] = (None, None)
            base, disc = comet_info[key]
            if base is None:
                continue
            base_amt, _ = decode(["uint256", "uint256"], data)
            v = usd(base, base_amt)
            out["Compound v3"].append(dict(block=int(lg["blockNumber"], 16), tx=lg["transactionHash"],
                                           liquidator=Web3.to_checksum_address("0x" + lg["topics"][1][-40:]),
                                           size=v, reward=None if v is None else v * (1 / (1 - disc) - 1)))
        elif topic == T["fluid"]:
            liq = Web3.to_checksum_address("0x" + data[12:32].hex())
            col, debt = decode(["uint256", "uint256"], data[32:96])
            out["Fluid"].append(dict(block=int(lg["blockNumber"], 16), tx=lg["transactionHash"], vault=addr,
                                     liquidator=liq, col=col, debt=debt, size=None, reward=None))

    # Fluid reports amounts in its own internal units, so rewards are not valued here.
    for e in out["Fluid"]:
        e.pop("col", None), e.pop("debt", None)

    summary = {}
    for name, rows in out.items():
        valued = [r for r in rows if r["reward"] is not None]
        by = collections.Counter(r["liquidator"] for r in rows)
        reward_by = collections.defaultdict(float)
        for r in valued:
            reward_by[r["liquidator"]] += r["reward"]
        total = sum(reward_by.values())
        top = max(reward_by.values()) if reward_by else 0
        summary[name] = dict(liquidations=len(rows), valued=len(valued),
                             size_usd=round(sum(r["size"] for r in valued)), reward_usd=round(total),
                             liquidators=len(by), top_share=round(top / total, 3) if total else None,
                             biggest_reward=round(max((r["reward"] for r in valued), default=0)))
        print(name, summary[name], flush=True)
    (HERE / "real" / "other_markets.json").write_text(json.dumps(dict(head=head, start=start, summary=summary,
                                                                      events={k: v for k, v in out.items()}), indent=0))


if __name__ == "__main__":
    main()
