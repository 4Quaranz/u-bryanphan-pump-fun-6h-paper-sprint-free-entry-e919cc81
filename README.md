# Pump.fun 6h Paper Sprint — Burst-Rider Bot

![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/4Quaranz/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/4Quaranz/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/reward.svg)

A deterministic paper-trading bot for the [Pump.fun 6h Paper Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) on make.fun. Paper money only — no real funds are traded.

## Strategy

**Burst-rider:** watch every bonding curve's recent tape and buy only when a
burst of real buying is already under way — several distinct buyers, net SOL
flowing in, price climbing but not yet vertical, price sitting near its recent
high, and the newer half of the tape pulling in more SOL than the older half.

- First buy is small (0.05 SOL). The bot pyramids into strength only: it
  adds while the price keeps rising above the last buy and inflow stays
  strong, up to 3 buys per coin.
- Every position leaves on the first of a stop loss (-25% vs cost), a
  trailing stop (-25% from peak value, armed after +10%), or a maximum hold
  of 4,000 slots.
- A probe mechanism keeps the run above the guardrail of 20 distinct coins:
  when too few coins have been traded and enough curves have been seen, it
  buys a small probe (0.02 SOL) of the most liquid curve and sells it on the
  next batch.

Deterministic by construction: no clock, no environment reads, no unseeded
random; iteration is over insertion-ordered dicts only, so two executions
produce identical action logs.

## Files

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bot.py` — the kit's replay-protocol shim, vendored byte for byte
- `.makefun/owner.json` — claim file naming the payout wallet

## Run locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
