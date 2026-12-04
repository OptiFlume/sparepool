"""The door keeps connections open, and machines say less: one heartbeat, and asking slower when idle."""
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error

from sparepool import door, policy
from sparepool.agent import Agent
from sparepool.client import Client
from sparepool.scheduler import Store, make_server

from .helpers import MACHINE, Pool, ScriptedMeter, simple_rule


class KeptConnections(unittest.TestCase):
    def setUp(self):
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def test_one_connection_carries_many_requests(self):
        for _ in range(50):
            self.pool.client.status()
        self.assertEqual(self.pool.server.connections, 1)

    def test_a_refused_request_does_not_spoil_the_next(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.pool.client.job("nope")                # 404 for a known key: the connection stays
        with self.assertRaises(urllib.error.HTTPError):
            self.pool.client.call("/no-such-path", {})  # refused before the body was read: it closes
        self.assertIn("agents", self.pool.client.status())

    def test_one_heartbeat_for_all_pieces(self):
        self.pool.client.submit("three", [{"cmd": "true"} for _ in range(3)])
        offer = {"gb": 8, "cores": 8, "away": True}
        ids = [self.pool.client.pull("a", offer, MACHINE)["id"] for _ in range(2)]
        self.assertEqual(self.pool.client.beats("a", ids + ["not-a-piece"]), set(ids))
        self.assertEqual(self.pool.client.beats("b", ids), set())       # not b's to keep


class CountingClient:
    """Stands in for a scheduler with nothing to give, counting what it is asked."""

    def __init__(self):
        self.pulls = 0

    def pull(self, *args, **kw):
        self.pulls += 1
        return None


class AskingLess(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)

    def test_an_idle_machine_asks_ever_more_slowly(self):
        client = CountingClient()
        a = Agent(client, name="m", meter=ScriptedMeter(), machine=MACHINE, log=lambda *x: None,
                  yield_rule=simple_rule, tick_s=0.05, ask_max_s=0.4)
        deadline = time.time() + 2
        while time.time() < deadline:
            a.step()
            time.sleep(0.01)
        # Every tick would be about 170 asks; slowing to one every 0.4 s is under ten.
        self.assertLess(client.pulls, 12)
        self.assertGreater(client.pulls, 3)


class ManyMachines(unittest.TestCase):
    def test_hundreds_of_open_connections_and_it_still_answers(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        server = make_server(Store(), "127.0.0.1", 0, "owner", ssl_context=door.server_context(home))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        ctx = door.client_context(door.cert_paths(home)[0])
        held = []
        for _ in range(500):                             # 500 machines connected and saying nothing
            raw = socket.create_connection(("127.0.0.1", port))
            held.append(ctx.wrap_socket(raw))
        self.addCleanup(lambda: [s.close() for s in held])
        began = time.time()
        client = Client("https://127.0.0.1:%d" % port, "owner", door.cert_paths(home)[0])
        for _ in range(20):
            client.status()
        self.assertLess(time.time() - began, 5)
        self.assertGreaterEqual(server.connections, 501)
