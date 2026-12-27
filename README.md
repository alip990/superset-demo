# Superset traffic dashboards

Apache Superset 6.1.0 with Jalali (Persian calendar) dates, a traffic dashboard scoped by
company, the same dashboard embedded in a small host app, and optional Keycloak login.

There are two ways to run it:

| | For | File |
|---|---|---|
| **Demo** | Trying it on your own machine. Logins like `admin` / `admin`, plain http. | `docker-compose.yml` (this page) |
| **Production** | Real data and real users. Refuses to start without its own secrets and https. | `docker-compose.prod.yml`, see [docs/PRODUCTION.md](docs/PRODUCTION.md) |

## Demo

```bash
docker compose up --build -d
docker compose logs -f superset-bootstrap     # wait for TRAFFIC_BOOTSTRAP_DONE
```

| | |
|---|---|
| Superset | http://localhost:8088 (`admin` / `admin`) |
| Host app | http://localhost:8090 |
| Vehicle data | `127.0.0.1:5441`, database `CrimeManagementDb` |

**Data.** With `backups/1may-backup.sql` next to `backups/02-bi.sql` (it is not in git), the
demo restores that dump. Without it, the demo loads `backups/synthetic-bi.sql`: made-up
companies, users and about 300,000 speed checks with the same tables and columns. The data is
loaded only when the volume is empty; `docker compose down -v` deletes both Postgres volumes.

**Who sees what.** Open the host app to pick a user from `um."User"` and a company from
`um."Company"`. The guest token lists that company and every company under it, and
`traffic-fa-embedded` keeps only those rows. `traffic-fa` is the same charts for a direct
Superset login: bootstrap creates a login for each active user of the data, with the username as
the password and the `TrafficCompanyUser` role, and that login sees its own company subtree. With
the made-up data, `fkreza` sees the whole country, `fkreza90` Tehran and `navidahmadian` Qom.

**From another machine.** The demo listens on 127.0.0.1 only, because its passwords are public.
To open it to your network, copy `.env.example` to `.env` and set `DEMO_BIND`,
`SUPERSET_PUBLIC_URL` and `SUPERSET_EMBED_ORIGINS` as shown there.

**After changing a file under `superset/`** rebuild: `docker compose up --build -d`. The
settings are part of the image.

## More

- [docs/PRODUCTION.md](docs/PRODUCTION.md): running it for real: settings, reverse proxy,
  embedding, backups, upgrades.
- [docs/JALALI.md](docs/JALALI.md): how the Jalali plugin is installed and used here, the
  rules the charts must keep, and how to upgrade it on existing volumes.
- [keycloak/README.md](keycloak/README.md): optional Keycloak login, Keycloak tokens on the
  API, and the admin API key for scripts. Off by default.

## Layout

```text
docker-compose.yml             the demo: Superset, its database, Redis, the vehicle data, the host app
docker-compose.prod.yml        production: Superset, its database, Redis, a backup job
.env.example, .env.prod.example  settings for the two
superset/Dockerfile            Superset 6.1 plus the pinned Jalali plugin, the settings and the font
superset/superset_config.py    Superset's settings, all read from the environment
superset/deploy_settings.py    the rules those settings go through (secrets, https, CSP, Redis)
superset/gunicorn_conf.py      the web server
superset/init_superset.py      database migrations and the first admin
superset/guest_user_attributes.py  company list on the guest token (backport from Superset master)
superset/keycloak_auth.py      Keycloak login, Keycloak API tokens, admin API key
superset/bootstrap_traffic.py  creates the datasets, charts, dashboards and roles (and the demo logins)
embed-app/                     demo host app that embeds the dashboard with a guest token
backups/restore.sh             loads 1may-backup.sql, or synthetic-bi.sql when it is not there
backups/02-bi.sql              bi.vehicle and bi.violation; companies and users stay in the backup
backups/synthetic-bi.sql       made-up data with the same tables
deploy/                        reverse proxy example and the backup script
keycloak/                      realm file and setup notes
tests/                         unit tests, and the end-to-end checks GitHub Actions runs (tests/e2e)
docs/                          production guide, Jalali notes, screenshots
```

## Tests

```bash
pip install -r tests/requirements.txt
pytest tests
```

The unit tests need neither Docker nor Superset. On every push GitHub Actions also builds the
image and tests the demo, the demo with Keycloak, and the production stack from outside, over
the API and in a browser; `tests/e2e/check.py` lists what is checked.
