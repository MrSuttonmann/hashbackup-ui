# hb-ui: a browse-and-restore web UI for HashBackup

> **hb-ui is an unofficial, community project.** It is not made, endorsed or supported by HashBackup or its author. Please report problems with hb-ui to this project's issue tracker, not to HashBackup support. HashBackup is a separate product with its own license; this project does not include or redistribute it.

> **Maintenance mode.** HashBackup itself is no longer maintained, so hb-ui is in maintenance mode: it will get bug and security fixes, but no new features. It's meant for people who already run HashBackup. If you're choosing a backup tool today, pick one that's actively maintained.

A small web UI for an existing HashBackup setup. It doesn't touch your backup jobs, destinations or config. You can:

- browse any backup version, or jump to the backup from a given date
- see a file's history (every saved copy) and restore or download any of them
- compare a folder between two versions to see what was added, removed or changed
- restore files or folders into a scratch directory, cancel a running restore, and delete restored copies when you're done
- download single files up to a size limit (50 MB by default) straight to your browser
- see how recent your last backup is, and get a notification or a heartbeat ping when backups go stale (see [Health and alerts](#health-and-alerts))

## How it's put together

There are three containers. hb-web and hb-alerts each talk to hb-helper over a Unix socket in a private Docker volume, and hb-web also talks to hb-alerts over a second one:

| | hb-helper | hb-web | hb-alerts |
|---|---|---|---|
| Runs as | root, with only `CHOWN DAC_OVERRIDE FOWNER FSETID` | uid 10001, no capabilities | uid 10002, no capabilities |
| Can see | the hb binary (read-only), your backup dir, the restore dir | only the sockets | the helper's socket, its own socket and its settings volume. Not the backup. |
| Ports | none | 8080 (published on `127.0.0.1:8088` by default) | 8081 (published on `127.0.0.1:8089` by default) |
| Does | runs `hb versions`, `stats`, `ls`, `ls -a`, `get` and `jobs` | serves the UI, parses hb's output, compares listings | checks how recent the last backup is, sends notifications and pings, serves `/health` |

The helper only accepts those commands. Arguments are validated, hb is run without a shell, every command is pinned to `-c /backup`, and `hb get` always runs inside a new, empty folder: a restore folder under the restore directory, or a private temp folder for a download, which is deleted straight after. `--orig` is never passed, so nothing is ever overwritten in place. The only things the helper deletes are restore folders it created itself, matched by name and checked to sit directly inside the restore directory. All three containers have read-only root filesystems and `no-new-privileges`.

Downloads check the file's size with `hb ls` before fetching it, so an oversized file is refused before anything is pulled from a remote destination. Set `DOWNLOAD_MAX_MB=0` to turn downloads off.

Only one hb command runs at a time. While a restore is running, browsing returns "busy" until it finishes.

The helper checks which container is calling it. hb-alerts (uid 10002, set by `HB_ALERTS_UID`) may only run `versions`, `jobs` and `jobs_wait` (which lists jobs once one finishes), so it can read backup times and restore results but can't browse, restore or delete anything. Any other caller keeps the full command set. hb-alerts is also on its own Docker network, so it can't reach hb-web. This check relies on user IDs meaning the same thing in all three containers, so it assumes you haven't remapped users differently per container (for example with user-namespace remapping). If the helper can't look up the caller's uid, it refuses the request.

## Health and alerts

hb-alerts runs by default. Out of the box it only checks the backup and serves the health URL; it sends nothing until you set it up. Two screens in the UI cover it:

- **Status** shows the newest backup (version, when it started, how long it took), the last ~14 versions, an overdue warning, and what hb-alerts last did.
- **Settings** is where you configure everything: notification targets, server name, how many hours without a backup counts as overdue (26 by default), how often to check (every 15 minutes), how many failed checks before "can't read backup" (3), restore notifications, and ping URLs. There are no environment variables for these. Settings are validated when you save, and saving triggers a check straight away. If hb-alerts isn't running, the UI says so and everything else keeps working.

**Notifications** go through [Apprise](https://github.com/caronc/apprise/wiki), which supports ntfy, Telegram, Discord, email and many more. Add one or more Apprise URLs in Settings and use **Send test notification** to check them. You get a message when a backup becomes overdue, when hb can't be read, when either clears, and when a restore finishes or fails (this one can be turned off). Restore notifications go out within a second or two of the restore ending: hb-alerts asks the helper to tell it as soon as one finishes, rather than waiting for the next check. If sending fails, it's retried on the next check. Saved URLs are never shown in full again; remove and re-add one to change it.

Restore notifications leave out file paths by default. If you turn on **include paths** in Settings, the restore folder's path is sent to your notification service, which may be a third party such as a public ntfy topic. Only turn it on if you're happy with that.

**Heartbeat pings** suit monitors like Healthchecks, Uptime Kuma push monitors and Better Stack heartbeats. Set **Ping URL** and hb-alerts requests it after every check that finds a recent backup. Set **Failure ping URL** and it's requested after every check that finds the backup overdue or unreadable. For Healthchecks, use the same URL with `/fail` on the end. If you leave the failure URL empty, the monitor simply notices the missing pings. While a long restore keeps hb busy, the last result is pinged again so the monitor doesn't think hb-ui has died.

**Health URL.** `GET /health` on `ALERTS_BIND` (`http://127.0.0.1:8089/health` by default) is for monitors that poll, such as an Uptime Kuma HTTP monitor. It returns `200` when the last check found a backup within the limit, `200` with status `unknown` before the first successful check, and `503` when the backup is overdue or can't be read. The JSON body has the status, newest version and its time, age in hours, the overdue limit, last check time and last error. It has no login and never includes file names or paths, so keep it on localhost or behind your reverse proxy.

## Setup

Prebuilt images for amd64 and arm64 are on Docker Hub as `mrsuttonmann/hb-ui-web`, `mrsuttonmann/hb-ui-helper` and `mrsuttonmann/hb-ui-alerts`. You only need `docker-compose.yml` and `.env.example` from this repo:

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose pull
docker compose up -d
```

To build the images yourself instead, run `docker compose up -d --build`. Pin a release by setting `HBUI_TAG` in `.env`.

Then open `http://127.0.0.1:8088` (or put it behind your reverse proxy) and log in with `UI_USER` / `UI_PASSWORD`.

`UI_AUTH=off` turns off the UI's own login, so if you also put `UI_BIND` on a LAN address, anything that can reach that address, including any other container on the host, can browse and restore without logging in. Keep `UI_AUTH` on, or keep the UI on localhost behind your reverse proxy.

Restored files land in `HB_RESTORE_DIR/<date>-<version>-<id>/` on the host with their original ownership. They're usually root-owned, so use `sudo` to copy them where you need them. Restore logs are kept in `HB_RESTORE_DIR/.hbui-jobs/`.

### Upgrading from 1.0

1.1 adds a third container, hb-alerts, and the compose file is what starts it, so pulling new images alone isn't enough:

1. Get the new `docker-compose.yml` from this repo and replace yours. If you changed yours, carry your changes across.
2. Optionally add `ALERTS_BIND` from the new `.env.example` to your `.env` (it defaults to `127.0.0.1:8089`).
3. Run `docker compose pull && docker compose up -d`.

hb-alerts sends nothing until you set up notifications or pings in Settings.

## Environment variables

### In `.env`

`docker-compose.yml` reads these from `.env`. Paths are on the host.

| Variable | Default | What it does |
|---|---|---|
| `HB_BACKUP_DIR` | none (required) | Your HashBackup backup directory, the one holding `key.conf` and `hb.db`. Mounted into the helper at `/backup`. |
| `HB_BINARY` | `/usr/local/bin/hb` | The `hb` binary on the host. Mounted read-only into the helper. |
| `HB_RESTORE_DIR` | `/srv/hb-restore` | Where restores are written. Created if missing. |
| `UI_USER` | `admin` | Username for the UI's basic-auth login. |
| `UI_PASSWORD` | none | Password for the UI's login. Required unless `UI_AUTH=off`: the web container won't start without one. |
| `UI_AUTH` | `on` | Set to `off` to turn off the UI's own login. Only do this if your reverse proxy handles authentication. |
| `UI_BIND` | `127.0.0.1:8088` | Host address and port the UI is published on. Use e.g. `8088` to reach it from your LAN. |
| `ALERTS_BIND` | `127.0.0.1:8089` | Host address and port for hb-alerts' `/health` URL. |
| `HB_START_PATH` | `/` | Folder the browser opens on. |
| `DOWNLOAD_MAX_MB` | `50` | Largest single file that can be downloaded straight to the browser, in MB. `0` turns downloads off. |
| `HBUI_TAG` | `latest` | Image tag to run, e.g. `1.0.0`. |
| `HBUI_IMAGE_NS` | `mrsuttonmann` | Docker Hub namespace to pull the images from. |

### Advanced

These aren't in `.env.example`. To change one, add it to the service's `environment:` block in `docker-compose.yml`.

**hb-helper**

| Variable | Default | What it does |
|---|---|---|
| `HB_MAX_LS_LINES` | `50000` | Most lines read from a single `hb ls`. Longer listings are cut off and the UI says so. |
| `HB_LS_TIMEOUT` | `180` | Seconds a listing or file-history command may run. |
| `HB_INFO_TIMEOUT` | `120` | Seconds `hb versions` and `hb stats` may run. |
| `HB_DOWNLOAD_TIMEOUT` | `600` | Seconds a browser download may take to fetch the file. |
| `HB_LOCK_WAIT` | `3` | Seconds a request waits for another hb command to finish before returning "busy". |
| `HB_ALERTS_UID` | `10002` | The uid hb-alerts runs as. That caller may only run `versions` and `jobs`. Change it only if you change the uid hb-alerts runs as. |

**hb-web**

| Variable | Default | What it does |
|---|---|---|
| `HB_CACHE_TTL` | `300` | Seconds a folder listing is cached. Lower it if you want new backups to show up sooner. |

**hb-alerts**

| Variable | Default | What it does |
|---|---|---|
| `HB_WEB_UID` | `10001` | The uid hb-web runs as. Only that caller may use hb-alerts' control socket. Change it only if you change the uid hb-web runs as. |
| `ALERTS_PORT` | `8081` | Port the health URL listens on inside the container. |

Like the uid check on the helper, `HB_ALERTS_UID` and `HB_WEB_UID` assume containers aren't user-namespace remapped differently from one another.

All three containers read `HB_SOCKET` (the Unix socket to the helper, `/run/hbui/helper.sock`). hb-web and hb-alerts also read `ALERTS_SOCKET` (`/run/hbui-alerts/alerts.sock`), hb-alerts reads `ALERTS_DATA` (`/data`, where its settings and state live), and the helper reads `HB_BIN`, `HB_BACKUP_DIR` and `HB_RESTORE_DIR` for paths inside the container. Their built-in defaults match the compose file's mounts (the compose file also sets `HB_BACKUP_DIR` and `HB_RESTORE_DIR` explicitly), so leave them alone. Note that inside the helper, `HB_BACKUP_DIR` and `HB_RESTORE_DIR` are the container paths `/backup` and `/restore`, not the host paths from `.env`.

## First-run checks

Before relying on it, run these to confirm hb behaves in the container as it does on the host:

```sh
docker compose logs hb-helper                    # warnings about the hb binary or key.conf?
docker compose exec hb-helper hb versions -c /backup
docker compose exec hb-helper hb ls -c /backup -l /etc | head -20
```

A few things are worth knowing:

- **Listing format.** The UI parses `hb ls -l` output. It expects lines that start with a mode string (`drwxr-xr-x …`) and end with the full path, and it falls back to plain `/path` lines. It handles `hb ls` being recursive or not. If folders come up empty, compare the output of the command above with what the UI shows.
- **File history** uses `hb ls -a -l <file>`. Check it lists one line per saved copy: `docker compose exec hb-helper hb ls -c /backup -a -l /etc/hosts`. If a copy was saved in a version that `retain` has since pruned, the UI restores it from the next active version that still contains it.
- **Compare** looks at one folder at a time. Open a subfolder to compare inside it.
- **Passphrase-protected keys.** If your `key.conf` asks for a passphrase, hb can't prompt from inside the helper, so commands will fail. A key without a passphrase works.
- **Remote fetches.** If you use `cache-size-limit`, restores download archive files from your destinations, so the helper keeps network access by default. If your local backup directory is a complete copy, uncomment `network_mode: none` in the compose file.
- **The backup dir is mounted read-write** because hb may update its lock or cache even when listing. The helper never runs a command that changes the backup.
- **Large folders.** Listings stop at 50,000 lines (`HB_MAX_LS_LINES`), and the UI says when a listing was cut short. Set `HB_START_PATH` to open somewhere more specific than `/`.

## Updating HashBackup

The hb binary is bind-mounted from the host, so upgrading HashBackup on the host is all you need to do. Restart the helper afterwards: `docker compose restart hb-helper`.

## Publishing images

`.github/workflows/docker-publish.yml` builds all three images for `linux/amd64` and `linux/arm64`. Pull requests only build. Pushes to `main` publish `latest`, and tags like `v1.2.3` publish `1.2.3`, `1.2` and `1`. Every published build also gets a `sha-<commit>` tag.

It needs two repository secrets: `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a Docker Hub access token with read/write scope). Images go to that user's namespace unless you set a `DOCKERHUB_NAMESPACE` repository variable.

To keep the Docker Hub overviews in sync, add a third secret, `DOCKERHUB_README_TOKEN`: a Docker Hub access token with Read, Write & Delete scope. Pushes to `main` then publish `dockerhub/web.md`, `dockerhub/helper.md` and `dockerhub/alerts.md` as the three repos' overviews. Without the secret, that step is skipped.

## License

hb-ui is released under the [MIT License](LICENSE). That covers hb-ui's own code only. HashBackup is a separate product under its own license terms, and you need your own copy of it. "HashBackup" is used here only to describe what this software works with.
