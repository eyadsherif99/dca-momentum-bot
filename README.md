# DCA Momentum Bot

A command-line tool for momentum-based portfolio rebalancing on Binance Spot. No auto-trading -- you decide when to rebalance.

## Strategy

Ranks the top 50 crypto coins by a **risk-adjusted momentum score** and maintains an equal-weight portfolio of the top 5.

### How Momentum is Scored

The scoring combines 4 techniques from quantitative finance:

1. **Skip recent 7 days** -- The most recent week tends to mean-revert. Returns are measured from 7 days ago to avoid buying short-term tops.

2. **Weighted lookback periods** -- Recent trends matter more:
   - 14-day return: 4x weight
   - 30-day return: 3x weight
   - 60-day return: 2x weight
   - 90-day return: 1x weight

3. **Risk-adjusted (Sharpe-like)** -- Raw momentum is divided by volatility (std dev of daily returns). This favors steady climbers over volatile pumps.

4. **Acceleration** -- Linear regression slope of weekly returns. Coins with accelerating momentum get a bonus; decelerating ones get penalized.

### Cash Filter

If a coin's momentum score is negative, that slot stays in USDT instead. In bear markets, this can move the entire portfolio to cash.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your Binance API key and secret
```

Your API key needs **Spot Trading** permission enabled on Binance.

## Usage

```bash
# Rank top 50 coins by momentum
python dca_momentum.py scan

# Show your current holdings
python dca_momentum.py holdings

# See what the bot would buy/sell
python dca_momentum.py recommend

# Execute the rebalance
python dca_momentum.py rebalance
```

## Configuration

Edit the variables at the top of `dca_momentum.py`:

| Variable | Default | Description |
|----------|---------|-------------|
| `TOP_N` | 50 | Number of coins to scan |
| `HOLD_SLOTS` | 5 | Number of coins to hold |
| `MIN_ORDER_USD` | 6 | Minimum order size |
| `MIN_VOLUME_USD` | 10M | Minimum 24h volume filter |
| `CASH_FILTER` | True | Move to USDT when momentum is negative |

## How it Works

1. Fetches the top 50 USDT pairs by 24h trading volume
2. Calculates momentum score for each using daily candles
3. Ranks them and picks the top 5 with positive momentum
4. On rebalance: sells coins no longer in top 5, buys new ones, rebalances weights

## Rebalancing Frequency

There's no automatic schedule. Run `recommend` whenever you want to check, and `rebalance` when you're ready to act. Monthly rebalancing is a good starting point.

## Risk Warning

This is not financial advice. Cryptocurrency trading carries significant risk. Past momentum does not guarantee future returns. Only invest what you can afford to lose.
