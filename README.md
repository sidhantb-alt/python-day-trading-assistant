# 📈 Day Trading Assistant

A pre-market scanner that generates **1–2 intraday trade *ideas*** for a
universe of liquid US stocks. Each morning it:

1. Pulls previous-close data and pre-market (04:00–09:30 ET) minute bars from **Polygon.io**
2. Filters for liquid names that are **gapping** on real pre-market volume
3. Layers on **catalysts** (earnings / rating changes / news via Finnhub) and
   **technical signals** (VWAP, RSI, EMAs, MACD, ATR, Bollinger)
4. Ranks the candidates and builds an **entry / stop / target** plan with
   risk-based position sizing
5. Writes the results to a **CSV** (always) and optionally a **Google Sheet**

> ⚠️ **This is an educational project, not financial advice.** It does **not**
> place trades. The signals are simple heuristics and have not been backtested
> or validated. Anyone using it is responsible for their own decisions and risk.

---

## 🚀 Quick start (5 minutes)

```bash
# 1. Clone and enter the repo
git clone https://github.com/sidhantb-alt/python-day-trading-assistant.git
cd python-day-trading-assistant

# 2. Create a virtual environment
python3 -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate

# 3. Install pinned dependencies
pip install -r requirements.txt

# 4. Configure your keys
cp .env.example .env
#   ...then edit .env and paste in your own POLYGON_KEY (and optionally FINNHUB_KEY)

# 5. Run it
python day_trading_assistant.py
```

Ideas print to the console and append to `signals.csv`.

---

## 🔑 What subscriptions do I need?

**The only paid service that matters is Polygon.** Everything else is free or optional.

| Service | Cost | Required? | Why |
|---|---|---|---|
| **[Polygon.io](https://polygon.io/pricing)** | Free → **Stocks Starter ~$29/mo** | ✅ **Yes** | Pre-market minute bars + previous-close data. **Free tier has no pre-market/real-time data and only 5 calls/min** — fine for tinkering with historical dates, but a *live* morning scan needs Stocks Starter (15-min delayed) or higher. |
| **[Finnhub](https://finnhub.io/pricing)** | Free | ⬜ Optional | Catalyst detection. `company-news` works on free; `earnings` and `upgrade-downgrade` are premium and just return empty on free — the code handles that. Skip it and catalysts are simply ignored. |
| **Google Sheets** (service account) | Free | ⬜ Optional | Shared logging. Off by default; CSV works without it. |

**Not needed / removed:** Alpaca, Benzinga, AlphaVantage, Finviz, email — the
original `.env` carried keys for these but the code never used them.

### Recommended starting point for the group
- Everyone gets their **own free Polygon key** to start and runs against recent
  historical dates for development.
- One person upgrades to **Polygon Stocks Starter (~$29/mo)** once you want real
  live pre-market scans, or you split a single paid key privately (don't commit it!).

---

## ⚙️ Configuration

All configuration is via the `.env` file (copied from `.env.example`). Highlights:

| Variable | Default | Meaning |
|---|---|---|
| `POLYGON_KEY` | — | **Required.** Your Polygon API key. |
| `FINNHUB_KEY` | — | Optional. Enables catalyst checks. |
| `BUYING_POWER` | 1500 | Total capital (USD) used for sizing. |
| `MAX_TRADES` | 2 | How many ideas to output. |
| `VOL_MIN` / `GAP_MIN` | 100000 / 0.5 | Pre-market volume & gap filters. |
| `PRICE_MIN` / `PRICE_MAX` | 5 / 500 | Price guard-rails. |
| `RISK_PER_TRADE` | 0.02 | Max fraction of capital risked per trade. |
| `UNIVERSE` | (built-in 50) | Comma-separated ticker override. |
| `POLYGON_CALLS_PER_MINUTE` | 5 | Raise to 100+ on a paid plan for speed. |
| `ENABLE_GSHEET` | false | Turn on Google Sheets output. |

---

## 📊 Optional: Google Sheets output

1. In [Google Cloud Console](https://console.cloud.google.com/), create a
   project → enable the **Google Sheets API** and **Google Drive API**.
2. Create a **service account**, add a **JSON key**, download it, rename it to
   `creds.json`, and drop it in this folder (it's git-ignored).
3. Create a Google Sheet, copy its **ID** (the long string in the URL), and put
   it in `.env` as `SHEET_ID`.
4. **Share the sheet** with the service account's `client_email` as an **Editor**.
5. Set `ENABLE_GSHEET=true` in `.env`.

Alternatively, paste the whole JSON into `.env` as `GOOGLE_SHEETS_CREDS=` on one
line instead of using a `creds.json` file.

---

## 🔒 Security — read this before sharing

- **Never commit `.env` or `creds.json`.** They're in `.gitignore` for a reason.
  Only the `.example` templates (with blank placeholders) belong in git.
- **Each person uses their own keys.** Don't paste real keys into the shared chat
  or the repo.
- If a key ever leaks, **rotate it immediately** (regenerate on the provider, and
  for Google delete the service-account key and issue a new one).

---

## 🗺️ How it works (for contributors)

```
main()
 ├─ premarket_movers()        # scan universe, filter by gap + volume + price
 │    ├─ get_previous_close_data()   # Polygon grouped daily aggregates
 │    └─ get_premarket_data()        # Polygon 1-min bars, 04:00–09:30 ET
 ├─ has_catalyst()            # Finnhub earnings / ratings / news (optional)
 ├─ fetch_bars() + compute_indicators()   # 5-min bars → VWAP/RSI/MACD/ATR/...
 ├─ score_ticker()            # weighted rank
 ├─ build_trade_plan()        # entry/stop/target + risk-based sizing
 └─ write_csv() / write_gsheet()
```

Everything is in a single file, `day_trading_assistant.py`, to keep it easy to
read and hack on. Tuning knobs live at the top (weights, filters) and in `.env`.
Technical indicators are computed in plain pandas/numpy (no `pandas_ta`), so the
package installs cleanly on any modern Python without version-pin headaches.

### Good first contributions
- Backtest the signals on historical data before trusting them live.
- Add a proper scheduler (cron / PythonAnywhere task) for the morning run.
- Expand or make the universe dynamic (e.g. Polygon's full-market gainers).
- Add unit tests around `build_trade_plan` and `score_ticker`.
- Replace `company-news` heuristics with real sentiment.

---

## 🕒 Scheduling (PythonAnywhere / cron)

This was originally built to run on PythonAnywhere. To schedule the morning run:
- **cron:** `30 8 * * 1-5  cd /path/to/repo && .venv/bin/python day_trading_assistant.py`
  (08:30 ET, weekdays — adjust for your server's timezone)
- **PythonAnywhere:** add a **Scheduled Task** pointing at the script with the
  virtualenv's Python. Note the free tier runs in UTC.

---

## 📁 Repo layout

```
day_trading_assistant.py   # the program
requirements.txt           # lean deps (plain pandas/numpy — no pandas_ta)
.env.example               # copy to .env and fill in
creds.example.json         # template for Google service-account key
test_smoke.py              # offline sanity checks (no API keys needed)
.gitignore                 # keeps secrets out of git
README.md
LICENSE
```

## License
MIT — see [LICENSE](LICENSE).
