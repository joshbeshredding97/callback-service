"""Connect a Polymarket account with a Session Key: a separate signer that can trade but
cannot withdraw.

The wallet owner approves it by signing one message in their own browser wallet, so the
owner's private key and seed phrase never reach this program. The session key is generated
here, kept in a file only this user can read, and never sent to the browser or logged.
"""
import json
import os
import re
import secrets
import time

from .. import config
from .brokers import LiveBroker

ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
LIFETIME = 4_315 * 3600  # the only expiry the relayer accepts (about 180 days)
_pending = {}


class ConnectError(Exception):
    pass


def check_address(value, label="wallet address"):
    value = (value or "").strip()
    if not ADDRESS.match(value) or int(value, 16) == 0:
        raise ConnectError(f"that {label} is not a 0x… address of 40 hex characters")
    return value


def sdk():
    try:
        import polymarket  # noqa: F401
    except ImportError:
        raise ConnectError("live trading needs Python 3.11+ and: "
                           "pip install -r signal_engine/requirements-live.txt") from None


def status():
    """What is connected. Never includes the key."""
    try:
        with open(config.SESSION_FILE) as f:
            s = json.load(f)
        return {"wallet": s["wallet"], "session_address": s["session_address"],
                "expires": s["expires"], "expired": s["expires"] <= time.time()}
    except (OSError, ValueError, KeyError):
        return None


def _save(data):
    fd = os.open(config.SESSION_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600) if hasattr(os, "fchmod") else None
        json.dump(data, f)


def disconnect():
    """Destroys the only copy of the session key."""
    if os.path.exists(config.SESSION_FILE):
        os.remove(config.SESSION_FILE)


def _relayer(method, path, relayer_key=None, owner=None, **kwargs):
    import httpx
    from polymarket.environments import PRODUCTION
    from polymarket._internal.environment import get_environment_config

    headers = kwargs.pop("headers", {})
    if relayer_key:
        headers.update({"RELAYER_API_KEY": relayer_key, "RELAYER_API_KEY_ADDRESS": owner})
    url = get_environment_config(PRODUCTION).relayer_url + path
    resp = httpx.request(method, url, headers=headers, timeout=60, **kwargs)
    if resp.status_code >= 300:
        raise ConnectError(f"Polymarket relayer said {resp.status_code}: {resp.text[:200]}")
    return resp.json()


def prepare(wallet, owner, relayer_key):
    """Build the message the owner must sign to authorize a new trade-only key."""
    sdk()
    from eth_account import Account
    from polymarket.environments import PRODUCTION
    from polymarket._internal.actions.relayer.calls import authorize_session_signer_call
    from polymarket._internal.actions.relayer.signing.deposit_wallet import (
        build_deposit_wallet_typed_data)
    from polymarket._internal.environment import get_environment_config
    from polymarket._internal.wallet import try_classify_wallet_type

    wallet, owner = check_address(wallet), check_address(owner, "owner address")
    if not (relayer_key or "").strip():
        raise ConnectError("a Relayer API key is required (polymarket.com → Settings → API Keys)")
    env = get_environment_config(PRODUCTION)
    kind = try_classify_wallet_type(signer=owner, wallet=wallet, config=env.wallet_derivation)
    if kind != "DEPOSIT_WALLET":
        raise ConnectError(
            "this browser wallet is not the owner of that account" if kind is None else
            f"that account is a legacy {kind} wallet; session keys need a Deposit Wallet")
    session = Account.create()
    valid_until = int(time.time()) + LIFETIME
    call = authorize_session_signer_call(
        wallet_address=wallet, session_signer=session.address, valid_until=valid_until)
    nonce = _relayer("GET", "/v1/account/transactions/params", relayer_key.strip(), owner,
                     params={"address": owner, "type": "WALLET"})["nonce"]
    deadline = int(time.time()) + 600
    typed = build_deposit_wallet_typed_data(
        wallet=wallet, calls=[call], nonce=str(nonce), deadline=str(deadline),
        chain_id=env.chain_id)
    request_id = secrets.token_urlsafe(16)
    _pending.clear()  # one connection attempt at a time
    _pending[request_id] = {
        "wallet": wallet, "owner": owner, "relayer_key": relayer_key.strip(),
        "session": session, "valid_until": valid_until, "nonce": str(nonce),
        "deadline": deadline, "typed": typed}
    return {"id": request_id, "typed_data": as_json(typed), "chain_id": env.chain_id}


def as_json(typed):
    """The same message in the form browser wallets accept (no raw bytes, no big numbers)."""
    message = typed["message"]
    calls = [{"target": c["target"], "value": str(c["value"]), "data": "0x" + c["data"].hex()}
             for c in message["calls"]]
    return dict(typed, message=dict(message, nonce=str(message["nonce"]),
                                    deadline=str(message["deadline"]), calls=calls))


def submit(request_id, signature):
    """Send the owner's approval, wait for it to be confirmed, then keep the session key."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    p = _pending.pop(request_id, None)
    if not p or time.time() > p["deadline"]:
        raise ConnectError("that request expired; start again")
    signer = Account.recover_message(encode_typed_data(full_message=p["typed"]),
                                     signature=signature)
    if signer.lower() != p["owner"].lower():
        raise ConnectError("the signature is not from the account owner")
    session = p["session"]
    record = {"wallet": p["wallet"], "session_address": session.address,
              "private_key": "0x" + bytes(session.key).hex(), "expires": p["valid_until"]}
    sent = _relayer(
        "POST", "/v1/session-signers/authorizations", p["relayer_key"], p["owner"],
        headers={"Idempotency-Key": secrets.token_hex(16)},
        json={"walletAddress": p["wallet"], "sessionSignerAddress": session.address,
              "scopes": ["CLOB"], "validUntil": str(p["valid_until"]), "nonce": p["nonce"],
              "deadline": str(p["deadline"]), "signature": signature})
    _save(record)  # from here on the key may be authorized, so do not lose it
    for _ in range(60):
        state = _relayer("GET", f"/v1/account/transactions/{sent['transactionId']}").get("state")
        if state == "STATE_CONFIRMED":
            return status()
        if state in ("STATE_FAILED", "STATE_INVALID"):
            disconnect()
            raise ConnectError("the authorization transaction failed")
        time.sleep(2)
    raise ConnectError("still waiting for confirmation; try enabling live mode in a few minutes")


def live_broker(ledger):
    """The LiveBroker for the connected account. Raises ConnectError if there is none."""
    sdk()
    from polymarket import SecureClient

    info = status()
    if not info:
        raise ConnectError("no Polymarket account is connected")
    if info["expired"]:
        raise ConnectError("the session key has expired; connect again")
    with open(config.SESSION_FILE) as f:
        key = json.load(f)["private_key"]
    client = SecureClient.create(private_key=key, wallet=info["wallet"])
    return LiveBroker(client, ledger.claimed_order_ids)
