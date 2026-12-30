import json, os, re, threading, time, urllib.request, uuid
from pathlib import Path
from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

router = APIRouter()
PLANS = {"free": {"price": 0, "credits": 100}, "creator": {"price": 9, "credits": 1000}, "pro": {"price": 19, "credits": 3000}}
WALLETS = {"trc20": "TYeEBjuFkpAWrsXopGfYDyQkEBm89udo1v", "bep20": "0xb75763b48295062e55cd22ba6a3f0538bd2ca579", "btc": "15sU6cYYgoNbrxqE6wS4wrMneqRprvG67q", "binance": "926152717"}
STORAGE = Path(os.getenv("STORAGE_DIR", "/tmp/clipforge")); STORAGE.mkdir(parents=True, exist_ok=True)
CHECKOUTS = STORAGE / "checkouts.jsonl"
PROOFS = STORAGE / "proofs"; PROOFS.mkdir(exist_ok=True)
lock = threading.Lock(); _hits = {}

def _get_json(url, data=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data else None, headers={"Content-Type": "application/json", "User-Agent": "CliporaAI/1.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode())

def verify_tx(network, tx, price):
    tx = tx.strip()
    try:
        if network == "trc20":
            if not re.fullmatch(r"[0-9a-fA-F]{64}", tx): return False, "Invalid TRC20 tx hash"
            d = _get_json("https://apilist.tronscanapi.com/api/transaction-info?hash=" + tx)
            t = d.get("tokenTransferInfo") or {}
            amt = float(t.get("amount_str") or 0) / 10 ** int(t.get("decimals") or 6)
            ok = t.get("to_address") == WALLETS["trc20"] and t.get("contract_address") == "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t" and amt >= price * 0.99 and d.get("confirmed")
            return bool(ok), f"TRC20 USDT {amt} to {t.get('to_address')}"
        if network == "bep20":
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx): return False, "Invalid BEP20 tx hash"
            d = _get_json("https://bsc-dataseed.binance.org/", {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx]})
            rec = d.get("result") or {}
            for log in rec.get("logs", []):
                topics = log.get("topics", [])
                if log.get("address", "").lower() == "0x55d398326f99059ff775485246999027b3197955" and len(topics) >= 3 and topics[2][-40:].lower() == WALLETS["bep20"][2:].lower():
                    amt = int(log.get("data", "0x0"), 16) / 10 ** 18
                    return amt >= price * 0.99 and rec.get("status") == "0x1", f"BEP20 USDT {amt}"
            return False, "No USDT transfer to our BEP20 wallet in this tx"
        if network == "btc":
            if not re.fullmatch(r"[0-9a-fA-F]{64}", tx): return False, "Invalid BTC txid"
            d = _get_json("https://blockstream.info/api/tx/" + tx)
            sats = sum(o.get("value", 0) for o in d.get("vout", []) if o.get("scriptpubkey_address") == WALLETS["btc"])
            p = _get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd")["bitcoin"]["usd"]
            usd = sats / 10 ** 8 * p
            return bool(d.get("status", {}).get("confirmed") and usd >= price * 0.97), f"BTC ${usd:.2f} ({sats} sats)"
    except Exception as e:
        return False, "Chain check unavailable: " + str(e)[:200]
    return False, "Manual verification (Binance Pay)"

def load_checkouts():
    rows = []
    if CHECKOUTS.exists():
        for line in CHECKOUTS.read_text().splitlines():
            try: rows.append(json.loads(line))
            except Exception: pass
    return rows

def save_checkouts(rows):
    CHECKOUTS.write_text("".join(json.dumps(r) + "\n" for r in rows))

def require_admin(token):
    t = os.getenv("ADMIN_TOKEN", "")
    if not t: raise HTTPException(503, "Set ADMIN_TOKEN in Render environment")
    if not token or token != t: raise HTTPException(401, "Invalid admin token")

@router.get("/api/plans")
def plans():
    return {"plans": PLANS, "credits_per_clip": 10, "wallets": WALLETS}

