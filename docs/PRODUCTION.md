# Running it in production

`docker-compose.yml` is the demo: published passwords, plain http, logins like `admin` / `admin`.
`docker-compose.prod.yml` is the same Superset image with none of that. This page explains how
to run it, what each setting does and what is left for you to decide.

The rule behind every setting: **production is the default.** Only `SUPERSET_DEMO=1` (set by
`docker-compose.yml`) relaxes anything. Without it Superset refuses to start until its secrets,
its database password and its public https address are set, and it lists everything that is
missing in one message:

```text
Superset will not start with these settings:
  - SUPERSET_SECRET_KEY is not set
  - DATABASE_PASSWORD is too short (8 characters, need 12 or more)
  - SUPERSET_PUBLIC_URL must start with https://
```

## What runs

```text
browser ──https──> your reverse proxy ──http──> superset (gunicorn, 127.0.0.1:8088)
                   (TLS, deploy/nginx.conf.example)   ├─ db      PostgreSQL 16: dashboards, charts, users
                                                      ├─ redis   caches, rate limits, login sessions
                                                      └─ your BI database (read-only connection)
superset-init   runs before every start: database migrations, roles, first admin
db-backup       dumps the metadata database every day
```

`db` and `redis` sit on a network without a route to the outside and publish no port. Superset
publishes one port, on 127.0.0.1, for the proxy. The Superset containers run as a normal user,
with a read-only filesystem, no Linux capabilities and no way to gain privileges.

## Start

```bash
cp .env.prod.example .env && chmod 600 .env
# fill in the four required values; a good secret:
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'

docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml logs -f superset-init superset
```

Then put the proxy in front (`deploy/nginx.conf.example`: copy, change the host name and the
two certificate paths) and open `SUPERSET_PUBLIC_URL`.

To create the traffic datasets, charts and dashboards of this repository (optional, once):

```bash
# needs SUPERSET_ADMIN_API_KEY and BI_DATABASE_URI in .env
docker compose -f docker-compose.prod.yml --profile bootstrap run --rm superset-bootstrap
```

Running it again resets those charts and dashboards to the versions in this repository. It
creates no logins outside the demo.

The settings files are part of the image. After changing anything under `superset/`, rebuild
(`up -d --build`). After changing `.env`, `up -d` is enough.

## Settings

All of them are environment variables in `.env`. Any of them can instead be given as
`NAME_FILE`, the path of a file that holds the value (Docker or Kubernetes secrets).

### Required

