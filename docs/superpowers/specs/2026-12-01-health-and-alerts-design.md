# Health and alerts (v1.1) — design

Date: 2026-12-01
Status: draft, awaiting approval

## Why

hb-ui is now public. Its owner gets a Healthchecks ping from their own backup script, but that's custom to their setup; most other HashBackup users have nothing telling them a backup stopped running. An unwatched backup is the one that fails silently. hb-ui already reads the backup, so it can notice when backups stop arriving and say so: when you open the UI, through notifications, and to the uptime monitors people already run.

The owner wants end users to have as many notification choices as possible, and as **few environment variables to set as possible**: alerting is configured in the UI.

## Goals

- A **status view** in the UI that answers "is my backup OK?" at a glance.
- An **alerts container** that watches the backup and sends notifications through Apprise (ntfy, Discord, Telegram, Gotify, Pushover, email, ~100 others).
- **Outgoing pings** for heartbeat monitors such as Healthchecks.
- A **health URL** for monitors that poll, such as Uptime Kuma.
- **All alert settings configured in the UI**, with a test button. Turning alerts on needs no `.env` changes.
- Ship as **v1.1.0**, with a third published image.

## Non-goals (for this release)

- Destination status ("is B2 caught up?"): needs a new hb command and investigation of what hb reports.
- Alerts on backups that shrank or grew sharply: too prone to false alarms without more thought.
- Moving non-alert settings (`HB_START_PATH`, `DOWNLOAD_MAX_MB`, …) into the UI. Possible later.
- Running or scheduling backups. hb-ui never changes the backup.

## Anti-goals

- **Weakening the helper.** The root helper must not gain network needs, new dependencies, settings storage, or new commands that change anything. It must still work with `network_mode: none`.
- **The alerts container becoming a way in.** It must not be able to restore, download, cancel or delete anything, even if compromised.
- **Alert spam.** Each condition notifies once when it starts and once when it clears, never on every check, and not again after a container restart.
- **False alarms from "busy".** A check that can't run because a restore holds the helper's lock is not a failure.
- **Secrets leaking back out.** Notification URLs often contain tokens; once saved, the UI never shows them in full again.

## Approaches considered

### Where the watcher runs

| | Option | Trade-off |
|---|---|---|
| A | Background thread in hb-web | No new image; but hb-web has no storage, so state is lost on restart, and the UI container takes on a second job. |
| B | In hb-helper | Never sees "busy"; but puts Apprise and network access into the root container. Ruled out (anti-goal). |
| **C (chosen)** | **New `hb-alerts` container** | Cleanest separation; keeps state on its own volume. Costs a third image to build, publish and document. |

The health URL lives in hb-alerts too (owner's decision), so everything to do with watching the backup is in one container.

### Where UI-edited settings live

| | Option | Trade-off |
|---|---|---|
| **1 (chosen)** | **hb-alerts stores them and serves its own Unix socket, mounted only by hb-web** | Connections can only start from hb-web, so the network separation holds. Gives the UI live alert status and a test button. |
| 2 | Shared settings volume written by hb-web, re-read by hb-alerts | Simpler, but no live status or test button without extra plumbing, and hb-web gains write access to disk. |
| 3 | The helper stores them | Puts a settings store, and secrets, into the root container. Ruled out (anti-goal). |

### Notification library

**Apprise** (owner wants maximum choice). Plain ntfy or plain webhooks were the alternatives; Apprise covers both and more for one dependency. Outgoing pings are plain HTTP requests, not Apprise.

## Design

### 1. Helper: per-caller permissions

Today anything that can reach the helper's socket can run every command. The helper will read the caller's uid from the Unix socket (`SO_PEERCRED`) and:

- uid **10002** (hb-alerts, configurable as `HB_ALERTS_UID`) may run only `versions` and `jobs`. Anything else is refused with "That command isn't allowed."
- every other uid keeps today's full command set, so existing deployments are unaffected.

### 2. Helper: report its time zone

hb prints dates in the helper container's local time (UTC unless `TZ` is set). The `versions` reply gains `tz` (the helper's `TZ` value, if any) and `utc_offset` (seconds east of UTC right now). Consumers convert each date with the named zone when there is one, so dates before a daylight-saving change come out right, and fall back to the fixed offset otherwise. hb-web and hb-alerts install the `tzdata` package so zone names resolve in the slim images. Both compute ages in UTC.

No other helper changes.

### 3. Shared parsing

hb-web already parses `hb versions` (`parse_version_table` and fallbacks in `web/app.py`). hb-alerts needs the same parsing plus "newest version, its start/end time and age". Builder's call how to share it: a shared module with repo-root build contexts, or a small duplicated module with a test that keeps them in step. Parsed fields per version: number, start, end, duration, files, file space.

