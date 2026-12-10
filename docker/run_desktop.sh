#!/usr/bin/env bash
# Совместимость: делегирует в единый docker/run.sh профиль `twin`
# (desktop-образ, WSLg GUI + audio-I/O, локальный DDS). Все прежние env
# (IMAGE, LAUNCH_OVERRIDE, ROS_DOMAIN_ID, RMW_IMPLEMENTATION, ZENOH_*,
#  DDS_PROFILES_FILE, MODELS_ENV_FILE) работают как раньше.
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/run.sh" twin "$@"
