// https://sparepool.dev/install.py: the one-line installer,
//   curl -fsSL https://sparepool.dev/install.py | python3 -
//
// The script itself is pinned: served from GitHub at the commit of one release,
// and only if its bytes hash to the value below, so a moved tag or a new push
// cannot change the script this address hands out. What the script then
// installs is not pinned: it downloads sparepool's latest release (or the one
// named by SPAREPOOL_REF); if GitHub's API and its release page both fail, the script stops with a message.
// To move to a new release, change all three lines together (release, url, sha256):
//   git rev-list -n1 vX.Y.Z
//   git show vX.Y.Z:install.py | shasum -a 256
export const INSTALLER = {
  release: "v0.4.0",
  url: "https://raw.githubusercontent.com/OptiFlume/sparepool/d1e447de61be9c15f70e3fbf2083da51d5c4b433/install.py",
  sha256: "12e4dbc80dfcbe02d5299a62136ba3bce17967967f3291d75d6e8a6e1d2fdc63",
};

// The Mac package: the same installer as a download (packaging/mac), signed and notarized, attached to a release.
export const MAC_PACKAGE = "https://github.com/OptiFlume/sparepool/releases/download/v0.5.0/sparepool.pkg";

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