| Variable | Meaning |
|---|---|
| `SUPERSET_SECRET_KEY` | Signs sessions and encrypts the database passwords Superset stores. 32+ characters. Losing it makes the saved connections unreadable; see [Changing secrets](#changing-secrets). |
| `GUEST_TOKEN_JWT_SECRET` | Signs the guest tokens of embedded dashboards. 32+ characters. |
| `DATABASE_PASSWORD` | Password of Superset's own PostgreSQL. 12+ characters, any characters. |
| `SUPERSET_PUBLIC_URL` | The address people open, e.g. `https://bi.example.com`. It must be https: cookies are then HTTPS-only and browsers are told to always use https (HSTS). |

### People and scripts

| Variable | Default | Meaning |
|---|---|---|
| `SUPERSET_ADMIN_USERNAME`, `SUPERSET_ADMIN_PASSWORD`, `SUPERSET_ADMIN_EMAIL` | `admin`, none, `admin@example.com` | The first admin, created by `superset-init` if no user of that name exists. 12+ characters. An existing user is never changed, so the password can be removed from `.env` after the first start. |
| `KEYCLOAK_URL` and the other `KEYCLOAK_*` | off | Login through Keycloak; see [keycloak/README.md](../keycloak/README.md). Must be https. With Keycloak on, no local admin is needed. |
| `SUPERSET_PASSWORD_LOGIN` | `0` next to Keycloak | `1` keeps Superset's own password login open on the API while Keycloak is on. Off by default, because a local password would bypass Keycloak's second factor and lock-out. |
| `SUPERSET_ADMIN_API_KEY` | off | A secret that lets scripts and your application call the API as one Superset user. 32+ characters. Treat it as an admin password. |
| `SUPERSET_ADMIN_API_KEY_USER` | `admin` | The user the key acts as. Give it its own name (e.g. `svc-superset-api`): `superset-init` creates it without a usable password, and its actions are then easy to tell apart in Superset's action log. |

One of these must be there, or `superset-init` stops: an admin password, Keycloak, or the API key.

### Embedding and the browser

| Variable | Default | Meaning |
|---|---|---|
| `SUPERSET_EMBED_ORIGINS` | empty: nobody | Sites allowed to show Superset in an iframe, e.g. `https://app.example.com`. Separate several with spaces or commas. |
| `SUPERSET_COOKIE_SAMESITE` | `Lax` | `None` lets a host application on an unrelated domain embed dashboards; see [Embedding](#embedding-in-your-application). |
| `MAP_TILE_URL` | OpenStreetMap | Tile server of the map charts, e.g. `https://tiles.example.com/{z}/{x}/{y}.png`. |
| `SUPERSET_CSP_EXTRA` | empty | More sources for the Content-Security-Policy, e.g. `img-src https://cdn.example.com; connect-src https://api.example.com`. |
| `SUPERSET_CSP_REPORT_URI`, `SUPERSET_CSP_REPORT_ONLY` | off | Where browsers report policy violations, and `1` to only report instead of block. |

### Behind the proxy

| Variable | Default | Meaning |
|---|---|---|
| `SUPERSET_PROXY_HOPS` | `1` | How many proxies stand in front of Superset. Superset trusts `X-Forwarded-For`, `-Proto`, `-Host` and `-Port` from that many. Too low: every visitor shares one rate limit. Too high: visitors can fake their address. Behind a load balancer plus nginx it is `2`. |
| `SUPERSET_ALLOW_INSECURE_HTTP` | `0` | `1` accepts `http://` addresses, for a closed network without TLS. Cookies are then not HTTPS-only. |

### Size and limits

| Variable | Default | Meaning |
|---|---|---|
| `SERVER_WORKER_AMOUNT` | `2` | gunicorn processes. About 250 MB each when idle, more while they handle large query results. |
| `SERVER_THREADS_AMOUNT` | `8` | Threads per process: requests served at the same time = processes x threads. |
| `GUNICORN_TIMEOUT` | `120` | Seconds before a request is given up. Keep the proxy's timeout a little above it. |
| `DATABASE_POOL_SIZE` | threads | Metadata connections kept per process. At most processes x (pool + 5) are opened. |
| `SUPERSET_CACHE_SECONDS` | `300` | How long a chart's query result is reused. |
| `SUPERSET_SESSION_HOURS` | `12` | A login ends after this long without activity. |
| `SUPERSET_AUTH_RATE_LIMIT` | `30 per minute` | Login attempts per client address, on the login form and on the API. |
| `SUPERSET_RATE_LIMIT` | `50 per second` | All requests per client address (static files do not count). Raise it when many people share one address. |
| `SUPERSET_MEMORY`, `DATABASE_MEMORY`, `REDIS_MAXMEMORY` | `3g`, `1g`, `256mb` | Container memory limits, and how much Redis may hold before it drops the least recently used keys. |

Also: `DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_NAME`, `DATABASE_USER`, `DATABASE_SSLMODE` (or
one `SUPERSET_DATABASE_URI`) and `REDIS_URL` for servers of your own; `SUPERSET_BIND`,
`SUPERSET_HOST_PORT` and `SUPERSET_IMAGE` for where the proxy finds Superset and for a prebuilt
image; `BACKUP_DIR`, `BACKUP_INTERVAL_HOURS`, `BACKUP_KEEP_DAYS`, `LOG_KEEP_DAYS`; `BI_DATABASE_URI` for the
bootstrap job. `.env.prod.example` shows them all.

## The reverse proxy

`deploy/nginx.conf.example` is complete: it redirects http to https, ends TLS and sets the four
`X-Forwarded-*` headers itself, so a visitor cannot send their own. Any proxy works if it does
the same. Two things to keep:

* Superset must not be reachable around the proxy. It listens on 127.0.0.1 for that reason;
  if the proxy is on another machine, set `SUPERSET_BIND` to a private address and firewall it.
* `SUPERSET_PROXY_HOPS` must match the number of proxies.

## Logins

* **Local accounts.** Sessions live in Redis and the cookie holds only a random id. Logging out
  deletes the session there, and a request that was still running at that moment cannot bring
  it back. To log everybody out: `docker compose -f docker-compose.prod.yml exec redis
  redis-cli -n 2 flushdb`.
* **Keycloak.** Roles come from Keycloak at every login. Superset's own password login on the
  API is refused while Keycloak is on (see `SUPERSET_PASSWORD_LOGIN`). A Keycloak token that
  is not accepted on the API is answered `401` with the reason, or `503` while Keycloak cannot
  be reached for its signing keys. The keys are kept for five minutes.
* **Admin API key.** `Authorization: Bearer <key>` on any API call. Send it only from servers,
  never from a browser. For a script that needs fewer rights, prefer a Keycloak service account
  with its own role. A wrong key is answered `401`.

## Embedding in your application

1. List your application's address in `SUPERSET_EMBED_ORIGINS`. The browser then lets only
   that site frame Superset, and the bootstrap job limits the embedded dashboard to it. For a
   dashboard you embed by hand, enter the same address in its "Embed dashboard" dialog.
2. Your server asks Superset for a guest token (`POST /api/v1/security/guest_token/` with the
   admin API key) and hands it to the page; `embed-app/app.py` shows the call. The token says
   which companies the visitor may see and lasts 10 minutes; the SDK asks for a new one in time.
3. Host Superset on a sibling address of your application (`app.example.com` and
   `bi.example.com`). Browsers then treat the iframe as the same site and everything works with
   the default cookies. On unrelated domains set `SUPERSET_COOKIE_SAMESITE=None`; browsers that
   block third-party cookies may still refuse them, so the sibling address is the reliable choice.

`embed-app` itself is a demo and refuses to start outside it: it hands out a token for any
company without asking who you are.

## Content-Security-Policy

Superset tells the browser to load scripts, styles, fonts and data only from Superset itself,
plus the map tile server. That is why the Persian font is served from the image and not from a
font CDN. Two consequences:

* Something you add later (an image from another site in a Markdown box, another tile server)
  is blocked until you allow it with `SUPERSET_CSP_EXTRA` or `MAP_TILE_URL`. The browser console
  names the blocked address.
* Superset's own usage-statistics image (`apachesuperset.gateway.scarf.sh`) is blocked on
  purpose. It shows as one harmless console message.
* `eval` is not allowed. One library inside Superset asks the browser on every page whether it
  may use it, is told no and works without. The browser's developer tools list that question
  as a blocked `eval`; nothing is lost.

To try a change without breaking anything, set `SUPERSET_CSP_REPORT_URI` and
`SUPERSET_CSP_REPORT_ONLY=1`: the browser then reports what it would have blocked.

## The BI database

Superset reads your data through the connection in `BI_DATABASE_URI` (or one you add in the
UI). Give it a role that can only `SELECT`, and on PostgreSQL set a time limit on that role so
a runaway chart cannot hold the database: `ALTER ROLE bi_reader SET statement_timeout = '120s';`.
Superset opens one connection per running query and closes it afterwards; if that becomes too
many, put PgBouncer in front of the BI database.

## Backups

`db-backup` writes `superset-<UTC time>.dump` every 24 hours and deletes dumps older than
14 days. Each dump is checked with `pg_restore --list` before it counts. Set `BACKUP_DIR` to a
folder on another disk, and copy it off the machine with whatever you already use for that.

```bash
# a backup right now
docker compose -f docker-compose.prod.yml run --rm db-backup once

# restore
docker compose -f docker-compose.prod.yml stop superset
docker compose -f docker-compose.prod.yml run --rm --entrypoint bash db-backup -c \
  'pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" /backups/superset-<time>.dump'
docker compose -f docker-compose.prod.yml up -d
```

A restore needs the `SUPERSET_SECRET_KEY` the backup was made with. Redis is not backed up:
it holds caches and sessions only.

**The action log.** Superset adds a row to its `logs` table for every page view and never
removes one, so the table only grows. With `LOG_KEEP_DAYS=90` the same job deletes rows older
than 90 days after each successful backup. Without the variable nothing is deleted.

## Upgrades

```bash
docker compose -f docker-compose.prod.yml run --rm db-backup once
git pull            # or point SUPERSET_IMAGE at the new image
docker compose -f docker-compose.prod.yml up -d --build
```

`superset-init` migrates the database first, and the web server is only replaced after that
succeeded. Expect about a minute without service while the new one starts.

## Changing secrets

* `SUPERSET_SECRET_KEY`: set `SUPERSET_PREVIOUS_SECRET_KEY` to the old value and
  `SUPERSET_SECRET_KEY` to the new one, then
  `docker compose -f docker-compose.prod.yml run --rm superset-init superset re-encrypt-secrets`
  and `up -d`. Remove `SUPERSET_PREVIOUS_SECRET_KEY` afterwards. API tokens issued before the
  change stop working and open pages need a reload.
* `GUEST_TOKEN_JWT_SECRET`, `SUPERSET_ADMIN_API_KEY`: change the value and `up -d`. Update the
  application that uses the key at the same time.
* `DATABASE_PASSWORD`: change it in PostgreSQL (`ALTER ROLE superset PASSWORD '...'`), then in
  `.env`, then `up -d`.

## Watching it

* `GET /health` answers `OK`; the container health check uses it.
* Logs go to the container log, rotated at 5 x 20 MB. Each request line starts with the
  visitor's address as the proxy reported it and ends with the seconds it took.
* An error below 500 (a page that does not exist, a login attempt over the limit) is one log
  line. Errors from 500 up are logged with their traceback.
* `docker compose stop` gives requests in flight 30 seconds to finish.

## More than one server

The web server keeps nothing in memory between requests: sessions, caches and rate limits are
in Redis. Several `superset` containers behind one proxy therefore work, on one machine or on
several, as long as they share the database and Redis.

`docker-compose.prod.yml` is written for Docker Compose. Docker Swarm (`docker stack deploy`)
does not build images and does not wait for `depends_on` conditions, so a stack file needs its
own version: the image pushed to a registry, the init command run as a one-off task before the
service is updated, and the secrets given as Docker secrets through the `NAME_FILE` variables.

## Not included, and worth adding

| | Why |
|---|---|
| Error tracking (Sentry) and metrics (statsd or Prometheus) | Superset supports both through `superset_config.py`; nothing here sends data anywhere yet. |
| Celery workers | Needed for scheduled reports, alerts, thumbnails and SQL Lab's asynchronous queries. The dashboards here do not need them. |
| Image pinned by digest, plugin from a release | The image builds `superset-jalali` from a pinned git commit and starts from the tag `apache/superset:6.1.0`. A digest and a released wheel make builds repeatable offline. |
| An API key with fewer rights | The admin API key is all or nothing. A user whose role only allows `can_grant_guest_token` would be enough for an application that only embeds. |
| Your own map tiles | The public OpenStreetMap server asks not to be used heavily. |
| Off-site backup copies | `db-backup` keeps its dumps on this machine. |

## How this is tested

Every push runs four jobs on GitHub Actions (`.github/workflows/test.yml`):

* unit tests for the settings rules, the config file, the init job and the Keycloak code;
* the demo stack, with made-up data;
* the demo stack with Keycloak and the admin API key;
* `docker-compose.prod.yml` behind `deploy/nginx.conf.example` with a test certificate.

The last three build the image, start everything and check it from outside, over the API and
in a real browser: logins, row counts per company, the embedded dashboard, the response headers,
that nothing is blocked by the Content-Security-Policy, that logging out ends the session (also
while another request of that session is still running), the login rate limit, a backup restored
into an empty database, and that unsafe settings are refused.
