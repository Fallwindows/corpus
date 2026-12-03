# Local mode (deploy/local/compose.yaml): the backend image (deploy/api.Dockerfile, tagged
# corpuslocal-backend:dev by `docker compose build api`) plus what one-shot jobs and ingest need:
#  - ffmpeg/ffprobe (ingest probes media and makes thumbnails),
#  - the schema files (corpus.common.migrate reads docs/contracts/schema.sql next to the source tree),
#  - locust + the stress scenario (make local-sim), and the sample farm photos (seed).
# Build from the repo root, after the backend image: scripts/local.sh does this.
ARG BASE=corpuslocal-backend:dev
FROM ${BASE}
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && pip install "locust>=2.31"
COPY docs/contracts /app/docs/contracts
COPY stress/__init__.py stress/common.py stress/locustfile.py /app/stress/
COPY web/labeler/public/site/photos /app/localseed/photos
USER nobody
