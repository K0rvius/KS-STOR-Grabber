# OVH KS-STOR Auto-Orderer

**Note: This is vibe coded, plsnobully**

A small, single-file Python script that watches OVHcloud Eco for a restock of
one specific server configuration and orders it the moment it appears —
faster than a human refreshing the page. Restocks of popular Eco plans often
sell out in about a minute.

It was built for the **KS-STOR base model** on the Canadian catalogue
(plan `24skstor01-v1`, 16 GB ECC / 4×4 TB SATA + 1×500 GB NVMe), but the
plan, configuration, datacentres, and price cap are constants at the top of
the script and can be retargeted.

## How it works

1. Every 30 seconds it polls OVH's public availability API
   (`GET /dedicated/server/datacenter/availabilities?planCode=...`).
2. It only matches the exact base configuration (by fully-qualified name,
   `BASE_FQN`) in the datacentres listed in `DATACENTERS`.
3. On a hit, it builds a cart through the OVH API: creates and assigns the
   cart, adds the server and its options, sets datacentre/region/OS
   configuration, and fetches the checkout preview.
4. It validates the preview total against a hard price cap
   (`MAX_TOTAL_CAD`, tax included) before doing anything else.
5. In **dry-run mode** (the default) it stops there and sends a Telegram
   message saying it *would* have ordered. In **live mode** it checks out
   with `autoPayWithPreferredPaymentMethod`, so the account's default
   payment method (e.g. PayPal) is charged automatically — no redirect.
6. After a successful live order it records an `ordered` flag in
   `state.json` and will refuse to place a second order until that flag is
   manually cleared.