### 4. hb-alerts container

New directory `alerts/`, image `mrsuttonmann/hb-ui-alerts`. **Runs by default** in `docker-compose.yml`: with nothing configured it only checks the backup and serves the health URL, which is harmless, and turning alerts on is then purely a UI action.

**Runs as** uid 10002, `cap_drop: [ALL]`, `no-new-privileges`, read-only root filesystem, tmpfs `/tmp`. Mounts:
- `hbui-sock` (the helper's socket, as a client),
- `hbui-alerts-sock` at `/run/hbui-alerts` (its own socket, which it serves),
- `hbui-alerts` at `/data` (settings and state).

Needs outbound network for notifications and pings. No access to the backup, the hb binary or the restore directory.

**Own network.** hb-alerts goes on its own compose network, separate from hb-web's. Otherwise it could reach `http://hb-web:8080`, and with `UI_AUTH=off` (login left to a reverse proxy) that would let it restore, download or delete through the UI, which the uid check alone doesn't prevent.

#### Check loop

Every *check interval* minutes:

1. Ask the helper for `versions`. Outcomes:
   - **ok** → work out the newest version's age (from its start time, in UTC).
   - **busy** → skip this round; no state change.
   - **hb failed / helper unreachable / unreadable reply** → count a failed check.
2. Ask the helper for `jobs` and look for restores that finished since the last check.
3. Update state, send notifications and pings, save state.

Settings changes from the UI take effect on the next check; saving also triggers a check straight away.

#### Conditions and notifications

| Condition | Starts when | Clears when | Notifies |
|---|---|---|---|
| Backup overdue | newest version older than the *overdue limit* | a newer version appears within the limit | on start ("No backup for 31 hours; last was v123 at …") and on clear ("Backups are back: v124 at …") |
| Can't read backup | *failed checks* consecutive failures | a successful check | on start (with hb's last error lines) and on clear |
| Restore finished | a job moves to `done` or `failed` | — | once per job (version, result, duration, restore folder name). `cancelled` doesn't notify. Can be turned off. |

