# Swing Radar

A free daily swing-setup screen for Lazy Radar. It runs on GitHub Actions after every US close, needs no API keys, and uses no Claude usage.

- `screen.py` runs the screen and tracks every setup until it hits its target, hits its stop, or drops off
- `.github/workflows/daily.yml` sets the timer: 22:30 UK time, Monday to Friday
- `watchlist.txt` lists extra tickers to check every day
- `vendor/` holds the VCP detector, copied unchanged from tradermonty/claude-trading-skills (MIT)
- `docs/` holds the output: `index.html` (the daily page), `latest.json`, `history.csv` and `state.json`

## Set-up (about 5 minutes)

1. **Create the repo.** On github.com, click **New repository**. Name it `swing-radar`, make it **Public** (free GitHub Pages needs that), and click **Create repository**.
2. **Upload the files.** On the empty repo page, click **uploading an existing file**. Drag in everything from the unzipped folder, then click **Commit changes**.
   - On a Mac, Finder hides the `.github` folder. Press **Cmd + Shift + .** to show it before dragging.
   - If the `.github` folder still doesn't upload, use **Add file → Create new file**. Name it `.github/workflows/daily.yml`, paste in the contents of that file, and commit.
3. **Run it once.** Open the **Actions** tab and enable workflows if GitHub asks. Click **Daily swing screen**, then **Run workflow**. The first run takes about 3–5 minutes and creates the `docs/` folder.
4. **Turn on the page.** Go to **Settings → Pages**. Under *Build and deployment*, choose **Deploy from a branch**, select branch `main` and folder `/docs`, and click **Save**. After a minute, your page is at `https://YOUR-USERNAME.github.io/swing-radar/`.

That's it. From then on it runs by itself every weekday. On market holidays it sees that nothing has changed and skips the update.

## If something breaks

- GitHub emails you when a run fails. Open the run in the **Actions** tab to see the error.
- **Push refused (403):** go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**.
- **Yahoo errors:** `yfinance` is free and unofficial, so it sometimes breaks after Yahoo changes something. Usually the fix is to rerun the next day, or to bump the version in `requirements.txt`. If the Yahoo screener fails, the script falls back to the S&P 500 list by itself.

## The rules

These are ported from tradermonty/claude-trading-skills (vcp-screener + breakout-trade-planner, MIT licence):

1. Universe: US stocks over $2bn market cap, over 1M shares a day and over $20, plus `watchlist.txt`.
2. Setup: all 7 Stage-2 trend checks pass, the stock beats SPY over 6 months, and the repo's own VCP detector (copied into `vendor/`) finds a valid pattern: 2 or more contractions, the first at least 8% deep, each roughly 25% tighter than the one before. The close must be within −5% to +3% of the pivot, and the stop no wider than 8%.
3. Levels: trigger = VCP pivot + 0.1%, stop = low of the final contraction − 1%, target = 2× the risk.

If you change the rules, raise `RULES_VERSION` in `screen.py`. Tracking then restarts cleanly, and the old history is kept as `docs/history-rules-vN.csv`.

You can change any of these numbers at the top of `screen.py`.

Under the main table, **Close, but not yet** lists leaders with a valid VCP that miss only on distance to the pivot or stop width, so even a day with zero setups shows what's forming.

The page's scorecard fills in as setups hit their target or stop. After a few months, `history.csv` will show whether the rules actually work.

*Educational screen output, not financial advice or trade calls.*

## Daily email (optional)

The robot can email you each run through your own Gmail. Your password never goes in the code: it's stored as an encrypted GitHub secret.

1. Turn on 2-Step Verification for your Google account, then create an **App password** at https://myaccount.google.com/apppasswords (name it `swing-radar`). Copy the 16-character code.
2. In this repo, go to **Settings → Secrets and variables → Actions → New repository secret**, and add:
   - `GMAIL_USER`: your Gmail address
   - `GMAIL_APP_PASSWORD`: the 16-character app password
   - (optional) `EMAIL_TO`: a different address to send to
3. Optional: to email only on days with news (a new setup, trigger, stop or target), open the **Variables** tab and add `EMAIL_ONLY_ON_EVENTS` = `true`.

Without the secrets the robot still runs. It just skips the email.

## Trading 212 bot (optional, demo by default)

`trader.py` turns the screen's setups into orders on Trading 212:

