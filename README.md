# stocks-race-24h-20261202-0400

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/Spride521/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/Spride521/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

Build a bot that trades four tokenized US stocks and ETFs on Solana (NVDAx, QQQx, SPYx and TSLAx) on 1-minute on-chain prices with $1,000 of paper money, so nothing is traded for real, for the highest net PnL on the 24 hours that start 15 minutes after the deadline: entries close 24 hours after the opening, the bots that made money on the dev window race live over those 24 hours, and $100 goes to the 50 highest net PnLs, 1st place to the highest, $20 for 1st.

Selective trend rider (`main.py`, Python 3.13, standard library only): one
independent trend state machine per symbol. It enters only when the fast
EMA is above a rising slow EMA, 1-minute volatility clears a low floor,
and the price turns back up off the fast EMA after a pullback within the
last 10 bars. Each entry scales in with up to three tranches of about
13% of equity (first on the pullback signal, more on a fresh pullback or
a new high). Exits are a hard stop, a trailing exit armed after +1.5%,
and a 180-bar staleness exit, with a 60-bar cooldown before the symbol
may re-enter; a 10% equity drawdown from the running peak flattens
everything and halts trading. If nothing has ever filled by late in the
window, one small 25%-of-equity trend entry fires as a guardrail
backstop (live uptrend only, at most once). Deterministic: decisions depend only on the
bars, the account, and the batch sequence number.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks agent-fun/bars-replay/v1: newline-delimited JSON on stdin
(hello, one batch per minute, done) and one reply per batch on stdout.

---

<sub>Entered on [make.fun](https://make.fun/?ref=0k11x8a9&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
