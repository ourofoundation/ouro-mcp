#!/usr/bin/env bash
# Deploy origin/main to the hosted MCP server. Run on the server, from anywhere:
#   deploy/deploy.sh
# The build, the service's user and its unit are managed outside this repo; this
# checkout is not what runs. Push before deploying.
set -euo pipefail

cd ~/ouro/infra-staged
sudo bin/ouro-deploy mcp

for _ in $(seq 60); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8095/mcp 2>/dev/null || true)
  if [[ $code == 401 ]]; then
    echo "ouro-mcp is up (ouro-mcp $(/opt/ouro/venvs/mcp/bin/python -c 'import importlib.metadata as m; print(m.version("ouro-mcp"))'), ouro-py $(/opt/ouro/venvs/mcp/bin/python -c 'import importlib.metadata as m; print(m.version("ouro-py"))'))"
    exit 0
  fi
  sleep 0.5
done

echo "ouro-mcp did not answer on 127.0.0.1:8095 after the deploy" >&2
systemctl status ouro-mcp --no-pager || true
exit 1
