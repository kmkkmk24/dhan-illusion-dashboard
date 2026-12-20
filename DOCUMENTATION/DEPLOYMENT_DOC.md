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
3. Copy the deploy files, the key's public half and the data package to the VM. Each `scp` asks for the
   VM password (the same one PuTTY uses; the VM accepts password logins):
   ```powershell
   scp -r deploy kaushik@80.225.254.132:~/
   scp "$HOME\.ssh\dhan_github_deploy.pub" kaushik@80.225.254.132:~/deploy/github_deploy.pub
   scp "$HOME\dhan-data.tgz" kaushik@80.225.254.132:~/
   ```

**On the VM (`ssh kaushik@80.225.254.132`):**

4. Set it up (swap, users, fresh clone, venv, service, timer, deploy key). The old app is stopped and its
   folder moved aside, not deleted, so **the dashboard is offline from here until step 5 finishes**. Takes
   5–10 minutes on the Micro node, mostly the silent "python environment" part:
   ```bash
   sudo bash ~/deploy/setup-vm.sh
   ```
   The VM's clock is UTC, so names like `old-app-20261219-195436` are UTC; the app itself runs on IST.
5. Put the data in place and start the app (first start takes ~15 s):
   ```bash
   sudo bash ~/deploy/install-data.sh ~/dhan-data.tgz && rm ~/dhan-data.tgz
   ```
6. Open https://dhan-illusion-dashboard.duckdns.org/, log in, check Settings → Dhan connection.

**Outgoing IP (Oracle quirk) — do this before whitelisting.** This VM has two private IPs on `ens3`:
`10.0.0.127` (DHCP; goes out as an *ephemeral* public IP, `141.148.216.34`) and `10.0.0.78` (goes out as the
*reserved* `80.225.254.132`). Incoming traffic uses `80.225.254.132`, but by default outgoing traffic left
from `10.0.0.127`, so Dhan saw `141.148.216.34`. Check and fix:
   ```bash
   curl -4 -s https://api.ipify.org; echo                          # what Dhan sees
   curl -4 -s --interface 10.0.0.78 https://api.ipify.org; echo    # should print 80.225.254.132
   echo 'SRC_IP=10.0.0.78' | sudo tee /etc/default/dhan-src-route
   sudo systemctl enable --now dhan-src-route.timer && sudo systemctl start dhan-src-route.service
   curl -4 -s https://api.ipify.org; echo                          # now 80.225.254.132
   ```
`dhan-src-route` (run at boot and every minute) only changes the *source* of the existing default route; it
never deletes a route and does nothing if `SRC_IP` is not on the machine. The alternative is to move the
reserved IP onto the primary private IP in the Oracle console (Instance → Attached VNICs → IPv4 Addresses).

**At Dhan:** whitelist `80.225.254.132` as IP Address 1 (DhanHQ → Trading APIs → Static IP Setting). Dhan
allows changing it only once every 7 days. Then test from the VM — it only cancels a non-existent order:
   ```bash
   sudo -u dhan -H bash -c 'cd /kmkdata1/dhan/dhan-illusion-dashboard && venv/bin/python -' <<'EOF'
   import asyncio
   from backend.services import token_manager
   from backend.services.dhan_client import DhanClient
   token_manager.load_persisted_token()
   async def main():
       http = await DhanClient()._get_client()
       print("VM public IP:", (await http.get("https://api.ipify.org")).text)
       for path in ("/orders/1", "/forever/orders/1"):
           r = await http.delete(path)
           print(path, "->", r.status_code, r.text[:250])
   asyncio.run(main())
   EOF
   ```
`"Invalid IP"` means Dhan does not accept the VM yet; any other error ("bad values", "incorrect request
for order") means the IP check passed. If the IP is saved and it still says Invalid IP, generate a new
access token in the VM's dashboard (Settings → Access token).
Then, in the VM's dashboard: Index Trading → Settings → turn the controller on.

**On GitHub (on the PC, needs `gh auth login`):**

7. Add the three secrets. The first two in PowerShell:
   ```powershell
   gh secret set DEPLOY_HOST --repo kmkkmk24/dhan-illusion-dashboard --body "80.225.254.132"
   Get-Content "$HOME\.ssh\dhan_github_deploy" -Raw | gh secret set DEPLOY_SSH_KEY --repo kmkkmk24/dhan-illusion-dashboard
   ```
   The third in **Git Bash, not PowerShell**: Windows' built-in `ssh-keyscan` is too old for the VM's SSH
   (it prints `unsupported KEX method` and outputs no key), which saves an empty secret and the deploy
   then fails with `Host key verification failed`. Git Bash's `ssh-keyscan` is newer and works:
   ```bash
   ssh-keyscan -t ed25519 80.225.254.132 2>/dev/null | grep -v '^#' | gh secret set DEPLOY_KNOWN_HOSTS --repo kmkkmk24/dhan-illusion-dashboard
   ```
   Check it is not empty first: `ssh-keyscan -t ed25519 80.225.254.132 2>/dev/null | grep -v '^#'` must print
   one `80.225.254.132 ssh-ed25519 AAAA…` line.
8. Delete the private key from the PC once GitHub has it: `Remove-Item "$HOME\.ssh\dhan_github_deploy"`.
9. Merge `f-deploy-vm` into `dev`. From then on, `[deploy]` in a commit message deploys.

## Only one place may trade and renew the token

- The **VM** runs the controller and owns the Dhan token.
- On the **PC**, keep the Index Trading controller **off**. The PC dev server also renews the Dhan token
  on its own (06:00 and whenever Dhan rejects the token), and a new token from the PC invalidates the
  VM's (DH-906). Run the PC dev server only while developing, ideally with the Dhan credentials cleared in
  its Settings.

## Everyday commands on the VM

```bash
curl -4 -s https://api.ipify.org; echo          # must be 80.225.254.132, or Dhan orders fail
systemctl status dhan-src-route.timer --no-pager
```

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
