"""Writes the .env file a CI run starts its stack with:  python tests/e2e/make_env.py keycloak|production

Every secret is random and lives only for that run. The production run also gets what a real
installation already has: a certificate and the proxy settings made from deploy/nginx.conf.example.
"""
from __future__ import annotations

import secrets
import subprocess
import sys

from common import REPO

WORK = REPO / "tests" / "e2e" / ".work"
HOST = "bi.example.test"  # Superset, in the production run
HOST_APP = "https://app.example.test"  # the site allowed to embed it


def secret() -> str:
    return secrets.token_urlsafe(48)


def write_env(values: dict[str, str]) -> None:
    (REPO / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8")
    print(f"wrote .env with {', '.join(values)}")


def keycloak() -> None:
    write_env({
        "KEYCLOAK_URL": "http://localhost:8180",
        "KEYCLOAK_INTERNAL_URL": "http://keycloak:8080",
        "KEYCLOAK_ADMIN_PASSWORD": secret(),
        "KEYCLOAK_CLIENT_SECRET": secret(),
        "SUPERSET_ADMIN_API_KEY": secret(),
        # What production does by default next to Keycloak; the demo needs to be told.
        "SUPERSET_PASSWORD_LOGIN": "0",
    })


def production() -> None:
    bi_password = secret()
    write_env({
        "SUPERSET_SECRET_KEY": secret(),
        "GUEST_TOKEN_JWT_SECRET": secret(),
        "DATABASE_PASSWORD": secret(),
        "SUPERSET_PUBLIC_URL": f"https://{HOST}",
        "SUPERSET_ADMIN_USERNAME": "admin",
        "SUPERSET_ADMIN_PASSWORD": secret(),
        "SUPERSET_EMBED_ORIGINS": HOST_APP,
        "SUPERSET_ADMIN_API_KEY": secret(),
        "SUPERSET_ADMIN_API_KEY_USER": "svc-superset-api",
        "BI_DATABASE_URI": f"postgresql+psycopg2://bi_reader:{bi_password}@bi-db:5432/CrimeManagementDb",
        "BACKUP_DIR": "./tests/e2e/.work/backups",
        "LOG_KEEP_DAYS": "30",
        # Only for tests/e2e/docker-compose.ci.yml: the stand-in BI database.
        "CI_BI_ADMIN_PASSWORD": secret(),
        "CI_BI_READER_PASSWORD": bi_password,
    })

    tls = WORK / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    (WORK / "backups").mkdir(exist_ok=True)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={HOST}",
         "-addext", f"subjectAltName=DNS:{HOST}", "-keyout", str(tls / "privkey.pem"), "-out", str(tls / "fullchain.pem")],
        check=True, capture_output=True,
    )
    # The documented proxy settings, with only the host name and the certificate folder changed.
    config = (REPO / "deploy" / "nginx.conf.example").read_text(encoding="utf-8")
    config = config.replace("bi.example.com", HOST).replace(f"/etc/letsencrypt/live/{HOST}/", "/etc/nginx/tls/")
    (WORK / "nginx.conf").write_text(config, encoding="utf-8")
    print("wrote the test certificate and nginx.conf")


if __name__ == "__main__":
    {"keycloak": keycloak, "production": production}[sys.argv[1]]()
