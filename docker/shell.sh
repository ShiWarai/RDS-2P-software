#!/usr/bin/env bash
# Интерактивный bash внутри запущенного desktop-контейнера: ROS-окружение
# уже source-нуто (окружение как у entrypoint). Ничего не перезапускает.
#
#   bash docker/shell.sh              # первый живой desktop-контейнер
#   bash docker/shell.sh <name|id>    # конкретный контейнер
#
# Выйти: exit (или Ctrl+D) — твин остаётся жить.
set -euo pipefail

CONTAINER="${1:-}"
# живой desktop-контейнер: любой тег rds-2p-software-desktop / rds2p/desktop (prerelease, sha, local)
if ! docker ps --format '{{.Names}}' | grep -qx "${CONTAINER:-__none__}"; then
  CONTAINER="$(docker ps --format '{{.Names}}\t{{.Image}}' \
    | awk -F'\t' '$2 ~ /rds-2p-software-desktop|rds2p\/desktop/ {print $1; exit}')"
fi
if [ -z "$CONTAINER" ]; then
  echo "Не найден запущенный desktop-контейнер. Сначала подними твин:" >&2
  echo "  # локально (domain 1):   bash docker/run_desktop.sh" >&2
  echo "  # в облаке (zenoh d0):   docker/run.sh twin-cloud --image=<desktop-тег>" >&2
  exit 1
fi

echo "bash → контейнер '$CONTAINER' (окружение как у entrypoint; exit — выйти, твин останется жить)."
exec docker exec -it "$CONTAINER" bash -lc '
  export ROS_MODELS_PATH="${ROS_MODELS_PATH:-/models}"
  [ -f /opt/rds2p/models.env ] && { set -a; . /opt/rds2p/models.env; set +a; }
  source /opt/ros/humble/setup.bash
  [ -f /opt/rds2p/install/setup.bash ] && source /opt/rds2p/install/setup.bash
  for d in /opt/rds2p/install/*/lib; do [ -d "$d" ] && LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}$d"; done
  export LD_LIBRARY_PATH
  exec bash'
