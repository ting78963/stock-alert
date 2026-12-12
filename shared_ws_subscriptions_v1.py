"""Connection-local control plane for Fugle shared candles WebSocket.

Calls are serialized by the worker's lifecycle lock. The helper holds no
Runner references and writes no sockets. Subscription IDs are connection-local.
"""
from collections import defaultdict, OrderedDict


class CandleSubscriptions:
    ACK_TIMEOUT = 10
    QUERY_RETRY = 30
    MAX_TOMBSTONES = 4096

    def __init__(self):
        self.reset()

    def reset(self):
        self.wanted = set()
        self.remote = defaultdict(set)
        self.starting = {}
        self.stopping = {}
        self.probe = None
        self.probe_due = 0
        self.dead = OrderedDict()

    def _dispatch(self, symbol, now, send):
        ids = self.remote.get(symbol, ())
        if symbol in self.wanted:
            # Do not replace a subscription while its retirement is uncertain.
            if not ids and symbol not in self.starting:
                self.starting[symbol] = now
                send("subscribe", {"channel": "candles", "symbol": symbol})
            else:
                live = sorted(i for i in ids if (symbol, i) not in self.stopping)
                for i in live[1:]:
                    self.stopping[symbol, i] = now
                    send("unsubscribe", {"id": i})
        else:
            for i in sorted(ids):
                if (symbol, i) not in self.stopping:
                    self.stopping[symbol, i] = now
                    send("unsubscribe", {"id": i})

    def want(self, symbol, now, send):
        self.wanted.add(symbol)
        self._dispatch(symbol, now, send)

    def forget(self, symbol, now, send):
        self.wanted.discard(symbol)
        self._dispatch(symbol, now, send)

    @staticmethod
    def _parse(data, list_only=False):
        if isinstance(data, dict) and not list_only:
            data = [data]
        if not isinstance(data, list):
            return None
        rows = set()
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get("channel"), str):
                return None
            if row["channel"] != "candles":
                continue
            symbol, i = row.get("symbol"), row.get("id")
            if not isinstance(symbol, str) or not symbol or not isinstance(i, str) or not i:
                return None
            rows.add((symbol, i))
        if len({i for _, i in rows}) != len(rows):
            return None
        return rows

    def _drop(self, symbol, i):
        self.dead[symbol, i] = None
        if len(self.dead) > self.MAX_TOMBSTONES:
            self.dead.popitem(last=False)
        ids = self.remote.get(symbol)
        if ids is not None:
            ids.discard(i)
            if not ids:
                del self.remote[symbol]

    def receive(self, event, data, now, send):
        rows = self._parse(data, list_only=event == "subscriptions")
        if rows is None:
            return
        changed = set()
        if event == "subscribed":
            for symbol, i in rows:
                if (symbol, i) in self.dead:
                    continue
                self.starting.pop(symbol, None)
                self.remote[symbol].add(i)
                changed.add(symbol)
        elif event == "unsubscribed":
            for symbol, i in rows:
                if (symbol, i) not in self.stopping:
                    continue
                del self.stopping[symbol, i]
                self._drop(symbol, i)
                changed.add(symbol)
        elif event == "subscriptions" and self.probe is not None:
            start, stop = self.probe
            self.probe = None
            # Resolve only the outstanding generations captured before this probe.
            for symbol, stamp in start.items():
                if self.starting.get(symbol) != stamp:
                    continue
                del self.starting[symbol]
                for s, i in rows:
                    if s == symbol:
                        self.dead.pop((s, i), None)
                        self.remote[s].add(i)
                changed.add(symbol)
            for (symbol, i), stamp in stop.items():
                if self.stopping.get((symbol, i)) != stamp:
                    continue
                if any(other == i and s != symbol for s, other in rows):
                    continue
                if (symbol, i) in rows:
                    self.stopping[symbol, i] = now
                    send("unsubscribe", {"id": i})
                else:
                    del self.stopping[symbol, i]
                    self._drop(symbol, i)
                changed.add(symbol)
        for symbol in sorted(changed):
            self._dispatch(symbol, now, send)

    def maintain(self, now, send):
        # Generic server errors need not identify a request; reconcile on
        # timeout before retrying the exact confirmed retiring subscription.
        if now < self.probe_due:
            return
        if self.probe is None:
            start = {s: t for s, t in self.starting.items() if now - t >= self.ACK_TIMEOUT}
            stop = {k: t for k, t in self.stopping.items() if now - t >= self.ACK_TIMEOUT}
            if not start and not stop:
                return
            self.probe = (start, stop)
        self.probe_due = now + self.QUERY_RETRY
        send("subscriptions", None)
