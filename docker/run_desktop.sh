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

IMAGE="${IMAGE:-rds2p/desktop:humble}"
LAUNCH="${LAUNCH_OVERRIDE:-ros2 launch rds_2p_inference virtual_twin_desktop.launch.py}"

# Сеть DDS: по умолчанию — штатные дефолты ROS 2 (domain 0, rmw по умолчанию образа).
# DDS_PROFILES_FILE — xml профиля активного rmw:
#   fastdds  (fastrtps) -> FASTRTPS_DEFAULT_PROFILES_FILE   (<profiles xmlns="...fastRTPS_Profiles">)
#   cyclonedds (cyclone) -> CYCLONEDDS_URI=file://           (<CycloneDDS><Domain>...)
DDS_PROFILES_FILE="${DDS_PROFILES_FILE:-}"

ARGS=(docker run --rm -i --network host --shm-size=1g)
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

if [ -n "${DISPLAY:-}" ]; then
  ARGS+=(-e "DISPLAY=$DISPLAY")
  if [ -d /tmp/.X11-unix ]; then
    ARGS+=(-v /tmp/.X11-unix:/tmp/.X11-unix:rw)
  else
    echo "⚠️  /tmp/.X11-unix не найден — X11-сокет не примонтирован, GUI может не открыться."
  fi
fi
if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
  ARGS+=(-e "WAYLAND_DISPLAY=$WAYLAND_DISPLAY"
         -e "XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
         -v "$XDG_RUNTIME_DIR:$XDG_RUNTIME_DIR:rw")
fi

# WSLg PulseAudio → контейнер. Сокет WSLg (unix:/mnt/wslg/PulseServer) НЕ
# монтируется Docker'ом ("timed out waiting for /mnt/wslg to be automounted"),
# поэтому поднимаем на хосте TCP-мост (python3) 127.0.0.1:PORT -> сокет и
# отдаём контейнеру PULSE_SERVER=tcp:127.0.0.1:PORT (--network host уже в ARGS).
# PortAudio в контейнере (libpulse0 + /etc/asound.conf из desktop.Dockerfile)
# добирается до Pulse. Порт задаётся PULSE_BRIDGE_PORT (default 4713).
PULSE_FWD_PID=""
_pulse_fwd_ready() {
  python3 -c "import socket;s=socket.socket();s.settimeout(0.2);s.connect(('127.0.0.1',$1))" 2>/dev/null
}
_pulse_start_bridge() {
  local sock="$1" port="${PULSE_BRIDGE_PORT:-}" i
  # Без PULSE_BRIDGE_PORT — берём свободный порт (фиксированный 4713 может быть занят).
  if [ -z "$port" ]; then
    port="$(python3 -c "import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()" 2>/dev/null || echo 4713)"
  fi
  python3 - "$port" "$sock" >/tmp/rds2p-pulse-fwd.log 2>&1 <<'PY' &
import socket, threading, sys
port, sock = int(sys.argv[1]), sys.argv[2]
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port)); srv.listen(32)
print("rds2p pulse-fwd 127.0.0.1:%d -> %s" % (port, sock), flush=True)
def fwd(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except Exception:
        pass
    for s in (a, b):
        try:
            s.shutdown(2)
        except Exception:
            pass
while True:
    c, _ = srv.accept()
    u = socket.socket(socket.AF_UNIX)
    try:
        u.connect(sock)
    except Exception:
        continue
    threading.Thread(target=fwd, args=(c, u), daemon=True).start()
    threading.Thread(target=fwd, args=(u, c), daemon=True).start()
PY
  PULSE_FWD_PID=$!
  for i in $(seq 1 25); do
    if _pulse_fwd_ready "$port"; then
      ARGS+=(-e "PULSE_SERVER=tcp:127.0.0.1:${port}")
      return 0
    fi
    sleep 0.2
  done
  echo "⚠️  TCP-мост Pulse не начал слушать 127.0.0.1:$port (порт занят? нет python3?). См. /tmp/rds2p-pulse-fwd.log" >&2
  return 1
}
_pulse_cleanup() {
  if [ -n "$PULSE_FWD_PID" ]; then
    kill "$PULSE_FWD_PID" 2>/dev/null || true
  fi
}
trap _pulse_cleanup EXIT

if [ -n "${PULSE_SERVER:-}" ]; then
  case "${PULSE_SERVER}" in
    unix:*)
      SOCK="${PULSE_SERVER#unix:}"
      if [ -S "$SOCK" ]; then _pulse_start_bridge "$SOCK" || true; fi
      ;;
    *)
      # уже tcp:/inet-эндпоинт — пробрасываем как есть
      ARGS+=(-e "PULSE_SERVER=${PULSE_SERVER}")
      ;;
  esac
elif [ -n "${PULSE_SOCKET_PATH:-}" ]; then
  if [ -S "$PULSE_SOCKET_PATH" ]; then _pulse_start_bridge "$PULSE_SOCKET_PATH" || true; fi
fi
if [ -z "$PULSE_FWD_PID" ] && [ -n "${PULSE_SERVER:-${PULSE_SOCKET_PATH:-}}" ]; then
  echo "⚠️  Pulse-сокет не найден (${PULSE_SERVER:-$PULSE_SOCKET_PATH}) — аудио в контейнере может не заработать." >&2
  echo "   Запустите из сессии WSLg, где задан PULSE_SERVER (или PULSE_SOCKET_PATH)." >&2
fi

if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  echo "⚠️  DISPLAY и WAYLAND_DISPLAY оба не заданы — MuJoCo GUI не откроется."
  echo "   В WSLg должно быть DISPLAY=:0 (или WAYLAND_DISPLAY=wayland-0)."
  echo "   Если окно не появляется, выполните на хосте: xhost +local:"
fi

# Не exec: trap EXIT остановит TCP-мост Pulse (PULSE_FWD_PID) после выхода контейнера.
"${ARGS[@]}" "$IMAGE" "$LAUNCH"
