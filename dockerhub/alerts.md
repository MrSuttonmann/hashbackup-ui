# hb-ui alerts

> **Unofficial.** hb-ui is a community project. It is not made, endorsed or supported by HashBackup or its author. HashBackup is not included in this image.

> **Maintenance mode.** HashBackup is no longer maintained, so hb-ui gets bug and security fixes only, no new features. It's for people who already run HashBackup.

The backup watcher in hb-ui, a browse-and-restore UI for an existing HashBackup setup. It runs alongside [`mrsuttonmann/hb-ui-helper`](https://hub.docker.com/r/mrsuttonmann/hb-ui-helper) and [`mrsuttonmann/hb-ui-web`](https://hub.docker.com/r/mrsuttonmann/hb-ui-web).

It asks the helper for `hb versions` every 15 minutes by default and works out how old your newest backup is. It can send a notification (through [Apprise](https://github.com/caronc/apprise/wiki)) when a backup is overdue, when hb can't be read, and as soon as a restore finishes. It can also ping a heartbeat URL (Healthchecks, Uptime Kuma and similar) after each check, and it serves `GET /health` on port 8081 for monitors that poll. Everything is configured in the hb-ui web UI's Settings screen, not with environment variables.

It runs as uid 10002 with no capabilities and a read-only root filesystem. It can't see your backup, the hb binary or the restore folder, and the helper only lets it run `hb versions` and list restore jobs. It sits on its own Docker network so it can't reach the web UI. Restore notifications leave out file paths unless you turn that on.

## Setup

Get `docker-compose.yml` and `.env.example` from [GitHub](https://github.com/MrSuttonmann/hashbackup-ui), then:

```sh
cp .env.example .env      # set HB_BACKUP_DIR, HB_BINARY, HB_RESTORE_DIR, UI_PASSWORD
docker compose pull
docker compose up -d
```

The compose file starts hb-alerts with the other two. The [README](https://github.com/MrSuttonmann/hashbackup-ui#health-and-alerts) explains how to set up notifications and pings.

## Tags

`latest`, `1`, `1.1`, `1.1.0` and so on (this image starts at 1.1.0), plus `sha-<commit>` for every build. Images are built for amd64 and arm64.

## License

MIT. HashBackup is a separate product under its own license.
