# User guide

Open the app and sign in if asked. Type a symbol such as `AAPL` or `NSE:TCS` in the top bar and choose **Load**. Press `?`
for the keyboard shortcuts.

## Is this price live?

Every price has a label.

| Label | Meaning |
|---|---|
| Live | From a real-time feed that you connected on your own computer |
| Delayed | From the provider, usually about 15 minutes old |
| End of day, Historical | A completed trading day or bar |
| Delay not stated | The provider did not say how late the price is. Paper purchases work if the price is recent, and are refused if it is old |
| Stale | Old. Paper purchases are refused |
| Unavailable | No usable price. Nothing is filled in for it |

*Cached* means the server reused an answer from moments ago.

## Pages

| Page | Use it to |
|---|---|
| Market Overview | See indices, your watchlist, gainers and losers, your paper portfolio and recent alerts |
| Instrument Research | Study a chart with indicators, and compare it with a benchmark |
| Research Workspace | Read fundamentals and keep notes and theses |
| Watchlists, Market Screener, Alerts | Follow symbols, filter them, and be told when a condition is met |
| Forecast Lab, Model Evaluation, Strategy Backtesting | Run experimental models on your own computer and see how they compare with simple baselines |
| Portfolio & Paper, Portfolio Intelligence, Risk & Exposure | Practise with simulated money and see how concentrated or volatile the portfolio is |
| Cosmic Insights | Entertainment only, and hidden unless the server has `COSMIC_ENABLED=true`. See [COSMIC_INSIGHTS.md](COSMIC_INSIGHTS.md) |
| Data & Model Health, Settings | Check providers, change preferences, back up and restore |

*Gainers and losers* ranks only the symbols in your watchlist and the tape at the top, not the whole market.

## Good to know

- **Forecasts are experimental.** In the recorded test (4 US stocks, 99 days) the models did not beat the simple guess that tomorrow's price
  equals today's. Forecasting is switched off on the hosted site.
- **Alerts are checked only when the app is open** or when you choose *Evaluate now*. No email or phone message is sent.
- **Back up in Settings.** On the free hosting plan, saved data is erased by every update, restart and idle period.
- **Orders on these pages are simulated.** Nothing here is financial advice.