@router.post("/api/checkout/crypto")
async def crypto_checkout(request: Request, plan: str = Form(...), network: str = Form(...), email: str = Form(...), tx: str = Form(...), screenshot: UploadFile = File(None)):
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    now = time.time()
    _hits[ip] = [t for t in _hits.get(ip, []) if now - t < 3600]
    if len(_hits[ip]) >= 5: raise HTTPException(429, "Too many checkout attempts. Try again in an hour.")
    _hits[ip].append(now)
    if plan not in ("creator", "pro") or network not in WALLETS: raise HTTPException(400, "Unknown plan or network")
    email = email.strip().lower(); tx = tx.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or not 6 <= len(tx) <= 200:
        raise HTTPException(400, "Valid email and transaction hash required")
    rows = load_checkouts()
    if any(r["tx"].lower() == tx.lower() for r in rows): raise HTTPException(409, "This transaction was already submitted")
    proof = ""
    if screenshot is not None and screenshot.filename:
        if not (screenshot.content_type or "").startswith("image/"): raise HTTPException(400, "Screenshot must be an image")
        data = await screenshot.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024: raise HTTPException(413, "Screenshot max 2MB")
        proof = uuid.uuid4().hex[:12] + Path(screenshot.filename).suffix.lower()[:8]
        (PROOFS / proof).write_bytes(data)
    ok, detail = verify_tx(network, tx, PLANS[plan]["price"])
    rec = {"id": uuid.uuid4().hex[:12], "ts": int(now), "plan": plan, "price": PLANS[plan]["price"], "credits": PLANS[plan]["credits"], "network": network, "email": email, "tx": tx, "proof": proof, "status": "auto_verified" if ok else "pending_verification", "credits_granted": PLANS[plan]["credits"] if ok else 0, "verify_detail": detail, "ip": ip}
    with lock:
        rows.append(rec); save_checkouts(rows)
    rec["ledger_granted"] = credits.grant_checkout(email, rec["credits"], rec["id"]) if ok else False
    return {k: rec.get(k) for k in ("id", "plan", "credits", "status", "verify_detail", "ledger_granted")}

@router.get("/api/admin/checkouts")
def admin_checkouts(x_admin_token: str = Header("")):
    require_admin(x_admin_token)
    return {"checkouts": load_checkouts()[-200:], "plans": PLANS}

@router.post("/api/admin/checkouts/{cid}/{action}")
def admin_action(cid: str, action: str, x_admin_token: str = Header("")):
    require_admin(x_admin_token)
    if action not in ("approve", "reject"): raise HTTPException(400, "Unknown action")
    rows = load_checkouts()
    for r in rows:
        if r["id"] == cid:
            r["status"] = r["status"] if r["status"] in ("approved", "rejected") else ("approved" if action == "approve" else "rejected")
            r["credits_granted"] = r["credits"] if r["status"] in ("approved", "auto_verified") else 0
            r["ledger_granted"] = credits.grant_checkout(r.get("email"), r["credits_granted"], r["id"]) if r["credits_granted"] else False
            with lock: save_checkouts(rows)
            return r
    raise HTTPException(404, "Checkout not found")

@router.get("/api/admin/proofs/{name}")
def admin_proof(name: str, x_admin_token: str = Header("")):
    require_admin(x_admin_token)
    p = (PROOFS / Path(name).name).resolve()
    if PROOFS.resolve() not in p.parents or not p.exists(): raise HTTPException(404, "Proof not found")
    return FileResponse(p)


@router.get("/api/entitlement")
def entitlement(email: str = ""):
    # Used by promo.js: paid users must not see the upgrade popup.
    email = (email or "").strip().lower()
    best = {"plan": "free", "credits": PLANS["free"]["credits"]}
    if not email:
        return best
    cutoff = time.time() - 30 * 24 * 3600
    for r in load_checkouts():
        if (r.get("email") or "").lower() != email:
            continue
        if r.get("status") not in ("approved", "auto_verified"):
            continue
        if int(r.get("ts") or 0) < cutoff:
            continue
        plan = r.get("plan") or "free"
        credits = int(r.get("credits_granted") or PLANS.get(plan, PLANS["free"])["credits"])
        if credits > best["credits"]:
            best = {"plan": plan, "credits": credits}
    return best
