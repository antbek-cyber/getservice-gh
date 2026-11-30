"""MTN MoMo API client for GetServis.

Collection    = customers pay you (a "request to pay" prompt appears on their phone).
Disbursement  = you pay workers (a "transfer" from your disbursement wallet to theirs).

IMPORTANT: MTN gives Collection and Disbursement separate wallets, separate dashboards and separate
keys. Money collected from customers lands in the COLLECTION wallet; payouts are taken from the
DISBURSEMENT wallet. Ask MTN how (and how fast) funds move between the two, because that decides
whether payouts can be instant.

Environment variables
---------------------
MTN_ENV                     "sandbox" (default) or "live"
MTN_TARGET_ENVIRONMENT      live only: the value MTN gives you for Ghana (expected to be "mtnghana")
MTN_COLLECTION_KEY          Collection product subscription key (Ocp-Apim-Subscription-Key)
MTN_API_USER, MTN_API_KEY   Collection API user and key (the original names are kept)
MTN_DISBURSEMENT_KEY        Disbursement product subscription key
MTN_DISBURSEMENT_USER, MTN_DISBURSEMENT_API_KEY
                            Disbursement API user and key. If unset, MTN_API_USER / MTN_API_KEY are
                            used (fine in the sandbox; live accounts normally have separate ones).
MTN_CALLBACK_URL            optional; defaults to https://<your domain>/momo/callback
"""
import base64
import logging
import os
import re
import threading
import time

import requests

log = logging.getLogger("getservis.momo")

SANDBOX_URL = "https://sandbox.momodeveloper.mtn.com"
LIVE_URL = "https://proxy.momoapi.mtn.com"
TOKEN_SAFETY_SECONDS = 120

_tokens = {}   # product -> (access_token, expires_at)
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Configuration (read from the environment on every call, so changes take effect without edits here)
# ---------------------------------------------------------------------------
def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def _is_set(value):
    return bool(value) and not value.upper().startswith("YOUR_")   # ignore the old placeholder text


def is_sandbox():
    return _env("MTN_ENV", "sandbox").lower() == "sandbox"


def base_url():
    return SANDBOX_URL if is_sandbox() else LIVE_URL


def target_environment():
    return "sandbox" if is_sandbox() else _env("MTN_TARGET_ENVIRONMENT", "mtnghana")


def currency():
    return "EUR" if is_sandbox() else "GHS"   # MTN's sandbox only accepts EUR


def _creds(product):
    """(api_user, api_key, subscription_key) for 'collection' or 'disbursement'."""
    if product == "collection":
        return (_env("MTN_COLLECTION_USER") or _env("MTN_API_USER"),
                _env("MTN_COLLECTION_API_KEY") or _env("MTN_API_KEY"),
                _env("MTN_COLLECTION_KEY"))
    return (_env("MTN_DISBURSEMENT_USER") or _env("MTN_API_USER"),
            _env("MTN_DISBURSEMENT_API_KEY") or _env("MTN_API_KEY"),
            _env("MTN_DISBURSEMENT_KEY"))


def configured(product):
    return all(_is_set(part) for part in _creds(product))


def collection_configured():
    return configured("collection")


