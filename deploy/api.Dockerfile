# Build from the repo root:  docker build -f deploy/api.Dockerfile -t cpx-api:dev .
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml ./
COPY corpus ./corpus
RUN pip install .
EXPOSE 8000
USER nobody
# keep-alive 120 s > Traefik idle upstream timeout (90 s): uvicorn never closes a socket Traefik may reuse.
# graceful-shutdown 25 s: bound the drain of in-flight requests after SIGTERM (see api.yaml grace period).
CMD ["uvicorn", "corpus.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-keep-alive", "120", "--timeout-graceful-shutdown", "25"]
