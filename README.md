# Superset traffic dashboards (demo)

Apache Superset 6.1.0 with Jalali (Persian calendar) dates, a traffic dashboard scoped by
company, the same dashboard embedded in a small host app, and optional Keycloak login.

| | |
|---|---|
| Superset | http://localhost:8088 (`admin` / `admin`) |
| Host app | http://localhost:8090 |
| Vehicle backup | `127.0.0.1:5441`, database `CrimeManagementDb` |

Open the host app to pick a user from `um."User"` and a company from `um."Company"`. Those tables stay in the 1 May backup. The guest token lists that company and every company under it. `traffic-fa-embedded` keeps only those rows.

`traffic-fa` is the same charts for a direct Superset login. A login whose username matches `um."User"."UserName"` sees that user's company subtree.

## Start

`backups/1may-backup.sql` must sit next to `backups/02-bi.sql`. It is not in git.

```bash
docker compose up --build -d
docker compose logs -f superset-bootstrap
```

Wait for `TRAFFIC_BOOTSTRAP_DONE`.

`docker compose down -v` deletes both Postgres volumes. The dump is restored only when the backup volume is empty.

For this demo, bootstrap creates direct Superset logins for the backup's active users,
with the username as the password and the `TrafficCompanyUser` role. For example,
`navidahmadian` sees the Qom company subtree, `fkreza90` the Tehran subtree, and
`fkreza` the national subtree. The host picker continues to use the backup users and
companies directly. These are demo credentials.

## More

- [docs/JALALI.md](docs/JALALI.md): how the Jalali plugin is installed and used here, the
  rules the charts must keep, and how to upgrade it on existing volumes.
- [keycloak/README.md](keycloak/README.md): optional Keycloak login, Keycloak tokens on the
  API, and the admin API key for scripts. Off by default.

## Layout

```text
docker-compose.yml             the whole demo: Superset, its database, Redis, the backup, the host app
superset/Dockerfile            Superset 6.1 plus the pinned Jalali plugin
superset/superset_config.py    Persian UI, embedding, the Jalali macros
superset/guest_user_attributes.py  company list on the guest token (backport from Superset master)
superset/keycloak_auth.py      Keycloak login, Keycloak API tokens, admin API key
superset/bootstrap_traffic.py  creates the datasets, charts, dashboards, roles and demo logins
embed-app/                     host app that embeds the dashboard with a guest token
db/01-init.sql                 Superset metadata database
backups/restore.sh             loads 1may-backup.sql
backups/02-bi.sql              bi.vehicle and bi.violation; companies and users stay in the backup
keycloak/                      realm file and setup notes
tests/                         unit tests for keycloak_auth.py
docs/                          Jalali notes and screenshots
```
