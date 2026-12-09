// https://sparepool.dev/install.py: the one-line installer,
//   curl -fsSL https://sparepool.dev/install.py | python3 -
//
// The script itself is pinned: served from GitHub at the commit of one release,
// and only if its bytes hash to the value below, so a moved tag or a new push
// cannot change the script this address hands out. What the script then
// installs is not pinned: it downloads sparepool's latest release (or the one
// named by SPAREPOOL_REF). The v0.2.0 script falls back to the main branch when
// GitHub's API refuses it; later scripts stop with a message instead.
// To move to a new release, change all three lines together:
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

function refuse(why) {
  // `curl -fsSL ... | python3 -` drops the body of an error status and python3 runs an empty
  // program, so a failure is a 200 whose body is a Python error that says what happened.
  const text = `raise SystemExit(${JSON.stringify(why + " Install from GitHub instead: curl -fsSL " + INSTALLER.url + " | python3 -")})\n`;
  return new Response(text, { headers: { ...TEXT, "Cache-Control": "no-store", "X-Sparepool-Installer": "refused" } });
}

export async function installer(request, fetcher = fetch) {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("GET only\n", { status: 405, headers: { ...TEXT, Allow: "GET, HEAD" } });
  }
  let upstream;
  try {
    // Cache GitHub's answer at the edge only when it is the file: an error is asked again next time.
    upstream = await fetcher(INSTALLER.url, { cf: { cacheEverything: true, cacheTtlByStatus: { "200": 3600, "300-599": 0 } } });
  } catch (e) {
    return refuse("sparepool.dev could not reach GitHub for the installer.");
  }
  if (!upstream.ok) {
    return refuse(`sparepool.dev got ${upstream.status} from GitHub for the installer.`);
  }
  const body = await upstream.arrayBuffer();
  if (hex(await crypto.subtle.digest("SHA-256", body)) !== INSTALLER.sha256) {
    return refuse("The installer GitHub sent is not the one sparepool.dev pinned.");
  }
  return new Response(request.method === "HEAD" ? null : body, {
    headers: { ...TEXT, "Cache-Control": "public, max-age=300", "X-Sparepool-Release": INSTALLER.release },
  });
}
