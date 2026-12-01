#!/usr/bin/env bash
# Create the k3d cluster `cpx`, import the API image, install KEDA and apply manifests.
# Coexistence: API server 127.0.0.1:16443, load balancer 127.0.0.1:16880, containers labelled
# com.corpusplat=1. Kubeconfig goes to $CPX_KUBECONFIG (never touches ~/.kube/config).
#   SKIP_BUILD=1  do not build the image (must already exist as $IMAGE)
#   SKIP_APP=1    cluster + metrics-server + KEDA only (no api/relay manifests)
#   SKIP_KEDA=1   skip KEDA
set -euo pipefail
cd "$(dirname "$0")/../.."          # repo root (deploy/k3d/../..)
export CPX_KUBECONFIG="${CPX_KUBECONFIG:-/tmp/cpx-kubeconfig}"
IMAGE="${IMAGE:-cpx-api:dev}"
KEDA_VERSION="${KEDA_VERSION:-2.16.1}"
K=(kubectl --kubeconfig "$CPX_KUBECONFIG")

command -v k3d >/dev/null || { echo "k3d missing; installing via brew"; brew install k3d; }

for p in 16443 16880; do
  if lsof -nP -iTCP:$p -sTCP:LISTEN >/dev/null 2>&1 && ! k3d cluster list 2>/dev/null | grep -q '^cpx '; then
    echo "port $p is busy and cluster cpx does not exist - STOP (coexistence rules)"; exit 1
  fi
done

if ! k3d cluster list 2>/dev/null | grep -q '^cpx '; then
  k3d cluster create cpx \
    --api-port 127.0.0.1:16443 \
    -p "127.0.0.1:16880:80@loadbalancer" \
    --servers 1 --agents 0 \
    --runtime-label "com.corpusplat=1@all" \
    --kubeconfig-update-default=false --kubeconfig-switch-context=false \
    --wait --timeout 240s
fi
k3d kubeconfig get cpx > "$CPX_KUBECONFIG"
chmod 600 "$CPX_KUBECONFIG"

echo "waiting for metrics-server (bundled with k3s)"
"${K[@]}" -n kube-system rollout status deploy/metrics-server --timeout=180s

if [ "${SKIP_KEDA:-0}" != "1" ]; then
  if command -v helm >/dev/null; then
    helm --kubeconfig "$CPX_KUBECONFIG" repo add kedacore https://kedacore.github.io/charts >/dev/null
    helm --kubeconfig "$CPX_KUBECONFIG" upgrade --install keda kedacore/keda -n keda --create-namespace --wait
  else
    "${K[@]}" apply --server-side -f "https://github.com/kedacore/keda/releases/download/v${KEDA_VERSION}/keda-${KEDA_VERSION}.yaml"
    "${K[@]}" -n keda rollout status deploy/keda-operator --timeout=240s
  fi
fi

if [ "${SKIP_APP:-0}" != "1" ]; then
  if [ "${SKIP_BUILD:-0}" != "1" ]; then
    docker build -f deploy/api.Dockerfile -t "$IMAGE" .
  fi
  k3d image import "$IMAGE" -c cpx
  "${K[@]}" apply -f deploy/k3d/manifests/api.yaml
  if [ "${SKIP_KEDA:-0}" != "1" ]; then
    "${K[@]}" apply -f deploy/k3d/manifests/relay.yaml
  fi
fi

echo "cluster cpx up. export KUBECONFIG=$CPX_KUBECONFIG ; API LB: http://127.0.0.1:16880"
