"""Check your own endpoints from this machine: HTTP status and time, TLS days left, DNS.

    python3 check.py https://example.com https://api.example.com

Prints one JSON line per URL and also appends it to $SPAREPOOL_OUT/checks.jsonl
when that is set (a sparepool piece). Exits 1 if any check failed, so the piece
is marked failed. Python 3.9 or later, nothing else.
"""
import datetime
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

WARN_DAYS = int(os.environ.get("CHECK_TLS_WARN_DAYS", "14"))


def dns(host):
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)}), None
    except OSError as e:
        return [], str(e)


def tls_days_left(host, port):
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection((host, port), timeout=10) as raw:
        with context.wrap_socket(raw, server_hostname=host) as s:
            not_after = s.getpeercert()["notAfter"]
    ends = datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), datetime.timezone.utc)
    return (ends - datetime.datetime.now(datetime.timezone.utc)).days


def check(url):
    parts = urllib.parse.urlsplit(url)
    out = {"url": url, "from": socket.gethostname(), "at": int(time.time()), "ok": True, "problems": []}
    out["addresses"], err = dns(parts.hostname)
    if err:
        out["problems"].append("dns: " + err)
    start = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sparepool-check"}),
                                    timeout=15) as r:
            out["status"] = r.status
    except urllib.error.HTTPError as e:
        out["status"] = e.code
    except (OSError, ValueError) as e:
        out["status"] = None
        out["problems"].append("http: %s" % e)
    out["ms"] = round((time.monotonic() - start) * 1000)
    if out["status"] is not None and out["status"] >= 400:
        out["problems"].append("http: status %s" % out["status"])
    if parts.scheme == "https":
        try:
            out["tls_days_left"] = tls_days_left(parts.hostname, parts.port or 443)
            if out["tls_days_left"] < WARN_DAYS:
                out["problems"].append("tls: certificate ends in %d days" % out["tls_days_left"])
        except (OSError, ssl.SSLError) as e:
            out["problems"].append("tls: %s" % e)
    out["ok"] = not out["problems"]
    return out


def main(urls):
    if not urls:
        sys.exit(__doc__)
    results = [check(u) for u in urls]
    folder = os.environ.get("SPAREPOOL_OUT")
    for r in results:
        line = json.dumps(r, sort_keys=True)
        print(line)
        if folder:
            with open(os.path.join(folder, "checks.jsonl"), "a") as f:
                f.write(line + "\n")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
