# Polar Night Regime Rider — Cash in the Dark, Beta in the Light

[![make.fun bounty](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/renprayoga/u-gentle-badger-68-polar-night-sol-c2a96242/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/renprayoga/u-gentle-badger-68-polar-night-sol-c2a96242/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)

Entry for the make.fun bounty [Polar Night SOL Hourly Sprint](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242):
a long-only hourly trading bot for the 7-symbol Solana basket
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), ranked by paper
Net PnL on a final 3-day window that is recorded only after entries
close. Only bots that beat buy-and-hold qualify for the five paid
places; guardrails are at least 8 trades and at most 25% drawdown.

## Approach

The final window does not exist yet, so this bot contains **no fitted
schedule and no memorised dev prices** — it is purely causal and
deterministic (no clock, no randomness, no network), speaking
`agent-fun/bars-replay/v1` from a single standard-library `main.py`.

1. **Regime exposure.** An equal-weight basket index (12h/24h trend
   plus breadth, with a 6h snap-recovery/crash override) sets total
   exposure: near-full in an uptrend — the only way to beat
   buy-and-hold when the market rises — and mostly cash in a
   downtrend, which beats buy-and-hold by not bleeding.
2. **Slow rotation.** Targets recompute every 6 bars from a
   relative-strength score (12h/24h momentum, excess return vs the
   basket, volatility penalty, pool-depth liquidity tilt, incumbency
   bonus; a beta bonus replaces the liquidity tilt in strong
   regimes). At most four names, weights capped at 24% of equity.
   Round-trip cost is roughly 35–70 bps depending on pool depth, so
   hysteresis bands and the 6-bar epoch keep trades in the low
   dozens instead of flipping hourly. Because same-bar sell proceeds
   do not fund buys, epoch buys are topped up on the following bar.
3. **Washout rider.** A name down hard over 6h is bought off-epoch
   only after a strong green reclaim bar — never a falling knife —
   at partial size with a tight stop, take-profit and 6-bar time
   stop, at most two at once and only within the regime's exposure
   headroom.
4. **Risk exits every bar.** Per-position hard stop, trailing
   give-back exit, an off-epoch crash trim, and an equity drawdown
   guard that cuts exposure long before the 25% guardrail binds.

## Local validation

An approximate simulator (next-open fills, 10 bps fee, 5 bps
slippage, constant-product impact per pool hop, end flattening)
replayed the published dev window and synthetic 72-bar regimes.
Indicative results (USDC PnL on 10,000): dev window last 72 bars
with 64 warm-up bars −285 vs buy-and-hold −316 (33 trades, 2.9% max
drawdown); synthetic medians over 12 seeds each — downtrend −233 vs
buy-and-hold −1,461, chop −180 vs −427, crash-and-recover −22 vs
−32, strong uptrend +982 vs +1,195 (buy-and-hold's equal-weight
beta is hard to beat causally under a 25% weight cap; the bot stays
near-fully invested with a high-beta tilt to close the gap).
Two identical protocol runs produce byte-identical replies, and
empty-bar / zero-equity batches are answered with no orders.

## License

MIT — see `LICENSE`.
