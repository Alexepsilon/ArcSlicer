"""The fast engine on the fake market: detection by price, new borrowers, live sending,
local health accuracy, RPC failover and alerts."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from web3 import Web3

from liqbot.chain import FailoverProvider
from liqbot.fast import FastEngine, Notifier
from liqbot.planner import WAD

FAST = dict(poll_seconds=0, log_seconds=0, hot_check_seconds=0, full_rescan_seconds=3600, background=False,
            prearm=False)


def engine(market, mode="paper", **kw):
    cfg, chain, store = market.make(mode, **{**FAST, **kw})
    return FastEngine(cfg, chain, store), store


def test_local_health_matches_chain(market):
    eng, _ = engine(market)
    user = market.w3.eth.accounts[5]
    market.open_position(user, 1.15, 1500)  # health 1.23: watched
    eng.run_once()
    on_chain = eng.chain.health([user])[user][2] / WAD
    assert user in eng.book
    assert eng.local_hf(user) == pytest.approx(on_chain, rel=1e-6)


def test_price_drop_is_caught_on_the_next_tick(market):
    eng, store = engine(market)
    user = market.w3.eth.accounts[5]
    market.open_position(user)  # health 1.07: watched, not liquidatable
    eng.run_once()
    assert store.rows("SELECT * FROM trades") == [] and user in eng.book
    market.set_eth_price(1800)  # oracle moves, no pool event
    eng.run_once()
    trades = store.rows("SELECT * FROM trades")
    assert len(trades) == 1 and trades[0]["user"] == user
    assert trades[0]["profit_base"] == pytest.approx(37.125)
    assert trades[0]["note"].startswith("decided in")
    eng.run_once()
    assert len(store.rows("SELECT * FROM trades")) == 1  # booked once


def test_borrower_who_appears_after_start_is_tracked(market):
    eng, store = engine(market)
    eng.run_once()
    user = market.w3.eth.accounts[6]
    market.open_position(user)  # emits Borrow after the bot started
    eng.run_once()
    assert user in eng.book
    market.set_eth_price(1800)
    eng.run_once()
    assert [t["user"] for t in store.rows("SELECT user FROM trades")] == [user]


def test_healthy_borrowers_are_not_watched(market):
    eng, _ = engine(market)
    user = market.w3.eth.accounts[7]
    market.open_position(user, 2.0, 1000)  # health 3.2
    eng.run_once()
    assert user not in eng.book


def test_live_mode_sends_and_collects_receipt(market):
    eng, store = engine(market, "live")
    user = market.w3.eth.accounts[5]
    market.open_position(user)
    eng.run_once()
    market.set_eth_price(1800)
    eng.run_once()  # sends
    eng.run_once()  # collects the receipt
    t = store.rows("SELECT * FROM trades")[0]
    assert (t["mode"], t["status"]) == ("live", "success") and t["tx_hash"]
    assert market.usdc.functions.balanceOf(market.bot.address).call() == 37_125_000
    assert eng.pending == [] and eng.nonce == 2  # deployment used nonce 0


class _Handler(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).calls.append((self.path, self.headers.get("Title"), body))
        try:
            req = json.loads(body)
            reply = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": "0x2a"}).encode()
        except Exception:
            reply = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    _Handler.calls = []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_failover_skips_a_dead_endpoint(server):
    w3 = Web3(FailoverProvider(["http://127.0.0.1:9", server], timeout=2))
    assert w3.eth.chain_id == 42
    assert w3.provider.endpoint == server


def test_notifier(server):
    Notifier("").send("x", "y")  # no URL: nothing happens
    n = Notifier(server + "/topic")
    t = threading.Thread(target=n._post, args=("Paper liquidation", "net +5", "default"))
    t.start(); t.join()
    assert _Handler.calls == [("/topic", "Paper liquidation", b"net +5")]


def test_dust_positions_are_not_watched(market):
    eng, store = engine(market, min_profit=1000.0)  # every test position is now too small to pay
    user = market.w3.eth.accounts[5]
    market.open_position(user)
    eng.run_once()
    assert user not in eng.book
    market.set_eth_price(1800)
    eng.run_once()
    assert store.rows("SELECT * FROM trades") == []
    assert store.rows("SELECT hf FROM borrowers WHERE address = ?", (user,))  # still re-checked by rescans


def test_local_health_calibrates_to_rules_it_does_not_model(market):
    """E-mode and similar rules change the threshold on-chain; the local estimate must follow the chain."""
    eng, store = engine(market)
    user = market.w3.eth.accounts[5]
    market.open_position(user)  # health 1.07
    weth = market.weth.address
    r = eng.chain.reserves[weth]
    eng.chain.reserves[weth] = type(r)(**{**r.__dict__, "lt_bps": 9300})  # local formula now thinks 1.24
    eng.run_once()
    assert eng.local_hf(user) == pytest.approx(eng.chain.health([user])[user][2] / WAD, rel=1e-6)
    market.set_eth_price(1800)  # still caught on the next tick
    eng.run_once()
    assert [t["user"] for t in store.rows("SELECT user FROM trades")] == [user]


def _future(market, eng, usd):
    """Make the chain's 'future' (pending price unlocked) show ETH at `usd`, like a DualAggregator
    that has stored a new price which is not live yet."""
    tester = market.w3.provider.ethereum_tester
    chain = eng.chain

    lock = threading.Lock()  # the bot simulates routes in parallel; snapshots must not interleave

    def at_future(fn):
        def wrapped(*args):
            with lock:
                return run(fn, args)
        return wrapped

    def run(fn, args):
        snap = tester.take_snapshot()
        market.set_eth_price(usd)
        try:
            return fn(*args)
        finally:
            tester.revert_to_snapshot(snap)

    chain.prices_at = at_future(lambda t: chain.prices())
    chain.health_at = at_future(lambda users, t: chain.health(users))
    chain.simulate_at = at_future(lambda params, t: chain.simulate(params))


def test_liquidation_is_armed_before_the_price_unlocks(market):
    eng, store = engine(market, prearm=True, fire_delay=3600)
    user = market.w3.eth.accounts[5]
    market.open_position(user)  # health 1.07 now
    eng.run_once()
    _future(market, eng, 1800)  # a 10% drop is stored on-chain, not live yet
    eng.last_future = 0
    eng.run_once()
    assert user in eng.armed and store.rows("SELECT * FROM trades") == []
    eng.armed[user]["fire_at"] = 0  # the unlock second arrives
    eng.run_once()
    trades = store.rows("SELECT * FROM trades")
    assert [t["user"] for t in trades] == [user] and trades[0]["note"].startswith("pre-armed")
    assert eng.armed_stats["fired"] == 1


def test_armed_position_taken_first_is_not_booked(market):
    eng, store = engine(market, prearm=True, fire_delay=3600)
    user = market.w3.eth.accounts[5]
    market.open_position(user)
    eng.run_once()
    _future(market, eng, 1800)
    eng.last_future = 0
    eng.run_once()
    assert user in eng.armed
    eng.chain.health_at = lambda users, t: {}  # someone else liquidated it before the unlock
    eng.armed[user]["fire_at"] = 0
    eng.run_once()
    assert store.rows("SELECT * FROM trades") == [] and eng.armed_stats["taken_first"] == 1


def test_zero_fee_balancer_flash_loan_is_used_when_the_vault_has_liquidity(market):
    results = {}
    for name, vault in (("aave", ""), ("balancer", market.vault.address)):
        snap = market.w3.provider.ethereum_tester.take_snapshot()
        eng, store = engine(market, balancer_vault=vault)
        store.db.execute("DELETE FROM trades")  # both runs share the test database
        eng.paper_done = set()
        user = market.w3.eth.accounts[5]
        market.open_position(user)
        eng.run_once()
        market.set_eth_price(1800)
        eng.run_once()
        results[name] = store.rows("SELECT profit_base FROM trades")[0]["profit_base"]
        market.w3.provider.ethereum_tester.revert_to_snapshot(snap)
    # Aave charges 0.05% on the 750 USDC borrowed: 0.375 USDC more profit without it
    assert results["balancer"] - results["aave"] == pytest.approx(0.375, abs=1e-6)


def test_aave_is_used_when_the_vault_is_short(market):
    eng, _ = engine(market, balancer_vault=market.vault.address)
    assert eng.flash_lender(market.usdc.address, 10**30) == eng.chain.pool.address
    assert eng.flash_lender(market.usdc.address, 10**6) == market.vault.address
