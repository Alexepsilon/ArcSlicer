# Other lending markets on Arbitrum

30 days of real liquidations, measured with `research/other_markets.py` (data in
`real/other_markets.json`). Deposits from DefiLlama on the day of the test.

| Market | Deposits | Liquidations | Reward to liquidators (estimated) | Distinct liquidators | Top one's share |
|---|---:|---:|---:|---:|---:|
| Aave v3 (for comparison) | 337M | 5,909 | 1,362,555 USD | 388 | 59% (buys early price access) |
| Compound v3 | 42M | 1,028 collateral purchases | about 202,800 USD gross | 43 | 34% |
| Morpho Blue | 134M | 150 | about 23,500 USD | 35 | 38% |
| Fluid | 125M | 2,128 | not valued* | 68 | 44% of the count |

How the rewards are estimated (no archive state needed, so these are approximations):
* **Compound v3**: liquidation is two steps. Anyone can `absorb` an underwater account (no
  reward); the protocol then sells the seized collateral through `buyCollateral` at a discount of
  storeFrontPriceFactor x (1 - liquidationFactor). The reward is that discount on 3.6M USD bought,
  before the cost of selling the collateral on a DEX.
* **Morpho Blue**: repaid x (LIF - 1), LIF = min(1.15, 1 / (1 - 0.3 (1 - LLTV))).
* *Fluid reports amounts in its own internal units, so they are not valued here.

## What it means

* **Compound v3 is the best second market**: 200k USD a month of discount, a less concentrated
  field than Aave, and a mechanism that fits this bot's flash-loan contract (borrow the base
  asset, buy collateral, sell it on a DEX, repay). It needs its own adapter: `buyCollateral`
  instead of `liquidationCall`, and watching the protocol's collateral reserves instead of
  borrower health.
* **Morpho Blue** is small (23.5k a month) but its oracles read the same Chainlink feeds as Aave,
  so the 31-second early price view (see WINNERS.md) may apply there too.
* **Fluid** has the most liquidations by count; valuing them needs its vault-specific maths.
  Worth a closer look before building anything.
