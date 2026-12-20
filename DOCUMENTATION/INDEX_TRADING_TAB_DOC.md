# Index Trading Tab: trade controller for Nifty and Sensex options

The Index Trading tab is a **trade controller**: it takes, manages and exits your Nifty and Sensex option
positions with rules Dhan does not offer. It no longer generates signals. The signal engine was retired
after backtests on 15 months of real option prices found no reliable edge (see the appendix). Its
analysis code stays in the repo, without a tab, for research through the backtest API.

Code: `backend/services/index_options/` (`controller.py`, `rules.py`, `autolevel.py`, `broker.py`,
`instruments.py`, `streams.py` (re-exports the shared streams), `alerts.py`, `settings.py`), API `backend/api/index_options.py`, UI
`frontend/js/index_options.js` + the Index section of `frontend/index.html`.

**Master switch:** Settings → *Trade controller on* (`controller_enabled`, default **off**). While off,
nothing is picked up, changed or sold. The desk shows which Dhan positions *would* be picked up.

## 1) What gets managed

- Every **long option position on a managed index** (Nifty on NSE_FNO, Sensex on BSE_FNO; Settings →
  managed indices) in your Dhan account. That covers buys from the desk and buys in the Dhan app,
  Intraday and Normal (NRML, carry-forward). Positions that already exist when you switch the controller on
  are picked up too.
- Short option positions are ignored.
- Each position is keyed by security id **and** product (INTRADAY and MARGIN rows are managed separately).
- New positions are found within about a second through Dhan's live order-update stream, and at least
  every 10 seconds through the positions API.

## 2) Rules (applied the moment a position is picked up, editable per position)

| Rule | Default | How it works |
|---|---|---|
| Loss stop | ₹1,500 per lot, ₹3,000 per position | exit everything when the open loss reaches the **smaller** of (per-lot × lots) and the cap. 0 turns either off |
| Profit lock (step lock) | from ₹2,000, lock ₹1,000, step ₹1,000 | once the peak open profit reaches ₹2,000, ₹1,000 is locked; every further ₹1,000 of peak profit raises the lock by ₹1,000 (peak ₹4,100 → lock ₹3,000). Exit when the open profit falls to the lock. The lock only rises |
| Index level stop | on | exit when a **15-minute candle of the index closes** beyond the level (above it for a long PE, below it for a long CE) |
| Square-off | 15:15 | intraday positions; also every position on its expiry day (Settings → exit on expiry day) |

- **Tighter lock on expiry day** (on by default): on the option's own expiry day the step lock becomes
  ₹1,000 / ₹500 / ₹500 instead of ₹2,000 / ₹1,000 / ₹1,000. The reason is gamma: expiry-day gains vanish
  fast.
  - Evidence: in the 15-month exit study (399 trades) it was the only change that kept more profit than the
    standard lock in both halves. Expiry-day trades went from −₹35,080 to −₹5,422.
  - Settings: change it under *Default rules*, or per position in *Edit rules*. The card shows an
    "Expiry day" chip while it applies.
- **Lock tiles** on each position card set a rupee lock in one click: **+1K … +20K** and **−1K … −20K**,
  plus a custom amount (positive or negative).
  - **+X:** exit if the open profit falls back to ₹X. It may be lower than the current lock, with no
    confirmation. The step lock then keeps rising from ₹X, one step per ₹1,000 of new peak profit.
  - **−X:** exit if the open loss reaches ₹X. It replaces the per-lot and cap loss stops for that position.
  - **Amounts that would exit at once are refused:** a profit lock above the open profit, or a loss stop
    smaller than the loss already open. Those tiles are greyed out.
  - **The Dhan backup stop follows straight away:** it moves to the matching premium price,
    `avg + X / qty` for a lock and `avg − X / qty` for a loss stop.
  - API: `POST /positions/{id}/lock {"amount": X}`.
- **Stop to cost** sets the lock to at least ₹0. It is refused while the position is not in profit,
  because it would exit at once.
- **Averaging is allowed.** When lots are added, the average comes from Dhan, and the rupee stops and Dhan
  backups are recalculated. An alert shows the new average, loss stop and backup price. Adds are never
  blocked.
- **Book half** sells half the lots (rounded down; needs at least 2 lots).
- **Pause** stops the rules and removes the Dhan backups; **Resume** puts them back.

### Automatic index level (`autolevel.py`)

1. **Structure:** the most recent confirmed 15-minute swing beyond the index (swing high above it for a
   PE, swing low below it for a CE; 2 bars on each side). If there is none, the recent high or low.
2. **Buffer:** + 0.25 × ATR(14) of the 15-minute candles.
3. **OI:** if the heaviest call-OI strike (PE) or put-OI strike (CE) lies within 1 × ATR beyond the swing,
   the level moves beyond that wall.
