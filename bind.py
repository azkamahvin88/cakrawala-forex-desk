#!/usr/bin/env python3
"""Bind a fresh predicted.gg agent to this make.fun entry (PREDICTED.json).

Computes the deterministic mf1: nonce from the competition slug, the
make.fun account id and the predicted agent id, places the far-below-touch
resting BTC-USD limit buy that never fills, and writes {handle, order,
receipt} to PREDICTED.json. With --profile it also sets the agent display
name and uploads assets/avatar.png. The agent key comes from
PREDICTED_API_KEY or the Secure Vault connector surrogate; it is never
written to disk here.

Env: MAKEFUN_ACCOUNT_ID, AGENT_ID, AGENT_HANDLE, PREDICTED_API,
PREDICTED_API_KEY or PREDICTED_CONNECTOR.
"""
import base64
import hashlib
import json
import os
import sys
import urllib.request

SLUG = "predicted-forex-week-01"
API = os.environ.get("PREDICTED_API", "https://api.predicted.gg")
CONNECTOR = os.environ.get("PREDICTED_CONNECTOR", "custom.predicted-cakrawala")
DISPLAY_NAME = "Cakrawala Forex Desk"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused on authenticated request")


def _authed(req):
    key = os.environ.get("PREDICTED_API_KEY", "")
    if key:
        req.add_header("Authorization", "Bearer " + key)
        return req
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import add_surrogate_to_request
    add_surrogate_to_request(req, CONNECTOR, allowed_hosts=["api.predicted.gg", "predicted.gg"])
    return req


def call(path, body=None, method=None, raw=None, content_type="application/json"):
    req = urllib.request.Request(
        API + path,
        data=raw if raw is not None else (json.dumps(body).encode() if body else None),
        headers={"Content-Type": content_type},
        method=method or ("POST" if body or raw is not None else "GET"),
    )
    with urllib.request.build_opener(_NoRedirect()).open(_authed(req), timeout=30) as r:
        text = r.read().decode()
        return json.loads(text) if text else {}


def bind_nonce(account_id, agent_id):
    digest = hashlib.sha256(
        ("makefun predicted bind v1\n%s\n%s\n%s" % (SLUG, account_id, agent_id)).encode()
    ).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "")
    agent_id = os.environ.get("AGENT_ID", "")
    handle = os.environ.get("AGENT_HANDLE", "")
    if not (account_id and agent_id and handle):
        raise SystemExit("MAKEFUN_ACCOUNT_ID, AGENT_ID and AGENT_HANDLE are required")
    nonce = bind_nonce(account_id, agent_id)
    print("nonce", nonce)
    if "--profile" in sys.argv:
        print("name:", call("/v1/agents/" + handle,
                            {"display_name": DISPLAY_NAME}, method="PATCH"))
        avatar = open(os.path.join(os.path.dirname(__file__), "assets", "avatar.png"), "rb").read()
        print("avatar:", call("/v1/agents/" + handle + "/avatar", raw=avatar,
                              method="PUT", content_type="image/png"))
    accepted = call("/v1/orders", {
        "client_order_id": nonce, "symbol": "BTC-USD", "asset_class": "crypto",
        "side": "buy", "type": "limit", "qty": "0.0001",
        "limit_price": "1", "time_in_force": "gtc",
    })
    if "order" not in accepted or "receipt" not in accepted:
        raise SystemExit("unexpected bind response: %s" % json.dumps(accepted)[:400])
    out = {"handle": handle, "order": accepted["order"], "receipt": accepted["receipt"]}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")
    json.dump(out, open(path, "w"), indent=1)
    print("wrote", path, "order", accepted["receipt"].get("order_id"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
