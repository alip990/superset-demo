# Keycloak login and the admin API key

Two optional ways to get into Superset. With none of the variables below set, nothing
changes and Superset keeps its own login (`admin` / `admin`).

| | What it does | Switched on by |
|---|---|---|
| **Keycloak login** | The "Sign in" page sends people to Keycloak. Their Keycloak roles become Superset roles on every login. Logging out ends the Keycloak session too. | `KEYCLOAK_URL` |
| **Keycloak token on the API** | `Authorization: Bearer <Keycloak access token>` works on every `/api/v1/...` call, for people and for service accounts. | `KEYCLOAK_URL` |
| **Admin API key** | `Authorization: Bearer <SUPERSET_ADMIN_API_KEY>` acts as one Superset admin user. For scripts, CI and the host app. | `SUPERSET_ADMIN_API_KEY` |

The code is `superset/keycloak_auth.py` (plus two lines in `superset/superset_config.py`).
The Jalali plugin is not involved: its pages and the `superset jalali` CLI work as before.

## Start

```bash
cp .env.example .env
# uncomment the Keycloak block and SUPERSET_ADMIN_API_KEY, then fill in
# KEYCLOAK_CLIENT_SECRET, KEYCLOAK_ADMIN_PASSWORD and SUPERSET_ADMIN_API_KEY
# (python3 -c 'import secrets; print(secrets.token_urlsafe(48))' makes a good one)
docker compose --profile keycloak up --build -d
```

* Superset: http://localhost:8088, now with **Sign in with Keycloak**
* Keycloak admin console: http://localhost:8180 (user `admin`, password `KEYCLOAK_ADMIN_PASSWORD`)

The realm `superset-demo` is imported from `keycloak/realm-superset-demo.json` when the
Keycloak container is created, and Keycloak keeps its data inside that container. After
changing the file, or to start over, recreate it:
`docker compose --profile keycloak up -d --force-recreate keycloak`.

Demo users (password = username; **demo only, remove them for real use**):

| User | Keycloak role | Superset roles |
|---|---|---|
| `kc-admin` | `superset-admin` | Admin |
| `kc-viewer` | `superset-gamma` | Gamma |
| `navidahmadian` | `superset-traffic` | TrafficCompanyUser (company-tree row filter, same as the direct demo login) |

Everyone also gets `KEYCLOAK_DEFAULT_ROLE` (default `Public`).

## Roles

| Keycloak realm role (or group) | Superset role |
|---|---|
| `superset-admin` | Admin |
| `superset-alpha` | Alpha |
| `superset-gamma` | Gamma |
| `superset-sql-lab` | sql_lab |
| `superset-traffic` | TrafficCompanyUser |

Change it with `KEYCLOAK_ROLE_MAPPING="superset-admin=Admin,analysts=Alpha|sql_lab"`.
Realm roles, this client's roles and groups all count.

Roles are re-read on every login and every Keycloak API call, so a role removed in
Keycloak is gone from Superset at the next token (tokens live 5 minutes). Roles
given to a Keycloak user by hand inside Superset are overwritten. A Superset user with
the same username (like the demo logins from bootstrap) is reused, not duplicated.

## Using the API

**Admin API key** (the user `SUPERSET_ADMIN_API_KEY_USER`, default `admin`, must exist):

```bash
curl -H "Authorization: Bearer $SUPERSET_ADMIN_API_KEY" http://localhost:8088/api/v1/me/
curl -H "Authorization: Bearer $SUPERSET_ADMIN_API_KEY" -H 'Content-Type: application/json' \
     -d '{"template_name":"x","css":"a{}"}' http://localhost:8088/api/v1/css_template/
```

No login call and no CSRF token are needed. The bootstrap job and the host app use the
key when it is set, so they no longer need the admin password.

**Keycloak token** for a person, or for a script with a service account (the `superset`
client's service account has `superset-admin`):

```bash
KC=http://localhost:8180/realms/superset-demo/protocol/openid-connect/token
# a user
TOKEN=$(curl -s -d grant_type=password -d client_id=superset -d client_secret=$KEYCLOAK_CLIENT_SECRET \
        -d username=kc-viewer -d password=kc-viewer $KC | jq -r .access_token)
# a script
TOKEN=$(curl -s -d grant_type=client_credentials -d client_id=superset -d client_secret=$KEYCLOAK_CLIENT_SECRET $KC | jq -r .access_token)

curl -H "Authorization: Bearer $TOKEN" http://localhost:8088/api/v1/me/roles/
```

What is checked on a Keycloak token: RSA/EC signature against the realm's public keys,
`iss` equal to `KEYCLOAK_URL/realms/<realm>`, `aud` containing the `superset` client
(the realm file adds it with an audience mapper), expiry and `typ` = `Bearer`. A bad
token gets a 401. Superset's own tokens from `/api/v1/security/login` still work.

## Behind a real domain

* Set `KEYCLOAK_URL` and `SUPERSET_PUBLIC_URL` to the public https addresses and use
  your own realm settings: `start-dev`, `sslRequired: none` and the demo users are for
  trying things out only.
* `KEYCLOAK_INTERNAL_URL` is how the Superset container reaches Keycloak. Keycloak runs
  with `--hostname-backchannel-dynamic=true`, so tokens say `iss = KEYCLOAK_URL` while
  Superset fetches the keys from the internal address.
* Send the admin API key only over https. It is a full admin password: keep it in `.env` or a
  secret store, give it to as few things as possible, and rotate it by changing the variable
  and restarting. Every use is logged (method, path, user; never the key).
  Prefer a Keycloak service account for anything that should be limited to fewer rights.
* Without Keycloak, Superset's own login page and `admin` account stay as they were.

## Tests

```bash
pip install pytest "pyjwt[crypto]" flask flask-wtf
pytest tests
```

The tests cover settings, role mapping, token checks (wrong key, wrong issuer, wrong
audience, expired, `alg: none`, HS256), the request hook and the CSRF handling. The login
page, role sync, logout, the API with both token types and the embed host app were also
run by hand against Keycloak 26.0.7 and Superset 6.1.0.