4. **Distance:** kept 0.5–1.5 × ATR from the index. Beyond that, the rupee stops are the real limit.

The card shows why the level was chosen. Typing your own level switches the auto level off for that
position; *Auto level* recalculates it.

## 3) Exits

1. Cancel the Dhan backups first (checked), so nothing can sell twice. If a cancel fails, **nothing is
   sold** and an alert is raised.
2. Re-read the real quantity from Dhan positions. If the position is already gone (a backup fired, or
   you sold it in the app), the trade is closed without selling.
3. Sell with a **limit at the best bid**; after 3 s (Settings) cancel the rest and sell it **at market**.
4. A partial exit re-places the backups for the remaining quantity.
5. **When an exit fails**, the backups are re-placed and the automatic rules wait before trying again:
   **60 s** while Dhan refuses every order (Invalid IP / static IP not set, DH-905, bad token), **10 s** for
   any other error. During the wait the Dhan backups stay in place (no cancel/re-place churn), the card
   shows "Exit not done … tries again at HH:MM:SS", and Telegram gets **one** "Exit not done" message
   (repeated at most every 5 minutes for the same reason). Your own Exit / Book half / Exit all buttons
   ignore the wait and try at once.
6. A Nifty/Sensex 15-minute level exit that fails stays **pending** and is retried after the wait, even
   though that candle is only checked once. Changing or recalculating the level clears it.

## 4) Backups at Dhan (protect the position while this app is down)

| Backup | Order | Level |
|---|---|---|
| Premium stop | intraday: a regular STOP_LOSS_MARKET order for the day (same product, so it can only close the position); Normal (NRML): a forever (GTT) order | the higher of the loss-stop price `avg − loss/qty` and the lock price `avg + lock/qty` |
| Index level | Dhan conditional order (`/alerts/orders`): IDX_I condition on the 15-minute timeframe, market sell of the option | the app's level **plus 0.5 × ATR** beyond it, as an emergency net. Dhan's condition fires on a touch, so it must sit beyond the app's own 15-minute-close level |

The backups follow every rule change, add, partial exit and lock rise. When a position closes outside the
controller, its backups are cancelled, so a stale stop can never open a short.

**First live check:** Dhan documents index conditions with orders in any segment, but does not spell out
an index condition with an option order. Watch the first live position's card: *Dhan level ✓* means the
conditional order was accepted. Any failure shows on the card and in the alerts.

## 5) Daily lock

When the day's index-option P&L (Dhan's realised P&L for today plus live open P&L) reaches −daily loss
limit (₹8,000), every managed position is exited and desk buys are blocked until the next session
(`data/index_options/daily_lock.json`). A position opened in the Dhan app while the lock is on is exited
too. Dhan's kill switch is **not** used, so your other trading is unaffected.

## 6) Desk (new trade ticket)

Pick the index, expiry, product (Intraday / Normal (NRML); default in Settings → Desk default product), side and strike (ATM outlined, premium shown).
Lots and the rules default from Settings and can be changed for this trade only. The preview shows cost,
loss stop and its premium price, the lock and the level stop. **Buy** sends a limit at the ask, then
market for the rest after 3 s. The position is picked up straight away with the ticket's rules.

## 7) Live data

| Stream | Use | Fallback |
|---|---|---|
| Market feed `wss://api-feed.dhan.co` (ticker mode) | option and index prices: every new price of a held option runs the rule check at once (at most 5 checks a second; at least once a second) | REST LTP every 2 s |
| Order updates `wss://api-order-update.dhan.co` | wakes the controller on any fill (pickups, adds) | positions API every 10 s |

The streams live in `backend/services/dhan_streams.py` and are shared with Swing: one connection each,
subscribed to the union of what both sections need. They start on first use and stop once no section has
used them for 90 s. Both reconnect on their own with fresh credentials, so the daily token renewal is
picked up. The
header shows *live* or *polling* for each. The 15-minute level check always uses Dhan's official candle,
fetched 8 s after each close.

### Live push to the page (`index_options/live.py`, `GET /api/index-options/live`)

The page keeps one Server-Sent Events connection open while the Index tab is visible. It carries:

