"""How fast is today's scheduler? In-process (no network) by queue size, then over HTTPS with many clients."""
import os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sparepool.scheduler import Store, make_server
from sparepool.client import Client
from sparepool import door

OFFER, MACHINE = {"gb": 8, "cores": 4, "away": True}, {"os": "darwin"}

print("journal mode:", Store(os.path.join(tempfile.mkdtemp(), "j.db"))._db.execute("pragma journal_mode").fetchone()[0])
for n in (1_000, 10_000, 100_000, 1_000_000):
    s = Store(os.path.join(tempfile.mkdtemp(), "p.db"))
    t0 = time.time()
    for j in range(10):                                   # ten jobs of different shapes
        s.add_job("load %d" % j, [{"cmd": "true", "est_s": i % 97, "need_gb": 0.25 * (1 + j % 4)}
                                  for i in range(n // 10)])
    added = time.time() - t0
    t = time.time(); k = 0
    while time.time() - t < 3:
        s.pull("m%d" % (k % 50), OFFER, MACHINE); k += 1
    pull = k / (time.time() - t)
    ids = [r[0] for r in s._db.execute("select id from pieces where state='running' limit 200")]
    t = time.time(); b = 0
    while time.time() - t < 2:
        s.beat("m%d" % (b % 50), ids[b % len(ids)]); b += 1
    t0 = time.time(); s2 = Store(s._db.execute("pragma database_list").fetchone()[2]); s2.ready(); rebuild = time.time() - t0
    print("%9d waiting: %8.0f pulls/s   %8.0f beats/s   added in %.1f s, rebuilt after a restart in %.1f s"
          % (n, pull, b / (time.time() - t), added, rebuild))

# over HTTPS: 10,000 waiting pieces, 32 machines asking at once
home = tempfile.mkdtemp()
s = Store(os.path.join(home, "p.db"))
s.add_job("load", [{"cmd": "true"} for _ in range(10_000)])
srv = make_server(s, "127.0.0.1", 0, "owner")
srv.socket = door.server_context(home).wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = "https://127.0.0.1:%d" % srv.server_address[1]
count, stop = [0], time.time() + 5
def machine(i):
    c = Client(url, "owner", door.cert_paths(home)[0])
    while time.time() < stop:
        c.pull("m%d" % i, OFFER, MACHINE, take=False); count[0] += 1
threads = [threading.Thread(target=machine, args=(i,)) for i in range(32)]
[t.start() for t in threads]; [t.join() for t in threads]
print("over HTTPS, 32 machines at once: %.0f requests/s (a new TLS connection each)" % (count[0] / 5))