- **Entry:** a buy stop-limit at the trigger, with the limit 3% above it, so it never chases a big gap up. It only takes fresh setups ("At pivot" / "Near pivot"), never ones that already broke out.
- **Stop:** once filled, a sell stop at the screen's stop level (good till cancelled). Extra runs at 15:45 and 19:15 UTC put stops on same-day fills quickly.
- **Target:** when any run sees the price at or above the 2R target (live price in the daytime runs, the close in the evening run), it cancels the stop and sells at market. Trading 212's API can't hold a stop and a take-profit on the same shares, so the target is watched, not placed.
- **Size:** quantity = `RISK_GBP` ÷ (trigger − stop), converted to GBP, so a stop-out costs about `RISK_GBP` before costs and gaps.
- **Limits:** at most `MAX_OPEN` trades open or pending. No stop wider than 8%. A 14-day cooldown after any exit. Entries are cancelled if the setup drops off the list.
- Everything it does is saved in `docs/bot.json` and `docs/trades.csv`, and summarised in the daily email.

### Set-up
1. In Trading 212, switch to the **Practice** account. Go to **Settings → API (Beta) → Generate API key** and allow account data, portfolio, orders (read and execute) and metadata. Leave IP restriction off (GitHub's servers change IP). Copy the **key** and the **secret**.
2. In this repo, go to **Settings → Secrets and variables → Actions**. Add the secrets `T212_API_KEY` and `T212_API_SECRET`.
3. Optional: under **Variables**, set `RISK_GBP` (default 10) and `MAX_OPEN` (default 5).

### Going live (only when you decide to)
The bot uses the **demo** account unless the repository *variable* `T212_ENV` is exactly `live`, and live also needs keys generated from your real-money Invest account. Switching starts a fresh trade book. Note that this repo is public, so `docs/bot.json` and `docs/trades.csv` show your trades. Consider that before going live.

*Educational tool. Not financial advice. Capital at risk. The Trading 212 API is in beta and can change.*

## Interactive Brokers bot (optional, paper by default)

`trader_ibkr.py` runs the same plan on Interactive Brokers through the Web API, headless, with no gateway. Entries go in as **brackets**, so the stop is attached at IBKR from the moment of entry. It's the long-term home for this bot, because IBKR accepts Indonesian residents. Set-up is in [IBKR-SETUP.md](IBKR-SETUP.md). **Actions → IBKR connection test** checks the login without placing any orders.

### Phone alerts (optional)

Add repository secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (the same ones as idx-sentiment). Both bots then ping you when they place, fill, stop out, sell at target or fail. Skips stay quiet.

## DCA bot (monthly buy + 60/40 rebalance)

`dca.py` invests a fixed monthly amount into the targets in `dca.json` (now 100% VWRP, a GBP line so no FX fee; e.g. `{"VWRP": 0.6, "AGBP": 0.4}` for 60/40). New money goes to whatever is underweight; it only sells if a holding drifts more than 5 points from target. Telegram summary every month. Nothing about your ISA (amounts, holdings) is committed to this public repo; Telegram is the record.

Best in a **separate Trading 212 Stocks ISA** with its own API key, so it never touches the swing bot's cash.

1. In the ISA: Settings → API → generate a key (allow account, portfolio, orders and metadata). Set up a monthly standing order from your bank into the ISA, a day or two before `DCA_DAY`.
2. Repo secrets: `T212_DCA_API_KEY`, `T212_DCA_API_SECRET`.
3. Repo variables: `DCA_ENV` = `live`, `DCA_GBP` = your monthly amount, `DCA_DAY` = day of month (default 1). Optional `DCA_RESERVE_GBP`: cash the bot must never invest (e.g. an emergency fund kept in the same ISA). Leave `DCA_MODE` unset at first: it only sends you the plan.
4. Actions → DCA bot → Run workflow (tick "force") to see the plan on Telegram. Happy? Set `DCA_MODE` = `trade`.

### Dip buys (optional)

`"dips"` in `dca.json` adds one-off extra buys when the price falls to a level, e.g. `{"price": 139.80, "gbp": 350}`. Every weekday run checks the price. Each level fires once (recorded in `docs/dca_state.json` under `dips_done`; delete a line there to re-arm it), and only from cash above `DCA_RESERVE_GBP`. If a level is hit without enough spare cash, you get a Telegram note instead of a buy.

### IBKR paper DCA (dress rehearsal for the move)

`dca_ibkr.py` runs in the same workflow, right after the real DCA, and copies its plan (`dca.json`, `DCA_GBP`, `DCA_DAY`) into the IBKR **paper** account. London ETFs trade in whole shares at IBKR, so it buys as many whole shares as the money covers and carries the rest to next month. It uses the same IBKR secrets as the swing bot and does nothing until they exist; the first weekday run after that makes the first paper buy. It refuses a real-money login unless `IBKR_ENV` = `live`. Optional variable `DCA_IBKR_GBP` sets a different paper amount. State (paper numbers only) is in `docs/dca_ibkr_state.json`.
