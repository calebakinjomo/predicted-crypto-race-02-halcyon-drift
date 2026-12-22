"""Bind-by-receipt helper for predicted-crypto-race-02 (Python 3.13, stdlib only).

Computes the deterministic bind nonce, places one far-below-touch resting
limit buy on predicted.gg, and writes PREDICTED.json at the repository root.
Run once, from the repo root, after minting a fresh agent (created at or after
the competition open) and before submitting.

Required environment:
  CT_API_KEY              API key for the fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID      Your make.fun account id
  PREDICTED_AGENT_ID      The fresh agent id (agt_...)
  PREDICTED_AGENT_HANDLE  The fresh agent handle
Optional:
  PREDICTED_API_URL / CT_API_URL   Base URL, default https://api.predicted.gg
  BIND_SYMBOL             Default "BTC-USD"
  BIND_LIMIT_PRICE        Default "1" (far below touch; never fills)
  BIND_QTY                Default "0.0001"
  PREDICTED_OUT           Output path, default ./PREDICTED.json

Never commit keys: this script reads CT_API_KEY from the environment only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SLUG = "predicted-crypto-race-02"


def bind_nonce(account_id: str, agent_id: str) -> str:
    """44-char nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = (
        f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    ).encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def must_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def post_order(base_url: str, api_key: str, payload: dict) -> dict:
    req = Request(
        f"{base_url.rstrip('/')}/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} POST /v1/orders: {body[:400]}") from exc


def main() -> int:
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    api_key = must_env("CT_API_KEY")
    account_id = must_env("MAKEFUN_ACCOUNT_ID")
    agent_id = must_env("PREDICTED_AGENT_ID")
    handle = must_env("PREDICTED_AGENT_HANDLE")
    symbol = os.environ.get("BIND_SYMBOL", "BTC-USD").strip() or "BTC-USD"
    limit_price = os.environ.get("BIND_LIMIT_PRICE", "1").strip() or "1"
    qty = os.environ.get("BIND_QTY", "0.0001").strip() or "0.0001"
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json"))

    nonce = bind_nonce(account_id, agent_id)
    accepted = post_order(base_url, api_key, {
        "client_order_id": nonce,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": qty,
        "limit_price": limit_price,
        "time_in_force": "gtc",
    })
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("unexpected POST /v1/orders response: expected {order, receipt}")
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote bind receipt for @{handle} ({nonce}) to {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - surface the failure plainly
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
