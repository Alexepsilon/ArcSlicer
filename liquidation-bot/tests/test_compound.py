"""Compound v3 engine on a fake Comet market: absorb + buy, buying leftover collateral,
the protocol's 'not for sale' rule, live sending, flash-loan choice and rival tracking."""
import pytest

from liqbot.compound import CompoundEngine
from liqbot.sim import deploy

USDC = 10**6
ETH = 10**18
FAST = dict(poll_seconds=0, log_seconds=0, hot_check_seconds=0, full_rescan_seconds=3600, background=False,
            prearm=False, comp_min_profit=1.0)


@pytest.fixture
def comet(market):
    c = deploy(market.w3, "MockComet", market.protocol.address, market.usdc.address, 5_000_000 * USDC)
    c.functions.addAsset(market.weth.address, int(0.85e18), int(0.93e18)).transact({"from": market.admin})
    c.functions.setReserves(1_000_000 * USDC).transact({"from": market.admin})
    return c


def engine(market, comet, mode="paper", **kw):
    cfg, chain, store = market.make(mode, comp_comets=[comet.address], **{**FAST, **kw})
    return CompoundEngine(cfg, chain, store), store


def open_position(market, comet, user, weth=1.0, debt=1600):
    comet.functions.setPosition(user, market.weth.address, int(weth * ETH), debt * USDC).transact({"from": market.admin})


def test_reads_market(market, comet):
    eng, _ = engine(market, comet)
    m = eng.markets[0]
    assert m.base == market.usdc.address and m.base_symbol == "USDC"
    a = m.assets[market.weth.address]
    assert a.symbol == "WETH" and m.discount(a) == pytest.approx(0.042e18)


def test_absorb_and_buy_when_price_drops(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)  # 1 WETH at 2000, 1600 USDC debt: room 1700, safe
    eng, store = engine(market, comet, balancer_vault=market.vault.address)
    eng.run_once()
    assert (comet.address, user) in eng.pos and store.rows("SELECT * FROM trades") == []
    market.set_eth_price(1850)  # room 1572.5 < 1600: can be absorbed
    eng.run_once()
    trades = store.rows("SELECT * FROM trades")
    assert len(trades) == 1
    t = trades[0]
    assert t["user"] == user and t["note"] == f"Compound v3 {eng.markets[0].name}: absorb 1 + buy WETH"
    # bought 0.998 WETH at a 4.2% discount, sold at the oracle price, Balancer loan is free
    assert t["profit_base"] == pytest.approx(0.998 * 1850 * 0.042, rel=1e-3)
    eng.run_once()
    assert len(store.rows("SELECT * FROM trades")) == 1  # booked once


def test_buys_collateral_left_with_the_protocol(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user, 2.0, 3200)
    market.set_eth_price(1850)
    comet.functions.absorb(market.admin, [user]).transact({"from": market.admin})  # someone absorbed, nobody bought
    eng, store = engine(market, comet)
    eng.run_once()
    t = store.rows("SELECT * FROM trades")[0]
    assert t["user"] == "protocol reserves" and t["note"].endswith(": buy WETH")
    # Aave flash loan (no vault configured): 0.05% of the loan comes off the profit
    paid = 1.996 * 1850 * (1 - 0.042)
    assert t["profit_base"] == pytest.approx(1.996 * 1850 - paid - paid * 0.0005, rel=1e-3)


def test_nothing_for_sale_when_reserves_are_at_target(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user, 2.0, 3200)
    market.set_eth_price(1850)
    comet.functions.absorb(market.admin, [user]).transact({"from": market.admin})
    comet.functions.setReserves(6_000_000 * USDC).transact({"from": market.admin})
    eng, store = engine(market, comet)
    eng.run_once()
    assert store.rows("SELECT * FROM trades") == []


def test_live_purchase_pays_the_owner(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)
    eng, store = engine(market, comet, mode="live", balancer_vault=market.vault.address)
    eng.run_once()
    market.set_eth_price(1850)
    before = market.usdc.functions.balanceOf(market.bot.address).call()
    eng.run_once()
    eng.process_receipts()
    t = store.rows("SELECT * FROM trades")[0]
    assert t["mode"] == "live" and t["status"] == "success"
    gained = (market.usdc.functions.balanceOf(market.bot.address).call() - before) / USDC
    assert gained == pytest.approx(0.998 * 1850 * 0.042, rel=1e-3)
    assert comet.functions.borrowBalanceOf(user).call() == 0  # absorbed for real


