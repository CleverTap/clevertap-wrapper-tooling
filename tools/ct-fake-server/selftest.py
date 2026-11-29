#!/usr/bin/env python3
"""Checks the fake server and proxy themselves. No phone, no internet, a few seconds.

WHY: several repos will use this tool. If a change breaks it, every one of their device tests
breaks in a confusing way. This file fails first, and says what broke.

It starts the tool on its own ports in its own temp folder, plays the part of an SDK, and stops
the tool again. Each line it prints is one fact:

    PASS  a request sent straight to the server is written down under its account
    FAIL  a planned reply goes only to the planned account (expected {'vars': {'price': 99}}, got {})

Run it:  python3 ctfake.py selftest
"""
import http.client
import json
import os
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_PORT = 18443
PROXY_PORT = 18888
ANDROID_HEADER = "X-CleverTap-Account-ID"
IOS_HEADER = "X-CleverTap-Account-Id"


class _Run:
    def __init__(self, folder):
        self.folder = folder
        self.failed = 0
        self.tls = None

    def check(self, what, got, expected):
        if got == expected:
            print("  PASS  %s" % what)
        else:
            print("  FAIL  %s (expected %r, got %r)" % (what, expected, got))
            self.failed += 1

    def ctfake(self, command):
        return subprocess.run([sys.executable, os.path.join(HERE, "ctfake.py"), command, "--dir", self.folder,
                               "--server-port", str(SERVER_PORT), "--proxy-port", str(PROXY_PORT)],
                              capture_output=True, text=True)

    def call(self, method, path, body=None, headers=None, via_proxy_to=None):
        """One https call. Straight to the server, or through the proxy to the host named."""
        if via_proxy_to:
            conn = http.client.HTTPSConnection("127.0.0.1", PROXY_PORT, context=self.tls, timeout=10)
            conn.set_tunnel(via_proxy_to, 443)
        else:
            conn = http.client.HTTPSConnection("localhost", SERVER_PORT, context=self.tls, timeout=10)
        data = json.dumps(body) if body is not None else None
        conn.request(method, path, body=data, headers=headers or {})
        response = conn.getresponse()
        text = response.read().decode()
        marker = response.getheader("X-CT-Fake")
        conn.close()
        return json.loads(text), marker

    def witness(self, name, method="GET", body=None):
        return self.call(method, "/__witness/" + name, body)[0]


