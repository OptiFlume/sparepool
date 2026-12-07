#!/bin/sh
# Every commit in BASE..HEAD, merges aside, must carry a Signed-off-by line
# with its author's email address (see CONTRIBUTING.md).
base=$1 head=$2 missing=0
for c in $(git rev-list --no-merges "$base..$head"); do
  email=$(git log -1 --format=%ae "$c")
  if ! git log -1 --format=%B "$c" | grep -i '^Signed-off-by:' | grep -qiF "<$email>"; then
    echo "::error::$(git log -1 --format='%h %s' "$c"): no 'Signed-off-by: ... <$email>'"
    missing=1
  fi
done
if [ "$missing" = 1 ]; then
  echo "Sign off each commit with: git commit -s   (see CONTRIBUTING.md)"
  exit 1
fi
echo "Every commit is signed off."