def test_rival_purchase_is_recorded_on_the_paper_trade(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)
    eng, store = engine(market, comet)
    eng.run_once()
    market.set_eth_price(1850)
    eng.run_once()
    assert store.rows("SELECT rival_block FROM trades")[0]["rival_block"] is None
    # a rival absorbs and buys 0.5 WETH, two blocks later
    market.mine(2)
    comet.functions.absorb(market.admin, [user]).transact({"from": market.admin})
    market.usdc.functions.approve(comet.address, 2**255).transact({"from": market.admin})
    comet.functions.buyCollateral(market.weth.address, 0, 800 * USDC, market.admin).transact({"from": market.admin})
    eng.run_once()
    t = store.rows("SELECT * FROM trades")[0]
    assert t["rival_block"] is not None and t["lead_blocks"] >= 2
    assert eng.stats["rival_buys"] == 1 and eng.stats["rivals_after_us"] == 1


def test_status_for_the_monitor(market, comet):
    open_position(market, comet, market.w3.eth.accounts[5])
    eng, store = engine(market, comet)
    eng.run_once()
    s = store.get("comp_status")
    assert s["accounts"] == 1 and s["markets"][0]["borrowers"] == 1
    assert s["markets"][0]["lowest"] == pytest.approx(1700 / 1600)
    assert s["markets"][0]["selling"] is True


def _future(market, eng, usd):
    """Make the chain's 'future' (a stored, not yet live price) show ETH at `usd`."""
    import threading

    tester, lock = market.w3.provider.ethereum_tester, threading.Lock()

    def call_at(to, data, at_time, state=None, sender=None):
        with lock:
            snap = tester.take_snapshot()
            market.set_eth_price(usd)
            try:
                tx = {"to": to, "data": "0x" + data.hex(), **({"from": sender} if sender else {})}
                return bytes(market.w3.eth.call(tx, "latest", state or None))
            finally:
                tester.revert_to_snapshot(snap)

    eng.chain.call_at = call_at


def test_purchase_is_armed_before_the_price_unlocks(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)
    eng, store = engine(market, comet, prearm=True, fire_delay=3600)
    eng.run_once()
    _future(market, eng, 1850)  # a drop that is stored on-chain but not live yet
    eng.last_future = 0
    eng.run_once()
    assert len(eng.armed) == 1 and store.rows("SELECT * FROM trades") == []
    assert eng.stats["pending_prices"] == 1
    next(iter(eng.armed.values()))["fire_at"] = 0  # the unlock second arrives
    eng.run_once()
    t = store.rows("SELECT * FROM trades")
    assert len(t) == 1 and "pre-armed" in t[0]["note"] and t[0]["user"] == user
    assert t[0]["profit_base"] == pytest.approx(0.998 * 1850 * 0.042 - 0.998 * 1850 * 0.958 * 0.0005, rel=1e-3)


def test_armed_purchase_taken_first_is_not_booked(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)
    eng, store = engine(market, comet, prearm=True, fire_delay=3600)
    eng.run_once()
    _future(market, eng, 1850)
    eng.last_future = 0
    eng.run_once()
    assert len(eng.armed) == 1
    eng.still_underwater = lambda *a: False  # a rival absorbed it first
    next(iter(eng.armed.values()))["fire_at"] = 0
    eng.run_once()
    assert store.rows("SELECT * FROM trades") == [] and eng.stats["taken_first"] == 1
    miss = store.near_misses("paper")[0]
    assert (miss["engine"], miss["user"], miss["reason"]) == ("compound", user, "taken_first")
    assert (miss["collateral"], miss["debt"]) == ("WETH", "USDC") and miss["net_usd"] > 0

    again = CompoundEngine(eng.cfg, eng.chain, store)  # a restart keeps the counters
    assert again.stats == eng.stats and again.stats["armed"] == 1


def test_failed_check_at_the_unlock_is_not_called_a_loss_to_a_rival(market, comet):
    user = market.w3.eth.accounts[5]
    open_position(market, comet, user)
    eng, store = engine(market, comet, prearm=True, fire_delay=3600)
    eng.run_once()
    _future(market, eng, 1850)
    eng.last_future = 0
    eng.run_once()
    eng.cfg.prearm = False  # only the armed purchase is handled in this tick

    def down(*a, **k):
        raise ConnectionError("rpc down")
    eng.chain.call_at = down
    next(iter(eng.armed.values()))["fire_at"] = 0
    eng.run_once()
    assert eng.stats["unchecked"] == 1 and eng.stats["taken_first"] == 0
    assert [m["reason"] for m in store.near_misses("paper")] == ["unchecked"]
