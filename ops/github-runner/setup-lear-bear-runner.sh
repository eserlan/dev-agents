#!/usr/bin/env bash
# Install the GitHub Actions self-hosted runner that runs LearBear's Nightly E2E
# workflow (eserlan/LearBear#760).
#
# Run it as your normal user, not with sudo: it asks GitHub for a registration
# token with your gh login and uses sudo only for the system changes. It is safe
# to run again; finished steps are skipped.
set -euo pipefail

readonly REPO="eserlan/LearBear"
readonly RUNNER_USER="ghrunner-lb"
readonly RUNNER_HOME="/var/lib/github-runner-lear-bear"
readonly RUNNER_DIR="$RUNNER_HOME/actions-runner"
readonly RUNNER_LABELS="dev-agents-e2e"
readonly RUNNER_NAME="${RUNNER_NAME:-dev-agents-lb-$(hostname -s)}"
readonly UNIT="github-runner-lear-bear.service"
readonly HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() {
  echo "error: $*" >&2
  exit 1
}
step() { echo "==> $*"; }

[ "$EUID" -ne 0 ] || die "run this as your normal user; it uses sudo where it needs root"
command -v pacman >/dev/null || die "this script expects Arch (pacman)"
command -v gh >/dev/null || die "gh is not on PATH"
gh auth status >/dev/null 2>&1 || die "gh is not logged in"

step "Installing the tools the workflow needs (gh, git, jq, curl, unzip, icu)"
sudo pacman -S --needed --noconfirm github-cli git jq curl unzip icu
# Playwright needs a system Node, and Chromium's libraries (its own
# `install-deps` only supports apt).
[ -x /usr/bin/node ] || sudo pacman -S --needed --noconfirm nodejs
sudo pacman -S --needed --noconfirm nss nspr at-spi2-core libcups libdrm libxkbcommon \
  mesa alsa-lib libxcomposite libxdamage libxrandr pango cairo

if id "$RUNNER_USER" >/dev/null 2>&1; then
  step "User $RUNNER_USER already exists"
else
  step "Creating system user $RUNNER_USER with home $RUNNER_HOME"
  sudo useradd --system --create-home --home-dir "$RUNNER_HOME" \
    --shell /usr/bin/nologin "$RUNNER_USER"
fi

if sudo test -x "$RUNNER_DIR/config.sh"; then
  step "Runner already unpacked in $RUNNER_DIR"
else
  step "Downloading the latest actions/runner release"
  read -r url digest < <(gh api repos/actions/runner/releases/latest --jq \
    '.assets[] | select(.name | test("^actions-runner-linux-x64-[0-9.]+\\.tar\\.gz$")) | "\(.browser_download_url) \(.digest)"')
  [ -n "${url:-}" ] && [[ "${digest:-}" == sha256:* ]] || die "could not find the linux-x64 runner asset and its digest"
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  curl -fsSL -o "$tmp/runner.tar.gz" "$url"
  echo "${digest#sha256:}  $tmp/runner.tar.gz" | sha256sum -c --quiet - || die "checksum mismatch for $url"
  sudo install -d -o "$RUNNER_USER" -g "$RUNNER_USER" -m 750 "$RUNNER_DIR"
  sudo tar -xzf "$tmp/runner.tar.gz" -C "$RUNNER_DIR"
  # The runner updates itself in place, so it must own its directory.
  sudo chown -R "$RUNNER_USER:$RUNNER_USER" "$RUNNER_DIR"
fi

if sudo test -f "$RUNNER_DIR/.runner"; then
  step "Runner already registered"
else
  step "Registering runner $RUNNER_NAME on $REPO with label $RUNNER_LABELS"
  token="$(gh api -X POST "repos/$REPO/actions/runners/registration-token" --jq .token)"
  sudo -H -u "$RUNNER_USER" env -C "$RUNNER_DIR" ./config.sh --unattended \
    --url "https://github.com/$REPO" --token "$token" \
    --name "$RUNNER_NAME" --labels "$RUNNER_LABELS" --work _work --replace
fi

step "Installing and starting $UNIT"
sudo install -m 644 "$HERE/$UNIT" "/etc/systemd/system/$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable "$UNIT"
# restart, not start, so a rerun picks up a changed unit file.
sudo systemctl restart "$UNIT"

step "Runners on $REPO:"
sleep 5
gh api "repos/$REPO/actions/runners" \
  --jq '.runners[] | "  \(.name)  \(.status)  [\([.labels[].name] | join(", "))]"'
