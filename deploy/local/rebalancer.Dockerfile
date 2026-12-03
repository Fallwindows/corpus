# Local mode, WITH_REBALANCER=1 only: the backend image plus the docker CLI (the local provisioner
# starts new shard containers through the Docker socket). See scripts/local.sh for the warning.
ARG BASE=corpuslocal-backend:dev
FROM docker:27-cli AS cli
FROM ${BASE}
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY docs/contracts /app/docs/contracts
