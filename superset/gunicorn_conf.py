"""gunicorn settings for Superset:  gunicorn -c /app/pythonpath/gunicorn_conf.py

Used instead of the image's own /app/docker/entrypoints/run-server.sh. That script starts
gunicorn as the child of a shell, the shell does not pass SIGTERM on, and `docker stop` then
kills the requests in flight when its timeout ends. Started directly, gunicorn lets them finish.

The variable names are the ones that script reads, so Superset's own documentation still applies.
"""
import sys

from deploy_settings import Env, SettingsError

_env = Env()

wsgi_app = "superset.app:create_app()"
bind = f"{_env.text('SUPERSET_BIND_ADDRESS', '0.0.0.0')}:{_env.integer('SUPERSET_PORT', 8088, minimum=1, maximum=65535)}"

# One worker is one process (about 500 MB); its threads share it. Requests mostly wait for the
# database, so threads are the cheap way to serve more of them at once.
workers = _env.integer("SERVER_WORKER_AMOUNT", 2, minimum=1, maximum=64)
worker_class = _env.text("SERVER_WORKER_CLASS", "gthread")
threads = _env.integer("SERVER_THREADS_AMOUNT", 8, minimum=1, maximum=256)

timeout = _env.integer("GUNICORN_TIMEOUT", 120, minimum=1, maximum=3600)
graceful_timeout = 30  # time given to requests in flight when the container stops
keepalive = _env.integer("GUNICORN_KEEPALIVE", 5, minimum=0, maximum=3600)

# A worker is replaced after this many requests, which returns memory that has built up.
max_requests = _env.integer("WORKER_MAX_REQUESTS", 2000, minimum=0)
max_requests_jitter = _env.integer("WORKER_MAX_REQUESTS_JITTER", 200, minimum=0)

# 0 = no limit, as in Superset's image: chart links can be very long.
limit_request_line = _env.integer("SERVER_LIMIT_REQUEST_LINE", 0, minimum=0, maximum=8190)
limit_request_field_size = _env.integer("SERVER_LIMIT_REQUEST_FIELD_SIZE", 0, minimum=0)

# The heartbeat file belongs in memory: on a slow or read-only disk a worker can look dead.
worker_tmp_dir = "/dev/shm"

accesslog = _env.text("ACCESS_LOG_FILE", "-")
errorlog = _env.text("ERROR_LOG_FILE", "-")
loglevel = _env.text("GUNICORN_LOGLEVEL", "info")
# Client address as the reverse proxy reports it, then the usual fields and the seconds taken.
access_log_format = '%({x-forwarded-for}i)s %(h)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(L)s'

try:
    _env.check()
except SettingsError as exc:
    print(f"\n{exc}\n", file=sys.stderr)
    raise SystemExit(1) from None
