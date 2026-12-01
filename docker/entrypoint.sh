#!/usr/bin/env bash
set -e

# Общие пути к моделям: .env монтируется docker/run_robot.sh / run_desktop.sh
# в /opt/rds2p/models.env. В контейнере модели лежат в /models.
export ROS_MODELS_PATH="${ROS_MODELS_PATH:-/models}"
if [ -f /opt/rds2p/models.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /opt/rds2p/models.env
  set +a
fi

source /opt/ros/humble/setup.bash
if [ -f /opt/rds2p/install/setup.bash ]; then
  source /opt/rds2p/install/setup.bash
fi

for d in /opt/rds2p/install/*/lib; do
  if [ -d "$d" ]; then
    LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}$d"
  fi
done
export LD_LIBRARY_PATH

if [ "$#" -eq 1 ]; then
  exec bash -c "$1"
fi
exec "$@"
