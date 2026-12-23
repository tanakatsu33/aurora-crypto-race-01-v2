"""Conservative paper-market EMA trader. No credentials or I/O at import time."""
import datetime as dt
import fcntl
from decimal import Decimal, ROUND_DOWN
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.parse
import urllib.request

from bind import API, USER_AGENT

D = Decimal
UTC = dt.timezone.utc
SYMBOLS = ("BTC-USD", "ETH-USD", "SOL-USD")
KRAKEN = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD"}
LOG = logging.getLogger("aurora")
TERMINAL_STATUSES = {"filled", "canceled", "cancelled", "rejected", "expired"}


def decimal_string(value):
    value = D(str(value))
    if not value.is_finite() or value <= 0:
        raise ValueError("Order amounts must be finite and positive")
    return format(value, "f")


def tagged_order_id(commit8, counter):
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise ValueError("RACE_COMMIT8 must be eight lowercase git hex characters")
    if not isinstance(counter, int) or counter < 1:
        raise ValueError("Order counter must be a positive integer")
    return f"mf1.{commit8}.{counter}"


def ema(previous, price, span):
    price = D(str(price))
    return price if previous is None else D(str(previous)) + (price - D(str(previous))) * D(2) / D(span + 1)


def signal(fast, slow):
    if fast > slow * D("1.0005"):
        return "buy"
    if fast < slow:
        return "close"
    return "hold"


def behind_pace(fills, now, start, deadline, target=16):
    if fills >= target or now < start:
        return False
    duration = (deadline - start).total_seconds()
    if duration <= 0:
        raise ValueError("Pacing deadline must follow race start")
    elapsed = min(max((now - start).total_seconds(), 0), duration)
    return fills < target * elapsed / duration