1. **Every price tick** of the held options and the indices, bundled to at most 5 messages a second. The
   page recalculates the card P&L, LTP, index price, the lock-tile P&L and the header Day P&L
   (Dhan's realized today + open P&L) on each tick, so it tracks the Dhan app within a fraction of a second.
2. **Controller events** (pickup, averaging, lock raised, exits, failures): the cards refresh at once.
3. **Alerts**: toasts appear at once instead of on the 10 s alert poll.

Each card shows a **price age** marker: *live* (new price under 2 s), *N s old*, *quiet* (stream up, the
option has not traded), or *polling* (stream down: the 2-second refresh is used).

Safety: the endpoint is read-only and never calls Dhan (it only forwards what the shared stream and the
controller already have); the stream callback stores the newest price and sets a flag, nothing else, and
cannot raise into the controller; at most 4 pages at once (more get 429 and keep polling); each connection
closes after 25 s and the browser reconnects in about 1 s (so a dev-server reload is never held up); it
closes while the tab is hidden. The normal 2-second refresh keeps running underneath as the backup.

Still request-only at Dhan (no stream exists): positions/average/realized (about 1 s after a fill via the
order stream, else every 10 s), free margin (cached 10 s), the option chain on the desk (30 s) and the
official 15-minute candle.

## 8) Alerts

- **In-app:** activity log, toasts and sound on every tab.
- **Telegram:** pickups (with rules and the level reason), averaging warnings, lock rises, partial and full
  exits, exit and backup failures. Action buttons (Exit / Stop to cost / Book half) exist in code but stay
  off (`telegram_buttons`). They need a hook in the shared Telegram callback poller, which currently
  handles only the sector buttons.

## 9) Settings (`data/index_options/settings.json`)

Controller on/off, managed indices, daily loss limit, square-off time, expiry-day exit, default rules
(loss per lot, loss cap, lock start/first lock/step, level stop), auto-level parameters (buffer, OI wall
reach, min/max distance in ATR), backups (premium stop, level order and its extra ATR), limit wait
before market, desk default product, Telegram alerts and buttons. The backtest settings (setups, score,
alignment, exit style) remain in the file for the research API.

## 10) Scheduler

One job: **Index trade controller supervisor** every 20 s keeps the controller loop alive. The loop idles
while the controller is off, ticks every second in market hours, and checks every 30 s outside them. The
old scan, positional scan, grading and manual-monitor jobs are removed.

## 11) Database

No new tables. Controller positions are `trades` rows with `notes = "index-controller"`:
- `entry_price`: Dhan's average.
- `open_qty` / `quantity`: open and maximum quantity.
- `sl_price`: the Dhan stop trigger.
- `sl_order_id` / `target_order_id`: the Dhan stop and conditional order ids.
- `spot_sl`: the index level.
- `advice` (JSON): `ctl` (index, segment, product, rules, lock state, ATR, backups, warnings) and the event
  log.

`index_setups` stays in the DB, unused.

## API (`/api/index-options`)

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/settings` | read / save settings (saving with the controller on starts the loop) |
| GET | `/status` | controller state, streams, day P&L, lock, free margin, index prices |
| GET | `/positions` | managed positions with live prices, today's closed, and (while off) the positions that would be picked up |
| POST | `/positions/sync` | reconcile with Dhan now |
| POST | `/positions/{id}/rules` | change rules (`loss_per_lot`, `loss_cap`, `trail_*`, `level`, `level_on`, `backup_*`) |
| POST | `/positions/{id}/level` · `/cost` · `/half` · `/exit` · `/pause` · `/resume` | actions |
| POST | `/exit-all` | exit every managed position |
| GET | `/desk/quote?index=&expiry=` | strikes around ATM, auto levels, default rules |
| POST | `/desk/buy` | buy from the desk with optional rules for this position |
| GET | `/activity?after=` | alert feed + recent Dhan order updates |
| GET | `/journal?days=` | closed positions, summary, P&L by exit reason |
| POST/GET | `/backtest` | research backtest of the retired signal engine (no tab) |

## Appendix: why the signal engine was retired

- **Data:** real expired-option premiums from Dhan's rolling option data (5m and 1m). About 18% of 5m
  bars carry the neighbouring strike's open/high/low; `backtest.clean_series` fixes them. Entries fill at
  the close of the signal bar.
- **First window, 61 sessions (31 Aug – 27 Nov 2026):** filtered rules (ORB + VWAP pullback, score ≥ 65,
  bias, max 2/day) made ₹+42,637 (PF 1.70) with half at T1 + trail. The +30/−25 scalp made ₹+13,370
  (PF 1.33) on 1m data. The filters were chosen on this same window.
- **242 earlier sessions (Sep 2025 – Aug 2026), never used for tuning:** every exit variant lost:
  - scalp ₹−52,144, PF 0.73;
  - half at T1 + trail ₹−72,007, PF 0.77;
  - only 4 of 12 months positive.
- **VWAP pullbacks alone, 303 sessions in four periods:**
  - Puts, score ≥ 65, +25/−30 with no time stop: ₹+25,028 on 102 trades, PF 1.36. Profitable in 3 of 4
    periods.
  - Chosen on the first half (PF 1.53), the same rules gave PF 1.21 on the second half.
  - Calls lost in 3 of 4 periods.
  - No variant won in every period.
- **Averaging down** made the worst trade and the drawdown larger, without a consistent gain.
