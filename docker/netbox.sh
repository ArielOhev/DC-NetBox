#!/usr/bin/env bash
# NetBox for DC-Netbox-Lab, run with the official netbox-docker project.
#
# Usage (from the repo root):
#   ./docker/netbox.sh install     # first time: download netbox-docker and create random passwords
#   ./docker/netbox.sh build       # build our NetBox image with its plugins (Topology View, Diode, Floorplan, Rack Design, Impact Simulation)
#   ./docker/netbox.sh up          # start NetBox (again, if plugins.py changed) and wait until it is healthy
#   ./docker/netbox.sh superuser   # create the NetBox admin user (asks for name/password)
#   ./docker/netbox.sh status      # show the containers
#   ./docker/netbox.sh logs        # follow the NetBox logs (Ctrl+C to exit)
#   ./docker/netbox.sh down        # stop NetBox (data is kept in Docker volumes)
#   ./docker/netbox.sh backup      # dump the database to docker/backups/ (keeps the last 3)
#   ./docker/netbox.sh restore <file>  # wipe the database and restore it from a backup file
set -euo pipefail

# Pinned release of netbox-community/netbox-docker (ships NetBox v4.7).
NETBOX_DOCKER_VERSION="5.1.2"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NBD_DIR="${SCRIPT_DIR}/netbox-docker"   # git-ignored: upstream code and its env files with our secrets
BACKUP_DIR="${SCRIPT_DIR}/backups"      # git-ignored: database dumps, kept only on this server
BACKUPS_TO_KEEP=3
IMAGE="dc-netbox-lab/netbox:plugins"    # built by "build", same name as in docker-compose.override.yml

# Use sudo for docker only if the current user is not in the docker group yet.
DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  DOCKER=(sudo docker)
fi

compose() {
  (cd "${NBD_DIR}" && "${DOCKER[@]}" compose "$@")
}

need_install() {
  if [[ ! -f "${NBD_DIR}/docker-compose.yml" ]]; then
    echo "netbox-docker is not installed yet. Run: ./docker/netbox.sh install" >&2
    exit 1
  fi
}

rand() {
  # 64 hex characters: long enough for SECRET_KEY / API_TOKEN_PEPPER (min. 50), no special characters
  python3 -c 'import secrets; print(secrets.token_hex(32))'
}

set_var() {
  # set_var <file> <VAR> <value>: replace the line VAR=... in an env file
  sed -i "s|^$2=.*|$2=$3|" "$1"
}

