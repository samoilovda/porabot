# Deploy

Merging to `main` deploys. The server does it: `porabot-autodeploy.timer` looks at `origin/main` every 5 minutes and runs `autodeploy.sh`. GitHub holds no key to the server.

A commit goes live only when the `test` job (`.github/workflows/ci.yml`) has passed on it. The script then builds the image, runs `scripts/backup.sh` and `scripts/verify_backup.sh` from the new commit, switches the live checkout, starts the container, and waits for `healthy` and for the Mini App address to answer. On failure it goes back to the previous image and commit and records the bad commit in `state/failed`.

## Commands on the server
```bash
sudo -u deploy /srv/porabot-autodeploy/autodeploy.sh --rollback
sudo -u deploy /srv/porabot-autodeploy/autodeploy.sh --force
sudo systemctl disable --now porabot-autodeploy.timer
journalctl -u porabot-autodeploy -n 50
```
After `--rollback` the timer skips the current `origin/main`; the next commit deploys as usual.

## Install
From a checkout of this repository on the server:
```bash
sudo install -d -o deploy -g deploy -m 750 /srv/porabot-autodeploy
sudo -u deploy git clone -q https://github.com/samoilovda/porabot /srv/porabot-autodeploy/repo
sudo install -o deploy -g deploy -m 755 deploy/autodeploy.sh /srv/porabot-autodeploy/
sudo install -m 644 deploy/porabot-autodeploy.service deploy/porabot-autodeploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now porabot-autodeploy.timer
```
The installed script is a copy: repeat the `install … autodeploy.sh` line after changing it here.
