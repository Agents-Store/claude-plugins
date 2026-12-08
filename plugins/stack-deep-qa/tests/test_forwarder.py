from __future__ import annotations

import socket
import time
from unittest import mock
import threading

from helpers import *  # noqa: F401,F403
import forwarder


def free_port() -> int:
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    return port


class Relay(unittest.TestCase):
    def test_forwarder_relays_bytes_both_ways(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        self.addCleanup(echo.close)
        threading.Thread(target=lambda: (lambda c: (c.sendall(c.recv(1024)), c.close()))(echo.accept()[0]),
                         daemon=True).start()
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        listen_port = free.getsockname()[1]
        free.close()
        ready, stop = threading.Event(), threading.Event()
        spec = "127.0.0.1:%d=127.0.0.1:%d" % (listen_port, echo.getsockname()[1])
        threading.Thread(target=forwarder.serve, args=([forwarder.parse_map(spec)],),
                         kwargs={"ready": ready, "stop": stop}, daemon=True).start()
        self.assertTrue(ready.wait(5))
        with socket.create_connection(("127.0.0.1", listen_port), timeout=5) as c:
            c.sendall(b"ping")
            self.assertEqual(c.recv(1024), b"ping")
        stop.set()

    def test_map_must_listen_on_loopback(self):
        with self.assertRaises(ValueError):
            forwarder.parse_map("0.0.0.0:%d=web:3000" % 8080)

    def test_parse_map_reads_host_port_service_port(self):
        self.assertEqual(forwarder.parse_map("127.0.0.1:%d=web:%d" % (49153, 3000)), ("127.0.0.1", 49153, "web", 3000))
        self.assertEqual(forwarder.parse_map("127.0.0.1:%d=my-db.internal:%d" % (49154, 5432)),
                         ("127.0.0.1", 49154, "my-db.internal", 5432))

    def test_parse_map_refuses_malformed_maps(self):
        for bad in ("", "web:3000", "127.0.0.1:0=web:3000", "127.0.0.1:%d=web:3000" % 70000, "127.0.0.1:%d=web" % 8080,
                    "127.0.0.1:%d=web:0" % 8080, "127.0.0.1:%d=we b:3000" % 8080, "127.0.0.1:%d==web:3000" % 8080,
                    "localhost:%d=web:3000" % 8080, "127.0.0.1:%d=-x:3000" % 8080, "127.0.0.1:abc=web:3000"):
            with self.assertRaises(ValueError, msg=bad):
                forwarder.parse_map(bad)

    def test_a_dead_target_closes_the_client(self):
        listen_port = free_port()
        ready, stop = threading.Event(), threading.Event()
        spec = "127.0.0.1:%d=127.0.0.1:%d" % (listen_port, free_port())
        threading.Thread(target=forwarder.serve, args=([forwarder.parse_map(spec)],),
                         kwargs={"ready": ready, "stop": stop}, daemon=True).start()
        self.assertTrue(ready.wait(5))
        with socket.create_connection(("127.0.0.1", listen_port), timeout=5) as c:
            self.assertEqual(c.recv(1024), b"")
        stop.set()

    def test_listener_limits(self):
        self.assertEqual(forwarder.MAX_CONNECTIONS, 256)
        self.assertEqual(forwarder.IDLE_SECONDS, 300)

    def test_connections_above_the_limit_are_closed(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(8)
        self.addCleanup(echo.close)
        accepted = []
        threading.Thread(target=lambda: [accepted.append(echo.accept()[0]) for _ in range(2)], daemon=True).start()
        listen_port = free_port()
        ready, stop = threading.Event(), threading.Event()
        spec = "127.0.0.1:%d=127.0.0.1:%d" % (listen_port, echo.getsockname()[1])
        with mock.patch.object(forwarder, "MAX_CONNECTIONS", 1):
            threading.Thread(target=forwarder.serve, args=([forwarder.parse_map(spec)],),
                             kwargs={"ready": ready, "stop": stop}, daemon=True).start()
            self.assertTrue(ready.wait(5))
            first = socket.create_connection(("127.0.0.1", listen_port), timeout=5)
            self.addCleanup(first.close)
            first.sendall(b"hold")
            deadline = time.time() + 5
            while not accepted and time.time() < deadline:
                time.sleep(0.02)
            second = socket.create_connection(("127.0.0.1", listen_port), timeout=5)
            self.addCleanup(second.close)
            self.assertEqual(second.recv(1024), b"")
        stop.set()


if __name__ == "__main__":
    unittest.main()
