# Running the bot 24/7 (without your laptop on)

Pick **one** of the three options below. All of them will let the bot run around the clock. Before you start any of this, **make sure your bot is still set to `TESTNET=true` in `.env`**. Do not move to mainnet until you've watched it run on testnet for at least 2–4 weeks.

---

## Option A — Oracle Cloud Always-Free (recommended, zero cost)

Oracle's "Always Free" tier gives you a legitimately-free ARM VM with 4 CPUs and 24 GB RAM, forever. Massive overkill for this bot, but it's free and doesn't expire.

1. Sign up at https://www.oracle.com/cloud/free/. It does ask for a credit card for verification but it does **not** charge for Always-Free resources. Read the fine print if you're cautious.
2. After signup, go to **Compute → Instances → Create Instance**.
3. Shape: pick **VM.Standard.A1.Flex** (ARM), configure **1 OCPU and 6 GB RAM**. This stays inside the Always-Free limit.
4. Image: **Ubuntu 22.04** or newer.
5. Generate an SSH key pair when prompted and download it. Keep the private key safe.
6. Create the instance and wait until it shows "Running". Note the public IP.
7. From your Mac terminal:

```bash
chmod 600 ~/Downloads/your-key.key
ssh -i ~/Downloads/your-key.key ubuntu@<public-ip>
```

8. On the VM, install Python and Git:

```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git
```

9. Copy the bot to the VM. Easiest way, from your Mac:

```bash
scp -i ~/Downloads/your-key.key -r ~/Desktop/binance-futures-bot ubuntu@<public-ip>:~/
```

10. On the VM, set it up:

```bash
cd ~/binance-futures-bot
rm -rf venv __pycache__
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

11. Edit `.env` on the VM with `nano .env` and paste your testnet API keys (and Telegram keys, if you set them up).

12. Test once:

```bash
python run.py --status
python run.py --once
```

13. Set up `systemd` to run the bot forever and restart on crash (see **"Running as a service"** below).

---

## Option B — Raspberry Pi at home

If you have a Pi (any model from Pi 3 onwards works) you already have a free 24/7 machine.

1. Flash Raspberry Pi OS Lite (64-bit) to an SD card. Use the Pi Imager — enable SSH and Wi-Fi during imaging.
2. Boot the Pi, SSH into it:

```bash
ssh pi@raspberrypi.local
```

3. Same from Oracle option step 8 onwards: install Python, copy the bot, set up venv, edit `.env`, set up systemd.

Pros: no recurring cost, data stays in your house.
Cons: if your home internet or power drops, the bot stops. Add a UPS if you care.

---

## Option C — Cheap VPS ($4–5/mo)

If Oracle is too much setup, any of these work fine:

- **Hetzner Cloud** — €4.15/mo for a solid ARM VM (great value)
- **DigitalOcean** — $4/mo droplet
- **Vultr / Linode** — similar prices

Buy the smallest VM (1 vCPU, 1 GB RAM is plenty), pick Ubuntu 22.04, then follow Oracle steps 7–13.

---

## Pick one of three modes to run

| Mode | Command | What it does |
|---|---|---|
| **A. Signals-only** (recommended for first weeks) | `python run.py --signals-only` | Scans 24/7, sends Telegram alerts, writes signal logs. Never places trades. |
| **B. Web dashboard** | `streamlit run app.py` | Local website showing scan + charts. Read-only. Best paired with A on the same VM. |
| **C. Autonomous trading** | `python run.py` | Places real trades. Only run after you've watched A for 2–4 weeks and the signals look good. |

For your first weeks of testing, run **A + B together** on the same VM. The background scanner does the heavy lifting; the web dashboard reads its output and shows charts.

## Running as a service (any Linux VM)

This makes the bot start on boot and restart if it crashes. Setup below is for the **signals-only** background scanner, which is what you want first. Switch the `ExecStart` line later if you move to autonomous trading.

### 1. Create the scanner service

```bash
sudo nano /etc/systemd/system/futures-scanner.service
```

Paste this (adjust paths if your username isn't `ubuntu`):

```ini
[Unit]
Description=Binance Futures Background Scanner (no trading)
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/binance-futures-bot
ExecStart=/home/ubuntu/binance-futures-bot/venv/bin/python /home/ubuntu/binance-futures-bot/run.py --signals-only
Restart=always
RestartSec=30
StandardOutput=append:/home/ubuntu/binance-futures-bot/scanner.log
StandardError=append:/home/ubuntu/binance-futures-bot/scanner.log

