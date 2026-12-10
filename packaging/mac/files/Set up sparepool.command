#!/bin/bash
# What sparepool.pkg opens in Terminal: install sparepool, then start a pool or join one.
here="$(cd "$(dirname "$0")" && pwd)"
clear
echo "Setting up sparepool."
echo

find_python() {
  # Without Apple's command line tools, /usr/bin/python3 is only a stub that asks for them.
  if xcode-select -p >/dev/null 2>&1 && /usr/bin/python3 -c pass >/dev/null 2>&1; then echo /usr/bin/python3; return; fi
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if [ -x "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then echo "$p"; return; fi
  done
}

python="$(find_python)"
if [ -z "$python" ]; then
  echo "sparepool needs Apple's command line tools. macOS is asking to install them: press Install."
  echo "This window carries on by itself when they are ready (a few minutes)."
  xcode-select --install >/dev/null 2>&1
  while [ -z "$python" ]; do sleep 5; python="$(find_python)"; done
  echo
fi

if "$python" "$here/install.py"; then
  echo
  echo "Done. You can close this window."
else
  echo
  echo "That did not finish. To try again, open this file: $here/Set up sparepool.command"
fi
