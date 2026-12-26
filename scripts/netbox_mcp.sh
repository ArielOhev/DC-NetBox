#!/usr/bin/env bash
# Start the read-only NetBox MCP server (netbox-mcp-server) over stdio.
# An MCP client starts this script; it is not meant to be run by hand.
#
# Only NETBOX_URL, NETBOX_SSL_VERIFY and NETBOX_MCP_TOKEN are read from .env.
# The server looks for a variable named NETBOX_TOKEN, which is the name of our
# main token, and also reads a file named .env from the folder it runs in. So
# the environment is emptied first, and the server runs in / instead of the repo.
set -euo pipefail

repo_root="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
env_file="${repo_root}/.env"
server="${repo_root}/.venv/bin/netbox-mcp-server"

fail() {
  echo "[FAIL] $1" >&2
  exit 1
}

# Print the value of one variable in .env, without quotes.
read_env() {
  sed -n "s/^$1=//p" "${env_file}" | tail -n 1 | tr -d "\"'\r"
}

[[ -f "${env_file}" ]] || fail "${env_file} not found. Run: cp .env.example .env"
[[ -x "${server}" ]] || fail "netbox-mcp-server is not installed. Run: .venv/bin/pip install -r requirements.txt"

url="$(read_env NETBOX_URL)"
token="$(read_env NETBOX_MCP_TOKEN)"
# NetBox's "Copy" button copies "Bearer nbt_...": accept the token with or without it.
token="${token#Bearer }"
# Like the other scripts: verify the certificate when the line is missing.
ssl_verify="$(read_env NETBOX_SSL_VERIFY)"
[[ "${ssl_verify:=true}" == [Tt][Rr][Uu][Ee] ]] && ssl_verify=true || ssl_verify=false

[[ -n "${url}" ]] || fail "NETBOX_URL is empty in .env."
if [[ -z "${token}" || "${token}" == *replace_with* ]]; then
  fail "NETBOX_MCP_TOKEN is missing in .env. Create a NetBox token without write permission and put it there. The main NETBOX_TOKEN is never used instead."
fi

while IFS= read -r name; do
  unset "${name}"
done < <(compgen -e)

export NETBOX_URL="${url}" NETBOX_TOKEN="${token}" VERIFY_SSL="${ssl_verify}"
export TRANSPORT=stdio ENABLE_PLUGIN_DISCOVERY=false LOG_LEVEL=WARNING

cd /
exec "${server}"
