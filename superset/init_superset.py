"""Prepares Superset's database: migrations, roles and permissions, and the first users.

Run it before the web server starts and again after every upgrade of the image. It is safe
to repeat: a user that already exists is never changed.

  SUPERSET_ADMIN_USERNAME    first admin, default "admin"
  SUPERSET_ADMIN_PASSWORD    its password (12+ characters). Not needed when people sign in
                             through Keycloak or when only the admin API key is used: the user
                             is then created without a usable password.
  SUPERSET_ADMIN_EMAIL       default admin@example.com
  SUPERSET_ADMIN_API_KEY_USER  the user the admin API key acts as; created here if missing
"""
import secrets
import subprocess
import sys

from deploy_settings import MIN_PASSWORD_LENGTH, Env, SettingsError


def wanted_users(env: Env) -> list[dict]:
    """The admin accounts that must exist.

    `needs_password` False means the account gets a long random password nobody is told, so it
    can only be used through the admin API key.
    """
    admin = env.text("SUPERSET_ADMIN_USERNAME", "admin")
    key_user = env.text("SUPERSET_ADMIN_API_KEY_USER", "admin") if env.text("SUPERSET_ADMIN_API_KEY") else ""
    has_password = bool(env.text("SUPERSET_ADMIN_PASSWORD")) or env.demo
    # Keycloak admins come from Keycloak roles; the API key acts as its own user.
    another_way_in = bool(env.text("KEYCLOAK_URL")) or bool(key_user)
    users = []
    # Without either, somebody must be able to log in, so a missing password is an error.
    if has_password or key_user == admin or not another_way_in:
        users.append({
            "username": admin,
            "email": env.text("SUPERSET_ADMIN_EMAIL", "admin@example.com"),
            "needs_password": has_password or key_user != admin,
        })
    if key_user and key_user != admin:
        users.append({"username": key_user, "email": f"{key_user}@service.local", "needs_password": False})
    return users


def ensure_user(sm, env: Env, user: dict) -> None:
    name = user["username"]
    if sm.find_user(username=name):
        print(f"init: user {name!r} exists, left unchanged", flush=True)
        return
    password = None
    if user["needs_password"]:
        password = env.secret("SUPERSET_ADMIN_PASSWORD", "admin", min_length=MIN_PASSWORD_LENGTH)
        env.check()
    created = sm.add_user(name, "Superset", "Admin", user["email"], sm.find_role("Admin"),
                          password=password or secrets.token_urlsafe(48))
    if not created:
        raise SystemExit(f"init: could not create user {name!r} (is the e-mail {user['email']!r} taken?)")
    how = "with the password from SUPERSET_ADMIN_PASSWORD" if password else "without a usable password"
    print(f"init: created admin user {name!r} {how}", flush=True)


def main() -> None:
    env = Env()
    for command in (["superset", "db", "upgrade"], ["superset", "init"]):
        print("init:", " ".join(command), flush=True)
        code = subprocess.run(command).returncode
        if code:  # the command has already said why
            raise SystemExit(code)

    from superset.app import create_app

    with create_app().app_context():
        from superset import security_manager

        for user in wanted_users(env):
            ensure_user(security_manager, env, user)
    print("init: done", flush=True)


if __name__ == "__main__":
    try:
        main()
    except SettingsError as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        raise SystemExit(1) from None
