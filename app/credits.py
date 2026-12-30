"""Supabase-backed credit ledger enforcement.

The ledger itself lives in Supabase (see supabase/migrations). This module
only verifies the caller's Supabase access token and calls service-role RPCs
that insert ledger rows atomically, so concurrent jobs cannot double-spend.

Rollout modes (CREDITS_ENFORCEMENT):
  auto (default) enforce when SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY are set
  1 / true / on  always enforce; fail closed (503) when not configured
  0 / false / off never enforce (local development only)
"""
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass


def credits_per_clip():
    return max(1, int(os.getenv("CREDITS_PER_CLIP", "10")))


def free_credits():
    return max(0, int(os.getenv("FREE_CREDITS", "100")))


def _mode():
    return os.getenv("CREDITS_ENFORCEMENT", "auto").strip().lower()


def configured():
    return bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY"))


def enforcement_enabled():
    mode = _mode()
    if mode in ("0", "false", "off", "no"):
        return False
    if mode in ("1", "true", "on", "yes"):
        return True
    return configured()


class CreditError(Exception):
    def __init__(self, status, detail):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


@dataclass
class CreditUser:
    id: str
    email: str


# Tests may inject a fake transport: callable(method, url, headers, body) -> (status, json)
_transport_override = None


def _request(method, url, headers, body=None):
    if _transport_override is not None:
        return _transport_override(method, url, headers, body)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode() or "null"
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode() or "null"
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"message": raw[:200]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CreditError(503, {"code": "credits_unavailable", "message": f"Credit service unavailable: {exc}"})


def _base():
    return os.getenv("SUPABASE_URL", "").rstrip("/")


def _service_key():
    return os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")


def _anon_key():
    return os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or _service_key()


def _require_configured():
    if not configured():
        raise CreditError(503, {"code": "credits_not_configured",
                                "message": "Credits are not configured on the server."})


def verify_user(authorization):
    """Verify a Supabase Bearer token via GoTrue; never trust client-supplied ids."""
    _require_configured()
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise CreditError(401, {"code": "sign_in_required",
                                "message": "Sign in to create clips."})
    status, data = _request("GET", f"{_base()}/auth/v1/user",
                            {"apikey": _anon_key(), "Authorization": f"Bearer {token}"})
    if status != 200 or not isinstance(data, dict) or not data.get("id"):
        raise CreditError(401, {"code": "invalid_session",
                                "message": "Your session has expired. Sign in again."})
    return CreditUser(id=str(data["id"]), email=str(data.get("email") or "").lower())


def _rpc(name, payload):
    _require_configured()
    status, data = _request("POST", f"{_base()}/rest/v1/rpc/{name}",
                            {"apikey": _service_key(),
                             "Authorization": f"Bearer {_service_key()}",
                             "Content-Type": "application/json"}, payload)
    if status >= 400:
        raise CreditError(503, {"code": "credits_unavailable",
                                "message": "Credit ledger request failed.", "supabase_status": status})
    return data


def _as_dict(data):
    if isinstance(data, list):
        return data[0] if data and isinstance(data[0], dict) else {}
    return data if isinstance(data, dict) else {"balance": data}


def grant(user_id, email, amount, reason, idempotency_key, job_id=None):
    return _as_dict(_rpc("grant_credits", {
        "p_user_id": user_id, "p_email": (email or "").lower() or None,
        "p_amount": int(amount), "p_reason": reason,
        "p_idempotency_key": idempotency_key, "p_job_id": job_id}))


def ensure_free_grant(user):
    if free_credits():
        grant(user.id, user.email, free_credits(), "free_grant", f"free:{user.id}")


def balance(user):
    ensure_free_grant(user)
    data = _rpc("credit_balance", {"p_user_id": user.id, "p_email": user.email or None})
    result = _as_dict(data)
    return int(result.get("balance", data if isinstance(data, (int, float)) else 0))