"Busy" never counts as failed. While "can't read backup" is active, the overdue condition is left as it was (we don't know).

**No paths by default.** Notifications often go to third-party services (a public ntfy.sh topic is the common case), so restore notifications leave out the restored path unless *include paths* is on. The setting's help text says what that sends where.

**Sending.** A failed send is logged and retried on the next check, so a transition isn't lost when the notification service is briefly down (the transition counts as notified only once sending succeeds). Titles start with `hb-ui:` and include the *server name* so people with several servers can tell them apart.

#### Outgoing pings

For heartbeat monitors (Healthchecks, Uptime Kuma push monitors, Better Stack heartbeats…). Two optional settings:

- **Ping URL**: requested after every check whose result is OK.
- **Failure ping URL**: requested after every check whose result is overdue or can't-read. If empty, nothing is sent on failure and the monitor notices the missing OK pings instead. The help text shows the Healthchecks form (`…/fail`).

On **busy**, the last known result is pinged again, so a long restore doesn't make a heartbeat monitor think hb-ui has died. Pings are plain HTTP GETs with a short timeout; failures are logged, not retried (the next check pings again).

#### State

`/data/state.json`: active conditions, the newest version seen, the consecutive-failure count, the IDs of finished jobs already notified, and the last check's time and result. On the very first start (no state file), all already-finished jobs are marked as seen, and no "cleared" notification is sent for conditions that were never raised. If the state file is unreadable, start fresh and log a warning.

#### Settings

Stored in `/data/settings.json`, edited only through the UI:

| Setting | Default |
|---|---|
| Notification targets (Apprise URLs, a list) | none |
| Server name (in titles) | the container's hostname |
| Overdue limit (hours) | 26 |
| Check interval (minutes) | 15 |
| Failed checks before "can't read backup" | 3 |
| Restore notifications | on |
| Include paths in notifications | off |
| Ping URL | none |
| Failure ping URL | none |

hb-alerts validates every setting (ranges for numbers; Apprise must accept each target; ping URLs must be http/https) and rejects the whole save with field-level errors if anything is invalid.

**Secrets.** Once saved, notification targets and ping URLs are never sent back in full. The UI gets a redacted form (scheme and host plus the last 4 characters, e.g. `ntfys://ntfy.sh/…opic`) and an opaque ID per target. Targets can be added or removed, not edited in place. The settings file is readable only by uid 10002.

#### Control socket

hb-alerts listens on `/run/hbui-alerts/alerts.sock`, same framing as the helper (one JSON request line, one JSON reply). It only accepts callers with hb-web's uid (10001, configurable as `HB_WEB_UID`), via `SO_PEERCRED`. Commands:

- `status` → last check time and result, active conditions, newest version and age, last error, last notification/ping result.
- `get_settings` → settings with secrets redacted.
- `save_settings` → validate, save, run a check; reply with errors or the new settings.
- `test` → send a test notification to every target (or one target by ID) and a test ping, reporting success or the error for each.

#### Health URL

Small HTTP server on port 8081 in the container, published as `127.0.0.1:8089` by default (`ALERTS_BIND`). No auth: it shows only status, not file names or paths.

- `GET /health` → `200` when the last successful check found a backup within the limit; `503` when overdue or when "can't read backup" is active; `200` with status `unknown` before the first successful check.
- JSON body: `status` (`ok` / `overdue` / `error` / `unknown`), `newest_version`, `newest_backup_utc`, `age_hours`, `overdue_hours`, `last_check_utc`, `last_error`.

### 5. hb-web: Status and Settings

hb-web mounts `hbui-alerts-sock` and talks to hb-alerts through it. If hb-alerts isn't reachable, the UI says so ("Alerts aren't running: start the hb-alerts container") and everything else keeps working.

**Status** (header button, next to "Backup stats", which stays):
- the newest backup: version, when it started (local and "x hours ago"), how long it took
- a table of the last ~14 versions: date, duration, files, space added
- an overdue warning, using the overdue limit from hb-alerts' settings when hb-alerts is reachable (no warning otherwise)
- alerts status from hb-alerts: last check, active conditions, last notification/ping result

hb-web works out the backup facts from `versions` itself, so they show even without hb-alerts.

**Settings** (header button): a form for every setting in §4, with the target list (add / remove, redacted), help text and links to the Apprise URL docs, field-level errors from hb-alerts, and **Send test notification** / **Send test ping** buttons showing per-target results.

Both screens will be shown to the owner as mockups before the UI is built.

### 6. Compose, config, publishing

- `docker-compose.yml`: add the `hb-alerts` service (default on), the `hbui-alerts` and `hbui-alerts-sock` volumes, and a separate network for hb-alerts. Mount `hbui-alerts-sock` in hb-web.
- `.env.example`: only `ALERTS_BIND` is new. All alert configuration happens in the UI.
- Workflow: add `alerts` to the build matrix; add `dockerhub/alerts.md` for its Docker Hub overview.
- README: "Health and alerts" section, the uid-based permission note, an update to the containers table, and the new variables (`ALERTS_BIND`, plus the advanced `HB_ALERTS_UID` / `HB_WEB_UID`).
- Release as v1.1.0. Upgrading users get hb-alerts automatically on their next `docker compose pull && up -d`, with nothing sent until they configure it.

## Owner's decisions

- Alerts are mainly for other users; the owner's own setup already has Healthchecks.
- Maximum notification choice → Apprise.
- Separate `hb-alerts` container (approach C). Health URL lives in it.
- Outgoing pings, for Healthchecks-style monitors.
- Alert settings are configured in the UI, to keep environment variables to a minimum.
- Settings stored by hb-alerts and reached over its own socket from hb-web (option 1).
- Health and alerts first; "finding files" and "other people's setups" are later, separate projects.

## Calls made by Claude (open to correction)

- hb-alerts runs by default; with nothing configured it only serves the health URL.
- Only alert settings move to the UI in this release.
- Default overdue limit 26 hours; check every 15 minutes; 3 failed checks before "can't read backup".
- Restore notifications on by default; cancelled restores don't notify; paths left out unless turned on.
- On "busy", the last known result is pinged again.
- Secrets are shown redacted after saving; targets can be added or removed, not edited.
- Helper permissions by uid, defaulting to full access for unknown uids (backward compatible).
- The helper sends its time-zone name as well as the offset.
- hb-alerts gets its own compose network; its control socket only accepts hb-web's uid.
- Health URL unauthenticated, published on localhost only by default.

## Left to the builder

- How the `versions` parsing is shared (§3).
- HTTP server, scheduler and socket server implementation in hb-alerts (stdlib is fine; Apprise is the only required dependency).
- Exact notification wording.
- Test setup: the repo has no tests today. Add pytest unit tests at least for version parsing, time-zone/age conversion, the alert state machine (transitions, busy, first start, failed sends, pings), settings validation and redaction.

## To verify during build

- How `hb versions` behaves while a backup is running (does it wait, fail with a lock error, or show a partial version?). The checker must treat that as "busy", not as overdue or failed.
- Whether an interrupted backup shows up in `hb versions` at all, and if so how to tell it apart.
- That `SO_PEERCRED` reports the expected uids across containers sharing a socket volume, including under rootless Docker / userns-remap. If uids can't be trusted there, document the limitation.
