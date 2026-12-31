#!/bin/bash
# Get the newest files from GitHub and install them, if there are any. Run as root.
# The first time, say where from:   kellex-update git@github.com:OWNER/REPO.git BRANCH
# After that:                       kellex-update
# A private repository needs a key: this makes one and shows what to do with it.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this as root" >&2; exit 1; }
settings=/etc/kellex-update src=/opt/kellex-src key=/root/.ssh/kellex-update

[ $# = 0 ] || printf 'repo=%q\nbranch=%q\n' "$1" "${2:-main}" > "$settings"
[ -f "$settings" ] || { sed -n '3p' "$0" | cut -c3-; exit 1; }
. "$settings"

command -v git >/dev/null && command -v ssh-keygen >/dev/null || {
  apt-get update -q; DEBIAN_FRONTEND=noninteractive apt-get install -yq --no-install-recommends git openssh-client; }

case $repo in git@github.com:*)
  mkdir -p -m 700 /root/.ssh
  # GitHub's own published host key, so that nobody can pose as GitHub.
  echo 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' > "$key.host"
  export GIT_SSH_COMMAND="ssh -i $key -o IdentitiesOnly=yes -o BatchMode=yes -o UserKnownHostsFile=$key.host -o StrictHostKeyChecking=yes"
  if [ ! -f "$key" ]; then
    ssh-keygen -q -t ed25519 -N '' -C kellex-update -f "$key"
    web=${repo#git@github.com:}
    echo "Open https://github.com/${web%.git}/settings/keys/new"
    echo "Paste this line as the key, leave \"Allow write access\" off, and run kellex-update again:"
    echo
    cat "$key.pub"
    exit 0
  fi
esac

[ -d "$src/.git" ] || git init -q "$src"
cd "$src"
git fetch -q --depth 1 "$repo" "$branch"
new=$(git rev-parse FETCH_HEAD)
if [ "$new" = "$(cat /opt/kellex/installed-commit 2>/dev/null || true)" ]; then
  echo "Already up to date"
  exit 0
fi
git reset -q --hard FETCH_HEAD
echo "Installing: $(git log -1 --format='%s (%cs)')"
bash deploy/install.sh
echo "$new" > /opt/kellex/installed-commit
