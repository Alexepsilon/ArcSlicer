# Liquidation bot

A flash-loan liquidation bot for lending protocols that are forks of Aave v3, plus a
paper-trading mode, a backtester and a web monitor. It lives in this repository only for
convenience; it has nothing to do with ArcSlicer.

**How it earns:** when a borrower's collateral falls below the required level, the protocol
lets anyone repay part of the debt and take the collateral at a discount (usually 5-10%).
The bot borrows the repayment with a flash loan, liquidates, sells the collateral and repays
the loan in a single transaction. Your own money only pays for gas. If the trade would not
be profitable the transaction reverts.

![monitor](docs/monitor.png)

## Status: read this first

- **Paused since 13 December 2026**, paper mode only. Where it stood and how to restart:
  [RESUME.md](RESUME.md).
- Everything is tested end to end against a **fake market on an in-memory chain** (49 tests),
  and the paper mode has run against **live Aave v3 on Arbitrum**. Live sending is tested on
  the fake chain only.
- The contract is unaudited. Keep no funds on it; the bot wallet should hold gas money only.
- Liquidations are rare and contested. Run paper mode for a few weeks before going live.

## Run it 24/7 on Arbitrum (paper mode, no money)

`config.arbitrum.toml` is ready: Aave v3 on Arbitrum, free public RPCs with failover, Uniswap
and PancakeSwap exits, the fast event-driven engine. Paper mode needs no wallet and no key.
The first start discovers every past borrower (about 15 minutes, resumable), then it reacts to
every block.

It has to run on a machine that stays on: a PC that never sleeps, a Raspberry Pi, or a ~5 EUR/month
VPS. (A Claude Code cloud session cannot: its container is shut down when idle.)

**Windows:** install Python 3.11+ from python.org, then double-click in `scripts\windows\`:
`setup.bat` once, then `install_autostart.bat` (starts at every login) or `run_bot.bat` +
`run_monitor.bat` now. Both restart themselves if anything crashes. Set Windows to never sleep.

**Linux / Raspberry Pi / VPS:** `scripts/linux/install.sh` installs them as systemd services that
start at boot and restart on failure. Logs: `journalctl --user -u liqbot -f`.

**Watch it from your phone:** run `tailscale serve --bg 8787` on that machine and open
`https://<machine>.<tailnet>.ts.net` from any device on your tailnet. Never use `tailscale funnel`.

**Get alerts:** install the free ntfy app, subscribe to a long random topic name (anyone who
guesses it can read it), and set `notify_url = "https://ntfy.sh/<that-topic>"` in the config.
You get a push when it starts, when it would liquidate (paper) or did (live), and if it stalls.

**Speed:** with free RPCs it reacts in roughly 1-2 s plus RPC latency. A free API key from a node
provider as `rpc_url` (and the public ones as `rpc_urls` fallbacks) makes it faster and steadier.
The Arbitrum test showed the wins went to whoever acted within ~6 s.

