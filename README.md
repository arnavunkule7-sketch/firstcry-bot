

## 2. Create the GitHub repo

1. Go to github.com → New repository → name it (e.g. `firstcry-bot`) →
   keep it **Public** (private also works, doesn't matter here) → Create.
2. Click **Add file → Upload files**, and drag in everything from this
   folder, including the `.github` folder — GitHub preserves the folder
   structure on upload. Commit.

  # FirstCry Hot Wheels Stock Alert Bot (Telegram)

Watches the exact FirstCry product pages in `watchlist.txt` and sends you a Telegram
message — with photo, price and a "Open on FirstCry" button — the moment one comes
**in stock**, restocks, or drops in price. Runs 24/7 on GitHub Actions (free), so your
PC/phone can be off.

---

## A. One-time setup

### 1. Make your Telegram bot (3 min)
1. In Telegram, search **@BotFather** → tap **Start** → send `/newbot`.
2. Give it a name (e.g. `Hot Wheels Alerts`) and a username ending in `bot`
   (e.g. `abhay_hw_alert_bot`).
3. BotFather replies with a **token** like `123456789:AAH...`. Copy it. **Keep it private.**
4. Open your new bot (tap the link BotFather gives), press **Start**, send `hello`.
   (A bot can't message you until you've messaged it first.)
5. Get your **chat id**: in a browser open
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   (replace `<TOKEN>` with your token — keep the word `bot` in front of it).
   Find `"chat":{"id":123456789` — that number is your chat id.
   If the page shows `"result":[]`, send another message to the bot and refresh.
   *(Want a friend/group to get alerts too? Put several ids separated by commas.)*

### 2. Put the files in your GitHub repo
Use the repo you already have (`firstcry-bot`). Delete the old `seen_products.json`
and `SETUP_GUIDE.md` (open file → 🗑 trash icon → Commit).

For each file below: **Add file → Create new file**, type the file name exactly
(typing `/` makes folders), paste the contents, **Commit changes**.
If a file already exists (`scraper.py`, `requirements.txt`, `README.md`), open it,
tap the ✏️ pencil, select-all, paste the new text, commit.

Do them **in this order** (monitor.yml last):
1. `requirements.txt`, `scraper.py`, `diagnose.py`, `watchlist.txt`, `config.json`, `state.json`, `README.md`
2. `.github/workflows/diagnose.yml`

### 3. Add your two secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**
- Name `TELEGRAM_BOT_TOKEN` → value: your token
- Name `TELEGRAM_CHAT_ID` → value: your chat id

### 4. Test it (Diagnose)
**Actions** tab → **Diagnose (run once to test)** → **Run workflow**.
Tick **"Also test with a real browser"** → **Run workflow**.
You should get a test message on Telegram, and the run page shows a report of what
the bot can read from each product page. If anything says ❌ or `unknown`,
copy the report and send it to Claude.

### 5. Switch it on
Create/edit `.github/workflows/monitor.yml` (paste the file). Committing it starts the
bot automatically. Within ~2 minutes Telegram shows **"👀 Now watching 15 products"**
with each item's status.

---

## B. Adding or removing cars later (no coding)

1. Open the car on FirstCry (app or website) → copy its link
   (app: Share → Copy link). It must end in `/product-detail`.
2. GitHub repo → open **`watchlist.txt`** → ✏️ pencil icon.
3. Paste the link on a **new line** → **Commit changes**.
4. Within ~2 minutes the bot restarts by itself and messages
   "👀 Now watching 1 new product".

| I want to…                         | Do this                                                       |
|------------------------------------|---------------------------------------------------------------|
| Stop watching a car                | Delete its line                                               |
| Pause a car without deleting       | Put `#` at the very start of its line                         |
| Only alert if price ≤ ₹500         | Add ` max=500` after the link on the same line                |
| Add a note                         | New line starting with `#`                                    |

Example line with a price cap:
`https://www.firstcry.com/hot-wheels/some-car/12345678/product-detail max=500`

---

## C. What the alerts mean
- 🟢 **IN STOCK** – it was out (or never seen) and is now available.
- 💸 **PRICE DROP** – an in-stock item got cheaper.
- 👀 **Now watching** – sent when you add products; shows each one's current status.
- ✅ **Bot is alive** – one summary a day (~9 AM IST). If a day passes without it, check the Actions tab.
- ⚠️ **Bot can't read FirstCry** – blocked or page layout changed. Tell Claude.

## D. Settings (`config.json`, optional)
| Setting | Default | Meaning |
|---|---|---|
| `poll_seconds` | 90 | seconds between checks of the whole list (min 30). Lower = faster but easier to get blocked |
| `fetch_mode` | `auto` | `http` (fast), `browser` (real Chromium), `auto` (http first, browser if http can't tell) |
| `notify_price_drop` | true | alert on price drops |
| `notify_out_of_stock` | false | also tell me when something sells out again |
| `heartbeat_hour_ist` | 9 | daily "alive" message hour; `-1` turns it off |

Saving `config.json` or `watchlist.txt` restarts the bot automatically.

## E. How it stays up 24/7
A new run starts every ~5 hours and lives ~5h45m, so runs overlap and there is no gap.
The bot saves its memory in `state.json` (small automatic commits — that's normal), so
a restart never causes duplicate alerts.

## F. Honest limits
- Checks are every ~90 seconds, so alerts arrive within about 1–3 minutes of stock appearing — not instantly.
- GitHub's scheduler is best-effort and its servers can be blocked by shops. The bot warns you if it can't read FirstCry.
- Keep the repo **Public** (free unlimited Actions minutes). Never paste your Telegram token into any file.
- Checking every 2 minutes nonstop is already fairly aggressive for a
  page that rarely changes. If FirstCry ever starts blocking the
  requests (you'll see errors in the Action logs, or it'll just stop
  finding new products), tell me and I'll back off the interval.
