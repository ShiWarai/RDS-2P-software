#!/usr/bin/env bash
# Интерактивный bash внутри запущенного desktop-контейнера: ROS-окружение
# уже source-нуто (как активация venv), дальше команды печатаешь сам.
#
#   bash docker/shell.sh            # контейнер твина по умолчанию
#   bash docker/shell.sh <name|id>  # конкретный контейнер
#
# Ничего не перезапускает и не убивает — это просто exec в живой контейнер.
# Выйти: exit (или Ctrl+D).
set -euo pipefail

CONTAINER="${1:-thirsty_boyd}"
if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
  CONTAINER="$(docker ps --filter 'ancestor=ghcr.io/shiwarai/rds-2p-software-desktop:prerelease' --format '{{.Names}}' | head -1)"
fi
if [ -z "$CONTAINER" ]; then
  echo "Не найден запущенный desktop-контейнер (prerelease). Сначала: bash docker/run_desktop.sh" >&2
  exit 1
fi

echo "bash → контейнер '$CONTAINER' (окружение как у entrypoint; exit — выйти, твин останется жить)."
# Повтор env-блока /entrypoint.sh, чтобы шелл совпадал с окружением живых нод.
exec docker exec -it "$CONTAINER" bash -lc '
  export ROS_MODELS_PATH="${ROS_MODELS_PATH:-/models}"
  [ -f /opt/rds2p/models.env ] && { set -a; . /opt/rds2p/models.env; set +a; }
  source /opt/ros/humble/setup.bash
  [ -f /opt/rds2p/install/setup.bash ] && source /opt/rds2p/install/setup.bash
  for d in /opt/rds2p/install/*/lib; do [ -d "$d" ] && LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}$d"; done
  export LD_LIBRARY_PATH
  exec bash'
