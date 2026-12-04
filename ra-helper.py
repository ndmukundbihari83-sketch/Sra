#!/usr/bin/env python3
"""OTSuraksha remote-access helper.

Run this on YOUR computer while a remote-access session is approved. It opens local addresses and forwards what you connect to
them, through OTSuraksha Central and the site sensor, to the approved device only. Nothing here needs installing (Python 3 only).

  Windows : double-click this file, or:  py ra-helper.py
  Then use the DEVICE'S OWN ADDRESS in your program - nothing else to type:
      Remote Desktop to the device address   |   Studio 5000 / RSLinx: add the PLC's real IP (TCP and UDP 44818 are both carried)
  The helper makes your computer answer for that one address while it runs (it needs administrator rights once; Windows asks)
  and removes it again when it stops. If that is not possible it falls back to 127.0.0.2.

It stops by itself when the session ends. Press Ctrl+C to stop sooner.
"""
import atexit, ctypes, http.client, json, os, platform, queue, socket, ssl, struct, subprocess, sys, threading, time, urllib.parse

_RAW = r'''__CONFIG__'''
CONFIG = None if _RAW.strip() == "__" + "CONFIG" + "__" else json.loads(_RAW)      # empty in the ready-made program: the session file (.otsra) is read instead


def load_trailer():
    """ready-made program downloaded from Central: this session's details are appended to the program file itself."""
    try:
        f = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
        with open(f, "rb") as h:
            h.seek(0, 2)
            n = h.tell()
            h.seek(max(0, n - 8192))
            t = h.read()
        i, j = t.rfind(b"\n#OTSRA#"), t.rfind(b"#OTSRA-END#")
        if i >= 0 and j > i:
            c = json.loads(t[i + 8:j].decode("utf-8"))
            if c.get("token") and c.get("ip") and c.get("expires", 0) > time.time():
                return c
    except Exception:
        pass
    return None


def load_session_file():
    """ra-helper.exe: the session details come in a small file downloaded from Central (otsuraksha-RA-xxxxx.otsra): next to the program, in Downloads, or given on the command line."""
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cands = [a for a in args if os.path.isfile(a)]
    if not cands:
        here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
        for d in (os.getcwd(), here, os.path.join(os.path.expanduser("~"), "Downloads")):
            try:
                cands += [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".otsra")]
            except Exception:
                pass
        cands.sort(key=lambda f: os.path.getmtime(f), reverse=True)
    for f in cands:
        try:
            c = json.load(open(f, encoding="utf-8"))
            if c.get("token") and c.get("ip") and c.get("expires", 0) > time.time():
                return c
        except Exception:
            pass
    return None


class Link:
    """One keep-alive HTTPS connection to central (one per direction per forwarded connection)."""
    def __init__(self):
        u = urllib.parse.urlparse(CONFIG["url"])
        self.tls = u.scheme == "https"
        self.host, self.port = u.hostname, u.port or (443 if self.tls else 80)
        self.base = u.path.rstrip("/")
        self.c = None

    def req(self, method, path, body=None, timeout=40):
        for attempt in (0, 1):
            try:
                if self.c is None:
                    self.c = (http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=ssl.create_default_context())
                              if self.tls else http.client.HTTPConnection(self.host, self.port, timeout=timeout))
                self.c.timeout = timeout
                if self.c.sock:
                    self.c.sock.settimeout(timeout)
                self.c.request(method, self.base + path, body=body, headers={
                    "Authorization": "Bearer " + CONFIG["token"], "Content-Type": "application/octet-stream", "Connection": "keep-alive"})
                r = self.c.getresponse()
                data = r.read()
                return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data
            except Exception:
                try:
                    self.c.close()
                except Exception:
                    pass
                self.c = None
                if attempt:
                    raise
        return 0, {}, b""


def log(m):
    print(time.strftime("%H:%M:%S ") + m, flush=True)


def forward(sock, port):
    up, down = Link(), Link()
    try:
        st, _h, d = up.req("POST", "/api/ra/h/open?port=%d" % port, b"")
        if st != 200:
            log("central refused the connection (%s): %s" % (st, d[:200].decode("utf-8", "replace")))
            return
        ch = json.loads(d)["ch"]
    except Exception as e:
        log("cannot reach central: %s" % e)
        return
    done = threading.Event()

    def pump_up():
        try:
            while not done.is_set():
                b = sock.recv(32768)
                if not b:
                    break
                while True:
                    st, _h, _d = up.req("POST", "/api/ra/h/send?ch=" + ch, b)
                    if st == 200:
                        break
                    if st == 429:
                        time.sleep(0.05)
                        continue
                    raise IOError("send failed (%s)" % st)
        except Exception:
            pass
        finally:
            done.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

    t = threading.Thread(target=pump_up, daemon=True)
    t.start()
    try:
        while not done.is_set():
            st, h, d = down.req("GET", "/api/ra/h/recv?ch=%s&wait=20" % ch, timeout=45)
            if st == 200 and d:
                sock.sendall(d)
            if st >= 400 or h.get("x-closed"):
                if h.get("x-error"):
                    log("the sensor could not reach the device: " + urllib.parse.unquote(h["x-error"]))
                break
    except Exception:
        pass
    finally:
        done.set()
        try:
            up.req("POST", "/api/ra/h/close?ch=" + ch, b"")
        except Exception:
            pass
        try:
            sock.shutdown(socket.SHUT_RDWR)      # wakes the other thread that is waiting in recv()
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass


