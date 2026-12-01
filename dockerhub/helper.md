# hb-ui helper

> **Unofficial.** hb-ui is a community project. It is not made, endorsed or supported by HashBackup or its author. HashBackup is not included in this image.

> **Maintenance mode.** HashBackup is no longer maintained, so hb-ui gets bug and security fixes only, no new features. It's for people who already run HashBackup.

The privileged half of hb-ui, a browse-and-restore UI for an existing HashBackup setup. It runs alongside [`mrsuttonmann/hb-ui-web`](https://hub.docker.com/r/mrsuttonmann/hb-ui-web).

The helper runs your host's `hb` binary, bind-mounted read-only, against your backup directory. It accepts only `hb versions`, `stats`, `ls`, `ls -a` and `get`. Arguments are validated, there's no shell, and `get` always restores into a new, empty folder, never over the original files. It runs as root with only `CHOWN DAC_OVERRIDE FOWNER FSETID`, has no published ports and has a read-only root filesystem.

## Setup

Get `docker-compose.yml` and `.env.example` from [GitHub](https://github.com/MrSuttonmann/hashbackup-ui), then:

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose pull
docker compose up -d
```

The [README](https://github.com/MrSuttonmann/hashbackup-ui#readme) covers every setting and some first-run checks.

## Tags

`latest`, `1`, `1.0`, `1.0.0` and so on, plus `sha-<commit>` for every build. Images are built for amd64 and arm64.

## License

MIT. HashBackup is a separate product under its own license.
