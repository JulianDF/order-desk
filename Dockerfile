FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
# Dependencies first, at the exact versions in the lock, so this layer is cached until the
# lock changes. The package itself is then installed without resolving anything again.
COPY requirements.lock ./
RUN pip install -r requirements.lock
COPY pyproject.toml README.md ./
COPY src ./src
COPY demo ./demo
RUN pip install --no-deps .

# Run as an unprivileged user. /data is created and owned by it before the volume is mounted,
# so a new named volume inherits that ownership.
RUN useradd --system --uid 10001 --no-create-home app \
    && mkdir /data \
    && chown app:app /data
USER app

ENV DATA_DIR=/data
EXPOSE 8000
# Python is already here, so the check needs no curl.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]
CMD ["python", "-m", "order_desk.main", "--host", "0.0.0.0", "--port", "8000"]