def deduct_for_job(user, clips, job_id):
    """Atomically deduct credits_per_clip * clips. Raises CreditError(402)."""
    clips = max(1, int(clips))
    amount = clips * credits_per_clip()
    ensure_free_grant(user)
    result = _as_dict(_rpc("deduct_credits", {
        "p_user_id": user.id, "p_email": user.email or None,
        "p_amount": amount, "p_job_id": job_id}))
    if not result.get("ok"):
        raise CreditError(402, {"code": "insufficient_credits",
                                "message": "Not enough credits for this job.",
                                "balance": int(result.get("balance", 0)),
                                "required": amount, "clips": clips,
                                "credits_per_clip": credits_per_clip()})
    return {"user_id": user.id, "email": user.email, "clips": clips,
            "credits_charged": amount,
            "balance": int(result.get("balance", 0)),
            "already_charged": bool(result.get("already_charged"))}


def charge_for_job(authorization, clips, job_id):
    """Entry point for job creation. Returns charge dict, or None if disabled."""
    if not enforcement_enabled():
        return None
    user = verify_user(authorization)
    return deduct_for_job(user, clips, job_id)


def refund_charge(charge, job_id):
    """Idempotently refund a charge when its job fails. Best effort."""
    if not charge or not charge.get("credits_charged"):
        return None
    try:
        return grant(charge.get("user_id"), charge.get("email"),
                     charge["credits_charged"], "job_refund",
                     f"refund:{job_id}", job_id=job_id)
    except CreditError:
        return None


def grant_checkout(email, amount, checkout_id):
    """Grant purchased credits by email (checkout may precede sign-in).

    Returns True when the ledger accepted (or already had) the grant.
    Idempotent per checkout, so admin approval retries cannot double-grant.
    """
    if not configured() or not email or not amount:
        return False
    try:
        grant(None, email, int(amount), "checkout", f"checkout:{checkout_id}")
        return True
    except CreditError:
        return False


# --- Owner Pro (Sami) ---
# Server-side only: the email below comes from verify_user(), which validates
# the Supabase access token with Supabase Auth. Client-supplied emails/flags
# are never trusted. Override/extend via OWNER_EMAILS env (comma-separated).
def owner_emails():
    raw = os.environ.get("OWNER_EMAILS", "ow5225015@gmail.com")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}

def is_owner(user):
    return bool(user) and (user.get("email") or "").strip().lower() in owner_emails()

def balance_info(user):
    owner = is_owner(user)
    return {
        "balance": balance(user),
        "email": user.get("email"),
        "owner": owner,
        "unlimited": owner,
        "plan": "owner_pro" if owner else "standard",
        "watermark": not owner,
    }

_charge_for_job_standard = charge_for_job

def charge_for_job(authorization, clips, job_id):
    """Owner Pro: unlimited, zero deduction, no watermark. Others: unchanged enforcement."""
    if authorization:
        try:
            user = verify_user(authorization)
        except CreditError:
            user = None
        if is_owner(user):
            return {
                "user_id": user.get("id"),
                "email": user.get("email"),
                "credits_charged": 0,
                "balance": balance(user),
                "already_charged": False,
                "owner": True,
                "unlimited": True,
                "plan": "owner_pro",
                "watermark": False,
            }
    return _charge_for_job_standard(authorization, clips, job_id)


def _safe_balance(user):
    try:
        return balance(user)
    except Exception:
        return 0

def balance_info(user):
    owner = is_owner(user)
    return {"balance": _safe_balance(user), "email": user.get("email"), "owner": owner, "unlimited": owner, "plan": "owner_pro" if owner else "standard", "watermark": not owner}


# CreditUser is a dataclass (not a dict): correct owner helpers.
def _user_email(user):
    if not user:
        return ""
    return (getattr(user, "email", None) or (user.get("email") if isinstance(user, dict) else "") or "").strip().lower()

def is_owner(user):
    return _user_email(user) in owner_emails()

def balance_info(user):
    owner = is_owner(user)
    return {"balance": _safe_balance(user), "email": _user_email(user), "owner": owner, "unlimited": owner, "plan": "owner_pro" if owner else "standard", "watermark": not owner}

def charge_for_job(authorization, clips, job_id):
    if authorization:
        try:
            user = verify_user(authorization)
        except Exception:
            user = None
        if is_owner(user):
            return {"user_id": getattr(user, "id", None), "email": _user_email(user), "credits_charged": 0, "balance": _safe_balance(user), "already_charged": False, "owner": True, "unlimited": True, "plan": "owner_pro", "watermark": False}
    return _charge_for_job_standard(authorization, clips, job_id)
