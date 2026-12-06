"""All on-chain reads and writes. Every read takes a block so the backtest can
replay history with exactly the same code the live bot uses."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from eth_account import Account
from web3 import Web3
from web3.providers.rpc import HTTPProvider

from .config import Config
from .planner import Reserve, UserReserve

ARTIFACTS = Path(__file__).parent / "artifacts"
# Where the liquidator "lives" when it is injected by state override instead of deployed.
VIRTUAL_LIQUIDATOR = Web3.to_checksum_address("0x00000000000000000000000000000000004c4951")
BORROW_TOPIC = Web3.to_hex(Web3.keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)"))
LIQUIDATION_TOPIC = Web3.to_hex(
    Web3.keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)")
)


# Every pool event that changes a borrower's position. user_topic = which topic holds the user.
POSITION_EVENTS = {
    BORROW_TOPIC: 2,
    LIQUIDATION_TOPIC: 3,
    Web3.to_hex(Web3.keccak(text="Repay(address,address,address,uint256,bool)")): 2,
    Web3.to_hex(Web3.keccak(text="Supply(address,address,address,uint256,uint16)")): 2,
    Web3.to_hex(Web3.keccak(text="Withdraw(address,address,address,uint256)")): 2,
    Web3.to_hex(Web3.keccak(text="ReserveUsedAsCollateralEnabled(address,address)")): 2,
    Web3.to_hex(Web3.keccak(text="ReserveUsedAsCollateralDisabled(address,address)")): 2,
    Web3.to_hex(Web3.keccak(text="UserEModeSet(address,uint8)")): 1,
}
SEL_RESERVE_DATA = Web3.keccak(text="getReserveData(address)")[:4]
SEL_USER_CONFIG = Web3.keccak(text="getUserConfiguration(address)")[:4]
SEL_BLOCK_NUMBER = Web3.keccak(text="getBlockNumber()")[:4]
# On Arbitrum chains `block.number` inside a contract is the Ethereum L1 block; ArbSys gives the L2 one.
ARBSYS = "0x0000000000000000000000000000000000000064"
SEL_ARB_BLOCK_NUMBER = Web3.keccak(text="arbBlockNumber()")[:4]
ARBITRUM_CHAINS = {42161, 42170, 421614}
RETRYABLE = ("limit", "too many", "429", "timeout", "timed out", "unavailable", "502", "503", "504",
             "connection", "temporarily", "capacity", "unknown block", "header not found")


class FailoverProvider(HTTPProvider):
    """HTTP provider over several endpoints. Rate limits, timeouts and connection errors
    move to the next endpoint; contract reverts are returned as they are."""

    def __init__(self, urls: list[str], timeout: float = 15):
        self.urls = [u for u in dict.fromkeys(urls) if u]
        self.providers = [HTTPProvider(u, request_kwargs={"timeout": timeout}) for u in self.urls]
        self.current = 0
        self.cooldown = [0.0] * len(self.urls)
        self.lock = threading.Lock()
        super().__init__(self.urls[0], request_kwargs={"timeout": timeout})

    def _retryable(self, text: str) -> bool:
        text = text.lower()
        return any(k in text for k in RETRYABLE)

    def make_request(self, method, params):
        last = None
        for _ in range(2 * len(self.providers)):
            with self.lock:
                now = time.time()
                order = sorted(range(len(self.providers)), key=lambda i: (self.cooldown[i] > now, i != self.current))
                index = order[0]
            try:
                response = self.providers[index].make_request(method, params)
            except Exception as exc:  # network trouble
                last = exc
                self._bench(index)
                continue
            error = response.get("error") if isinstance(response, dict) else None
            if error and self._retryable(str(error)) and "revert" not in str(error).lower():
                last = RuntimeError(str(error))
                self._bench(index)
                continue
            with self.lock:
                self.current = index
            return response
        raise last or RuntimeError("all RPC endpoints failed")

    def _bench(self, index: int) -> None:
        with self.lock:
            self.cooldown[index] = time.time() + 30
            if index == self.current and len(self.providers) > 1:
                self.current = (index + 1) % len(self.providers)

    @property
    def endpoint(self) -> str:
        return self.urls[self.current]


def artifact(name: str) -> dict:
    return json.loads((ARTIFACTS / f"{name}.json").read_text())


def _topic_addr(topic) -> str:
    return Web3.to_checksum_address(bytes(topic)[-20:])


class Chain:
    def __init__(self, cfg: Config, w3: Web3 | None = None, force_virtual: bool = False):
        self.cfg = cfg
        self.w3 = w3 or Web3(FailoverProvider([cfg.rpc_url, *cfg.rpc_urls]))
        # live transactions can go to a dedicated endpoint (the sequencer on rollups)
        self.send_w3 = Web3(HTTPProvider(cfg.send_url, request_kwargs={"timeout": 10})) if cfg.send_url else self.w3
        self.chain_id = self.w3.eth.chain_id
        if cfg.chain_id and self.chain_id != cfg.chain_id:
            raise RuntimeError(f"RPC is chain {self.chain_id}, config expects {cfg.chain_id}")

        provider = self._contract("IAddressesProvider", cfg.addresses_provider)
        self.pool = self._contract("IAavePool", provider.functions.getPool().call())
        self.oracle = self._contract("IOracle", provider.functions.getPriceOracle().call())
        self.data = self._contract("IDataProvider", provider.functions.getPoolDataProvider().call())
        self.multicall3 = self._contract("IMulticall3", cfg.multicall3)
        self.native = Web3.to_checksum_address(cfg.wrapped_native)
        self.base_unit = self.oracle.functions.BASE_CURRENCY_UNIT().call()

        key = cfg.private_key
        self.account = Account.from_key(key) if key else None
        owner = self.account.address if self.account else cfg.owner
        if not owner:
            raise RuntimeError("set bot.owner in the config (any address you control) or LIQBOT_PRIVATE_KEY")
        self.owner = Web3.to_checksum_address(owner)

        # Paper trading and backtests do not need a deployed contract: the code is injected
        # into eth_call with a state override, with storage slot 0 (owner) set to us.
        self.override = None
        if cfg.liquidator and not force_virtual:
            address = cfg.liquidator
        else:
            address = VIRTUAL_LIQUIDATOR
            slot0 = "0x" + "00" * 31 + "00"
            owner_word = "0x" + "00" * 12 + self.owner[2:].lower()
            code = artifact("FlashLiquidator")["deployedBytecode"]
            self.override = {address: {"code": code, "stateDiff": {slot0: owner_word}}}
        self.liquidator = self._contract("FlashLiquidator", address)
        self.reserves: dict[str, Reserve] = {}
        self.refresh_reserves()

    def _contract(self, name: str, address: str):
        return self.w3.eth.contract(address=Web3.to_checksum_address(address), abi=artifact(name)["abi"])

    # --- generic helpers -------------------------------------------------
    def multicall(self, calls: list[tuple[str, bytes]], block="latest") -> list[tuple[bool, bytes]]:
        out: list[tuple[bool, bytes]] = []
        size = self.cfg.multicall_batch
        for i in range(0, len(calls), size):
            out += self._aggregate([(target, True, data) for target, data in calls[i : i + size]], block)
        return out

    def _aggregate(self, batch, block):
        """One aggregate3 call; split in half if the node refuses it (gas cap, response size)."""
        try:
            return self.multicall3.functions.aggregate3(batch).call(block_identifier=block)
        except Exception:
            if len(batch) <= 4:
                raise
            half = len(batch) // 2
            return self._aggregate(batch[:half], block) + self._aggregate(batch[half:], block)

    def logs(self, from_block: int, to_block: int, topics: list, progress=None) -> list:
        """eth_getLogs over a range. Long ranges are split and fetched in parallel."""
        span = to_block - from_block + 1
        parts = 1 if span <= self.cfg.log_chunk * 4 else 4
        if parts == 1:
            return self._logs(from_block, to_block, topics)
        from concurrent.futures import ThreadPoolExecutor

        step = self.cfg.log_chunk * 20
        ranges = [(b, min(b + step - 1, to_block)) for b in range(from_block, to_block + 1, step)]
        out = []
        with ThreadPoolExecutor(parts) as ex:
            for i, chunk in enumerate(ex.map(lambda r: self._logs(r[0], r[1], topics), ranges)):
                out += chunk
                if progress and i % 50 == 0:
                    progress(i, len(ranges), len(out))
        return out

    def _logs(self, from_block: int, to_block: int, topics: list) -> list:
        """eth_getLogs over a range, shrinking the chunk when the RPC complains."""
        out, start, chunk = [], from_block, self.cfg.log_chunk
        while start <= to_block:
            end = min(start + chunk - 1, to_block)
            try:
                out += self.w3.eth.get_logs(
                    {"address": self.pool.address, "fromBlock": start, "toBlock": end, "topics": [topics]}
                )
            except Exception:
                if chunk <= 10:
                    raise
                chunk //= 2
                continue
            start = end + 1
        return out

    def position_events(self, from_block: int, to_block: int) -> tuple[set[str], list]:
        """Users whose position changed in the range, and the raw logs."""
        logs = self.logs(from_block, to_block, list(POSITION_EVENTS))
        users = set()
        for log in logs:
            index = POSITION_EVENTS.get(Web3.to_hex(log["topics"][0]))
            if index is not None and len(log["topics"]) > index:
                users.add(_topic_addr(log["topics"][index]))
        return users, logs

    @staticmethod
    def decode_log(log) -> dict:
        """Returns {'type': 'borrow', 'user'} or {'type': 'liquidation', ...}."""
        topics = log["topics"]
        if Web3.to_hex(topics[0]) == BORROW_TOPIC:
            return {"type": "borrow", "user": _topic_addr(topics[2])}
        data = bytes(log["data"])
        if Web3.to_hex(topics[0]) != LIQUIDATION_TOPIC:
            return {"type": "other", "user": None}
        return {
            "type": "liquidation",
            "collateral": _topic_addr(topics[1]),
            "debt": _topic_addr(topics[2]),
            "user": _topic_addr(topics[3]),
            "liquidator": Web3.to_checksum_address(data[64 + 12 : 96]),
            "block": log["blockNumber"],
            "tx_hash": bytes(log["transactionHash"]).hex(),
            "log_index": log["logIndex"],
        }

    # --- protocol reads --------------------------------------------------
    def refresh_reserves(self) -> None:
        assets = self.pool.functions.getReservesList().call()
        erc20 = self._contract("IERC20", assets[0]) if assets else None
        calls = []
        for a in assets:
            calls.append((self.data.address, self.data.encode_abi("getReserveConfigurationData", args=[a])))
            calls.append((a, erc20.encode_abi("symbol", args=[])))
            calls.append((self.pool.address, SEL_RESERVE_DATA + bytes(12) + bytes.fromhex(a[2:])))
        res = self.multicall(calls)
        for i, a in enumerate(assets):
            ok, cfg_data = res[3 * i]
            if not ok:
                continue
            decimals, _, lt, bonus = self.w3.codec.decode(["uint256"] * 4, cfg_data[:128])
            try:
                symbol = self.w3.codec.decode(["string"], res[3 * i + 1][1])[0]
            except Exception:
                symbol = a[:8]  # non-standard token (bytes32 symbol or none)
            ok, rd = res[3 * i + 2]
            # the reserve id is the 8th word of getReserveData's result on Aave v3
            reserve_id = int.from_bytes(rd[7 * 32 : 8 * 32], "big") if ok and len(rd) >= 8 * 32 else -1
            self.reserves[a] = Reserve(a, symbol, decimals, bonus, lt, reserve_id)

    def prices(self, block="latest") -> dict[str, int]:
        assets = list(self.reserves)
        if self.native not in self.reserves:
            assets.append(self.native)
        values = self.oracle.functions.getAssetsPrices(assets).call(block_identifier=block)
        return dict(zip(assets, values))

    def health(self, users: list[str], block="latest") -> dict[str, tuple[int, int, int]]:
        """user -> (collateral in base units, debt in base units, health factor in wad)."""
        calls = [(self.pool.address, self.pool.encode_abi("getUserAccountData", args=[u])) for u in users]
        out = {}
        for user, (ok, data) in zip(users, self.multicall(calls, block)):
            if ok:
                coll, debt, _, _, _, hf = self.w3.codec.decode(["uint256"] * 6, data)
                out[user] = (coll, debt, hf)
        return out

    def tick(self) -> tuple[int, dict[str, int]]:
        """Head block and every oracle price, in a single call."""
        assets = list(self.reserves)
        if self.native not in self.reserves:
            assets.append(self.native)
        block_call = ((ARBSYS, SEL_ARB_BLOCK_NUMBER) if self.chain_id in ARBITRUM_CHAINS
                      else (self.multicall3.address, SEL_BLOCK_NUMBER))
        calls = [block_call,
                 (self.oracle.address, self.oracle.encode_abi("getAssetsPrices", args=[assets]))]
        (ok1, b), (ok2, p) = self._aggregate([(t, False, d) for t, d in calls], "latest")
        block = int.from_bytes(b, "big")
        prices = self.w3.codec.decode(["uint256[]"], p)[0]
        return block, dict(zip(assets, prices))

    def user_assets(self, users: list[str]) -> dict[str, list[str]]:
        """The reserves each user supplies as collateral or borrows, from their configuration bitmap."""
        by_id = {r.id: a for a, r in self.reserves.items() if r.id >= 0}
        if len(by_id) != len(self.reserves):  # ids unknown: fall back to every reserve
            return {u: list(self.reserves) for u in users}
        calls = [(self.pool.address, SEL_USER_CONFIG + bytes(12) + bytes.fromhex(u[2:])) for u in users]
        out = {}
        for user, (ok, data) in zip(users, self.multicall(calls)):
            if not ok:
                out[user] = list(self.reserves)
                continue
            bits = int.from_bytes(data[:32], "big")
            out[user] = [a for i, a in by_id.items() if (bits >> (2 * i)) & 3]
        return out

    def positions_many(self, wanted: dict[str, list[str]], block="latest") -> dict[str, list[UserReserve]]:
        """Balances for many users at once: {user: [assets]} -> {user: [UserReserve]}."""
        pairs = [(u, a) for u, assets in wanted.items() for a in assets]
        calls = [(self.data.address, self.data.encode_abi("getUserReserveData", args=[a, u])) for u, a in pairs]
        types = ["uint256"] * 7 + ["uint40", "bool"]
        out: dict[str, list[UserReserve]] = {u: [] for u in wanted}
        for (user, asset), (ok, data) in zip(pairs, self.multicall(calls, block)):
            if not ok:
                continue
            row = self.w3.codec.decode(types, data)
            atoken, stable, variable, as_collateral = row[0], row[1], row[2], row[8]
            if atoken or stable or variable:
                out[user].append(UserReserve(asset, atoken if as_collateral else 0, stable + variable))
        return out

    def positions(self, user: str, block="latest") -> list[UserReserve]:
        assets = list(self.reserves)
        calls = [(self.data.address, self.data.encode_abi("getUserReserveData", args=[a, user])) for a in assets]
        types = ["uint256"] * 7 + ["uint40", "bool"]
        out = []
        for asset, (ok, data) in zip(assets, self.multicall(calls, block)):
            if not ok:
                continue
            row = self.w3.codec.decode(types, data)
            atoken, stable, variable, as_collateral = row[0], row[1], row[2], row[8]
            if atoken or stable or variable:
                out.append(UserReserve(asset, atoken if as_collateral else 0, stable + variable))
        return out

    def gas_price(self, block="latest") -> int:
        if block == "latest":
            return int(self.w3.eth.gas_price * self.cfg.gas_price_multiplier)
        base_fee = self.w3.eth.get_block(block).get("baseFeePerGas")
        return int((base_fee or self.w3.eth.gas_price) * self.cfg.gas_price_multiplier)

    # --- liquidator ------------------------------------------------------
    # --- the future: eth_call with the block time moved forward ---------------
    # Aave's Chainlink feeds on Arbitrum (DualAggregator) store each new price ~31 s before the
    # public price path returns it. Simulating at a later timestamp reveals it early.
    def call_at(self, to: str, data: bytes, at_time: int, state=None, sender=None) -> bytes:
        tx = {"to": to, "data": Web3.to_hex(data)}
        if sender:
            tx["from"] = sender
        resp = self.w3.provider.make_request("eth_call", [tx, "latest", state or {}, {"time": hex(int(at_time))}])
        if "error" in resp:
            raise RuntimeError(str(resp["error"])[:200])
        return bytes.fromhex(resp["result"][2:])

    def prices_at(self, at_time: int) -> dict[str, int]:
        assets = list(self.reserves)
        if self.native not in self.reserves:
            assets.append(self.native)
        data = self.oracle.encode_abi("getAssetsPrices", args=[assets])
        values = self.w3.codec.decode(["uint256[]"], self.call_at(self.oracle.address, bytes.fromhex(data[2:]), at_time))[0]
        return dict(zip(assets, values))

    def health_at(self, users: list[str], at_time: int) -> dict[str, tuple[int, int, int]]:
        calls = [(self.pool.address, True, self.pool.encode_abi("getUserAccountData", args=[u])) for u in users]
        data = self.multicall3.encode_abi("aggregate3", args=[calls])
        out = self.call_at(self.multicall3.address, bytes.fromhex(data[2:]), at_time)
        results = self.w3.codec.decode(["(bool,bytes)[]"], out)[0]
        health = {}
        for user, (ok, ret) in zip(users, results):
            if ok:
                coll, debt, _, _, _, hf = self.w3.codec.decode(["uint256"] * 6, ret)
                health[user] = (coll, debt, hf)
        return health

    def simulate_at(self, params: tuple, at_time: int) -> int | None:
        """Like simulate, but at a future timestamp (pending prices unlocked)."""
        data = self.liquidator.encode_abi("liquidate", args=[params])
        try:
            out = self.call_at(self.liquidator.address, bytes.fromhex(data[2:]), at_time, self.override, self.owner)
        except Exception:
            return None
        return self.w3.codec.decode(["uint256"], out)[0]

    def token_balance(self, token: str, holder: str) -> int:
        data = Web3.keccak(text="balanceOf(address)")[:4] + bytes(12) + bytes.fromhex(holder[2:])
        return int.from_bytes(self.w3.eth.call({"to": token, "data": Web3.to_hex(data)}), "big")

    def simulate(self, params: tuple, block="latest") -> int | None:
        """Profit in debt-asset units if the liquidation would succeed, else None."""
        try:
            return self.liquidator.functions.liquidate(params).call(
                {"from": self.owner}, block_identifier=block, state_override=self.override
            )
        except Exception:
            return None

    def estimate_gas(self, params: tuple, block="latest") -> int:
        try:
            tx = self.liquidator.functions.liquidate(params).build_transaction(
                {"from": self.owner, "gas": 5_000_000, "gasPrice": 0, "nonce": 0, "chainId": self.chain_id}
            )
            call = {"from": tx["from"], "to": tx["to"], "data": tx["data"]}
            return self.w3.eth.estimate_gas(call, block, self.override)
        except Exception:
            return self.cfg.gas_fallback

    def send_fast(self, params: tuple, gas: int, gas_price: int, nonce: int) -> str:
        """Sign and broadcast without waiting. Returns the transaction hash."""
        tx = self.liquidator.functions.liquidate(params).build_transaction(
            {"from": self.owner, "nonce": nonce, "gas": gas, "gasPrice": gas_price, "chainId": self.chain_id}
        )
        signed = self.account.sign_transaction(tx)
        return Web3.to_hex(self.send_w3.eth.send_raw_transaction(signed.raw_transaction))

    def send(self, params: tuple, gas: int, gas_price: int):
        """Sign and broadcast a live liquidation. Returns the receipt."""
        tx = self.liquidator.functions.liquidate(params).build_transaction(
            {
                "from": self.owner,
                "nonce": self.w3.eth.get_transaction_count(self.owner),
                "gas": gas,
                "gasPrice": gas_price,
                "chainId": self.chain_id,
            }
        )
        signed = self.account.sign_transaction(tx)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        return self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
