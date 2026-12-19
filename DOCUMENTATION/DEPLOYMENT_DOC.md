# Deployment: Oracle VM + GitHub Actions

The dashboard runs on the Oracle Free Tier VM (`80.225.254.132`, Ubuntu 24.04, Micro node) behind Caddy at
**https://dhan-illusion-dashboard.duckdns.org/**. The VM's static IP is what Dhan's order APIs require.

## How it works

| Piece | Where | What it does |
|---|---|---|
| `dhan-dashboard.service` | systemd on the VM | runs `uvicorn backend.app:app` as user `dhan`: one worker, no auto-reload, `TZ=Asia/Kolkata`, restarts on crash, logs in `journalctl -u dhan-dashboard` |
| Caddy | VM (unchanged) | HTTPS for the duckdns name → `127.0.0.1:8000` |
| `dhan-deploy` | `/usr/local/bin` on the VM | deploys one commit of `dev`: database backup → checkout → `pip install` if `requirements.txt` changed → restart → health check → **automatic rollback** (code + database) if it does not come up |
| Market-hours guard | `dhan-deploy` + `dhan-deploy-pending.timer` | weekdays 09:00–15:35 IST a deploy is **parked**; the timer applies it at 15:40 IST |
| `dhan-deploy-gate` | the `deploy` user's forced SSH command | GitHub's key can run only `deploy <sha> [force]` or `status` — no shell |
| `.github/workflows/deploy.yml` | GitHub Actions | tests on every push/PR; deploys pushes to `dev` whose commit message says so |

### Deploy flags (in the commit message, pushed to `dev`)

| Flag | Effect |
|---|---|
| *(none)* | tests only |
| `[deploy]` | tests, then deploy; during market hours it is parked until 15:40 IST |
| `[deploy!]` | tests, then deploy **now**, even during market hours (open positions are without the app for ~15 s; the Dhan-side backups still protect them) |

A merged pull request deploys when the merge commit message contains the flag (edit the merge message on
GitHub), or run the workflow by hand: Actions → tests-and-deploy → *Run workflow* (with a "force" tick box).

Only commits on `origin/dev` can be deployed; anything else is refused.

### Folders on the VM

```
/kmkdata1/dhan/dhan-illusion-dashboard   the app (git checkout of dev, venv/, config.yaml, data/)
/kmkdata1/dhan/deploy/                   deploy.log, current, pending, backups/ (last 10 database copies)
/kmkdata1/dhan/old-app-<time>/           the previous install, moved aside by setup (delete when happy)
```

## One-time setup

**On the PC (PowerShell, in the project folder, on the `f-deploy-vm` branch or later):**

1. Package this PC's data (config.yaml + data/; the controller is switched off in the copy):
   ```powershell
   .venv\Scripts\python.exe deploy\pack-data.py
   ```
2. Create the key GitHub will use to deploy (no passphrase: GitHub has to use it unattended):
   ```powershell
   ssh-keygen -t ed25519 -f "$HOME\.ssh\dhan_github_deploy" -N '""' -C "github-actions-deploy"
   ```
3. Copy the deploy files, the key's public half and the data package to the VM:
   ```powershell
   scp -r deploy kaushik@80.225.254.132:~/
   scp "$HOME\.ssh\dhan_github_deploy.pub" kaushik@80.225.254.132:~/deploy/github_deploy.pub
   scp "$HOME\dhan-data.tgz" kaushik@80.225.254.132:~/
   ```

**On the VM (`ssh kaushik@80.225.254.132`):**

4. Set it up (swap, users, fresh clone, venv, service, timer, deploy key). The old app is stopped and its
   folder moved aside, not deleted:
   ```bash
   sudo bash ~/deploy/setup-vm.sh
   ```
5. Put the data in place and start the app:
   ```bash
   sudo bash ~/deploy/install-data.sh ~/dhan-data.tgz && rm ~/dhan-data.tgz
   ```
6. Open https://dhan-illusion-dashboard.duckdns.org/, log in, check Settings → Dhan connection.

**At Dhan:** whitelist `80.225.254.132` as the static IP for the API (DhanHQ → API settings).
Then, in the VM's dashboard: Index Trading → Settings → turn the controller on.

**On GitHub (PowerShell on the PC, needs `gh auth login`):**

7. Add the three secrets:
   ```powershell
   gh secret set DEPLOY_HOST --body "80.225.254.132"
   Get-Content "$HOME\.ssh\dhan_github_deploy" -Raw | gh secret set DEPLOY_SSH_KEY
   ssh-keyscan -t ed25519 80.225.254.132 | gh secret set DEPLOY_KNOWN_HOSTS
   ```
8. Merge `f-deploy-vm` into `dev`. From then on, `[deploy]` in a commit message deploys.

## Only one place may trade and renew the token

- The **VM** runs the controller and owns the Dhan token.
- On the **PC**, keep the Index Trading controller **off**. The PC dev server also renews the Dhan token
  on its own (06:00 and whenever Dhan rejects the token), and a new token from the PC invalidates the
  VM's (DH-906). Run the PC dev server only while developing, ideally with the Dhan credentials cleared in
  its Settings.

## Everyday commands on the VM

```bash
sudo dhan-deploy --status                       # what runs, what is parked, how many backups
sudo journalctl -u dhan-dashboard -f            # live app log
sudo tail -n 30 /kmkdata1/dhan/deploy/deploy.log
sudo systemctl restart dhan-dashboard
sudo dhan-deploy <full-commit-sha> --force      # deploy or roll back to any dev commit by hand
```

Restore a database backup by hand:
```bash
sudo systemctl stop dhan-dashboard
sudo cp /kmkdata1/dhan/deploy/backups/<file>.db /kmkdata1/dhan/dhan-illusion-dashboard/data/trades.db
sudo rm -f /kmkdata1/dhan/dhan-illusion-dashboard/data/trades.db-wal /kmkdata1/dhan/dhan-illusion-dashboard/data/trades.db-shm
sudo chown dhan:dhan /kmkdata1/dhan/dhan-illusion-dashboard/data/trades.db
sudo systemctl start dhan-dashboard
```

## Testing the deploy scripts

`deploy/` scripts are checked with shellcheck. `dhan-deploy` reads `DHAN_*` environment overrides
(app/state folders, service name, health URL, market-open flag) so it can be exercised against a throwaway
git repo with fake `systemctl`/`curl`; `sudo` resets the environment, so these cannot be set through the
GitHub key.
