# hb-ui: a browse-and-restore web UI for HashBackup

> **hb-ui is an unofficial, community project.** It is not made, endorsed or supported by HashBackup or its author. Please report problems with hb-ui to this project's issue tracker, not to HashBackup support. HashBackup is a separate product with its own license; this project does not include or redistribute it.

A small web UI for an existing HashBackup setup. It doesn't touch your backup jobs, destinations or config. You can:

- browse any backup version, or jump to the backup from a given date
- see a file's history (every saved copy) and restore or download any of them
- compare a folder between two versions to see what was added, removed or changed
- restore files or folders into a scratch directory, cancel a running restore, and delete restored copies when you're done
- download single files up to a size limit (50 MB by default) straight to your browser

## How it's put together

There are two containers that talk over a Unix socket in a private Docker volume:

| | hb-helper | hb-web |
|---|---|---|
| Runs as | root, with only `CHOWN DAC_OVERRIDE FOWNER FSETID` | uid 10001, no capabilities |
| Can see | the hb binary (read-only), your backup dir, the restore dir | only the socket |
| Ports | none | 8080 (published on `127.0.0.1:8088` by default) |
| Does | runs `hb versions`, `stats`, `ls`, `ls -a` and `get` | serves the UI, parses hb's output, compares listings |

The helper only accepts those commands. Arguments are validated, hb is run without a shell, every command is pinned to `-c /backup`, and `hb get` always runs inside a new, empty folder: a restore folder under the restore directory, or a private temp folder for a download, which is deleted straight after. `--orig` is never passed, so nothing is ever overwritten in place. The only things the helper deletes are restore folders it created itself, matched by name and checked to sit directly inside the restore directory. Both containers have read-only root filesystems and `no-new-privileges`.

Downloads check the file's size with `hb ls` before fetching it, so an oversized file is refused before anything is pulled from a remote destination. Set `DOWNLOAD_MAX_MB=0` to turn downloads off.

Only one hb command runs at a time. While a restore is running, browsing returns "busy" until it finishes.

## Setup

Prebuilt images for amd64 and arm64 are on Docker Hub as `mrsuttonmann/hb-ui-web` and `mrsuttonmann/hb-ui-helper`. You only need `docker-compose.yml` and `.env.example` from this repo:

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose pull
docker compose up -d
```

To build the images yourself instead, run `docker compose up -d --build`. Pin a release by setting `HBUI_TAG` in `.env`.

Then open `http://127.0.0.1:8088` (or put it behind your reverse proxy) and log in with `UI_USER` / `UI_PASSWORD`.

Restored files land in `HB_RESTORE_DIR/<date>-<version>-<id>/` on the host with their original ownership. They're usually root-owned, so use `sudo` to copy them where you need them. Restore logs are kept in `HB_RESTORE_DIR/.hbui-jobs/`.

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

`.github/workflows/docker-publish.yml` builds both images for `linux/amd64` and `linux/arm64`. Pull requests only build. Pushes to `main` publish `latest`, and tags like `v1.2.3` publish `1.2.3` and `1.2`. Every published build also gets a `sha-<commit>` tag.

It needs two repository secrets: `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a Docker Hub access token with read/write scope). Images go to that user's namespace unless you set a `DOCKERHUB_NAMESPACE` repository variable.

## License

hb-ui is released under the [MIT License](LICENSE). That covers hb-ui's own code only. HashBackup is a separate product under its own license terms, and you need your own copy of it. "HashBackup" is used here only to describe what this software works with.
