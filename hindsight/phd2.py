"""Small client for PHD2's event server (JSON lines on TCP 4400)."""
import itertools
import json
import queue
import socket
import threading


class PHD2Error(Exception):
    pass


class Client:
    """One thread reads the socket. Events go to `events`; replies wake the caller."""

    def __init__(self, host="127.0.0.1", port=4400):
        self.sock = socket.create_connection((host, port), timeout=4)
        self.sock.settimeout(None)
        self.events, self.wait, self.ids = queue.Queue(), {}, itertools.count(1)
        self.alive = True
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.sock.makefile("r", encoding="utf-8", errors="replace"):
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if "Event" in m:
                    self.events.put(m)
                elif m.get("id") in self.wait:
                    self.wait[m["id"]].put(m)
        except OSError:
            pass
        self.alive = False
        self.events.put({"Event": "_Closed"})

    def call(self, method, *params, timeout=6):
        i, q = next(self.ids), queue.Queue()
        self.wait[i] = q
        try:
            self.sock.sendall((json.dumps(dict(method=method, params=list(params), id=i)) + "\r\n").encode())
            m = q.get(timeout=timeout)
        except (OSError, queue.Empty):
            raise PHD2Error("PHD2 did not answer " + method)
        finally:
            self.wait.pop(i, None)
        if "error" in m:
            raise PHD2Error(m["error"].get("message", "error"))
        return m.get("result")

    def close(self):
        self.alive = False
        for f in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                f()
            except OSError:
                pass
