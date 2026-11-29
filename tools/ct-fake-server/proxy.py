"""A small forwarding proxy with a leak guard. Needs no root on the device or on this machine.

WHY A PROXY
The Android SDK cannot use an address with a port. Example: proxyDomain "10.0.2.2:8443" becomes
https://10.0.2.2%3A8443/... (the ":" is escaped) and every request fails. Port 443 cannot be
opened without root. So the device is told "send your web traffic through this proxy", and the
app uses a plain name such as b.ctfake.test. For https the device first says

    CONNECT b.ctfake.test:443

and then speaks encrypted bytes. This proxy only decides WHERE those bytes go. It never
decrypts anything.

WHERE TRAFFIC GOES
    host                          goes to            log word
    ----------------------------  -----------------  ---------
    *.ctfake.test                 the fake server    FAKE
    real CleverTap (see below)    the fake server    SINKHOLE   <- the leak guard
    anything else (Google, ...)   the real host      REAL

THE LEAK GUARD
A test run must never reach real CleverTap. Example of how it can happen: an app setting is
lost on the way, so account B has no test address and calls clevertap-prod.com. Without the
guard that request quietly goes to production. With the guard it is caught here, written down
as a leak (the test reads /__witness/leaks), and never leaves this machine.

Turn the guard off with allow_real=True only when a run is MEANT to use real CleverTap.
"""
import socket
import threading
import time
from urllib.parse import urlsplit

from fake_server import FAKE_SUFFIXES, REAL_CLEVERTAP_SUFFIXES, host_matches


def _pump(src, dst):
    """Copies bytes one way until either side closes, then closes both."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Proxy:
    def __init__(self, port, fake_port, witness, on_note, allow_real=False):
        self._fake_port = fake_port
        self._witness = witness
        self._note = on_note
        self._allow_real = allow_real
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("0.0.0.0", port))
        self._sock.listen(128)

    def serve_forever(self):
        while True:
            client, _ = self._sock.accept()
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _route(self, host):
        """Returns (word for the log, address to connect to or None for "the host itself")."""
        fake = ("127.0.0.1", self._fake_port)
        if host_matches(host, FAKE_SUFFIXES):
            return "FAKE", fake
        if host_matches(host, REAL_CLEVERTAP_SUFFIXES) and not self._allow_real:
            return "SINKHOLE", fake
        return "REAL", None

    def _handle(self, client):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(65536)
                if not chunk:
                    return client.close()
                head += chunk
            first = head.split(b"\r\n", 1)[0].decode("latin-1")
            method, target, _ = first.split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                word, address = self._route(host)
                self._note("CONNECT %s -> %s" % (target, word))
                if word == "SINKHOLE":
                    # Written down at once, with the host only. If the app also completes the
                    # encrypted request, the fake server adds a second entry with the account.
                    self._witness.add_leak({"ts": time.time(), "stage": "connect", "host": host,
                                            "account": None, "path": None})
                upstream = socket.create_connection(address or (host, int(port)), timeout=15)
                upstream.settimeout(None)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                rest = head.split(b"\r\n\r\n", 1)[1]
                if rest:
                    upstream.sendall(rest)
            else:
                # Plain http (no encryption). The SDK never uses it; Android's own "am I online"
                # check does. Real CleverTap over plain http is refused outright.
                parts = urlsplit(target)
                host = parts.hostname or ""
                if host_matches(host, REAL_CLEVERTAP_SUFFIXES) and not self._allow_real:
                    self._note("%s %s (plain http) -> REFUSED" % (method, host))
                    self._witness.add_leak({"ts": time.time(), "stage": "plain-http", "host": host,
                                            "account": None, "path": parts.path})
                    client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return client.close()
                self._note("%s %s (plain http) -> REAL" % (method, host))
                upstream = socket.create_connection((host, parts.port or 80), timeout=15)
                upstream.settimeout(None)
                upstream.sendall(head)
            threading.Thread(target=_pump, args=(client, upstream), daemon=True).start()
            _pump(upstream, client)
        except Exception as e:  # one bad connection must never stop the proxy
            self._note("ERROR %r" % (e,))
            try:
                client.close()
            except OSError:
                pass