def listen(bind, port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((bind, port))
    except OSError as e:
        log("cannot listen on %s:%d (%s). Is another program using it? Use --bind to pick another local address." % (bind, port, e))
        return False
    s.listen(16)
    log("ready: connect to %s port %d  ->  %s" % (bind, port, CONFIG["ip"]))

    def loop():
        while True:
            c, _a = s.accept()
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=forward, args=(c, port), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return True


def udp_listen(bind, port):
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        u.bind((bind, port))
    except OSError as e:
        log("cannot listen on UDP %s:%d (%s) - the PLC will not be found by browsing, but TCP still works" % (bind, port, e))
        return False
    log("ready: UDP %s port %d  ->  %s" % (bind, port, CONFIG["ip"]))
    chans = {}
    lock = threading.Lock()

    def start(addr):
        up, down = Link(), Link()
        st, _h, d = up.req("POST", "/api/ra/h/open?port=%d&proto=udp" % port, b"")
        if st != 200:
            log("central refused the UDP channel (%s)" % st)
            return None
        ch = json.loads(d)["ch"]
        q = queue.Queue()
        state = {"last": time.time(), "q": q}

        def sender():
            try:
                while time.time() - state["last"] < 120:
                    try:
                        b = q.get(timeout=2)
                    except queue.Empty:
                        continue
                    up.req("POST", "/api/ra/h/send?ch=" + ch, b)
            except Exception:
                pass
            state["last"] = 0

        def receiver():
            buf = b""
            try:
                while state["last"] != 0 and time.time() - state["last"] < 120:
                    st, h, d = down.req("GET", "/api/ra/h/recv?ch=%s&wait=5" % ch, timeout=30)
                    if st >= 400 or h.get("x-closed"):
                        break
                    buf += d
                    while len(buf) >= 2:
                        n = struct.unpack(">H", buf[:2])[0]
                        if len(buf) < 2 + n:
                            break
                        u.sendto(buf[2:2 + n], addr)
                        buf = buf[2 + n:]
                        state["last"] = time.time()
            except Exception:
                pass
            try:
                up.req("POST", "/api/ra/h/close?ch=" + ch, b"")
            except Exception:
                pass
            with lock:
                chans.pop(addr, None)
        threading.Thread(target=sender, daemon=True).start()
        threading.Thread(target=receiver, daemon=True).start()
        return state

    def loop():
        while True:
            try:
                data, addr = u.recvfrom(65535)
            except OSError:
                continue
            with lock:
                st = chans.get(addr)
                if st is None or st["last"] == 0:
                    st = chans[addr] = start(addr)
            if st:
                st["last"] = time.time()
                st["q"].put(struct.pack(">H", len(data)) + data)
    threading.Thread(target=loop, daemon=True).start()
    return True


def is_local(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((ip, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


def is_admin():
    try:
        if os.name == "nt":
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


def alias(ip, add):
    """Make this computer answer for the device address (loopback only: nothing is announced on any network)."""
    sysn = platform.system()
    if sysn == "Windows":
        c = ["netsh", "interface", "ipv4", "add" if add else "delete", "address", "Loopback Pseudo-Interface 1", ip] + (["255.255.255.255"] if add else [])
    elif sysn == "Darwin":
        c = ["ifconfig", "lo0", "alias" if add else "-alias", ip]
    else:
        c = ["ip", "addr", "add" if add else "del", ip + "/32", "dev", "lo"]
    try:
        r = subprocess.run(c, capture_output=True, text=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def main():
    global CONFIG
    if CONFIG is None:
        CONFIG = load_trailer() or load_session_file()
        if CONFIG is None:
            print("This program has no active session in it (the session may have ended). Download it again from Central: Remote access > your approved session > 'Download for Windows (.exe)'.")
            input("Press Enter to close")
            return
    bind = CONFIG.get("bind") or "real"
    if "--bind" in sys.argv:
        bind = sys.argv[sys.argv.index("--bind") + 1]
    log("OTSuraksha remote access: %s  (device %s)" % (CONFIG.get("name", ""), CONFIG["ip"]))
    log("this session ends at %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(CONFIG["expires"])))
    if bind == "real":
        ip = CONFIG["ip"]
        if is_local(ip):
            log("this computer already has the address %s (it is on that network, or an earlier run left it): using it" % ip)
            bind = ip
        else:
            if os.name == "nt" and not is_admin() and "--noelev" not in sys.argv:
                log("asking Windows for administrator rights (needed once to answer for %s) ..." % ip)
                try:
                    a = (sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv) + ["--noelev"]
                    if ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, " ".join('"%s"' % x for x in a), None, 1) > 32:
                        return
                except Exception:
                    pass
            if alias(ip, True):
                atexit.register(alias, ip, False)
                log("this computer now answers for %s while the helper runs (removed again when it stops)" % ip)
                bind = ip
            else:
                log("could not add the address %s (run as administrator / root). Falling back to 127.0.0.2: use that address in your program instead." % ip)
                bind = "127.0.0.2"
    ok = []
    for p in CONFIG["ports"]:
        ok.append(listen(bind, int(p)))
        if int(p) == 44818:
            udp_listen(bind, int(p))
    if not any(ok):
        input("Press Enter to close")
        return
    try:
        while time.time() < CONFIG["expires"]:
            time.sleep(1)
        log("session time is over - closing")
    except KeyboardInterrupt:
        log("stopped")
    if os.name == "nt":
        try:
            input("Press Enter to close")
        except Exception:
            pass


if __name__ == "__main__":
    main()
