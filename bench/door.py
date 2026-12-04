"""How many requests a second the scheduler's door answers, as machines really use it.

    python3 bench/door.py

The scheduler runs in its own process with a real certificate; machines are
eight other processes of eight threads each, asking "anything for me?" (a
watching pull) as fast as they can. Measured twice: a new encrypted
connection per request, and one kept connection per machine. Then again with
5,000 more machines connected and quiet.
"""
import multiprocessing as mp
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sparepool import door                                   # noqa: E402
from sparepool.client import Client                          # noqa: E402
from sparepool.scheduler import Store, make_server           # noqa: E402

SECONDS, PROCESSES, THREADS = 5, 8, 8
OFFER = {"gb": 1, "cores": 1, "away": False, "held": "watching"}


def scheduler(home, port_out):
    server = make_server(Store(os.path.join(home, "pool.db")), "127.0.0.1", 0, "owner",
                         ssl_context=door.server_context(home))
    port_out.put(server.server_address[1])
    server.serve_forever()


def machines(url, cafile, fresh, until, out):
    count = [0]

    def one(i):
        c = Client(url, "owner", cafile)
        while time.time() < until:
            c.pull("m%d-%d" % (os.getpid(), i), OFFER, {"os": "darwin"}, take=False)
            count[0] += 1
            if fresh:
                c.close()
    threads = [threading.Thread(target=one, args=(i,)) for i in range(THREADS)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    out.put(count[0])


def quiet(port, cafile, n, ready, stop):
    ctx = door.client_context(cafile)
    held = [ctx.wrap_socket(socket.create_connection(("127.0.0.1", port))) for _ in range(n)]
    ready.set()
    stop.wait()
    [s.close() for s in held]


def measure(url, cafile, fresh):
    out, until = mp.Queue(), time.time() + SECONDS
    procs = [mp.Process(target=machines, args=(url, cafile, fresh, until, out)) for _ in range(PROCESSES)]
    [p.start() for p in procs]
    total = sum(out.get() for _ in procs)
    [p.join() for p in procs]
    return total / SECONDS


if __name__ == "__main__":
    home = tempfile.mkdtemp()
    door.ensure_cert(home)
    ports = mp.Queue()
    server = mp.Process(target=scheduler, args=(home, ports), daemon=True)
    server.start()
    port = ports.get()
    url, cafile = "https://127.0.0.1:%d" % port, door.cert_paths(home)[0]
    print("%d machines asking at once:" % (PROCESSES * THREADS))
    print("  a new encrypted connection per request: %6.0f requests/s" % measure(url, cafile, True))
    print("  one kept connection per machine:        %6.0f requests/s" % measure(url, cafile, False))
    ready, stop = mp.Event(), mp.Event()
    q = mp.Process(target=quiet, args=(port, cafile, 5000, ready, stop))
    q.start()
    ready.wait()
    print("  ... with 5,000 more connected and quiet: %6.0f requests/s" % measure(url, cafile, False))
    stop.set()
    q.join()
    server.terminate()
    shutil.rmtree(home, True)