def timestamp(name, default):
    value = dt.datetime.fromisoformat(os.environ.get(name, default).replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError(f"{name} must include a UTC offset")
    return value.astimezone(UTC)


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {
            "counter": 0, "ema": {}, "pace": None}
        if not isinstance(self.data.get("counter"), int) or self.data["counter"] < 0:
            raise ValueError("Corrupt order counter; refusing to reset state")
        self.data.setdefault("pending", None)
        self.lock_stream = None

    def lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_stream = self.path.with_suffix(self.path.suffix + ".lock").open("a")
        try:
            fcntl.flock(self.lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock_stream.close()
            raise RuntimeError("Another bot owns this state file") from None
        # Reload after acquiring the lock, avoiding a stale read during startup.
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
            self.data.setdefault("pending", None)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(self.data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def next_id(self, commit8):
        number = self.data["counter"] + 1
        result = tagged_order_id(commit8, number)
        self.data["counter"] = number
        self.save()  # Reserve BEFORE sending; a failed request must never reuse an ID.
        return result


def public_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                 "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def quote(symbol):
    try:
        response = public_json("https://api.kraken.com/0/public/Ticker?pair=" + KRAKEN[symbol])
        if response.get("error"):
            raise ValueError(str(response["error"]))
        price = D(next(iter(response["result"].values()))["c"][0])
    except Exception:
        LOG.warning("Kraken quote failed for %s; trying Yahoo", symbol, exc_info=True)
        url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol)
        response = public_json(url + "?interval=1m&range=1d")
        price = D(str(response["chart"]["result"][0]["meta"]["regularMarketPrice"]))
    if not price.is_finite() or price <= 0:
        raise ValueError("Invalid market price")
    return price


def rows(response, key):
    if isinstance(response, list):
        return response
    if isinstance(response.get("items"), list):
        return response["items"]
    return response[key]


class Bot:
    def __init__(self):
        self.api = API(os.environ["CT_API_KEY"])
        self.commit = os.environ["RACE_COMMIT8"]
        tagged_order_id(self.commit, 1)
        self.state = State(os.environ.get("BOT_STATE_FILE", "bot-state.json"))
        self.state.lock()
        self.start = timestamp("RACE_START_UTC", "2026-12-22T11:40:00Z")
        self.pace_deadline = timestamp("PACE_DEADLINE_UTC", "2026-12-23T10:30:00Z")
        self.close_at = timestamp("LIQUIDATE_AT_UTC", "2026-12-23T11:15:00Z")
        self.end_at = timestamp("STOP_AT_UTC", "2026-12-23T11:40:00Z")
        self.poll = float(os.environ.get("BOT_POLL_SECONDS", "120"))
        if not self.start < self.pace_deadline < self.close_at < self.end_at or self.poll <= 0:
            raise ValueError("Invalid schedule or poll interval")

    def order(self, symbol, side, *, qty=None, notional=None):
        if self.state.data["pending"]:
            raise RuntimeError("Prior order unresolved; refusing another submission")
        if (qty is None) == (notional is None):
            raise ValueError("Supply exactly one order amount")
        amount = decimal_string(qty if qty is not None else notional)
        payload = {"symbol": symbol, "side": side, "type": "market",
                   "time_in_force": "gtc", "asset_class": "crypto",
                   "client_order_id": self.state.next_id(self.commit),
                   "qty" if qty is not None else "notional": amount}
        # Persist intent before networking. A timeout is not proof of rejection.
        self.state.data["pending"] = payload
        self.state.save()
        result = self.api.order(payload)
        order = result.get("order", result)
        if order.get("client_order_id") != payload["client_order_id"]:
            raise ValueError("Order response did not identify our submitted order")
        if str(order.get("status", "")).lower() in TERMINAL_STATUSES:
            self.state.data["pending"] = None
            self.state.save()
        LOG.info("Order %s %s %s", payload["client_order_id"], side, symbol)
        return result

    def reconcile(self):
        pending = self.state.data["pending"]
        if not pending:
            return True
        query = urllib.parse.urlencode({"client_order_id": pending["client_order_id"]})
        orders = rows(self.api.request("GET", "/orders?" + query), "orders")
        for order in orders:
            if (order.get("client_order_id") == pending["client_order_id"] and
                    str(order.get("status", "")).lower() in TERMINAL_STATUSES):
                self.state.data["pending"] = None
                self.state.save()
                return True
        LOG.error("Unresolved order %s: trading paused; reconcile with venue, do not reset state",
                  pending["client_order_id"])
        return False

    def positions(self):
        return {p["symbol"]: D(str(p["qty"])) for p in rows(
            self.api.request("GET", "/positions"), "positions") if D(str(p["qty"])) != 0}

    def own_fill_count(self):
        prefix = f"mf1.{self.commit}."
        seen, cursors = set(), set()
        path = "/fills"
        for _ in range(100):
            response = self.api.request("GET", path)
            for fill in rows(response, "fills"):
                if str(fill.get("client_order_id", "")).startswith(prefix):
                    identity = fill.get("id", fill.get("fill_id"))
                    if identity is None:
                        raise ValueError("Fill has no stable ID; cannot safely count it")
                    seen.add(str(identity))
            cursor = response.get("next_cursor") if isinstance(response, dict) else None
            if not cursor:
                if isinstance(response, dict) and response.get("has_more"):
                    raise ValueError("Fill pagination has no continuation cursor")
                return len(seen)
            if str(cursor) in cursors:
                raise ValueError("Repeated fill pagination cursor")
            cursors.add(str(cursor))
            path = "/fills?" + urllib.parse.urlencode({"after": cursor})
        raise ValueError("Fill pagination exceeded safety limit")

    def cycle(self, now):
        if not self.reconcile():
            return
        positions = self.positions()
        if now >= self.close_at:
            for symbol, quantity in positions.items():
                self.order(symbol, "sell" if quantity > 0 else "buy", qty=abs(quantity))
            return
        if now < self.start:
            return
        account = self.api.request("GET", "/account")
        equity = D(str(account.get("account", account)["equity"]))
        if not equity.is_finite() or equity <= 0:
            raise ValueError("Invalid equity")
        if "starting_equity" not in self.state.data:
            self.state.data["starting_equity"] = str(equity)
            self.state.save()
        safe = equity >= D(self.state.data["starting_equity"]) * D("0.975")
        pace = self.state.data["pace"]
        # A scheduled close must not depend on a third-party quote succeeding.
        if pace and now.timestamp() >= pace["sell_at"]:
            quantity = positions.get("BTC-USD", D(0))
            if quantity > 0:
                self.order("BTC-USD", "sell", qty=quantity)
            self.state.data["pace"] = None
            self.state.save()
            return
        prices = {s: quote(s) for s in set(SYMBOLS) | set(positions)}
        gross = sum(abs(q) * prices[s] for s, q in positions.items())
        decisions = {}
        for symbol in SYMBOLS:
            previous = self.state.data["ema"].get(symbol, {})
            fast = ema(previous.get("fast"), prices[symbol], 8)
            slow = ema(previous.get("slow"), prices[symbol], 21)
            self.state.data["ema"][symbol] = {"fast": str(fast), "slow": str(slow)}
            decisions[symbol] = signal(fast, slow)
        self.state.save()
        if pace:
            return  # Update signals, but keep pacing isolated from strategy trades.
        try:
            fills = self.own_fill_count()
        except Exception:
            # Broken fill telemetry must not disable ordinary risk-reducing exits.
            LOG.exception("Fill count unavailable; pacing disabled this cycle")
            fills = 16
        if (safe and "BTC-USD" not in positions and
                now + dt.timedelta(minutes=3) < self.close_at and
                behind_pace(fills, now, self.start, self.pace_deadline)):
            amount = min(D(250), equity * D("0.05"), equity * D("0.12") - gross)
            if amount >= D(1):
                # Save the exit plan BEFORE the buy; restart cannot lose its timer.
                self.state.data["pace"] = {"sell_at": now.timestamp() + 180}
                self.state.save()
                self.order("BTC-USD", "buy", notional=amount.quantize(D("0.01"), rounding=ROUND_DOWN))
                return
        for symbol in SYMBOLS:
            decision = decisions[symbol]
            quantity = positions.get(symbol, D(0))
            if decision == "close" and quantity > 0:
                self.order(symbol, "sell", qty=quantity)
            elif decision == "buy" and safe and quantity == 0:
                amount = min(equity * D("0.05"), equity * D("0.12") - gross)
                if amount >= D(1):
                    amount = amount.quantize(D("0.01"), rounding=ROUND_DOWN)
                    self.order(symbol, "buy", notional=amount)
                    gross += amount
            if self.state.data["pending"]:
                break

    def run(self):
        while dt.datetime.now(UTC) < self.end_at:
            try:
                self.cycle(dt.datetime.now(UTC))
            except Exception:
                LOG.exception("Cycle failed; no automatic order retry")
            now = dt.datetime.now(UTC)
            delay = min(self.poll, max(0, (self.end_at - now).total_seconds()))
            for boundary in (self.start, self.close_at):
                if now < boundary:
                    delay = min(delay, (boundary - now).total_seconds())
            pace = self.state.data["pace"]
            if pace:
                delay = min(delay, max(1, pace["sell_at"] - now.timestamp()))
            time.sleep(delay)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Bot().run()


if __name__ == "__main__":
    main()
