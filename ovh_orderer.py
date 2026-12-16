#!/usr/bin/env python3
"""
OVH KS-STOR dry-run orderer — knotty-love
- Polls the public OVH availability API for the CA KS-STOR base config only.
- On availability, builds a cart and validates the price, then STOPS before
  checkout in dry-run mode (the default). Nothing is ever ordered in dry-run.
- Live ordering requires BOTH --live on the command line AND the file
  ~/ovh-orderer/LIVE present. Do not create that file without Nate's say-so.
- Hard bounds: plan 24skstor01-v1 only, base FQN only, qty 1, one order max,
  total with tax <= $90 CAD. Kill switch: create ~/ovh-orderer/STOP to stop.
- Telegram notification on: would-have-ordered (dry-run), order placed (live),
  and order-attempt failures after stock is seen.
- Heartbeat: a Telegram "still running" message every 3 hours, persisted in
  state.json so restarts do not spam it.
- Credentials live only in ~/.config/ovh-orderer/config.json (0600), read here.
  This script never prints a credential.
"""
import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

HOME = os.path.expanduser("~")
BASE_DIR = os.path.join(HOME, "ovh-orderer")
CFG_PATH = os.path.join(HOME, ".config", "ovh-orderer", "config.json")
LOG_PATH = os.path.join(BASE_DIR, "logs", "orderer.log")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
STOP_PATH = os.path.join(BASE_DIR, "STOP")
LIVE_PATH = os.path.join(BASE_DIR, "LIVE")

PLAN_CODE = "24skstor01-v1"  # CA catalogue only has this one; 24skstor012-v1 is EU-only
BASE_FQN = "24skstor01-v1.ram-16g-ecc-2133.hybridsoftraid-4x4000sa-1x500nvme"
OPTIONS = [
    # CA catalogue codes for 24skstor01-v1 (verified Dec 10 from the CA eco
    # catalogue — the EU-tutorial codes with -24skstor / -24sk suffixes
    # return 400 "Plan code not found" on the CA endpoint)
    "ram-16g-ecc-2133-24skstor01-v1",
    "hybridsoftraid-4x4000sa-1x500nvme-24skstor01-v1",
    "bandwidth-500-25sk",
]
DATACENTERS = ["bhs"]  # Beauharnois only, reset per Nate Dec 14, 2026
# ("lim" was added briefly the same day, then swapped for "fra": Nate meant
# Frankfurt. OVH lists no Limburg DC for 24skstor01-v1.)
REGION = {"bhs": "canada"}
MAX_TOTAL_CAD = 90.00
POLL_SECONDS = 30
HEARTBEAT_SECONDS = 3 * 3600  # every 3 hours, per Nate Dec 10, 2026


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S %Z')} {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    with open(CFG_PATH) as f:
        return json.load(f)


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE_PATH, "w") as f:
        json.dump(s, f, indent=2)


class OVH:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = f"https://{cfg['ovh_endpoint']}/1.0"

    def call(self, method, path, body=None):
        url = self.base + path
        body_str = json.dumps(body) if body is not None else ""
        ts = str(int(time.time()))
        sig_src = "+".join([
            self.cfg["ovh_application_secret"], self.cfg["ovh_consumer_key"],
            method, url, body_str, ts,
        ])
        sig = "$1$" + hashlib.sha1(sig_src.encode()).hexdigest()
        req = urllib.request.Request(
            url, data=body_str.encode() if body_str else None, method=method)
        for k, v in [
            ("X-Ovh-Application", self.cfg["ovh_application_key"]),
            ("X-Ovh-Consumer", self.cfg["ovh_consumer_key"]),
            ("X-Ovh-Timestamp", ts),
            ("X-Ovh-Signature", sig),
            ("Content-Type", "application/json"),
        ]:
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except Exception:
                return e.code, {"error": "unparsable body"}

    def public_get(self, url):
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read())