def disbursement_configured():
    return configured("disbursement")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def to_msisdn(phone):
    """0241234567 / +233 24 123 4567 -> 233241234567 (the format MTN requires)."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10 and digits.startswith("0"):
        digits = "233" + digits[1:]
    return digits


def valid_phone(phone):
    digits = to_msisdn(phone)
    if is_sandbox():
        return 8 <= len(digits) <= 15   # MTN's sandbox test numbers are not Ghanaian
    return bool(re.fullmatch(r"233\d{9}", digits))


def _amount_str(amount):
    text = f"{float(amount):.2f}"
    return text[:-3] if text.endswith(".00") else text   # 150.00 -> "150", 150.5 -> "150.50"


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _reason_text(reason):
    if isinstance(reason, dict):
        reason = reason.get("code") or reason.get("message")
    return str(reason)[:160] if reason else None


def _error_text(body):
    return _reason_text(body.get("message") or body.get("code") or body.get("error")) if isinstance(body, dict) else None


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------
def get_token(product):
    """A bearer token for the product, cached until shortly before it expires. None if it cannot be had."""
    now = time.time()
    with _lock:
        cached = _tokens.get(product)
        if cached and cached[1] > now:
            return cached[0]
    user, api_key, sub_key = _creds(product)
    if not (user and api_key and sub_key):
        return None
    auth = base64.b64encode(f"{user}:{api_key}".encode()).decode()
    try:
        response = requests.post(
            f"{base_url()}/{product}/token/",   # NB: "disbursement", singular. The plural 404s.
            headers={"Authorization": f"Basic {auth}", "Ocp-Apim-Subscription-Key": sub_key,
                     "X-Target-Environment": target_environment()},
            timeout=15)
    except requests.RequestException:
        log.exception("MoMo %s token request failed", product)
        return None
    if response.status_code != 200:
        log.warning("MoMo %s token refused: HTTP %s %s", product, response.status_code, response.text[:160])
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    token = body.get("access_token")
    if token:
        ttl = int(_to_float(body.get("expires_in")) or 3600)
        with _lock:
            _tokens[product] = (token, now + max(ttl - TOKEN_SAFETY_SECONDS, 30))
    return token


def _call(product, method, path, *, reference_id=None, callback_url=None, json=None):
    """One API call. Returns (http_status, body_dict); (None, {}) if MTN could not be reached."""
    sub_key = _creds(product)[2]
    for attempt in (1, 2):
        token = get_token(product)
        if not token:
            return None, {}
        headers = {"Authorization": f"Bearer {token}", "X-Target-Environment": target_environment(),
                   "Ocp-Apim-Subscription-Key": sub_key}
        if reference_id:
            headers["X-Reference-Id"] = reference_id
        if callback_url:
            headers["X-Callback-Url"] = callback_url
        if json is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = requests.request(method, f"{base_url()}/{product}/v1_0/{path}",
                                        headers=headers, json=json, timeout=20)
        except requests.RequestException:
            log.exception("MoMo %s %s failed", product, path.split("/")[0])
            return None, {}
        if response.status_code == 401 and attempt == 1:   # token expired early or was revoked: get a fresh one
            with _lock:
                _tokens.pop(product, None)
            continue
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}
    return None, {}


def _submission_result(status, body):
    """Turn the answer to a request-to-pay / transfer into ('accepted' | 'rejected' | 'unknown', detail).
    'unknown' means we cannot tell whether MTN got it (timeout, 5xx, duplicate): ask for the status instead."""
    if status == 202:
        return "accepted", None
    if status is None or status >= 500 or status in (409, 429):
        return "unknown", _error_text(body)
    return "rejected", _error_text(body) or f"HTTP {status}"


def _normalize(status, body):
    """MTN's status reply as {state: success|pending|failed|not_found|unknown, reason, amount, ...}."""
    out = {"state": "unknown", "reason": None, "amount": None, "currency": None, "txn_id": None, "external_id": None}
    if status is None or status >= 500:
        return out
    if status == 404:
        out["state"] = "not_found"
        return out
    if status != 200:
        out["reason"] = _error_text(body)
        return out
    raw = str(body.get("status") or "").upper()
    out["state"] = {"SUCCESSFUL": "success", "PENDING": "pending"}.get(raw, "failed" if raw else "unknown")
    out["reason"] = _reason_text(body.get("reason"))
    out["amount"] = _to_float(body.get("amount"))
    out["currency"] = body.get("currency")
    out["txn_id"] = body.get("financialTransactionId")
    out["external_id"] = body.get("externalId")
    return out


# ---------------------------------------------------------------------------
# 1. Collection: the customer pays you
# ---------------------------------------------------------------------------
def request_payment(phone, amount, reference_id, message, callback_url=None):
    """Ask the customer's phone to approve a payment. reference_id must be a fresh UUID.
    Returns ('accepted' | 'rejected' | 'unknown', detail)."""
    status, body = _call("collection", "POST", "requesttopay", reference_id=reference_id,
                         callback_url=callback_url, json={
                             "amount": _amount_str(amount), "currency": currency(),
                             "externalId": reference_id,   # comes back in the callback so we can find the payment
                             "payer": {"partyIdType": "MSISDN", "partyId": to_msisdn(phone)},
                             "payerMessage": message[:160], "payeeNote": message[:160]})
    return _submission_result(status, body)


def payment_status(reference_id):
    """What really happened to a payment. Always ask MTN; never trust a callback's contents."""
    return _normalize(*_call("collection", "GET", f"requesttopay/{reference_id}"))


# ---------------------------------------------------------------------------
# 2. Disbursement: you pay a worker
# ---------------------------------------------------------------------------
def send_money(phone, amount, reference_id, message, callback_url=None):
    """Send money from your disbursement wallet. reference_id must be a fresh UUID.
    Returns ('accepted' | 'rejected' | 'unknown', detail)."""
    status, body = _call("disbursement", "POST", "transfer", reference_id=reference_id,
                         callback_url=callback_url, json={
                             "amount": _amount_str(amount), "currency": currency(), "externalId": reference_id,
                             "payee": {"partyIdType": "MSISDN", "partyId": to_msisdn(phone)},
                             "payerMessage": message[:160], "payeeNote": message[:160]})
    return _submission_result(status, body)


def transfer_status(reference_id):
    return _normalize(*_call("disbursement", "GET", f"transfer/{reference_id}"))


def account_active(phone):
    """Is this an active MTN MoMo wallet? True / False, or None if MTN could not tell us."""
    status, body = _call("disbursement", "GET", f"accountholder/msisdn/{to_msisdn(phone)}/active")
    if status == 200:
        return str(body.get("result")).lower() == "true"
    return None


# ---------------------------------------------------------------------------
# 3. Balances
# ---------------------------------------------------------------------------
def balance(product):
    """(available_balance, currency) of the 'collection' or 'disbursement' wallet; (None, None) if unavailable."""
    status, body = _call(product, "GET", "account/balance")
    if status == 200:
        return _to_float(body.get("availableBalance")), body.get("currency")
    return None, None


if __name__ == "__main__":   # python momo.py  -> quick connection check
    logging.basicConfig(level=logging.INFO)
    for name in ("collection", "disbursement"):
        print(f"{name}: configured={configured(name)}", "balance=", balance(name) if configured(name) else "-")
