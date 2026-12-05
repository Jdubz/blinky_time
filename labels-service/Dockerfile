# The labels service (README.md). Build context: this directory.
#
#   docker build --build-arg LABELS_SERVICE_VERSION=$(git rev-parse HEAD:labels-service) -t labels-service labels-service
#
# Standard library Python plus numpy (requirements.txt, hash-pinned: the corpus's grid fit, server.py
# drawn_grid) and git (the service's own corpus clone). It holds no credential: the
# corpus's workflow pulls the labels (GET /api/export). Runs as uid 10001 and works with a read-only
# root filesystem: everything it writes goes to /corpus (the clone), /state (the shared labels, what
# was published) and /tmp.
FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin reviewer \
 && mkdir -p /corpus /state \
 && chown 10001:10001 /corpus /state

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY server.py state.py hosted.py labelcheck.py seeds.json index.html /app/

# The git tree hash of labels-service/: /api/config reports it, and the site stamps the same hash
# into the page, which asks for a reload when they differ.
ARG LABELS_SERVICE_VERSION=dev
ENV LABELS_SERVICE_VERSION=${LABELS_SERVICE_VERSION} \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp GIT_TERMINAL_PROMPT=0
USER 10001:10001
EXPOSE 8766
# Named volumes on these paths start out owned by 10001 (Docker copies the image's ownership).
VOLUME ["/corpus", "/state"]
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/healthz', timeout=4)"]
ENTRYPOINT ["python", "/app/server.py"]
