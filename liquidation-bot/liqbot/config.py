"""Configuration loading. Secrets never live in the config file: the private key
is read from the LIQBOT_PRIVATE_KEY environment variable, and only in live mode."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field

MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
SWAP_KINDS = {"v2": 0, "v3": 1, "v3_02": 2}


@dataclass
class Dex:
    kind: str
    router: str
    fees: list[int] = field(default_factory=lambda: [500, 3000])

    def __post_init__(self):
        if self.kind not in SWAP_KINDS:
            raise ValueError(f"dex kind must be one of {sorted(SWAP_KINDS)}, got {self.kind!r}")


@dataclass
class Config:
    # chain
    rpc_url: str
    wrapped_native: str
    addresses_provider: str
    chain_id: int = 0  # 0 = do not check
    multicall3: str = MULTICALL3
    rpc_urls: list[str] = field(default_factory=list)  # fallback endpoints, used when rpc_url fails
    send_url: str = ""  # where live transactions are sent (e.g. the chain's sequencer); default rpc_url
    start_block: int = 0
    hubs: list[str] = field(default_factory=list)  # extra intermediate swap tokens
    dexes: list[Dex] = field(default_factory=list)
    # bot
    mode: str = "paper"  # "paper" or "live"
    liquidator: str = ""  # deployed FlashLiquidator; may be empty in paper mode
    owner: str = ""  # only needed in paper mode without a private key
    db_path: str = "liqbot.db"
    poll_seconds: float = 2.0
    full_rescan_every: int = 30  # ticks between checks of every known borrower
    hot_hf: float = 1.05  # borrowers below this health factor are checked every tick
    min_profit: float = 1.0  # in the pool's base currency (USD on almost every deployment)
    gas_safety: float = 1.5  # profit must cover gas cost times this factor
    gas_price_multiplier: float = 1.1
    gas_fallback: int = 900_000  # used when the RPC cannot estimate gas
    log_chunk: int = 2000
    multicall_batch: int = 150
    paper_start_balance: float = 550.0  # about EUR 500, in base currency
    # --- fast engine (python -m liqbot run) ---
    engine: str = "fast"  # "fast" (event-driven, local health) or "simple" (the original polling loop)
    log_seconds: float = 2.0  # how often to fetch new pool events
    watch_hf: float = 1.25  # borrowers under this health factor are tracked locally, price by price
    local_margin: float = 0.01  # confirm on-chain when the local health estimate is below 1 + this
    balancer_vault: str = ""  # Balancer V2 vault: 0% fee flash loans when it holds enough of the debt asset
    # arbitrage scanner (paper): `python -m liqbot arb`
    arb_dexes: list = field(default_factory=list)  # [{name, kind: v3|v2, factory, quoter, fees | fee}]
    arb_min_tvl: float = 20_000  # USD on each side of a pool
    arb_min_edge: float = 0.0003  # marginal loop gain needed before quoting (0.03%)
    arb_max_hops: int = 4
    arb_max_candidates: int = 40
    arb_min_profit: float = 0.25  # USD after fees and gas
    arb_l1_fee_usd: float = 0.02  # rollup data fee cushion per transaction
    arb_poll_seconds: float = 0.5
    # Compound v3 engine (python -m liqbot compound): [compound] table in the config file
    comp_comets: list = field(default_factory=list)  # Comet market addresses
    comp_start_block: int = 0  # where borrower discovery starts (the oldest market's deployment)
    comp_min_profit: float = 1.0  # USD after gas
    comp_gas_units: int = 900_000  # first guess; learned from receipts in live mode
    prearm: bool = True  # read prices stored on-chain before they go live and prepare liquidations
    lookahead_seconds: int = 40  # how far ahead to look (Chainlink DualAggregator delay on Arbitrum: 31 s)
    future_seconds: float = 1.0  # how often to look
    fire_delay: float = 0.05  # send this long after the unlock second starts
    background: bool = True  # safety-net checks on a worker thread (off in tests: eth-tester is single-threaded)
    full_rescan_seconds: float = 600  # re-check every borrower this often
    hot_check_seconds: float = 5  # re-check borrowers under hot_hf on-chain this often regardless
    route_width: int = 3  # routes simulated in parallel per candidate before trying the rest
    workers: int = 6  # parallel simulations
    gas_limit: int = 2_000_000  # gas limit for live transactions
    notify_url: str = ""  # optional ntfy.sh topic URL for phone alerts, e.g. https://ntfy.sh/your-secret-topic

    def __post_init__(self):
        if self.engine not in ("fast", "simple"):
            raise ValueError("engine must be 'fast' or 'simple'")
        if self.mode not in ("paper", "live"):
            raise ValueError("mode must be 'paper' or 'live'")
        if self.mode == "live" and not self.liquidator:
            raise ValueError("live mode needs bot.liquidator (deploy the contract first)")

    @property
    def private_key(self) -> str | None:
        return os.environ.get("LIQBOT_PRIVATE_KEY") or None


def load(path: str) -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    flat = {**raw.get("chain", {}), **raw.get("protocol", {}), **raw.get("bot", {})}
    flat["dexes"] = [Dex(**d) for d in raw.get("dex", [])]
    arb = raw.get("arb", {})
    flat.update({f"arb_{k}": v for k, v in arb.items() if k != "dex"})
    flat["arb_dexes"] = arb.get("dex", [])
    flat.update({f"comp_{k}": v for k, v in raw.get("compound", {}).items()})
    return Config(**flat)