## Try it in two minutes (no RPC, no money)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                 # 36 tests
.venv/bin/python scripts/demo.py           # simulated price crash: paper trading + backtest
.venv/bin/python -m liqbot -c demo.toml monitor     # then open http://127.0.0.1:8787
```

## Pick a target

The edge is not the code, it is the choice of market. Look for an Aave v3 fork that is:

1. **Small and new**: roughly 1-50M USD deposited (DefiLlama lists forks), on a chain with
   cheap gas. Big bots ignore markets where a liquidation pays 20 USD.
2. **Slowly liquidated**: this is what the backtest measures. A long "head start" (positions
   sitting liquidatable for several blocks) and few distinct liquidators mean room for you.
3. **Swappable**: the collateral must be sellable for the debt asset on a DEX on that chain.

You need the protocol's `PoolAddressesProvider` address (in its docs), the chain's wrapped
native token, and a DEX router. Copy `config.example.toml` to `config.toml` and fill them in.

## Backtest with paper money

```bash
.venv/bin/python -m liqbot backtest --from-block 1234567
```

Replays every liquidation that really happened and simulates what this bot would have earned
one block before the real liquidator acted. Needs an **archive** RPC that supports `eth_call`
state overrides (most paid providers; many public endpoints do not keep history).

The result is an **upper bound**: it assumes you win every race you had time to win.
Liquidations done in the same block the price moved are listed as `same-block race` and
never counted, because winning those takes speed this bot does not have.

## Paper trading

```bash
.venv/bin/python -m liqbot run        # with mode = "paper" in config.toml
```

Watches the live chain and simulates each liquidation it would have sent, without sending
anything. No contract deployment, no private key, no funds. When a real liquidator later takes
the same position, the bot records how many blocks of head start you would have had: the
honest measure of whether you would have won.

## Monitor (over Tailscale)

```bash
.venv/bin/python -m liqbot monitor            # serves http://127.0.0.1:8787
tailscale serve --bg 8787                     # reachable at https://<machine>.<tailnet>.ts.net
```

The monitor is read-only and only reads the bot's database file. `tailscale serve` keeps it
inside your tailnet. Do **not** use `tailscale funnel`, which would make it public.

**Near-misses** lists every liquidation the bot prepared before a price unlock but could not book,
with the profit it expected and who took it. The list and its counters survive restarts. The log
keeps 20,000 trade, warning and error lines and 5,000 routine ones; the price notices that arrive
every few seconds (level `price`) are capped separately and not shown in the monitor.

## Compound v3 (second market)

`python -m liqbot -c config.arbitrum.toml compound` runs next to the Aave bot, in the same
database and monitor. It watches the 4 big Compound v3 markets on Arbitrum (USDC, USDT0, WETH,
bridged USDC). Compound pays liquidators differently: anyone can `absorb` an underwater account
(no reward), then the protocol sells the seized collateral at a 2-6% discount through
`buyCollateral` while its reserves are under target. The engine:

- absorbs underwater accounts and buys their collateral in the same transaction;
- buys collateral the protocol still holds (about 90k USD of the 200k USD/month discount on
  Arbitrum was taken this way, in pieces, often hundreds of blocks after the absorb), trying
  several sizes, because DEX slippage, not speed, decides the profit there;
- flash-borrows the base asset (Balancer at 0% when it holds enough, else Aave at 0.05%) and
  sells the collateral on Uniswap/PancakeSwap, all in one transaction that reverts if unprofitable;
- notes every purchase by someone else, so paper trades show whether you would have been first.

The same deployed contract does both Aave and Compound (`buyCollateral`). The Windows and Linux
24/7 scripts start it automatically. First start: about 10 minutes to find past borrowers.

## Going live

1. Create a **new wallet** used for nothing else and fund it with a little gas money.
2. `export LIQBOT_PRIVATE_KEY=0x...` (never put the key in a file in this repo).
3. `.venv/bin/python -m liqbot deploy`, then put the printed address in `config.toml` as
   `liquidator`, and set `mode = "live"`.
4. `.venv/bin/python -m liqbot run` (and `... compound` for Compound v3: same key, same contract)

## Risks and limits

- **Failed transactions cost gas.** If a rival lands first, yours reverts. The bot simulates
  first and the contract enforces a minimum profit, but races are lost on-chain.
- **Speed.** It polls every couple of seconds over public RPC. Good enough for sleepy markets,
  hopeless against professional bots on busy ones.
- **Rollup data fees** (the L1 part of gas on Optimism-style chains) are not in the gas
  estimate; `gas_safety` is the cushion.
- **Borrower discovery** comes from `Borrow` events since `start_block`. The fast engine keeps
  every borrower within `watch_hf` of liquidation in memory and recomputes their health on every
  price change; everyone else is re-checked on-chain every `full_rescan_seconds`.
- Profits are taxable income; keep the database as your record.

## Layout

| Path | What |
|---|---|
| `contracts/FlashLiquidator.sol` | the on-chain part: flash loan, liquidate, swap, profit check |
| `liqbot/engine.py`, `liqbot/fast.py` | the Aave loop: discover, watch health, evaluate, act |
| `liqbot/compound.py` | the Compound v3 engine (absorb + buy collateral) |
| `liqbot/arb.py` | the paper arbitrage scanner |
| `liqbot/planner.py` | pure logic choosing what to liquidate and how much |
| `liqbot/chain.py` | every RPC call |
| `liqbot/backtest.py`, `liqbot/monitor.py` | backtester and dashboard |
| `liqbot/sim.py`, `contracts/Mocks.sol` | the fake market used by tests and the demo |

After changing a contract: `npm install && npm run compile` (rewrites `liqbot/artifacts/`).
