"""The scheduler's encrypted door, and the join code that lets a machine through it.

The scheduler makes its own certificate once. A machine that joins is given a
join code holding the scheduler's address, the machine's own key and the
certificate's fingerprint; it fetches the certificate, checks the fingerprint,
and from then on trusts that one certificate and nothing else. No certificate
authority, no domain name, and the door works on a home network or across one.
"""
import base64
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
import urllib.parse

CODE_PREFIX = "spj1."

# A certificate that is its own authority: a joining machine trusts exactly this one.
CERT_CONFIG = """[req]
distinguished_name = dn
x509_extensions = v3
prompt = no
[dn]
CN = sparepool scheduler
[v3]
basicConstraints = critical, CA:TRUE
keyUsage = critical, digitalSignature, keyCertSign
subjectKeyIdentifier = hash
"""


def cert_paths(home):
    folder = os.path.join(home, "tls")
    return os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")


def ensure_cert(home):
    """The scheduler's certificate and private key, made on first use. Returns (cert path, key path)."""
    cert, key = cert_paths(home)
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key
    os.makedirs(os.path.dirname(cert), mode=0o700, exist_ok=True)
    openssl = "/usr/bin/openssl" if os.path.exists("/usr/bin/openssl") else shutil.which("openssl")
    if not openssl:
        raise SystemExit("Making the scheduler's certificate needs openssl, which every Mac has.")
    config = os.path.join(os.path.dirname(cert), "req.cnf")
    with open(config, "w") as f:
        f.write(CERT_CONFIG)
    # Two steps: macOS's own openssl makes a key TLS will not use when asked for both at once.
    subprocess.run([openssl, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key],
                   check=True, capture_output=True)
    subprocess.run([openssl, "req", "-x509", "-new", "-key", key, "-days", "3650", "-config", config, "-out", cert],
                   check=True, capture_output=True)
    os.chmod(key, 0o600)
    return cert, key


def fingerprint(pem):
    """sha256 of a certificate, from its PEM text."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def server_context(home):
    cert, key = ensure_cert(home)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


MAC_CERTS = "/etc/ssl/cert.pem"


def public_context():
    """For a coordinator with a public certificate (pool.sparepool.dev): Python's own store of
    certificate authorities, or the Mac's when Python came with none. Python from python.org
    has none until its "Install Certificates" step is run, and every check then fails."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if sys.platform == "darwin" and not ctx.cert_store_stats()["x509_ca"] and os.path.exists(MAC_CERTS):
        ctx.load_verify_locations(MAC_CERTS)
    return ctx


def client_context(cafile):
    """Trust exactly the certificate in `cafile`. The name in the address is not checked: the
    certificate itself is pinned, which is stronger, and lets the address be a name or a number."""
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.check_hostname = False
    return ctx


# --- join codes -------------------------------------------------------------

def make_code(url, name, key, cert_fingerprint):
    body = json.dumps({"u": url, "n": name, "k": key, "f": cert_fingerprint}, separators=(",", ":"))
    return CODE_PREFIX + base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")


def read_code(code):
    """{"u", "n", "k", "f"} from a join code, or ValueError."""
    code = code.strip()
    if not code.startswith(CODE_PREFIX):
        raise ValueError("that is not a sparepool join code (they start with %s)" % CODE_PREFIX)
    raw = code[len(CODE_PREFIX):]
    try:
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except ValueError:
        raise ValueError("the join code is damaged; copy it again in one piece")
    if not all(isinstance(body.get(k), str) for k in "unkf"):
        raise ValueError("the join code is damaged; copy it again in one piece")
    return body


def fetch_and_pin(url, expected_fingerprint, dest):
    """Fetch the scheduler's certificate, keep it only if it is the one the join code names."""
    parts = urllib.parse.urlsplit(url)
    pem = ssl.get_server_certificate((parts.hostname, parts.port or 443))
    got = fingerprint(pem)
    if got != expected_fingerprint:
        raise ValueError("the machine at %s is not the scheduler this code was made for "
                         "(certificate %s, expected %s)" % (url, got[:16], expected_fingerprint[:16]))
    with open(dest, "w") as f:
        f.write(pem)
    return dest
