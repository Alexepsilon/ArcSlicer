# Picking this project up again

**Paused on 13 December 2026.** Paper mode only, never live: no wallet, no private key, no
contract deployed, no money spent or earned. Nothing starts by itself any more (the Windows
autostart entry was removed).

How the bot works is in [README.md](README.md). This page is where things stood and how to restart.

The code is on the branch `claude/crypto-earnings-gas-fees-xwpb60`, not on `main`.

## What was running

| Part | Command | What it does |
|---|---|---|
| Aave bot | `run_bot.bat` | watches Aave v3 on Arbitrum, about 70,000 borrowers |
| Compound engine | `run_bot.bat compound` | watches 4 Compound v3 markets, about 4,300 borrowers |
| Monitor | `run_monitor.bat` | read-only page on http://127.0.0.1:8787 |
| Arbitrage scanner | `python -m liqbot -c config.arbitrum.toml arb` | paper only, never in autostart |

## What came out of it

**7-13 December, paper mode: 0 trades, balance still 550.00.** The bot worked; there was nothing
it could win.

- Only five Aave liquidations with more than 5 USD of debt happened while it was on (the largest
  1,381, 516 and 448 USD). All five were won inside Chainlink's price auction: the winner gets the
  new price and liquidates in the same transaction. One block earlier each account was still
  healthy, so a bot outside the auction cannot see them in time.
- Compound had nothing to liquidate.
- The arbitrage scanner ran for 35 hours (68,392 scans) and saw 7 gaps, the best worth 3.69 USD.
  None lasted into a second scan.

**Crash days are the whole business.** Aave liquidations with at least 50 USD of debt,
9 November to 13 December, by debt repaid:

| Period | Won through the auction | Open to other bots |
|---|---:|---:|
| 3-5 December (crash) | 10.5M USD | 9.8M USD |
| All other days | 2.4M USD | 0.18M USD |

The bot was started on 6 December, just after that crash, so **it has never been tested in the
conditions it is built for**. A quiet week proves nothing either way.

Earlier research, worth reading before deciding anything:
- [research/REAL_RESULTS.md](research/REAL_RESULTS.md): estimated profit by reaction time
  (about 98,500 USD in a month at 1 s, 2,600 USD at 6 s; nearly all from the crash, and assuming
  every race is won).
- [research/WINNERS.md](research/WINNERS.md): who wins and how, including the 31-second early view
  of public prices that the bot uses.
- [research/OTHER_MARKETS.md](research/OTHER_MARKETS.md): Compound, Morpho and Fluid compared.

## Start it again (Windows)

1. Install Python 3.13 from python.org (3.11 and 3.12 also work; 3.14 gave trouble).
2. In `scripts\windows\`, run `setup.bat` once.
3. Start `run_bot.bat`, `run_bot.bat compound` and `run_monitor.bat`, each in its own window.
4. Open http://127.0.0.1:8787. Within a few minutes both engines should say they are running.
5. To start them at every login: `install_autostart.bat`. To undo that, delete `liqbot.bat` from
   the Startup folder (Win+R, `shell:startup`).

To stop: close the three windows. Ending only `python.exe` is not enough, because the window
restarts it after 10 seconds.

Linux, Raspberry Pi or VPS: see the README.

**The database is not in git.** `arbitrum.db` (about 50 MB, plus its `-wal` and `-shm` files) holds
the borrower list, log and paper trades. Keep the three files together in this folder and a restart
only catches up on the missed blocks. Without them the first start searches the chain again, about
15 minutes for Aave and 10 for Compound.

## Before trusting a result

- **Let it live through a crash.** The PC must stay on: it was off for 17 hours in the last two days
  of this run.
- **Read the near-misses.** The monitor lists every liquidation the bot had ready but could not
  book, with the expected profit and who took it. This was added on the last day, so it has no real
  data yet. Many near-misses in a crash means the idea works but the bot is too slow; none means it
  never got close.
- **Expect one permanent "liquidatable" account.** It owes about 990 USD in EURS, which has no
  swap route on the exchanges the bot uses, so it is skipped on purpose.

## If it looks promising

1. Use a paid or free-key RPC as `rpc_url` in the config. The loop normally takes 0.5-0.8 s on the
   public ones, with spikes of 4-6 s, and crashes are when they are slowest.
2. Set `notify_url` (ntfy) to get a phone alert for every paper trade.
3. Look into joining the price auction (Chainlink SVR). That is where most of the profit goes.
4. Only then follow "Going live" in the README. The contract is unaudited.
