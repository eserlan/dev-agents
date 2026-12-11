# GitHub Actions runner for Codex-Cryptica coverage

This PC runs a self-hosted GitHub Actions runner for `eserlan/Codex-Cryptica`. It is used only
by `coverage-deploy.yml`, which runs the coverage suite against the newest staging build four
times a day and republishes it with `/coverage`. Running it here instead of on GitHub-hosted
runners saves about 4,500 minutes a month (#70).

## How it is set up

- **Scope:** registered on the repository only, not the `eserlan` org, with the extra label
  `dev-agents-coverage`. The workflow asks for `[self-hosted, linux, dev-agents-coverage]`, so
  no other workflow lands here by accident. It only runs workflow files from `staging`.
- **User:** a system user `ghrunner` with home `/var/lib/github-runner`. The runner lives in
  `/var/lib/github-runner/actions-runner` and updates itself there.
- **Service:** `github-runner-codex-cryptica.service`, a system unit, from
  [`ops/github-runner/`](../ops/github-runner/github-runner-codex-cryptica.service).
- **Isolation:**
  - `ProtectHome=yes` keeps jobs away from `/home`, where the agents' gh, SSH and model
    credentials live;
  - `ProtectSystem=strict` and `ProtectProc=invisible` keep jobs out of the rest of the system
    and hide other users' processes;
  - `NoNewPrivileges=yes` stops jobs from using `sudo`.
- **Load:** the unit runs at `Nice=10` with half CPU and IO weight, so the agents come first.
- **Tools:** `gh`, `git`, `jq`, `curl`, `unzip` and `icu` come from pacman. Bun 1.4.3 and Node 24
  are installed per job by the workflow's setup steps, into the runner's tool cache.

## Install

Run it in your own terminal as your normal user. It needs `sudo` and a gh login with admin
rights on the repository, used only to get a one-hour registration token:

```bash
ops/github-runner/setup-codex-cryptica-runner.sh
```

It is safe to run again: it skips finished steps and reinstalls the unit file. The runner is
named `dev-agents-<hostname>` by default; set `RUNNER_NAME` to change it.

## Check it

```bash
systemctl status github-runner-codex-cryptica.service
journalctl -u github-runner-codex-cryptica.service -f
gh api repos/eserlan/Codex-Cryptica/actions/runners --jq '.runners[] | {name, status}'
```

Start a coverage run by hand. This always runs, even if the build already has coverage:

```bash
gh workflow run coverage-deploy.yml -R eserlan/Codex-Cryptica --ref staging
```

Before restarting the runner, check whether a job is running:
`pgrep -u ghrunner -f Runner.Worker`.

## Remove it

```bash
sudo systemctl disable --now github-runner-codex-cryptica.service
token=$(gh api -X POST repos/eserlan/Codex-Cryptica/actions/runners/remove-token --jq .token)
sudo -H -u ghrunner env -C /var/lib/github-runner/actions-runner ./config.sh remove --token "$token"
sudo rm /etc/systemd/system/github-runner-codex-cryptica.service
sudo userdel -r ghrunner
```

Coverage Deploy then waits in the queue until a runner with the label comes back.

# GitHub Actions runner for LearBear nightly E2E

A second runner on this PC runs LearBear's `nightly-e2e.yml` (eserlan/LearBear#760). It is set up
like the one above, with its own user (`ghrunner-lb`), home (`/var/lib/github-runner-lear-bear`),
label (`dev-agents-e2e`) and unit (`github-runner-lear-bear.service`). It also needs a system
Node and Chromium's libraries, which the script installs with pacman.

```bash
ops/github-runner/setup-lear-bear-runner.sh
gh workflow run nightly-e2e.yml -R eserlan/LearBear
```
