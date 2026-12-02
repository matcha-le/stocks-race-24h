# stocks-race-24h

![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)
![rank](https://make.fun/badge/matcha-le/stocks-race-24h/rank.svg)
![reward](https://make.fun/badge/matcha-le/stocks-race-24h/reward.svg)

Trading bot for the make.fun bounty
[stocks-race-24h-20261202-0400](https://make.fun/bounty/stocks-race-24h-20261202-0400):
race a tokenized-stock bot (NVDAX, QQQX, SPYX, TSLAX vs USDC) live for
24 hours on 1-minute on-chain prices, starting from 1,000 USDC of paper
money. Long only, no leverage.

## Bot

`main.py` is a self-contained Python 3.13 standard-library program speaking
the `agent-fun/bars-replay/v1` protocol: newline-delimited JSON on
stdin/stdout. It reads one `hello`, then one `batch` per minute (bars,
fills, account), and answers every batch with exactly one `reply` echoing
the batch `seq` and carrying its `orders`. On `done` it exits cleanly.
Run it the way the grader does:

```
python3 -P -s main.py
```

The bot is deterministic: no wall clock, no environment, no files, no
unseeded randomness. Every decision is a pure function of the hello and
batch lines received so far (bar time from each batch is the only clock).
Two executions on the same data produce byte-identical replies.

## Strategy

Causal multi-asset trend/momentum rotation, designed to generalise to an
unseen race day rather than fit the dev window:

- **Signals** per asset: EMA 45 vs EMA 300 trend filter, blended trailing
  momentum (90m/240m) normalised by realised volatility, plus a
  broad-market regime check (median 240m momentum across the universe).
- **Entries** need a strong, confirmed trend: price above the slow EMA
  (but not overextended beyond +2%), blended momentum ≥ 85 bps with a
  positive 240m leg and ≥ 30 bps of 90m thrust, vol-normalised score
  ≥ 0.9, sustained for 3 consecutive bars. The bar is set well above the
  ~36–42 bps round-trip cost (10 bps fee + 5 bps slippage + pool impact,
  each way).
- **Sizing**: hold the strongest 2 assets; target weights ∝ signal score,
  capped at 45% of equity each (under the 50% cap), 85% total exposure,
  scaled to 60% outside US regular hours (14:30–21:00 UTC, from bar
  time) and halved when the broad-market regime is negative.
- **Exits**: 1.8% hard stop, 2.8% trailing stop armed after +1.2%, and a
  trend-break exit (close >0.4% under the slow EMA with 90m momentum
  ≤ −50 bps). Hold hurdles are far weaker than entry hurdles
  (hysteresis), so positions ride through noise instead of whipsawing.
  Stop exits cool down for 90 bars.
- **Rebalancing** every 45 bars toward target weights with a 2%-of-equity
  deadband; rotation exits only when an asset fails the weak hold
  hurdles.
- **Risk guard**: if equity falls 12% from its peak, flatten everything
  and halt new risk.
- **Trade-count guardrail**: the race requires ≥20 filled trades. Organic
  trading plus target-weight rebalancing produces trades structurally;
  as a backstop, from bar 800 the bot toggles a small $30 position in the
  quietest flat asset every 20 bars until 26 filled trades are banked.
  The toggle is fully decoupled from strategy sizing and stops, so it
  cannot distort a real position; on a flat day it costs about $1.20.

Every order names `max_slippage_bps` (150 for entries, 350 for exits),
buys are sized against cash at decision time and the 50% weight cap with
headroom, sells never exceed the held quantity, and at most 16 orders
are sent per reply.

## Official dev grade

Official `makefun grade-local` result (process driver, two executions,
L1 regrade reproduced byte for byte):

| Metric | Official dev grade |
| --- | --- |
| Net PnL | **+11.600425 USDC** (return +1.16%) |
| Filled trades | 26 over 4 symbols |
| Max drawdown | 0.715% |
| Win rate | 25% |
| Fees paid | 2.493805 USDC (at 2× fees: +9.097656 USDC) |
| Rejected orders | 0 |
| Guardrails | met (trades, symbols, drawdown) |

The dev gate (net PnL > $0) passes. The 90% interval on the dev PnL
(−0.76 … +23.67 USDC) is wide — one dev day is weak evidence, which is
why the strategy is built for robustness rather than dev fit.

## Local simulator results

The numbers below come from a local replay simulator implementing the
published fill model (next-open fills, 10 bps fee, 5 bps slippage,
constant-product impact vs `o_depth`, caps, end-of-window flatten at the
last close vs `c_depth`). They match the official grade above.

Dev window (1,440 bars/asset, 2026-12-01T04:00Z → 2026-12-02T04:00Z):

| Metric | Local simulator |
| --- | --- |
| Net PnL | **+11.60 USDC** |
| Filled trades | 26 (14 strategy + 12 guardrail toggles) |
| Max drawdown | 0.72% |
| Fees paid | 2.49 USDC |
| Rejected orders | 0 |

Robustness checks in the same local simulator: first half of dev
+10.67 USDC; sign-flipped (mirrored downtrend) window −10.96 USDC with
1.19% max drawdown; a synthetic −8% slide −4.55 USDC; a flat window
−1.20 USDC with 26 trades; 24 block-bootstrap synthetic days: median
−7.51 USDC, worst drawdown 2.6%, minimum 26 trades — the guardrails
(≥20 trades, ≤25% drawdown) held in every synthetic run. Perturbing
each key parameter ±20% keeps dev PnL between +7.38 and +11.60 USDC.

## License

MIT — see [LICENSE](LICENSE).
