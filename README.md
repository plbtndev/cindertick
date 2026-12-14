# Cindertick

A self-hosted bot that trades US stocks on [Alpaca](https://alpaca.markets) automatically, with a
mobile web app you reach from anywhere over [Tailscale](https://tailscale.com).
It runs in one Docker container, on a Proxmox LXC or VM.

> **It starts in paper trading (fake money).** Run it on paper for weeks before you even think about
> live trading. Automated trading can lose money quickly, and nothing here is financial advice.

## What it does

- **The trading loop.** Every *N* minutes during market hours, the bot evaluates a strategy on each symbol in your
  watchlist, using only closed bars.
  - **Buy signal**, no position held: it places a market buy with a stop-loss and a take-profit attached. Alpaca
    holds both, so they still work if this server is down. **If you set stop-loss to 0, there is no stop**, and
    nothing limits the loss on that position while the server is down.
  - If a buy is only partly filled after a minute, the bot cancels the rest and places the stop-loss and take-profit
    for the shares it got. Alpaca would otherwise leave them without a stop until the whole order fills.
    It can only do that once Alpaca confirms the cancellation. Until then those shares have no stop: the app shows a red
    warning and the bot retries every 30 seconds. If the warning stays, check the order in Alpaca.
  - If the bot loses track of a buy (Alpaca doesn't show the order, or not all of its shares), it doesn't buy that
    symbol again until you have checked in Alpaca that it isn't there. The app shows a button for that.
  - If shares from a buy arrive after you closed that position **in the app**, the bot sells them too, even while
    paused. If it sees that you bought the same stock yourself in the meantime, it leaves them alone and warns you. It
    can't see an order you place at that very moment, so don't buy a stock while the bot is still closing it. If you
    close a position at Alpaca instead, the bot doesn't know that you want to be out, and protects shares that arrive
    later. So pause the bot first and wait for the app to confirm it. Then cancel any open buy of that stock at Alpaca,
    wait until it shows as canceled, close the position and check that nothing is left.
  - No trade in the last 15 minutes on your data feed means no current price, so the bot skips that buy.
  - **Sell signal**, position held: it cancels that symbol's bracket legs and sells the position.
- **Strategies** (you choose one and tune it from the app):
  - *SMA Crossover*: trend following.
  - *RSI Mean Reversion*: buys oversold dips, with an optional trend filter.
  - *Donchian Breakout*: momentum.
- **Risk controls:**
  - Position size as a % of equity.
  - A cap on open positions.
  - Stop-loss % and take-profit %.
  - A daily loss limit. Once hit, it blocks new entries for the rest of the trading day, even if your equity
    recovers or the bot restarts. Exits still run.
  - A re-entry cooldown.
  - **Long-only**, so the bot never shorts.
- **Mobile app:**
  - Equity and day P/L, with an equity chart you can scrub.
  - An auto-trading switch, with confirmation.
  - Live signals for each symbol, showing *why* the bot did or didn't trade.
  - Positions, each with a close button, plus a **Close all & stop** panic button. It also cancels pending orders,
    and tells you about anything it could not close.
  - A red warning if a position could not be closed *and* its stop-loss could not be put back. It also appears if a
    close, or a buy that filled only partly, leaves shares without a stop-loss. Fractions of a share can't have a
    lasting stop at Alpaca, so they count too. A closing order that is still waiting at Alpaca shows no warning: you
    can see it under Orders.
  - Orders, with cancel buttons.
  - An activity log.
  - Settings.
  - You can install it to your home screen.
- **Safety:**
  - Paper trading by default. Live trading needs `ALPACA_PAPER=false` **and** `ALLOW_LIVE_TRADING=true`.
  - Password login.
  - The UI is reachable only through your tailnet.
  - If the API keys change to another Alpaca account (paper to live, for example), auto-trading pauses itself.
    Cooldowns, the daily halt and unfinished orders are kept separately for each account.
    The bot can only look after the account whose keys it has, so follow
    [Changing the Alpaca account](#changing-the-alpaca-account) when you change them.

### Things to know

- The bot manages **every position in your watchlist symbols**. That includes shares you bought by hand. Positions in
  other symbols are left alone, but they do count toward *max positions*.
- In accounts under $25k, **pattern-day-trader rules** apply to frequent same-day round trips.
  Use 1-hour or 1-day bars and a cooldown to stay clear of them.
- The free `iex` data feed covers a single exchange. Signals are fine for liquid stocks and ETFs.

## Project layout

```
app/
  main.py         FastAPI app: JSON API, login, serves the UI, starts the loop
  engine.py       trading loop and decision logic
  strategies.py   strategies (add your own: subclass Strategy, register it in STRATEGIES)
  indicators.py   SMA / EMA / RSI / channels (plain Python)
  risk.py         position sizing, bracket prices, daily-loss check
  broker.py       thin wrapper around alpaca-py
  store.py        SQLite: settings + activity log  (data/bot.db)
  static/         the mobile web app (vanilla HTML/CSS/JS, no build step)
tests/            unit + API tests;  tests/e2e = Playwright browser tests
deploy/           install script, Proxmox LXC script, Tailscale serve config
```

---

## 1. Get Alpaca API keys

1. Sign up at <https://app.alpaca.markets>. A paper account is free.
2. Switch to **Paper Trading**, open **API Keys**, and generate a key. Copy the key and the secret.

## 2. Try it on your PC first (optional)

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements-dev.txt
cp .env.example .env              # fill ALPACA_API_KEY, ALPACA_SECRET_KEY, APP_PASSWORD; set COOKIE_SECURE=false
uvicorn app.main:app --reload
```

Then open <http://localhost:8000>.

**Preview the UI without any keys.** This uses a fake broker with sample data, and no orders are sent:

```bash
python -m tests.e2e.serve_demo     # http://127.0.0.1:8765  password: demo
```

## 3. Proxmox: LXC or VM?

Docker works in either one.

| | **LXC** (lighter) | **VM** (most isolated) |
|---|---|---|
| RAM | ~300 MB in use | ~600 MB+ |
| Setup | `deploy/proxmox/create-lxc.sh` does it all | Install Debian/Ubuntu, then Docker |
| Notes | Needs `nesting=1,keyctl=1` (the script sets them) | Proxmox's officially recommended way to run Docker |

The Tailscale container runs in **userspace mode**, so you don't need `/dev/net/tun` passthrough in the LXC.

### Option A: LXC (scripted)

On the **Proxmox host** shell, as root:

```bash
# copy deploy/proxmox/create-lxc.sh to the host, then:
bash create-lxc.sh
# options: CTID=210 STORAGE=local-zfs MEMORY=2048 IP=192.168.1.50/24 GATEWAY=192.168.1.1 bash create-lxc.sh
```

This creates an unprivileged Debian container (2 cores, 1 GB RAM, 8 GB disk, starts on boot) and installs Docker in it.
If something fails halfway, run it again: it continues with the same container. Use `NEW=1` to create a separate one.

### Option B: VM

Create a Debian 12/13 or Ubuntu 24.04 VM (1–2 GB RAM, 10 GB disk), then run the following inside it:
`curl -fsSL https://get.docker.com | sh`.

## 4. Get the code onto the box

Pick one:

```bash
# a) from a git remote (private GitHub/Gitea repo)
git clone <your-repo-url> /opt/cindertick

# b) copy from your PC to the LXC/VM over SSH
scp -r cindertick root@<ip>:/opt/cindertick

# c) from the Proxmox host into an LXC, without SSH (tar it first)
tar czf bot.tgz -C cindertick . && pct push <CTID> bot.tgz /opt/bot.tgz
pct exec <CTID> -- bash -c "mkdir -p /opt/cindertick && tar xzf /opt/bot.tgz -C /opt/cindertick"
```

## 5. Set up Tailscale

1. In the [Tailscale admin console](https://login.tailscale.com/admin/dns), go to **DNS** and turn on **MagicDNS** and
   **HTTPS Certificates**.
2. Go to **Settings → Keys** and generate an **auth key**. It only needs to work once: the device remembers its
   login in `tailscale-state/`, and you can then blank `TS_AUTHKEY` in `.env`.

## 6. Install and start

Inside the LXC/VM:

```bash
cd /opt/cindertick
bash deploy/install.sh        # first run creates .env with a random UI password and prints it
nano .env                     # paste ALPACA_API_KEY, ALPACA_SECRET_KEY, TS_AUTHKEY
bash deploy/install.sh        # builds and starts; prints your https://cindertick.<tailnet>.ts.net URL
```

On your phone, open that URL with the Tailscale app connected. Log in with the password from `.env`, then use
**Share → Add to Home Screen**.

- **Already run Tailscale on the LXC/VM itself?** Use `bash deploy/install.sh host-tailscale`, then
  `sudo tailscale serve --bg 8000`.
- **At home on your LAN?** Use the same `https://` URL. Tailscale connects the two devices directly over the LAN when it
  can. Don't publish port 8000: it is plain HTTP, so your password could be read on the network.

## 7. Running it

- **Update:** run `bash deploy/install.sh` again. It does `git pull` if there's a remote, then rebuilds and restarts.
  It remembers whether you chose `host-tailscale`, so you don't need to repeat that.
  If `cindertick-update` is installed, run `cindertick-update --now` instead. It installs the latest release, and
  `deploy/install.sh` then only rebuilds the release you have.
- **Logs:** `docker logs -f cindertick`
- **Stop:** `docker stop cindertick`. Stop-loss and take-profit orders stay active on Alpaca.
  Automatic updates leave a stopped bot alone until you start it again.
- **Back up:** stop the bot first. The database keeps recent changes in a second file, so copying it while the bot
  runs can give you a broken backup.

  ```bash
  docker stop cindertick
  # as root. umask 077 makes the archive readable by root only.
  (umask 077 && rm -f cindertick-backup.tgz && tar czf cindertick-backup.tgz data .env)
  docker start cindertick
  ```

  `data/` holds your settings and activity log. Add `tailscale-state` to the list to also keep the device's
  Tailscale login. The archive contains your API keys, so store it somewhere private.
  You can also back up the whole CT/VM with Proxmox Backup.

## Going live (real money)

1. Run on paper long enough to trust the strategy and your settings.
2. Generate **live** API keys in Alpaca.
3. Follow steps 1 to 3 of [Changing the Alpaca account](#changing-the-alpaca-account) to leave the paper account tidy.
4. In `.env`, put in the live keys and set `ALPACA_PAPER=false` and `ALLOW_LIVE_TRADING=true`.
   Change `APP_PASSWORD` too, which logs out every device.
5. Restart: `bash deploy/install.sh`. The header badge turns into a red pulsing **LIVE** badge.
6. Auto-trading is paused, because this is a different account. Check your settings, then switch it on in the app.

If only `ALPACA_PAPER=false` is set, the bot refuses to connect.

## Changing the Alpaca account

Finish everything on the old account first. The new keys can't reach it.

1. Pause the bot in the app. It still finishes what it started, so wait a few minutes until the app shows no warnings.
2. Stop it, so that it can't send anything after your check: `docker stop cindertick`.
3. Check the old account at Alpaca:
   - No buy is open, and no market sell is waiting.
   - Every position has the stop-loss you want.
   - Today's filled and partly filled buys all show up, either as a position or as sold. New shares can take a moment
     to appear in the list.

   If something is unfinished, start the bot again with the old keys (`docker start cindertick`), let it finish, and go
   back to step 1.
4. Change the keys in `.env`, and the mode with them:
   - Paper account: `ALPACA_PAPER=true` and `ALLOW_LIVE_TRADING=false`.
   - Live account: `ALPACA_PAPER=false` and `ALLOW_LIVE_TRADING=true`.
5. Devices stay logged in. Change `APP_PASSWORD` too if you want to log them all out, which is a good idea when you go
   live.
6. Run `bash deploy/install.sh`.

If something was left unfinished after all, the Activity tab says so after the change. Put the old keys and the
old mode back to let the bot finish it.

## Tests

```bash
pytest                    # unit + API tests, no network needed
pytest tests/e2e          # Playwright browser tests (iPhone 13 viewport) against the fake broker
pytest tests/e2e --headed # watch them run
```

Before the first e2e run, install the browser once with `python -m playwright install chromium`.
Screenshots of every screen are saved to `test-results/screens/`.
