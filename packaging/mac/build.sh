#!/bin/bash
# Build sparepool.pkg, the download for Macs: packaging/mac/build.sh VERSION [OUT]
#
# It holds install.py and a script that runs it; install.py downloads sparepool itself, so a package
# keeps working after a release. To sign and notarize it, set
#   SIGN_INSTALLER="Developer ID Installer: ..."   and   NOTARY=<a notarytool keychain profile>
set -euo pipefail
version="${1:?usage: build.sh VERSION [OUT]}"
out="${2:-sparepool.pkg}"
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

mkdir -p "$work/root"
cp "$here/files/Set up sparepool.command" "$here/../../install.py" "$work/root/"
pkgbuild --quiet --root "$work/root" --scripts "$here/scripts" --identifier dev.sparepool.setup --version "$version" \
  --install-location "/Library/Application Support/sparepool" "$work/setup.pkg"
sign=()
[ -n "${SIGN_INSTALLER:-}" ] && sign=(--sign "$SIGN_INSTALLER")
productbuild --quiet --distribution "$here/distribution.xml" --resources "$here/resources" --package-path "$work" \
  --version "$version" ${sign[@]+"${sign[@]}"} "$out"
if [ -n "${NOTARY:-}" ]; then
  xcrun notarytool submit "$out" --keychain-profile "$NOTARY" --wait
  xcrun stapler staple "$out"
  spctl -a -vv -t install "$out"
fi
echo "$out: $(shasum -a 256 "$out" | cut -d' ' -f1)"
