ARG SUPERSET_JALALI_REF=599ec09e6aef207b1ce2628662cd468ba45d1fe4

# Once superset-jalali is on PyPI, replace the two build stages with
# uv pip install superset-jalali==<version> in Superset's Python environment.
FROM node:22-bookworm-slim AS jalali-js
ARG SUPERSET_JALALI_REF
RUN apt-get update && apt-get install -y --no-install-recommends git python3 ca-certificates && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/alip990/superset-jalali /src && git -C /src checkout "$SUPERSET_JALALI_REF"
WORKDIR /src/frontend
RUN npm ci && npm run build

FROM python:3.11-slim AS jalali-wheel
COPY --from=jalali-js /src /src
RUN pip wheel --no-deps -w /wheels /src
RUN python - <<'PY'
import json
from pathlib import Path
from zipfile import ZipFile

with ZipFile(next(Path('/wheels').glob('superset_jalali-*.whl'))) as wheel:
    manifest = 'superset_jalali/static/manifest.json'
    assert manifest in wheel.namelist(), 'Jalali manifest missing from wheel'
    bundle = json.loads(wheel.read(manifest))['bundle']
    assert 'superset_jalali/static/' + bundle in wheel.namelist(), 'Jalali bundle missing from wheel'
PY

FROM apache/superset:6.1.0
USER root
# psycopg2 is the PostgreSQL driver. Authlib is Flask-AppBuilder's OAuth client, used for the
# optional Keycloak login.
RUN uv pip install --python /app/.venv/bin/python --no-cache psycopg2-binary==2.9.13 Authlib==1.9.11
RUN --mount=type=bind,from=jalali-wheel,source=/wheels,target=/tmp/wheels \
    uv pip install --python /app/.venv/bin/python --no-cache /tmp/wheels/superset_jalali-*.whl

# Settings, the init job and the traffic bootstrap are part of the image, so what runs is what
# was built and tested. They stay owned by root: the running user cannot change them.
COPY superset/*.py /app/pythonpath/
ENV SUPERSET_CONFIG_PATH=/app/pythonpath/superset_config.py

# The dashboards' Persian font, served by Superset itself at /static/assets/vazirmatn/
# (no font CDN: it works on a closed network and under the Content-Security-Policy).
COPY embed-app/static/Vazirmatn-Variable.woff2 embed-app/static/LICENSE-font.txt /app/superset/static/assets/vazirmatn/

USER superset
# gunicorn itself, not the base image's shell script: it then receives SIGTERM and finishes
# the requests in flight before the container stops (see superset/gunicorn_conf.py).
CMD ["gunicorn", "-c", "/app/pythonpath/gunicorn_conf.py"]