[Install]
WantedBy=multi-user.target
```

### 2. (Optional) Create the dashboard service

If you also want the web dashboard reachable on the VM's IP:

```bash
sudo nano /etc/systemd/system/futures-dashboard.service
```

```ini
[Unit]
Description=Binance Futures Signal Dashboard (Streamlit)
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/binance-futures-bot
ExecStart=/home/ubuntu/binance-futures-bot/venv/bin/streamlit run app.py --server.address 0.0.0.0 --server.port 8501 --server.headless true --browser.gatherUsageStats false
Restart=always
RestartSec=30
StandardOutput=append:/home/ubuntu/binance-futures-bot/dashboard.log
StandardError=append:/home/ubuntu/binance-futures-bot/dashboard.log

[Install]
WantedBy=multi-user.target
```

Then open port 8501 on your cloud firewall (Oracle: Networking → Security Lists; DigitalOcean/Hetzner: Cloud Firewall) — **only from your home IP** if possible. You'll access the dashboard at `http://<vm-public-ip>:8501`.

### 3. Enable and start

```bash
sudo systemctl daemon-reload
sudo systemctl enable futures-scanner futures-dashboard
sudo systemctl start futures-scanner futures-dashboard
```

### 4. Useful commands

```bash
sudo systemctl status futures-scanner       # is the scanner running?
sudo systemctl status futures-dashboard     # is the dashboard running?
sudo systemctl restart futures-scanner      # restart after config change
tail -f ~/binance-futures-bot/scanner.log   # watch live scanner logs
tail -f ~/binance-futures-bot/dashboard.log # watch live dashboard logs
```

### 5. When you eventually want to switch to autonomous trading

Stop the scanner, switch the service file's `ExecStart` to drop `--signals-only`, and reload. **Only do this after you've watched signals for 2–4 weeks and they actually look profitable on paper.**

```bash
sudo systemctl stop futures-scanner
sudo nano /etc/systemd/system/futures-scanner.service   # remove --signals-only
sudo systemctl daemon-reload
sudo systemctl start futures-scanner
```

---

## Monitoring: making your phone the dashboard

SSH-ing into a VM every day to check on a bot is a pain. **Telegram is a better dashboard.** Free, instant, works anywhere.

### Set up Telegram alerts (5 minutes)

1. In Telegram, search for **@BotFather**. Message it `/newbot`, give it a name, and it returns a token that looks like `123456:AA...`. Copy it.
2. Search for **@userinfobot**. Message it anything. It replies with your numeric ID. Copy it.
3. Find your new bot and send it one message (this is required so it can reply to you — Telegram won't let bots message strangers).
4. On your VM, edit `.env` and paste:

```
TELEGRAM_BOT_TOKEN=123456:AA...
TELEGRAM_CHAT_ID=987654321
```

5. Test it:

```bash
cd ~/binance-futures-bot
source venv/bin/activate
python run.py --test-telegram
```

You should get a "test message" ping on your phone.

6. Restart the bot service:

```bash
sudo systemctl restart futuresbot
```

From now on, you'll get Telegram pings for:
- Every trade opened (symbol, side, leverage, entry, SL, TP)
- Emergency position closes (liquidation risk)
- Daily P&L summary (once per UTC day)
- Errors worth your attention

---

## Checking the dashboard manually

Anytime you SSH in, you can see a full report:

```bash
cd ~/binance-futures-bot
source venv/bin/activate
python run.py --report          # one-shot snapshot
python run.py --watch           # refreshes every 30s, Ctrl-C to exit
python run.py --status          # live balance from the exchange
```

The `--report` / `--watch` output reads from `trades.csv` and `snapshots.csv`, which the bot writes to automatically while it runs. Those CSVs are also fine to open in a spreadsheet.

---

## Don't forget

- Keep `.env` off of GitHub. Your `.gitignore` already excludes it.
- If the VM has a firewall, you only need outbound HTTPS open — you don't need any inbound ports.
- Your API key on the VM is now accessible to anyone who gets into the VM. Use an IP-restricted API key, disable withdrawals (mainnet), and use SSH keys instead of passwords. Never paste the key anywhere else.
- If you ever suspect the VM or key is compromised: revoke the API key in Binance, then rotate.
