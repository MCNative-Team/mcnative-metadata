#!/bin/sh
# Pushes $BRANCH to $REPO and opens a pull request into $BASE unless one is open.
# Needs GH_USER and GH_TOKEN (contents and pull requests: write).
set -eu

if git diff --quiet refs/remotes/publish/base HEAD -- versions; then
	echo "Nothing new to publish"
	exit 0
fi

# The token goes through a credential helper so that it appears in neither the process list nor .git/config.
git -c credential.helper= -c credential.helper='!f() { echo "username=$GH_USER"; echo "password=$GH_TOKEN"; }; f' \
	push --force "https://github.com/$REPO.git" "HEAD:refs/heads/$BRANCH"

api() {
	printf 'header = "Authorization: Bearer %s"\n' "$GH_TOKEN" |
		curl -fsS -K - -H 'Accept: application/vnd.github+json' "$@"
}
owner=${REPO%%/*}
open=$(api "https://api.github.com/repos/$REPO/pulls?state=open&base=$BASE&head=$owner:$BRANCH" |
	python3 -c 'import json, sys; print(len(json.load(sys.stdin)))')
if [ "$open" != 0 ]; then
	echo "Updated the open pull request"
	exit 0
fi

python3 - "$BRANCH" "$BASE" work/report.md > work/pull-request.json <<'PY'
import json, pathlib, sys
branch, base, report = sys.argv[1:]
body = pathlib.Path(report).read_text() if pathlib.Path(report).is_file() else ""
print(json.dumps({"title": "Update reachability metadata", "head": branch, "base": base, "body": body}))
PY
api -d @work/pull-request.json "https://api.github.com/repos/$REPO/pulls" |
	python3 -c 'import json, sys; print("Opened", json.load(sys.stdin)["html_url"])'
