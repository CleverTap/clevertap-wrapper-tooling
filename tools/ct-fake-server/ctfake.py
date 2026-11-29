#!/usr/bin/env python3
"""ctfake: start and stop the fake CleverTap server and its proxy with one command.

    python3 ctfake.py start      make certificates if needed, start in the background, wait
                                 until it answers, print how to use it
    python3 ctfake.py status     is it running, and how much has it seen
    python3 ctfake.py stop       stop it and check that it is really gone
    python3 ctfake.py selftest   check the tool itself, with no phone (see selftest.py)
    python3 ctfake.py serve      run in this terminal instead of the background (for debugging)

Everything of one run lives in one folder (--dir, default /tmp/ctfake):
    certs/ca.pem      give this to the test app or simulator so it trusts the fake server
    ctfake.pid        which process to stop
    ctfake.log        what the proxy did with each connection, and connection problems
    requests.jsonl    every request and leak, one per line, kept after the run for bug reports

Example of one test run on an Android emulator:
    python3 ctfake.py start
    adb shell settings put global http_proxy 10.0.2.2:8888     # emulator -> this proxy
    ... run the tests; the app uses proxyDomain "b.ctfake.test" ...
    adb shell settings put global http_proxy :0
    python3 ctfake.py stop
"""
import argparse
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _paths(folder):
    return {
        "certs": os.path.join(folder, "certs"),
        "ca": os.path.join(folder, "certs", "ca.pem"),
        "cert": os.path.join(folder, "certs", "server.pem"),
        "key": os.path.join(folder, "certs", "server.key"),
        "pid": os.path.join(folder, "ctfake.pid"),
        "log": os.path.join(folder, "ctfake.log"),
        "requests": os.path.join(folder, "requests.jsonl"),
        "ports": os.path.join(folder, "ports.json"),
    }


def say(text):
    """Prints, and keeps going if nobody is listening (example: "ctfake.py start | head -1").
    The work must finish and the exit code must stay right even when the output is cut off."""
    try:
        print(text, flush=True)
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass


def _port_is_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def _health(ca, server_port):
    """Asks the running server how it is. Returns its answer, or None if nobody answers."""
    context = ssl.create_default_context(cafile=ca)
    # No system proxy here on purpose: this must talk straight to the local server.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open("https://localhost:%d/__witness/health" % server_port, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid(p):
    try:
        return int(open(p["pid"]).read().strip())
    except (OSError, ValueError):
        return None


def serve(args):
    """Runs the fake server and the proxy in this process until it is told to stop."""
    from fake_server import FakeServer, Witness
    from proxy import Proxy

    p = _paths(args.dir)
    lock = threading.Lock()

    def note(line):
        with lock, open(p["log"], "a") as f:
            f.write("%.3f %s\n" % (time.time(), line))

    witness = Witness(log_path=p["requests"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(p["cert"], p["key"])
    server = FakeServer(args.server_port, tls, witness, note)
    if args.proxy_port:
        proxy = Proxy(args.proxy_port, args.server_port, witness, note, allow_real=args.allow_real_clevertap)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    note("started: fake server on %d, proxy %s, real CleverTap %s"
         % (args.server_port, ("on %d" % args.proxy_port) if args.proxy_port else "off",
            "ALLOWED" if args.allow_real_clevertap else "blocked (leak guard on)"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def start(args):
    p = _paths(args.dir)
    os.makedirs(args.dir, exist_ok=True)
    old = _read_pid(p)
    if old and _alive(old):
        say("already running (process %d). Run 'stop' first." % old)
        return 1
    for name, port in (("server", args.server_port), ("proxy", args.proxy_port)):
        if port and not _port_is_free(port):
            hint = " (or --proxy-port 0 to run without the proxy)" if name == "proxy" else ""
            say("cannot start: port %d is already in use by another program. "
                "Pick another with --%s-port%s." % (port, name, hint))
            return 1
    if not os.path.exists(p["ca"]):
        subprocess.run(["bash", os.path.join(HERE, "make_certs.sh"), p["certs"]], check=True,
                       stdout=subprocess.DEVNULL)
    # A fresh run starts with empty records, so an old run can never be mistaken for this one.
    for name in ("log", "requests"):
        if os.path.exists(p[name]):
            os.remove(p[name])
    command = [sys.executable, os.path.abspath(__file__), "serve", "--dir", args.dir,
               "--server-port", str(args.server_port), "--proxy-port", str(args.proxy_port)]
    if args.allow_real_clevertap:
        command.append("--allow-real-clevertap")
    with open(os.path.join(args.dir, "ctfake.out"), "w") as out:
        process = subprocess.Popen(command, stdout=out, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    with open(p["pid"], "w") as f:
        f.write(str(process.pid))
    with open(p["ports"], "w") as f:
        json.dump({"server": args.server_port, "proxy": args.proxy_port}, f)
    for _ in range(100):
        if _health(p["ca"], args.server_port):
            break
        if process.poll() is not None:
            say("failed to start. Output:\n" + open(os.path.join(args.dir, "ctfake.out")).read())
            os.remove(p["pid"])
            return 1
        time.sleep(0.1)
    else:
        say("started but not answering after 10 s. See %s" % os.path.join(args.dir, "ctfake.out"))
        return 1
    say("ctfake is running (process %d)" % process.pid)
    say("  fake server : https://localhost:%d   (Android emulator: https://10.0.2.2:%d)" % (args.server_port, args.server_port))
    if args.proxy_port:
        say("  proxy       : port %d                (Android emulator: 10.0.2.2:%d)" % (args.proxy_port, args.proxy_port))
        say("  real CleverTap: %s" % ("ALLOWED" if args.allow_real_clevertap else "blocked, attempts listed at /__witness/leaks"))
    else:
        say("  proxy       : off (so there is no leak guard in this run)")
    say("  certificate : %s" % p["ca"])
    return 0


def _ports(args, p):
    try:
        return json.load(open(p["ports"]))
    except (OSError, ValueError):
        return {"server": args.server_port, "proxy": args.proxy_port}


def status(args):
    p = _paths(args.dir)
    pid = _read_pid(p)
    if not pid or not _alive(pid):
        say("not running")
        return 1
    health = _health(p["ca"], _ports(args, p)["server"])
    say("running (process %d): %s" % (pid, health if health else "NOT answering"))
    return 0 if health else 1


def stop(args):
    p = _paths(args.dir)
    pid = _read_pid(p)
    if not pid or not _alive(pid):
        say("not running")
        if os.path.exists(p["pid"]):
            os.remove(p["pid"])
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    else:
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.2)
    os.remove(p["pid"])
    gone = not _alive(pid)
    say("stopped" if gone else "could NOT stop process %d" % pid)
    return 0 if gone else 1


def main():
    parser = argparse.ArgumentParser(description="Fake CleverTap server and proxy for device tests.")
    parser.add_argument("command", choices=["start", "stop", "status", "serve", "selftest"])
    parser.add_argument("--dir", default="/tmp/ctfake", help="folder for this run's files (default /tmp/ctfake)")
    parser.add_argument("--server-port", type=int, default=8443)
    parser.add_argument("--proxy-port", type=int, default=8888,
                        help="0 = run without the proxy (enough for the iOS simulator)")
    parser.add_argument("--allow-real-clevertap", action="store_true",
                        help="turn the leak guard off: let traffic to real CleverTap through")
    args = parser.parse_args()
    if args.command == "selftest":
        import selftest
        return selftest.main()
    return {"start": start, "stop": stop, "status": status, "serve": serve}[args.command](args) or 0


if __name__ == "__main__":
    sys.exit(main())
