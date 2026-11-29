"""The fake CleverTap server, and the "witness" that remembers what it saw.

WHY THIS EXISTS
A test must prove where an event really went. Example: the app calls recordEvent("Buy") on
account B. Did the request go to B, to A, twice, or nowhere? The SDK itself tells us: every
request it sends carries the account in a header (Android: X-CleverTap-Account-ID, iOS:
X-CleverTap-Account-Id). So we point the SDK at this server, and this server writes down every
request. The test then asks: "what did you see?"

    working case : one request, account B, body contains "Buy"      -> test passes
    breaking case: the request has account A, or arrives twice,     -> test fails, and the
                   or never arrives                                    list shows exactly why

WHAT IT ANSWERS
Like the real server by default (see default_answer). A test can also plan a reply:
"the next time account B sends a request containing Trigger, answer with this in-app".

THE WITNESS ADDRESSES (same https port as the SDK traffic)
    GET  /__witness/health     is the server up, and how much has it seen
    GET  /__witness/requests   every request seen (add ?account=B for one account)
    GET  /__witness/leaks      every attempt to reach REAL CleverTap (see proxy.py)
    POST /__witness/reply      plan one reply: {"account": "B", "match": "Trigger", "body": {...}}
    POST /__witness/reset      forget everything

Only Python's built-in parts are used, so nothing needs installing.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

# A host under this name is "ours". Example: b.ctfake.test
FAKE_SUFFIXES = ("ctfake.test",)
# Hosts of the REAL CleverTap. A test run must never talk to these.
REAL_CLEVERTAP_SUFFIXES = ("clevertap-prod.com", "wzrkt.com", "clevertap.com")


def host_matches(host, suffixes):
    """True if host is one of the suffixes or sits under one. The port is ignored.

    Example: host_matches("eu1.clevertap-prod.com:443", ("clevertap-prod.com",)) -> True
             host_matches("notclevertap-prod.com", ("clevertap-prod.com",))      -> False
    """
    name = (host or "").rsplit(":", 1)[0] if ":" in (host or "") else (host or "")
    name = name.lower().rstrip(".")
    return any(name == s or name.endswith("." + s) for s in suffixes)


def default_answer(body_text):
    """What the real server sends back when the test planned nothing.

    A variables fetch must get a "vars" object. Proven need: without it the SDK never calls
    back, and fetchVariables() in the app waits forever.

    Example: body has {"evtName": "wzrk_fetch", "evtData": {"t": 4}}  ->  {"vars": {}}
             anything else                                             ->  {}
    """
    try:
        items = json.loads(body_text) if body_text else []
    except ValueError:
        return {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("evtName") != "wzrk_fetch":
            continue
        data = item.get("evtData")
        if isinstance(data, dict) and data.get("t") == 4:
            return {"vars": {}}
    return {}


class Witness:
    """Everything remembered in one place. The server and the proxy share one Witness."""

    def __init__(self, log_path=None):
        self._lock = threading.Lock()
        self._requests = []
        self._leaks = []
        self._planned = []
        self._log_path = log_path

    def _write(self, kind, record):
        if self._log_path:
            with open(self._log_path, "a") as f:
                f.write(json.dumps(dict(record, kind=kind)) + "\n")

    def handle_sdk_request(self, record):
        """Stores one SDK request and returns the JSON to answer with."""
        with self._lock:
            answer = None
            for plan in self._planned:
                if plan["account"] == record["account"] and plan["match"] in record["body"]:
                    answer = plan["body"]
                    plan["times"] -= 1
                    if plan["times"] <= 0:
                        self._planned.remove(plan)
                    record["answered_with"] = sorted(answer.keys())
                    break
            if answer is None:
                answer = default_answer(record["body"])
            self._requests.append(record)
            self._write("request", record)
            return answer

    def add_leak(self, record):
        with self._lock:
            self._leaks.append(record)
            self._write("leak", record)

    def plan(self, plan):
        with self._lock:
            self._planned.append({
                "account": plan["account"],
                "match": plan.get("match", ""),
                "body": plan["body"],
                "times": int(plan.get("times", 1)),
            })
            return len(self._planned)

    def requests(self, account=None):
        with self._lock:
            return [r for r in self._requests if account is None or r["account"] == account]

    def leaks(self):
        with self._lock:
            return list(self._leaks)

    def reset(self):
        with self._lock:
            self._requests.clear()
            self._leaks.clear()
            self._planned.clear()

    def counts(self):
        with self._lock:
            return {"requests": len(self._requests), "leaks": len(self._leaks), "planned": len(self._planned)}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        # The TLS handshake is done here, on this request's own thread. A slow or failing client
        # (for example an app that does not trust the test certificate) cannot block the others.
        self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def _reply(self, payload, status=200, marker="1"):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-CT-Fake", marker)  # lets a test prove the answer came from here
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length).decode("utf-8", "replace") if length else ""

    def _witness_api(self, body):
        witness = self.server.witness
        parts = urlsplit(self.path)
        name = parts.path[len("/__witness/"):].strip("/")
        if name == "health":
            return self._reply(dict(witness.counts(), ok=True))
        if name == "requests":
            account = parse_qs(parts.query).get("account", [None])[0]
            return self._reply(witness.requests(account))
        if name == "leaks":
            return self._reply(witness.leaks())
        if name == "reset":
            witness.reset()
            return self._reply({"ok": True})
        if name == "reply" and self.command == "POST":
            try:
                plan = json.loads(body)
                planned = witness.plan(plan)
            except (ValueError, KeyError, TypeError) as e:
                return self._reply({"ok": False, "error": "a planned reply needs account and body: %r" % (e,)}, 400)
            return self._reply({"ok": True, "planned": planned})
        return self._reply({"ok": False, "error": "unknown witness address: " + parts.path}, 404)

    def _handle(self):
        body = self._body()
        if self.path.startswith("/__witness/"):
            return self._witness_api(body)
        headers = {k: v for k, v in self.headers.items()}
        # Header names are compared in lower case: Android sends "...-ID", iOS sends "...-Id".
        lower = {k.lower(): v for k, v in headers.items()}
        host = lower.get("host", "")
        record = {
            "ts": time.time(),
            "method": self.command,
            "host": host,
            "path": self.path,
            "account": lower.get("x-clevertap-account-id"),
            "headers": headers,
            "body": body,
        }
        if host_matches(host, REAL_CLEVERTAP_SUFFIXES):
            # The app tried to reach REAL CleverTap and the proxy sent it here instead. It is kept
            # apart from the normal list on purpose: a test that counts "Buy from B" must see 0,
            # so a lost server-address setting fails the test instead of hiding.
            record["stage"] = "request"
            self.server.witness.add_leak(record)
            return self._reply({}, marker="leak")
        self._reply(self.server.witness.handle_sdk_request(record))

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port, tls_context, witness, on_note):
        super().__init__(("0.0.0.0", port), _Handler)
        self.tls = tls_context
        self.witness = witness
        self._on_note = on_note

    def handle_error(self, request, client_address):
        # One readable line instead of a stack trace. The usual cause is a TLS handshake that the
        # client gave up on, which means the app does not trust the test certificate.
        import sys
        error = sys.exc_info()[1]
        self._on_note("connection from %s failed: %r (does the app trust the test certificate?)"
                      % (client_address[0], error))
