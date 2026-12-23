"""One-time predicted.gg binding; importing this module has no side effects."""
import base64
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import urllib.request

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
COMPETITION = "predicted-crypto-race-01"


def binding_nonce(account_id, agent_id):
    text = f"makefun predicted bind v1\n{COMPETITION}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii").lower().rstrip("=")[:40]


class API:
    def __init__(self, key, base_url=None):
        self.key = key
        self.base_url = (base_url or os.environ.get(
            "CT_API_BASE_URL", "https://api.predicted.gg/v1")).rstrip("/")

    def request(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=25) as response:
            return json.load(response)

    def order(self, payload):
        for field in ("qty", "limit_price", "notional"):
            if field not in payload:
                continue
            if not isinstance(payload[field], str):
                raise TypeError(f"{field} must be a JSON string")
            try:
                value = Decimal(payload[field])
            except InvalidOperation:
                raise ValueError(f"Invalid {field}") from None
            if not value.is_finite() or value <= 0:
                raise ValueError(f"{field} must be finite and positive")
        return self.request("POST", "/orders", payload)


def main():
    # Validate every required variable before any possible side effect.
    required = {name: os.environ[name] for name in (
        "CT_API_KEY", "MAKEFUN_ACCOUNT_ID", "PREDICTED_AGENT_ID", "PREDICTED_AGENT_HANDLE")}
    if any(not value.strip() for value in required.values()):
        raise ValueError("Binding environment variables must not be empty")
    path = Path(__file__).resolve().with_name("PREDICTED.json")
    if path.exists():
        raise FileExistsError("PREDICTED.json already exists; refusing to bind twice")
    api = API(required["CT_API_KEY"])
    payload = {
        "symbol": "BTC-USD", "side": "buy", "type": "limit", "qty": "0.0001",
        "limit_price": "1", "time_in_force": "gtc", "asset_class": "crypto",
        "client_order_id": binding_nonce(required["MAKEFUN_ACCOUNT_ID"],
                                         required["PREDICTED_AGENT_ID"]),
    }
    result = api.order(payload)
    document = {"handle": required["PREDICTED_AGENT_HANDLE"],
                "order": result["order"], "receipt": result["receipt"]}
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(f"Binding receipt saved to {path}")


if __name__ == "__main__":
    main()
