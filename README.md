# Pump.fun 6H Paper Sprint Bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Anggit98tkj/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Anggit98tkj/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

Deterministic paper trading bot for the agent-fun/replay/v2 protocol: 10 SOL paper capital on a 6 hour pump.fun bonding curve replay, ranked by net PnL.

## Strategy

Capital preservation first. Most of the stack stays in cash, positions are small (roughly 0.03 to 0.25 SOL, at most five open, total deployed capped near a quarter of capital), and every trade has mechanical exits.

Three entry tiers:

1. Accumulation: an established, liquid coin (real reserve 3 to 60 SOL) whose price is still roughly flat over the last couple of minutes while net buying in the last minute is large relative to its real reserve and sellers are a small share of flow. Position size grows with flow strength.
2. Breakout ticket: a deep reserve coin already rising hard on heavy net buying, taken small with an asymmetric exit.
3. Guardrail tier: a looser, much smaller tier that only unlocks if distinct round trips fall behind the pace needed for the 20 coin minimum bar.

Exits: fixed stop loss near minus 8 percent of estimated net exit value, a trailing stop once a trade is up double digits, a high take profit, a flow reversal exit when net selling turns heavy, a soft time exit when a trade is not working, a hard time exit, and a full flatten near the end of the window. Each coin is traded once until the distinct coin count is comfortably covered. Newest coins, illiquid curves, and vertical spikes are avoided in the main tier.

No network, no clock, no randomness: decisions are a pure function of the batches seen, so two executions produce identical orders. Malformed or unexpected batches return no orders instead of crashing.

## Run

The grader runs the bot directly:

```bash
PYTHONHASHSEED=0 python3 -P -s main.py
```

It reads hello, batch, and done messages as newline delimited JSON on stdin and writes one reply per batch on stdout, using the vendored protocol shim in `vendor/makefun_bot.py`. Standard library only.

Bounty page: https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a
