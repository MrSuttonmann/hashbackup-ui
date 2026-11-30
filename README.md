# hb-ui: a browse-and-restore web UI for HashBackup

A small web UI for an existing HashBackup setup. You can pick a backup version, browse its files and restore a file or folder into a scratch directory. It doesn't touch your backup jobs, destinations or config.

## How it's put together

There are two containers that talk over a Unix socket in a private Docker volume:

| | hb-helper | hb-web |
|---|---|---|
| Runs as | root, with only `CHOWN DAC_OVERRIDE FOWNER FSETID` | uid 10001, no capabilities |
| Can see | the hb binary (read-only), your backup dir, the restore dir | only the socket |
| Ports | none | 8080 (published on `127.0.0.1:8088` by default) |
| Does | runs `hb versions`, `stats`, `ls` and `get` | serves the UI and parses hb's output |

The helper only accepts those four commands. Arguments are validated, hb is run without a shell, every command is pinned to `-c /backup`, and `hb get` always runs inside a new, empty folder under the restore directory. `--orig` is never passed, so a restore can't overwrite anything in place. Both containers have read-only root filesystems and `no-new-privileges`.

Only one hb command runs at a time. While a restore is running, browsing returns "busy" until it finishes.

## Setup

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose up -d --build
```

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
- **Passphrase-protected keys.** If your `key.conf` asks for a passphrase, hb can't prompt from inside the helper, so commands will fail. A key without a passphrase works.
- **Remote fetches.** If you use `cache-size-limit`, restores download archive files from your destinations, so the helper keeps network access by default. If your local backup directory is a complete copy, uncomment `network_mode: none` in the compose file.
- **The backup dir is mounted read-write** because hb may update its lock or cache even when listing. The helper never runs a command that changes the backup.
- **Large folders.** Listings stop at 50,000 lines (`HB_MAX_LS_LINES`), and the UI says when a listing was cut short. Set `HB_START_PATH` to open somewhere more specific than `/`.

## Updating HashBackup

The hb binary is bind-mounted from the host, so upgrading HashBackup on the host is all you need to do. Restart the helper afterwards: `docker compose restart hb-helper`.
