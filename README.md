# Danger Zone engine

The engine behind the **Danger Zone Betting Model** Google Sheet. Every 30 minutes from 7 AM to 9 PM Pacific, GitHub Actions runs one cycle:

1. **Kalshi prices.** Pulls every open contract in the sports series listed on the sheet's Settings tab (moneyline, spread and total ladders), with bid, ask and depth.
2. **Sportsbook consensus.** Pulls prices from The Odds API (Pinnacle, DraftKings, FanDuel, BetMGM, Caesars and others) and removes the vig. Spread and total ladder rungs are priced from the book line with a normal model of the margin or total.
3. **Ratings and news.** Gets ESPN's win probability for each game, plus injury and news items.
4. **Fair price.** Computes fair % = weight × books + (1 − weight) × ratings + analyst adjustment. It then computes fee-aware edge, signals, grade and quarter-Kelly stake, and writes the best 400 contracts to **Live Board**.
5. **Picks.** Logs every contract that clears the sport's minimum edge with enough agreeing signals to **Picks**, and logs a paper copy to **Bets** so the model is graded whether or not you bet.
6. **Orders.** Places the rows you mark **Approve** as Kalshi limit orders. It only does this when Trading mode is LIVE, and only inside the limits in Settings.
7. **Sync.** Copies your real fills into **Bets**, records closing prices, settles results from Kalshi, and updates balance, exposure and errors on Settings.

The Claude scheduled tasks sit on top of this:

- **Daily scout:** researches the top edges and writes adjustments to **Overrides**.
- **Weekly review:** grades the model and adjusts the settings on **Settings**, logging every change on **Model Log**.

## One-time setup (about 30 minutes)

You'll need a GitHub account, a Google Cloud project (free), an Odds API key, and a Kalshi account. Never paste keys into chat, the sheet or code. They go only into GitHub secrets.

1. **Create the repo.** Make a new **private** GitHub repo (for example `danger-zone-engine`) and upload these files. Alternatively, start a new Claude chat with that empty repo added and ask Claude to push this code.
2. **Google service account** (lets the engine edit the sheet):
   1. Go to console.cloud.google.com, create a project, and enable the **Google Sheets API**.
   2. Go to IAM & Admin → Service accounts → Create. Then open the account → Keys → Add key → JSON. A file downloads.
   3. Open the sheet → Share. Add the service account's email (ends in `iam.gserviceaccount.com`) as **Editor**.
   4. In GitHub, go to Settings → Secrets and variables → Actions:
      - Add a secret `GOOGLE_SERVICE_ACCOUNT_JSON` containing the whole JSON file.
      - On the Variables tab, add `SHEET_ID` = `1OFkbne2xpi1xpG68e54dyByqYtFD-uj382q62yn8vBg`.
3. **The Odds API.**
   1. Sign up at the-odds-api.com. The 20K plan ($30/month at the time of writing) is enough.
   2. Add the secret `ODDS_API_KEY`.
   3. Each refresh costs 3 credits per sport with games on the board. Odds refresh every 30 minutes, and every 10 minutes within 2 hours of a game. You can tune this with the `ODDS_MAX_AGE_MIN` and `ODDS_NEAR_GAME_MIN` environment variables.
4. **Kalshi demo keys first.**
   1. Create a demo account at demo.kalshi.co. Go to Account → API keys → Create, and save the private key file.
   2. Add the secrets `KALSHI_DEMO_KEY_ID` and `KALSHI_DEMO_PRIVATE_KEY` (the full PEM text).
   3. Later, for real money, add `KALSHI_KEY_ID` and `KALSHI_PRIVATE_KEY` from kalshi.com.
5. **First runs.** Go to Actions → Danger Zone engine → Run workflow.
   1. Run `check` to confirm the sheet, keys and balance.
   2. Run `discover` to list Kalshi's sports series on the State tab. Compare them with Settings C24:C28 and fix any series ticker that differs. Only `KXNFLGAME` has been confirmed so far.
   3. Run `refresh`. Live Board should fill. After that, the 15-minute schedule takes over.

## Going live, safely

| Step | Settings | Leave it for |
|---|---|---|
| 1 | Environment DEMO, Trading mode DRY RUN | A few days: check that the Live Board prices match Kalshi and the books |
| 2 | DEMO, LIVE | A week: approve picks and watch orders, fills and settlement on the demo exchange |
| 3 | PRODUCTION, DRY RUN | A few days with your real keys |
| 4 | PRODUCTION, LIVE, Max order $10, Max daily $40 | Until the Stage gate in Settings (150+ picks, positive CLV, Brier better than Kalshi) is met |

To place a bet:

1. On **Picks**, set **Action** to `Approve`.
2. Optionally set a **Max price** and **Contracts to buy**. Left blank, the engine uses the default max price (the highest price that still clears the minimum edge) and the recommended contracts.
3. The next run places a good-till-canceled limit order that expires at kickoff and reports its status in column T.

Other controls:

- **Cancel a resting order:** set Action to `Cancel`.
- **Stop everything:** tick **Kill switch** on Settings. Resting orders are canceled at the next run.

## What the model does and doesn't do

- It is market-anchored. Most real edges on Kalshi come from its prices lagging sharp books after news, and from thin ladder rungs. It does not try to out-predict Pinnacle from scratch.
- Spread and total rungs come from a normal approximation. This ignores NFL key numbers (3, 7, 10), so treat NFL spread rungs near those numbers with care.
- ESPN's endpoints are unofficial and may change. If they fail, the model runs on books only.
- The Kalshi fee is approximated with the coefficient on Settings. Your real fees are read from your fills.
- Only `KXNFLGAME` is a confirmed series ticker. Run `discover` to confirm the others.
- Check that Kalshi sports contracts are available where you live. Bet only what you can afford to lose. This is a research tool, not a guarantee of results.

## Development

```
pip install -r requirements.txt pytest
pytest -q
```
