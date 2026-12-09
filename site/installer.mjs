// https://sparepool.dev/install.py: the one-line installer,
//   curl -fsSL https://sparepool.dev/install.py | python3 -
//
// Served from GitHub, pinned to the commit of one release, and only if its bytes
// hash to the value below: a moved tag or a new push cannot change what this
// address runs. To move to a new release, change all three lines together:
//   git rev-list -n1 vX.Y.Z
//   git show vX.Y.Z:install.py | shasum -a 256
export const INSTALLER = {
  release: "v0.2.0",
  url: "https://raw.githubusercontent.com/OptiFlume/sparepool/7ae48faada91a0b64713328c298b2bff870244ff/install.py",
  sha256: "c5d1850656fef389cde4bd1c18ec44dbc372edbb81ba9363b7eedaf157174ea9",
};

const TEXT = {
  "Content-Type": "text/plain; charset=utf-8",
  "X-Content-Type-Options": "nosniff",
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
};

function hex(buffer) {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function refuse(status, why) {
  // A shell pipes this into python3: make the failure a Python error that says what happened.
  const text = `raise SystemExit(${JSON.stringify(why + " Install from GitHub instead: curl -fsSL " + INSTALLER.url + " | python3 -")})\n`;
  return new Response(text, { status, headers: { ...TEXT, "Cache-Control": "no-store" } });
}

export async function installer(request, fetcher = fetch) {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("GET only\n", { status: 405, headers: { ...TEXT, Allow: "GET, HEAD" } });
  }
  let upstream;
  try {
    upstream = await fetcher(INSTALLER.url, { cf: { cacheTtl: 3600, cacheEverything: true } });
  } catch (e) {
    return refuse(502, "sparepool.dev could not reach GitHub for the installer.");
  }
  if (!upstream.ok) {
    return refuse(502, `sparepool.dev got ${upstream.status} from GitHub for the installer.`);
  }
  const body = await upstream.arrayBuffer();
  if (hex(await crypto.subtle.digest("SHA-256", body)) !== INSTALLER.sha256) {
    return refuse(502, "The installer GitHub sent is not the one sparepool.dev pinned.");
  }
  return new Response(request.method === "HEAD" ? null : body, {
    headers: { ...TEXT, "Cache-Control": "public, max-age=300", "X-Sparepool-Release": INSTALLER.release },
  });
}