class _Echo(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(100)
        self.request.sendall(b"PASSTHROUGH-OK")


def _port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    folder = tempfile.mkdtemp(prefix="ctfake-selftest-")
    run = _Run(folder)
    started = run.ctfake("start")
    print("selftest in %s" % folder)
    if started.returncode != 0:
        print("  FAIL  the tool starts\n" + started.stdout + started.stderr)
        return 1
    try:
        run.tls = ssl.create_default_context(cafile=os.path.join(folder, "certs", "ca.pem"))
        buy = [{"type": "meta"}, {"evtName": "Buy", "type": "event"}]

        print("1. the server writes down what it sees")
        run.call("POST", "/a1?os=Android", buy, {ANDROID_HEADER: "ACC-A"})
        seen = run.witness("requests")
        run.check("a request sent straight to the server is written down under its account",
                  [(r["account"], "Buy" in r["body"]) for r in seen], [("ACC-A", True)])
        run.call("POST", "/a1?os=iOS", buy, {IOS_HEADER: "ACC-B"})
        run.check("the iOS spelling of the account header is read too",
                  [r["account"] for r in run.witness("requests")], ["ACC-A", "ACC-B"])
        run.check("asking for one account gives only that account",
                  [r["account"] for r in run.witness("requests?account=ACC-B")], ["ACC-B"])

        print("2. the proxy sends *.ctfake.test to the fake server")
        answer, marker = run.call("POST", "/a1", buy, {ANDROID_HEADER: "ACC-B"}, via_proxy_to="b.ctfake.test")
        run.check("a request through the proxy is answered by the fake server", marker, "1")
        run.check("and is written down with its host",
                  run.witness("requests")[-1]["host"], "b.ctfake.test")

        print("3. planned replies")
        fetch = [{"evtName": "wzrk_fetch", "evtData": {"t": 4}}]
        run.check("a variables fetch gets a vars object by default (else the SDK waits forever)",
                  run.call("POST", "/a1", fetch, {ANDROID_HEADER: "ACC-A"})[0], {"vars": {}})
        run.witness("reply", "POST", {"account": "ACC-B", "match": "wzrk_fetch", "body": {"vars": {"price": 99}}})
        run.check("a planned reply does not go to another account",
                  run.call("POST", "/a1", fetch, {ANDROID_HEADER: "ACC-A"})[0], {"vars": {}})
        run.check("a planned reply goes to the planned account",
                  run.call("POST", "/a1", fetch, {ANDROID_HEADER: "ACC-B"})[0], {"vars": {"price": 99}})
        run.check("a planned reply is used once only",
                  run.call("POST", "/a1", fetch, {ANDROID_HEADER: "ACC-B"})[0], {"vars": {}})
        run.check("a normal event gets an empty answer",
                  run.call("POST", "/a1", buy, {ANDROID_HEADER: "ACC-B"})[0], {})

        print("4. the leak guard")
        before = len(run.witness("requests"))
        answer, marker = run.call("POST", "/a1", buy, {ANDROID_HEADER: "ACC-B"}, via_proxy_to="eu1.clevertap-prod.com")
        run.check("a request to real CleverTap is answered here, not by CleverTap", marker, "leak")
        leaks = run.witness("leaks")
        run.check("the leak is written down twice: the connection, then the request with its account",
                  [(l["stage"], l["host"], l["account"]) for l in leaks],
                  [("connect", "eu1.clevertap-prod.com", None), ("request", "eu1.clevertap-prod.com", "ACC-B")])
        run.check("a leaked request is NOT in the normal list (so a test counting events sees 0)",
                  len(run.witness("requests")), before)

        print("5. other hosts pass through untouched")
        echo = socketserver.TCPServer(("127.0.0.1", 0), _Echo)
        threading.Thread(target=echo.serve_forever, daemon=True).start()
        with socket.create_connection(("127.0.0.1", PROXY_PORT), timeout=5) as s:
            s.sendall(("CONNECT 127.0.0.1:%d HTTP/1.1\r\n\r\n" % echo.server_address[1]).encode())
            established = s.recv(100).startswith(b"HTTP/1.1 200")
            s.sendall(b"ping")
            reply = s.recv(100)
        echo.shutdown()
        run.check("a host that is neither fake nor CleverTap reaches its real destination",
                  (established, reply), (True, b"PASSTHROUGH-OK"))

        print("6. reset and the kept record")
        lines = [json.loads(l)["kind"] for l in open(os.path.join(folder, "requests.jsonl"))]
        run.check("every request and leak is also kept in requests.jsonl",
                  (lines.count("request"), lines.count("leak")), (before, 2))
        run.witness("reset", "POST")
        run.check("reset forgets everything",
                  run.witness("health"), {"requests": 0, "leaks": 0, "planned": 0, "ok": True})
    finally:
        stopped = run.ctfake("stop")
    print("7. stop")
    run.check("the tool stops", stopped.returncode, 0)
    run.check("and its ports are closed", (_port_open(SERVER_PORT), _port_open(PROXY_PORT)), (False, False))

    print("8. a busy port, and running without the proxy")
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("0.0.0.0", PROXY_PORT))
    blocker.listen(1)
    refused = run.ctfake("start")
    run.check("start refuses, in plain words, when a port is taken",
              (refused.returncode, "port %d is already in use" % PROXY_PORT in refused.stdout), (1, True))
    no_proxy = subprocess.run([sys.executable, os.path.join(HERE, "ctfake.py"), "start", "--dir", folder,
                               "--server-port", str(SERVER_PORT), "--proxy-port", "0"], capture_output=True, text=True)
    run.check("with --proxy-port 0 it starts anyway, without the proxy",
              (no_proxy.returncode, run.witness("health")["ok"] if no_proxy.returncode == 0 else None), (0, True))
    run.ctfake("stop")
    blocker.close()
    run.check("and stops again", _port_open(SERVER_PORT), False)
    print("RESULT: %s" % ("ALL PASS" if run.failed == 0 else "%d FAILED" % run.failed))
    return 1 if run.failed else 0


if __name__ == "__main__":
    sys.exit(main())
