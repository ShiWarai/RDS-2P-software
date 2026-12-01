#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODELS_ENV_FILE="${MODELS_ENV_FILE:-$ROOT_DIR/ros_packages/.env}"
if [ -f "$MODELS_ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$MODELS_ENV_FILE"
  set +a
fi

IMAGE="${IMAGE:-rds2p/robot:humble}"
MODELS_DIR="${MODELS_DIR:-${ROS_MODELS_PATH:-}}"
if [ -z "$MODELS_DIR" ]; then
  echo "❌ ROS_MODELS_PATH не задан — скопируйте ros_packages/.env.example в ros_packages/.env или передайте MODELS_DIR" >&2
  exit 1
fi
LAUNCH="${LAUNCH_OVERRIDE:-ros2 launch rds_2p panda.launch.py}"

# Сеть DDS: по умолчанию — штатные дефолты ROS 2 (domain 0, rmw по умолчанию образа).
# DDS_PROFILES_FILE — xml профиля активного rmw:
#   fastdds  (fastrtps) -> FASTRTPS_DEFAULT_PROFILES_FILE   (<profiles xmlns="...fastRTPS_Profiles">)
#   cyclonedds (cyclone) -> CYCLONEDDS_URI=file://           (<CycloneDDS><Domain>...)
DDS_PROFILES_FILE="${DDS_PROFILES_FILE:-}"

if [ ! -d "$MODELS_DIR" ]; then
  echo "⚠️  MODELS_DIR=$MODELS_DIR не существует — создаём пустой (модели монтируются в /models)."
  mkdir -p "$MODELS_DIR"
fi

# Закомментированный вариант точечных прав вместо --privileged (будущий hardening):
# docker run --rm -it --network host --shm-size=4g \
#   --device /dev/ttyS7 --device /dev/video0 \
#   --cap-add NET_ADMIN --cap-add SYS_ADMIN \
#   --group-add audio --group-add input --group-add video \
#   --device /dev/rga --device /dev/mpp_service --device /dev/dri/renderD128 \
#   --device /dev/snd ...

ARGS=(docker run --rm -i --network host --privileged --shm-size=4g
      --group-add audio
      -v "$MODELS_DIR:/models:ro")
if [ -f "$MODELS_ENV_FILE" ]; then
  ARGS+=(-v "$MODELS_ENV_FILE:/opt/rds2p/models.env:ro")
fi
if [ -t 0 ]; then ARGS+=(-t); fi

[ -n "${ROS_DOMAIN_ID:-}" ] && ARGS+=(-e "ROS_DOMAIN_ID=${ROS_DOMAIN_ID}")
[ -n "${RMW_IMPLEMENTATION:-}" ] && ARGS+=(-e "RMW_IMPLEMENTATION=${RMW_IMPLEMENTATION}")

if [ -n "$DDS_PROFILES_FILE" ]; then
  if [ -f "$DDS_PROFILES_FILE" ]; then
    ARGS+=(-v "$DDS_PROFILES_FILE:/opt/rds2p/dds_profile.xml:ro"
           -e "FASTRTPS_DEFAULT_PROFILES_FILE=/opt/rds2p/dds_profile.xml"
           -e "CYCLONEDDS_URI=file:///opt/rds2p/dds_profile.xml")
  else
    echo "⚠️  DDS_PROFILES_FILE=$DDS_PROFILES_FILE не найден — профиль не подключён." >&2
  fi
fi

# Zenoh (в паре с RMW_IMPLEMENTATION=rmw_zenoh_cpp). Проверенный end-to-end путь —
# inline ZENOH_CONFIG_OVERRIDE: на rmw_zenoh 0.1.11 (zenoh-cpp-vendor 0.1.11) сессия
# через файл ZENOH_CONFIG не поднималась ("Unable to connect to a Zenoh router").
#   ZENOH_CONFIG_OVERRIDE='mode="client";connect/endpoints=["tcp/…:7447"];…'
#     — пробрасывается как есть (для pod'ов: значение из секрета);
#   ZENOH_CONFIG_FILE=client.json5 — строгий JSON (пример: docker/zenoh/client.json5.example):
#     монтируется в контейнер (ZENOH_CONFIG) и из него генерируется inline-override.
if [ -n "${ZENOH_CONFIG_OVERRIDE:-}" ]; then
  ARGS+=(-e "ZENOH_CONFIG_OVERRIDE=${ZENOH_CONFIG_OVERRIDE}")
elif [ -n "${ZENOH_CONFIG_FILE:-}" ]; then
  if [ -f "$ZENOH_CONFIG_FILE" ]; then
    ZENOH_OVERRIDE="$(python3 - "$ZENOH_CONFIG_FILE" 2>/dev/null <<'PY'
import json, sys

def flat(prefix, d, out):
    for k, v in d.items():
        key = f"{prefix}/{k}" if prefix else k
        if isinstance(v, dict):
            flat(key, v, out)
        else:
            out.append(f"{key}={json.dumps(v, ensure_ascii=False)}")

out = []
flat("", json.load(open(sys.argv[1])), out)
print(";".join(out))
PY
)" || ZENOH_OVERRIDE=""
    ARGS+=(-v "$ZENOH_CONFIG_FILE:/opt/rds2p/zenoh_client.json5:ro"
           -e "ZENOH_CONFIG=/opt/rds2p/zenoh_client.json5")
    if [ -n "$ZENOH_OVERRIDE" ]; then
      ARGS+=(-e "ZENOH_CONFIG_OVERRIDE=$ZENOH_OVERRIDE")
    else
      echo "⚠️  ZENOH_CONFIG_FILE=$ZENOH_CONFIG_FILE не распарсился как строгий JSON —" >&2
      echo "    смонтирован только ZENOH_CONFIG; задай ZENOH_CONFIG_OVERRIDE явно." >&2
    fi
  else
    echo "⚠️  ZENOH_CONFIG_FILE=$ZENOH_CONFIG_FILE не найден — zenoh-конфиг не подключён." >&2
  fi
fi
# Cert'ы для внешнего tls-варианта (transport/link/tls/* в конфиге указывают пути
# /opt/rds2p/tls/...): каталог с ca.crt, tls.crt, tls.key монтируется read-only.
if [ -n "${ZENOH_TLS_DIR:-}" ]; then
  if [ -d "$ZENOH_TLS_DIR" ]; then
    ARGS+=(-v "$ZENOH_TLS_DIR:/opt/rds2p/tls:ro")
  else
    echo "⚠️  ZENOH_TLS_DIR=$ZENOH_TLS_DIR не найден — cert'ы не примонтированы." >&2
  fi
fi

if [ -n "${RKLLM_MODEL:-}" ]; then
  ARGS+=(-e "RKLLM_MODEL=/models/$(basename "$RKLLM_MODEL")")
fi
if [ -n "${RKNN_ENCODER_MODEL:-}" ]; then
  ARGS+=(-e "RKNN_ENCODER_MODEL=/models/$(basename "$RKNN_ENCODER_MODEL")")
fi

exec "${ARGS[@]}" "$IMAGE" "$LAUNCH"
