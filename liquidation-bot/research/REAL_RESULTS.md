# Real chain data: would the bot have made money?

Tested December 2026 on five Aave v3 markets, using every real liquidation in the window
(Base: a random sample of 600 of 4,400). Raw data in `real/`, full tables in
[REAL_RESULTS_TABLES.md](REAL_RESULTS_TABLES.md). Reproduce with `real_chain.py`,
`real_report.py`, `execute_real.py` and `python -m liqbot -c research/configs/<market>.toml backtest`.

## Update: with the fast engine (about 1 s reaction)

The first answer below was measured for a bot reacting in 6-10 s. The fast engine reacts in
about 1 s, so the same honest execution test was re-run on Arbitrum at 1 s and 2 s (random
sample of 400 of the liquidations still open after that time; scaled to the month):

| Reaction | Still open after it | Profitable for our bot (sample) | Estimated net in the 30 days |
|---|---:|---:|---:|
| 1 s | 2,754 | 142 of 400 | about **98,500 USD** |
| 2 s | 2,214 | 105 of 400 | about **44,100 USD** |
| 6 s | 1,417 | 11 of 150 | about 2,600 USD |

Read with care:
* **Almost all of it is from the crash at the end of the window** (December 4-5). On normal
  days there was very little. The bot earns on sharp moves and sits idle otherwise.
* **It is a sample estimate**: the three biggest trades are about a third of it.
* It assumes we win every race we were early for, and that our reaction holds during the crash,
  when RPCs are slowest.
* The top liquidator's 67% share is out of reach either way (see [WINNERS.md](WINNERS.md)).

## Answer (6-10 s reaction)

**No market gave a reliable income to a bot like this one.** The only money it could have made
came from the crash in the last three days of the window, on Arbitrum, and only if the bot reacts
within about 6 seconds, faster than a competitor that consistently takes these liquidations
after about 7 seconds.

| Market | Window | Liquidations | Paid to all liquidators | Distinct liquidators | Our bot, tested with real DEX pools |
|---|---:|---:|---:|---:|---|
| Arbitrum | 30 d | 5,909 | 1,362,555 | 388 | about **2,600** in the month at 6 s reaction; 228 at 8 s; 111 at 10 s. All of it in the 3-day crash. |
| Base | 30 d | 4,400 | 1,371,249 | 121 | about **240** in the month |
| Linea | 180 d | 249 | 9,558 | 87 | **63** in 6 months (upper bound) |
| Mantle | 180 d | 146 | 626 | 34 | **28** in 6 months (upper bound) |
| Gnosis | 180 d | 105 | 16,533 | 37 | at most about 170 even before execution tests; not tested further |

USD. "Our bot" = liquidations still profitable, through the bot's own contract and real
Uniswap-style pools, at the moment our transaction would have had to be sent to land before the
real winner. It still assumes we win every race we were early for.

## What the data shows

1. **Positions that sit open are open for a reason.** On the small chains (Linea, Mantle) the
   collateral cannot be sold: at the worst moment, selling 2.4 ETH on Linea's Uniswap and
   PancakeSwap pools lost 40-99%. 117 of 241 Linea and 136 of 146 Mantle liquidations had no
   profitable swap route at all.
2. **On the big chains the open ones are mostly dust or race-finished.** On Base, the large
   liquidations that seemed to sit open for a minute or more were profitable only in the last
   block before someone took them (the price moved against the oracle until then). Checked 6
   seconds earlier, the sampled profit fell from 821 to 33.
3. **Competition is real and fast.** A third to half of liquidations happen in the same block as
   the price update. On Arbitrum, the profitable leftovers were all taken 6.5-12 seconds after
   they appeared, which is exactly the gap a 6-second bot would need to beat.
4. **Income is lumpy.** About 75% of all Base and Arbitrum liquidations in the 30 days happened
   in the last 3 days. Quiet months pay close to nothing.

## Compared with the model

The parameter sweep (RESULTS.md) found the strategy works only when professionals ignore small
liquidations and rivals are slow. Real data puts every market tested in the "professional"
corner of that sweep: same-block takers present everywhere, and the slow leftovers mostly
unprofitable once real swap prices are used.

## If you still want to pursue it

The only lead is a fast bot on Arbitrum (or a similar deep chain) during crashes:
- Reaction time must be well under 6 seconds: a websocket feed of new blocks instead of polling,
  a local mirror of borrower health instead of RPC calls each tick, and pre-computed routes.
- A paid RPC is needed (the public ones rate-limit heavily).
- Expect long quiet stretches and a few hundred to a few thousand USD in a crash, against a
  competitor who may simply get faster.

## Limits of this test

- Small samples on Base and Arbitrum (150 open liquidations tested each); totals are scaled up.
- Swaps only through Uniswap/PancakeSwap/Agni v3-style routers. Aerodrome on Base, Curve and
  Balancer are not supported, which hurts Base and Gnosis most.
- The "6 seconds before" check uses one moment; a bot sending a bit earlier or later could see
  different prices.
