# Who wins liquidations on Aave v3 Arbitrum, and how

Data: every liquidation on Aave v3 Arbitrum over 30 days (5,909 liquidations, 1.36M USD gross
reward to liquidators), from `research/real/arbitrum.json`, plus direct checks on the chain.

## The top bot buys early access to prices

| Liquidator contract | Wins | Gross USD | Share | Won in the same block the position became liquidatable |
|---|---:|---:|---:|---:|
| 0x8ad1aE9D… | 1,628 | 805,096 | 59% | 97% |
| 0xF000042D… | 682 | 168,580 | 12% | 0% (median 12 blocks = 3 s later) |
| 0x4210356c… | 304 | 74,673 | 5% | 48% |
| 0xa8FCeF0F… | 775 | 58,434 | 4% | 6% |
| 88 others | 2,520 | 255,772 | 19% | |

How 0x8ad1 wins, checked on the chain:

1. Aave on Arbitrum reads prices from Chainlink **DualAggregator** feeds (`typeAndVersion()`
   returns `DualAggregator 1.0.0`). This is Chainlink SVR: the right to act first on each new
   price is auctioned.
2. When a new price is transmitted it is written on-chain, but the public price path keeps
   returning the old price for **31 more seconds** (measured by simulating the oracle at later
   timestamps: the price flips exactly at +31 s, every time).
3. 0x8ad1 liquidates in the **same second** the price is transmitted, before anyone else can see
   the new price take effect. In the block before, the victims' health was still 1.0002-1.009.

67% of all liquidation profit (907k of 1.36M USD a month) goes this way. It cannot be raced from
outside the auction.

## What is left for everyone else

The other 455k USD a month (3,996 liquidations) became liquidatable after the public unlock or
by other means. How long they stayed open:

| Open at least | Liquidations | Gross USD / month |
|---|---:|---:|
| 1 block (0.25 s) | 3,996 | 455,133 |
| 4 blocks (1 s) | 2,981 | 278,895 |
| 8 blocks (2 s) | 2,297 | 155,931 |
| 24 blocks (6 s) | 1,441 | 30,981 |

## What this means for the bot

* **Every public price change is known 31 s in advance.** The bot can read the pending price
  (simulate the oracle at a later timestamp), know which positions will become liquidatable,
  prepare and verify the liquidation, and send it the moment the price unlocks. That removes
  reaction time entirely for the public part of the market.
* The remaining race at the unlock second is against bots doing the same; latency to the
  sequencer decides it.
* Joining the SVR auction itself is the way to the 67%; worth researching separately.

Gross reward is before swap costs, flash-loan fees and gas; the execution tests in
`REAL_RESULTS.md` turn these into what this bot could really have earned.
