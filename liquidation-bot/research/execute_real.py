"""Run the bot's real simulation on the real liquidations it could have reached.

Takes the events found by real_chain.py, keeps those still open after the bot's reaction
time, and for each one asks the bot what it would have earned, using real DEX pools, with the
contract injected into the chain state at the moment our transaction must have been sent to
land before the real liquidator (reaction time before the winner's block).

Usage: python research/execute_real.py <market> [reaction_seconds=6]
Writes research/real/<market>_exec.json
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

from liqbot import config  # noqa: E402
from liqbot.chain import Chain  # noqa: E402
from liqbot.engine import Engine  # noqa: E402
from liqbot.store import Store  # noqa: E402


def main(market: str, reaction: float = 6.0) -> None:
    data = json.loads((HERE / "real" / f"{market}.json").read_text())
    need = math.ceil(reaction / data["block_time"])
    events = [e for e in data["events"] if e["head_blocks"] > need]
    eligible = len(events)
    sample = int(os.environ.get("SAMPLE", "0"))
    if sample and len(events) > sample:
        events = random.Random(7).sample(events, sample)
    cfg = config.load(str(HERE / "configs" / f"{market}.toml"))
    cfg.db_path = ":memory:"
    print(f"{market}: {eligible} of {len(data['events'])} liquidations were still open after {reaction}s; testing {len(events)}", flush=True)

    def run(e):
        chain = Chain(cfg, force_virtual=True)
        engine = Engine(cfg, chain, Store(":memory:"))
        # State `need` blocks before the winner's block: to beat the winner we must have sent our
        # transaction by then, so the liquidation has to be profitable already at that point.
        block = e["block"] - 1 - need
        try:
            health = chain.health([e["user"]], block)[e["user"]]
            opp = engine.evaluate(e["user"], health[2], block=block, block_number=block)
        except Exception as exc:
            return {**e, "result": "error", "error": str(exc)[:200]}
        if opp is None:
            return {**e, "result": "no_route"}
        return {**e, "result": "profitable" if engine.is_profitable(opp) else "unprofitable",
                "bot_profit": opp.profit_base, "bot_gas": opp.gas_base, "bot_net": opp.net_base,
                "route": opp.route.label, "bot_cover_usd": None}

    out = []
    with ThreadPoolExecutor(3) as ex:
        for i, r in enumerate(ex.map(run, events)):
            out.append(r)
            if i % 25 == 0:
                print(f"  {i}/{len(events)}", flush=True)
    (HERE / "real" / f"{market}_exec{os.environ.get('SUFFIX', '')}.json").write_text(json.dumps(dict(market=market, reaction=reaction, need_blocks=need,
                                                                         total=len(data["events"]), eligible=eligible, days=data["days"],
                                                                         total_events=data.get("total_events", len(data["events"])), results=out), indent=0))
    by = {}
    for r in out:
        by[r["result"]] = by.get(r["result"], 0) + 1
    net = sum(r.get("bot_net", 0) for r in out if r["result"] == "profitable")
    print(f"{market}: {by}, net from profitable ones {net:.2f} in {data['days']} days", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 6.0)