def telegram(cfg, text):
    payload = json.dumps(
        {"chat_id": cfg["telegram_chat_id"], "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage",
        data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
        return bool(d.get("ok"))
    except Exception as e:
        log(f"Telegram send failed: {e}")
        return False


def maybe_heartbeat(cfg, live, force=False, last_available=None):
    state = load_state()
    now = time.time()
    if not force and now - float(state.get("last_heartbeat", 0)) < HEARTBEAT_SECONDS:
        return False
    scope = ", ".join(dc.upper() for dc in DATACENTERS)
    stock_note = ("stock in " + ",".join(last_available)
                  if last_available else f"no stock in {scope}")
    msg = (f"OVH KS-STOR orderer heartbeat — still running\n"
           f"Mode: {'LIVE' if live else 'dry-run'}\n"
           f"Scope: {scope}, base 4x4TB (16G ECC)\n"
           f"Last check: {time.strftime('%Y-%m-%d %H:%M:%S %Z')} — {stock_note}\n"
           f"Next heartbeat in 3 hours.")
    if telegram(cfg, msg):
        state["last_heartbeat"] = now
        save_state(state)
        log("heartbeat sent")
        return True
    log("heartbeat send failed")
    return False


def check_availability(ovh):
    """Return list of datacentres where the base config is available.
    NOTE: OVH Eco plans report a restock as availability "1H-low", never
    "available" — verified Dec 10, 2026, when the BHS restock showed 1H-low
    on both the tracker and the API while this check (== "available") saw
    nothing. Treat 1H-low as in stock."""
    url = (f"{ovh.base}/dedicated/server/datacenter/availabilities"
           f"?planCode={PLAN_CODE}")
    items = ovh.public_get(url)
    found = []
    for it in items:
        if it.get("fqn") != BASE_FQN:
            continue
        for d in it.get("datacenters", []):
            if d.get("datacenter") in DATACENTERS and d.get("availability") in ("available", "1H-low"):
                found.append(d["datacenter"])
    return found


def build_cart(ovh, datacenter):
    """Create + assign cart, add server + options + configuration.
    Returns (cart_id, checkout_dict) or raises RuntimeError on any failure.
    Does NOT check out."""
    st, cart = ovh.call("POST", "/order/cart",
                        {"ovhSubsidiary": "CA", "description": "KS-STOR dry-run"})
    if st != 200 or not cart.get("cartId"):
        raise RuntimeError(f"cart create failed {st}: {cart}")
    cart_id = cart["cartId"]
    log(f"cart created {cart_id}")

    st, res = ovh.call("POST", f"/order/cart/{cart_id}/assign")
    if st != 200:
        raise RuntimeError(f"cart assign failed {st}: {res} — token scope missing POST /order/cart/*/assign?")

    st, item = ovh.call("POST", f"/order/cart/{cart_id}/eco", {
        "duration": "P1M", "planCode": PLAN_CODE,
        "pricingMode": "default", "quantity": 1})
    if st != 200 or not item.get("itemId"):
        raise RuntimeError(f"add eco item failed {st}: {item}")
    item_id = item["itemId"]
    log(f"eco item added itemId={item_id}")

    for opt in OPTIONS:
        st, res = ovh.call("POST", f"/order/cart/{cart_id}/eco/options", {
            "duration": "P1M", "itemId": item_id, "planCode": opt,
            "pricingMode": "default", "quantity": 1})
        if st != 200:
            raise RuntimeError(f"add option {opt} failed {st}: {res}")

    region = REGION.get(datacenter, "europe")
    for label, value in [
        ("dedicated_datacenter", datacenter),
        ("region", region),
        ("dedicated_os", "none_64.en"),
    ]:
        st, res = ovh.call("POST", f"/order/cart/{cart_id}/item/{item_id}/configuration",
                           {"label": label, "value": value})
        if st != 200:
            raise RuntimeError(f"set {label}={value} failed {st}: {res}")

    st, checkout = ovh.call("GET", f"/order/cart/{cart_id}/checkout")
    if st != 200:
        raise RuntimeError(f"checkout preview failed {st}: {checkout}")
    return cart_id, checkout


def price_ok(checkout):
    try:
        prices = checkout["prices"]
        total = float(prices["withTax"]["value"])
        currency = prices["withTax"]["currencyCode"]
    except Exception:
        return False, None, None
    return (currency == "CAD" and total <= MAX_TOTAL_CAD), total, currency


def attempt_order(ovh, cfg, datacenter, live):
    state = load_state()
    if state.get("ordered"):
        log("already ordered once — refusing a second order")
        return False
    log(f"stock seen in {datacenter} — building cart")
    try:
        cart_id, checkout = build_cart(ovh, datacenter)
    except RuntimeError as e:
        log(f"order attempt failed: {e}")
        telegram(cfg, f"OVH KS-STOR: stock seen in {datacenter.upper()}, but the order attempt failed:\n{e}\nNo order was placed.")
        return False
    ok, total, currency = price_ok(checkout)
    log(f"checkout preview: total={total} {currency} price_ok={ok}")
    if not ok:
        log("price check failed — refusing to check out")
        telegram(cfg, f"OVH KS-STOR: stock in {datacenter.upper()}, but price check failed (total {total} {currency}, cap ${MAX_TOTAL_CAD:.2f} CAD). No order placed.")
        return False
    if not live:
        msg = (f"DRY-RUN — would have ordered KS-STOR\n"
               f"Datacentre: {datacenter.upper()}\n"
               f"Plan: {PLAN_CODE} (base 4x4TB, 16G ECC)\n"
               f"Total: {total} {currency}\n"
               f"Cart: {cart_id}\n"
               f"No order was placed (dry-run mode).")
        log("DRY-RUN: would have ordered — stopping before checkout")
        telegram(cfg, msg)
        state["last_would_order"] = {"dc": datacenter, "total": total, "cart": cart_id, "at": time.time()}
        save_state(state)
        return True
    # LIVE — only reached with --live AND LIVE file present
    st, res = ovh.call("POST", f"/order/cart/{cart_id}/checkout", {
        "autoPayWithPreferredPaymentMethod": True,
        "waiveRetractationPeriod": False})
    if st != 200 or not res.get("orderId"):
        log(f"live checkout failed {st}: {res}")
        telegram(cfg, f"OVH KS-STOR: live checkout failed in {datacenter.upper()} ({st}). Check your OVH account before retrying — the order may have been created.")
        return False
    order_id = res["orderId"]
    log(f"LIVE ORDER PLACED orderId={order_id} dc={datacenter} total={total} {currency}")
    telegram(cfg, f"OVH KS-STOR ORDER PLACED\nDatacentre: {datacenter.upper()}\nPlan: {PLAN_CODE} (base 4x4TB, 16G ECC)\nTotal: {total} {currency}\nOrder ID: {order_id}")
    state["ordered"] = {"dc": datacenter, "total": total, "orderId": order_id, "at": time.time()}
    save_state(state)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    ap.add_argument("--test-assign", action="store_true",
                    help="create a cart and try assign only; no item, no order")
    ap.add_argument("--test-heartbeat", action="store_true",
                    help="send one heartbeat Telegram message now and exit")
    ap.add_argument("--live", action="store_true",
                    help="allow live checkout (also requires ~/ovh-orderer/LIVE file)")
    args = ap.parse_args()

    if os.path.exists(STOP_PATH):
        log("STOP file present — exiting")
        return 0
    cfg = load_config()
    ovh = OVH(cfg)
    live = bool(args.live and os.path.exists(LIVE_PATH))
    if args.live and not live:
        log("WARNING: --live given but LIVE file missing — staying in dry-run")
    log(f"starting (live={live}, plan={PLAN_CODE}, fqn={BASE_FQN})")

    if args.test_heartbeat:
        ok = maybe_heartbeat(cfg, live, force=True)
        print(f"heartbeat: {'sent' if ok else 'failed'}")
        return 0 if ok else 1

    if args.test_assign:
        st, cart = ovh.call("POST", "/order/cart",
                            {"ovhSubsidiary": "CA", "description": "assign test - no order"})
        print(f"cart create: {st} cartId={cart.get('cartId') if isinstance(cart, dict) else cart}")
        if st != 200:
            return 1
        st2, res = ovh.call("POST", f"/order/cart/{cart['cartId']}/assign")
        print(f"cart assign: {st2} {res}")
        return 0 if st2 == 200 else 1

    while True:
        try:
            available = check_availability(ovh)
        except Exception as e:
            log(f"availability check failed: {e}")
            available = []
        if available:
            log(f"available in: {available}")
            for dc in available:
                attempt_order(ovh, cfg, dc, live)
                break  # one attempt per poll; state prevents repeats
        else:
            log("no base-model stock anywhere")
        maybe_heartbeat(cfg, live, last_available=available)
        if args.once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
