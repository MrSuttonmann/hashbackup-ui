# hb-ui web

> **Unofficial.** hb-ui is a community project. It is not made, endorsed or supported by HashBackup or its author. HashBackup is not included in this image.

> **Maintenance mode.** HashBackup is no longer maintained, so hb-ui gets bug and security fixes only, no new features. It's for people who already run HashBackup.

The web front end of hb-ui, a browse-and-restore UI for an existing HashBackup setup. It runs alongside [`mrsuttonmann/hb-ui-helper`](https://hub.docker.com/r/mrsuttonmann/hb-ui-helper), which runs your host's `hb` binary. This container never sees your backup: it only talks to the helper over a Unix socket, runs as uid 10001 with no capabilities and has a read-only filesystem.

- Browse any backup version, or jump to a date
- See a file's history and restore or download any saved copy
- Compare a folder between two versions
- Restore into a scratch directory, cancel restores and delete restored copies

## Setup

Get `docker-compose.yml` and `.env.example` from [GitHub](https://github.com/MrSuttonmann/hashbackup-ui), then:

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose pull
docker compose up -d
```

The [README](https://github.com/MrSuttonmann/hashbackup-ui#readme) covers every setting.

## Tags

`latest`, `1`, `1.0`, `1.0.0` and so on, plus `sha-<commit>` for every build. Images are built for amd64 and arm64.

## License

MIT. HashBackup is a separate product under its own license.