Notifications go to Telegram: order placed, would-have-ordered (dry-run),
order-attempt failures after stock was seen, and a "still running" heartbeat
every 3 hours (timestamp persisted in `state.json` so restarts don't spam it).

### ⚠️ The `1H-low` gotcha

OVH Eco plans do **not** report a restock as `availability: "available"`.
They report it as **`"1H-low"`**. A checker that only accepts `"available"`
will poll forever and never fire — this exact bug cost two missed restocks
during development. The script accepts both. If you adapt it, test the
in-stock signal, not just the quiet path.

## Safety bounds (hard-coded)

- One plan code, one exact configuration (`BASE_FQN`) — other configs of the
  same plan never trigger an order.
- Quantity 1, **one order maximum** (enforced by the `ordered` flag).
- Total with tax must be ≤ `MAX_TOTAL_CAD` (default $90 CAD) in CAD, or it
  refuses to check out.
- Live ordering requires **both** the `--live` flag **and** a `LIVE` file in
  the script directory. Either one alone stays in dry-run.
- Kill switch: a `STOP` file in the script directory makes it exit at
  startup. Note the `STOP` file is only checked at startup, and the service
  does **not** stop itself after ordering — it keeps polling, but the
  `ordered` flag blocks any second purchase. Stop it with
  `sudo systemctl stop ovh-orderer` when you're done.

## Requirements

- Python 3 (standard library only — no pip installs)
- An OVHcloud account with a **default payment method** set (required for
  auto-pay at checkout)
- OVH API credentials (application key/secret + consumer key) with the
  scopes listed below
- A Telegram bot token and chat ID for notifications
- systemd (optional, for running it as a service)

## Setup

### 1. Get OVH API credentials

Create an application and token at your subsidiary's API console — for the
Canadian catalogue that's <https://ca.api.ovh.com/createToken/>. The token
needs these scopes:

| Method | Path |
|---|---|
| `GET` | `/me` |
| `GET` | `/me/payment/method/*` |
| `POST` | `/order/cart` |
| `POST` | `/order/cart/*/assign` |
| `POST` | `/order/cart/*/eco` |
| `POST` | `/order/cart/*/eco/options` |
| `POST` | `/order/cart/*/item/*/configuration` |
| `GET` | `/order/cart/*/checkout` |
| `POST` | `/order/cart/*/checkout` |

Missing scopes show up as `403`s — `POST /order/cart/*/assign` and `GET /me`
are the easy ones to forget. Give the token a validity long enough to cover
your watch window.

> **Catalogue note:** option codes differ between subsidiaries. The codes in
> the script (`ram-16g-ecc-2133-24skstor01-v1`, etc.) are the **CA**
> catalogue codes; EU-tutorial codes return `400 "Plan code not found"` on
> the CA endpoint. Also, the second KS-STOR listing `24skstor012-v1` exists
> only in the EU catalogue — the CA catalogue has only `24skstor01-v1`.

### 2. Create a Telegram bot

Message [@BotFather](https://t.me/BotFather), run `/newbot`, and save the
token. Then message your new bot once and fetch your chat ID from
`https://api.telegram.org/bot<TOKEN>/getUpdates`.

### 3. Install the script

```bash
mkdir -p ~/ovh-orderer/logs ~/.config/ovh-orderer
cp ovh_orderer.py ~/ovh-orderer/
```

### 4. Create the config file

Credentials live **only** in `~/.config/ovh-orderer/config.json` — never in
the repo, never in the script. Copy `config.example.json` there, fill it in,
and lock it down:

```bash
cp config.example.json ~/.config/ovh-orderer/config.json
chmod 600 ~/.config/ovh-orderer/config.json
# then edit it with your real values
```

```json
{
  "ovh_endpoint": "ca.api.ovh.com",
  "ovh_application_key": "YOUR_APPLICATION_KEY",
  "ovh_application_secret": "YOUR_APPLICATION_SECRET",
  "ovh_consumer_key": "YOUR_CONSUMER_KEY",
  "telegram_bot_token": "YOUR_TELEGRAM_BOT_TOKEN",
  "telegram_chat_id": "YOUR_TELEGRAM_CHAT_ID"
}
```

### 5. Test in dry-run (do not skip this)

```bash
# Verify Telegram works
python3 ~/ovh-orderer/ovh_orderer.py --test-heartbeat

# Verify API auth + cart assign scope (creates an empty cart, orders nothing)
python3 ~/ovh-orderer/ovh_orderer.py --test-assign

# Poll once and exit
python3 ~/ovh-orderer/ovh_orderer.py --once
```

Then let it run in dry-run for a while. If a restock happens, you should get
a "DRY-RUN — would have ordered" Telegram message with the total. That proves
the full path — availability signal, cart build, price check — without
spending anything.

### 6. Run it as a service (dry-run first)

Copy `ovh-orderer.service` to `/etc/systemd/system/`, adjust `User=` and the
paths, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ovh-orderer
journalctl -u ovh-orderer -f
```

The shipped unit includes `--live` in `ExecStart`, but that alone does
nothing — without the `LIVE` file the script logs a warning and stays in
dry-run.

### 7. Go live

Only after dry-run has proven itself:

```bash
touch ~/ovh-orderer/LIVE
sudo systemctl restart ovh-orderer
```

Confirm the startup log line says `live=True` and the next heartbeat says
`Mode: LIVE`. From here, the next matching restock in your datacentres gets
ordered and auto-paid, once.

## Configuration

Constants at the top of `ovh_orderer.py`:

| Constant | Default | Meaning |
|---|---|---|
| `PLAN_CODE` | `24skstor01-v1` | OVH Eco plan to watch |
| `BASE_FQN` | `24skstor01-v1.ram-16g-ecc-2133.hybridsoftraid-4x4000sa-1x500nvme` | Exact configuration that triggers an order |
| `OPTIONS` | RAM, storage, bandwidth codes | Cart options for the CA catalogue |
| `DATACENTERS` | `["bhs"]` | Datacentre codes to accept (e.g. `bhs` Beauharnois, `fra` Frankfurt, `gra` Gravelines) |
| `REGION` | `{"bhs": "canada"}` | Region label per datacentre; anything unlisted defaults to `europe` |
| `MAX_TOTAL_CAD` | `90.00` | Hard cap on checkout total, tax included |
| `POLL_SECONDS` | `30` | Availability poll interval |
| `HEARTBEAT_SECONDS` | `3 * 3600` | Telegram heartbeat interval |

To retarget another plan/datacentre, update `PLAN_CODE`, `BASE_FQN`,
`OPTIONS`, and `DATACENTERS` together — the FQN and option codes must match
your subsidiary's catalogue. Check which datacentres a plan actually exists
in via the availability endpoint before adding one; a code OVH doesn't list
for that plan is a silent no-op.

## Day-to-day operation

- **Logs:** stdout (journald under systemd) and `~/ovh-orderer/logs/orderer.log`.
- **State:** `~/ovh-orderer/state.json` — heartbeat timestamp, last dry-run
  hit, and the `ordered` record after a live purchase.
- **Order again:** clear the `ordered` key from `state.json` (keep a backup),
  confirm scope/cap, restart the service. The one-order cap then applies
  fresh to exactly one new order.
- **Stop:** `sudo systemctl stop ovh-orderer`. To prevent a restart from
  resuming, also remove the `LIVE` file or create the `STOP` file.
- **Heartbeat scope text** is derived from `DATACENTERS`, so it always
  reflects the running config.

## Files

| File | Purpose |
|---|---|
| `ovh_orderer.py` | The whole thing |
| `config.example.json` | Template for `~/.config/ovh-orderer/config.json` |
| `ovh-orderer.service` | systemd unit template |
| `state.json` | Runtime state (created automatically; do not commit) |
| `LIVE` / `STOP` | Live-mode gate / kill switch (do not commit) |
| `logs/orderer.log` | Append-only log (do not commit) |

## Security notes

- Real credentials belong only in `~/.config/ovh-orderer/config.json`
  (mode `0600`) on the host that runs the script. The `.gitignore` in this
  repo blocks `config.json`, `state.json`, `LIVE`, `STOP`, and logs as a
  backstop — but the real rule is: never put a secret in the repo tree.
- The script never prints credential values.
- The OVH token can spend money. Scope it as narrowly as the table above,
  set a sensible expiry, and revoke it when you're done watching.