install() {
  if [[ -d "${NBD_DIR}" ]]; then
    echo "Already installed: ${NBD_DIR}"
    echo "Installed version: $(git -C "${NBD_DIR}" describe --tags 2>/dev/null || echo unknown)"
    return
  fi

  echo ">> Downloading netbox-docker ${NETBOX_DOCKER_VERSION}"
  git -c advice.detachedHead=false clone --quiet --depth 1 --branch "${NETBOX_DOCKER_VERSION}" \
    https://github.com/netbox-community/netbox-docker.git "${NBD_DIR}"

  echo ">> Replacing the public default passwords with random ones"
  local env="${NBD_DIR}/env"
  local db_pw redis_pw cache_pw
  db_pw="$(rand)"; redis_pw="$(rand)"; cache_pw="$(rand)"

  set_var "${env}/netbox.env"      SECRET_KEY            "$(rand)"
  set_var "${env}/netbox.env"      API_TOKEN_PEPPER_1    "$(rand)"
  set_var "${env}/netbox.env"      DB_PASSWORD           "${db_pw}"
  set_var "${env}/postgres.env"    POSTGRES_PASSWORD     "${db_pw}"
  set_var "${env}/netbox.env"      REDIS_PASSWORD        "${redis_pw}"
  set_var "${env}/redis.env"       REDIS_PASSWORD        "${redis_pw}"
  set_var "${env}/netbox.env"      REDIS_CACHE_PASSWORD  "${cache_pw}"
  set_var "${env}/redis-cache.env" REDIS_PASSWORD        "${cache_pw}"
  chmod 600 "${env}"/*.env

  echo ">> Done. Next: ./docker/netbox.sh up"
}

sync_plugin_files() {
  # Copies our plugin build inputs into netbox-docker, overwriting its
  # placeholder configuration/plugins.py with ours.
  cp "${SCRIPT_DIR}/Dockerfile-Plugins" "${NBD_DIR}/Dockerfile-Plugins"
  cp "${SCRIPT_DIR}/plugin-requirements.txt" "${NBD_DIR}/plugin-requirements.txt"
  # Copied only when it differs: stop_outdated compares its time with the containers.
  if ! cmp -s "${SCRIPT_DIR}/configuration/plugins.py" "${NBD_DIR}/configuration/plugins.py"; then
    cp "${SCRIPT_DIR}/configuration/plugins.py" "${NBD_DIR}/configuration/plugins.py"
  fi
  # Our own plugin's source, a clean copy so deleted files do not linger.
  rm -rf "${NBD_DIR}/plugins"
  cp -r "${SCRIPT_DIR}/../plugins" "${NBD_DIR}/plugins"
  # Code that the script Network Comparison shares with the command line.
  rm -rf "${NBD_DIR}/switch_comparison"
  mkdir "${NBD_DIR}/switch_comparison"
  cp "${SCRIPT_DIR}/../discovery/switch_drift.py" "${SCRIPT_DIR}/../discovery/switch_ssh.py" \
    "${SCRIPT_DIR}/../discovery/network_scan.py" "${NBD_DIR}/switch_comparison/"
}

write_switch_login() {
  # Copies the login of the lab switch from .env to an env file that only netbox-worker
  # gets. After a change in .env, "up" starts the worker again with the new values.
  local repo_env="${SCRIPT_DIR}/../.env" file="${NBD_DIR}/env/switch.env"
  [[ -f "${repo_env}" ]] || return 0
  # Written aside first, so a failure does not leave an empty login behind.
  if (umask 077 && "${DOCKER[@]}" run --rm -i --entrypoint /opt/netbox/venv/bin/python "${IMAGE}" \
    -c "$(cat "${SCRIPT_DIR}/switch_env.py")" < "${repo_env}" > "${file}.new"); then
    mv "${file}.new" "${file}"
    # The web container shows both ranges in the form of the script. It gets no login.
    grep -E '^(LAB|SCAN)_RANGE=' "${file}" > "${NBD_DIR}/env/lab.env"
  else
    rm -f "${file}.new"
    echo "The switch login was not read from .env. If the image is old, run: ./docker/netbox.sh build" >&2
    exit 1
  fi
}

stop_outdated() {
  # NetBox reads plugins.py only when it starts, and Compose does not notice that a
  # mounted file changed. A container that started before the last change is stopped
  # here, and "up" starts it again.
  local service id started
  for service in netbox netbox-worker; do
    id="$(compose ps -q "${service}")"
    [[ -n "${id}" ]] || continue
    started="$("${DOCKER[@]}" inspect --format '{{.State.StartedAt}}' "${id}")"
    if [[ -n "$(find "${NBD_DIR}/configuration/plugins.py" -newermt "${started}")" ]]; then
      echo ">> plugins.py changed after ${service} started, restarting it"
      compose stop "${service}"
    fi
  done
}

need_image() {
  # Stops before plugins.py names a plugin that the image does not have yet (after
  # a git pull, for example), because NetBox does not start in that case.
  local missing
  if ! missing="$("${DOCKER[@]}" run --rm --entrypoint /opt/netbox/venv/bin/python \
    -v "${SCRIPT_DIR}/configuration/plugins.py:/tmp/plugins.py:ro" "${IMAGE}" -c '
import importlib.util, runpy
plugins = runpy.run_path("/tmp/plugins.py")["PLUGINS"]
print(" ".join(p for p in plugins if importlib.util.find_spec(p) is None))')"; then
    echo "The image ${IMAGE} is missing or broken. Run: ./docker/netbox.sh build" >&2
    exit 1
  fi
  if [[ -n "${missing}" ]]; then
    echo "The image ${IMAGE} does not have: ${missing}. Run: ./docker/netbox.sh build" >&2
    exit 1
  fi
}

build() {
  need_install
  sync_plugin_files
  cp "${SCRIPT_DIR}/docker-compose.override.yml" "${NBD_DIR}/docker-compose.override.yml"
  echo ">> Building the NetBox image with our plugins (Topology View, Diode, Floorplan, Rack Design, Impact Simulation) - takes a few minutes"
  compose build --no-cache netbox
  echo ">> Done. Next: ./docker/netbox.sh up"
}

up() {
  need_install
  need_image
  sync_plugin_files
  write_switch_login
  cp "${SCRIPT_DIR}/docker-compose.override.yml" "${NBD_DIR}/docker-compose.override.yml"
  echo ">> Pulling images (first time takes a few minutes)"
  compose pull --quiet
  stop_outdated
  echo ">> Starting NetBox and waiting until it is healthy (first start runs DB migrations, up to ~5 min)"
  compose up -d --wait --wait-timeout 600
  compose ps
  echo ""
  echo ">> NetBox is up: http://$(hostname -I | awk '{print $1}'):8000"
}

backup() {
  need_install
  mkdir -p "${BACKUP_DIR}"
  local file="${BACKUP_DIR}/netbox-$(date +%Y%m%d-%H%M%S).sql.gz"

  echo ">> Dumping the NetBox database"
  # --clean --if-exists: the dump includes "DROP ... IF EXISTS" statements, so
  # restoring it into an existing database replaces its contents cleanly.
  compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" --clean --if-exists "$POSTGRES_DB"' \
    | gzip > "${file}"
  echo ">> Saved: ${file} ($(du -h "${file}" | cut -f1))"

  echo ">> Keeping the ${BACKUPS_TO_KEEP} most recent backups"
  ls -1t "${BACKUP_DIR}"/netbox-*.sql.gz 2>/dev/null \
    | tail -n "+$((BACKUPS_TO_KEEP + 1))" \
    | xargs -r rm -v --
}

load_dump() {
  # Prints a dump as one transaction that first empties the database, so tables that
  # the dump does not know (from a newer plugin) cannot block it. COMMIT is printed
  # only after the whole file was read: if anything breaks before, nothing changes.
  echo "SET client_min_messages = warning;"
  echo "BEGIN;"
  echo "DROP SCHEMA public CASCADE;"
  echo "CREATE SCHEMA public;"
  gunzip -c "$1" || return 1
  echo "COMMIT;"
}

restore() {
  need_install
  local file="${1:-}"

  if [[ -z "${file}" ]]; then
    echo "Usage: ./docker/netbox.sh restore <backup-file>" >&2
    echo "Available backups in ${BACKUP_DIR}:" >&2
    ls -1 "${BACKUP_DIR}" 2>/dev/null >&2 || echo "  (none yet — run './docker/netbox.sh backup' first)" >&2
    exit 1
  fi
  if [[ ! -f "${file}" && -f "${BACKUP_DIR}/${file}" ]]; then
    file="${BACKUP_DIR}/${file}"
  fi
  if [[ ! -f "${file}" ]]; then
    echo "Backup file not found: ${file}" >&2
    exit 1
  fi

  # A dump that was cut off has no closing line. Checked before anything is stopped.
  if ! gunzip -c "${file}" | tail -n 10 | grep -q "PostgreSQL database dump complete"; then
    echo "This is not a complete NetBox backup: ${file}" >&2
    exit 1
  fi

  echo "!! This replaces everything currently in NetBox with the contents of:"
  echo "   ${file}"
  read -r -p "Type 'yes' to continue: " confirm
  if [[ "${confirm}" != "yes" ]]; then
    echo "Cancelled."
    exit 1
  fi

  echo ">> Stopping netbox and netbox-worker so nothing writes during the restore"
  compose stop netbox netbox-worker
  echo ">> Restoring the database from ${file}"
  local restored=yes
  load_dump "${file}" \
    | compose exec -T postgres sh -c 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -o /dev/null' \
    || restored=no
  if [[ "${restored}" == no ]]; then
    echo "Restore FAILED, see the error above. The database was not changed." >&2
  fi
  # Starting NetBox also runs the migrations that a backup from an older image lacks.
  echo ">> Restarting NetBox"
  compose up -d --wait --wait-timeout 600 netbox netbox-worker
  [[ "${restored}" == yes ]] || exit 1
  echo ">> Restore complete."
}

case "${1:-}" in
  install)   install ;;
  build)     build ;;
  up)        up ;;
  down)      need_install; compose down ;;
  status)    need_install; compose ps ;;
  logs)      need_install; compose logs -f --tail 100 netbox ;;
  superuser) need_install; compose exec netbox /opt/netbox/netbox/manage.py createsuperuser ;;
  backup)    backup ;;
  restore)   restore "${2:-}" ;;
  *)
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
