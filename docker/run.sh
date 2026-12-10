#!/usr/bin/env bash
# Единый launcher контейнеров RDS-2P: профиль задаёт «что и где», флаги/env — тонкую настройку.
#
#   docker/run.sh <profile> [flags]
#
# profiles:
#   robot-npu       image rds2p/robot:humble (или IMAGE=...rk3588), panda.launch, --privileged + /models + rkllm
#   robot-headless  то же, но panda.launch stt:=vosk (без NPU-звен) — тест/кластер-подобно
#   twin            desktop-образ, вирт.твин, WSLg GUI + audio-I/O, локальный DDS
#   twin-cloud      twin + шина облака (rmw_zenoh, ROS_DOMAIN_ID=0); zenoh-конфиг из env/файла
#
# flags:
#   --image=IMG        --launch=CMD        --bus=local|cloud
#   --domain=N         --mode=client|peer|router   --gui | --no-gui   --teleop
#   --models=DIR       --shm=SIZE          --privileged
#   -h|--help
#
# env (переопределяют профиль, как раньше):
#   IMAGE LAUNCH_OVERRIDE ROS_DOMAIN_ID RMW_IMPLEMENTATION DDS_PROFILES_FILE
#   ZENOH_CONFIG_OVERRIDE ZENOH_CONFIG_FILE ZENOH_TLS_DIR MODELS_DIR RKLLM_MODEL RKNN_ENCODER_MODEL
#
# Про zenoh для облака (bus=cloud): rmw_zenoh 0.1.11 peer-меш по localhost между многими
# процессами НЕ работает (OpenSyn close GENERIC). 50 Гц держать локально, не класть в WAN:
#   - mode="client" к ДАЛЁКОМУ роутеру — работает, но весь граф (вкл. 50 Гц) идёт через WAN;
#   - локальный zenoh-router (mode="router") на ноутбуке + федерация с кластерным — правильно,
#     тогда ноды-клиенты к localhost-роутеру, в WAN уезжает только подписанное издалека.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() { sed -n '2,30p' "$0"; }

PROFILE="${1:-}"
[ -z "$PROFILE" ] && { echo "нужен профиль: robot-npu | robot-headless | twin | twin-cloud" >&2; usage >&2; exit 1; }
shift || true

TARGET=""; NPU=0; GUI=0; AUDIO_IO=0; BUS=""; SHM=""; PRIV=""; ACTION=""; LIVE="${LIVE:-0}"; TELEOP="${TELEOP:-0}"
PRESET_IMAGE=""; PRESET_LAUNCH=""
case "$PROFILE" in
  robot-npu)      TARGET=robot; NPU=1; BUS=local; PRIV=1; SHM=4g
                  PRESET_IMAGE=rds2p/robot:humble
                  PRESET_LAUNCH="ros2 launch rds_2p panda.launch.py" ;;
  robot-headless) TARGET=robot; NPU=0; BUS=local; PRIV=1; SHM=4g
                  PRESET_IMAGE=rds2p/robot:humble
                  PRESET_LAUNCH="ros2 launch rds_2p panda.launch.py stt:=vosk" ;;
  twin)           TARGET=twin; NPU=0; BUS=local; GUI=1; AUDIO_IO=1; SHM=1g
                  PRESET_IMAGE=rds2p/desktop:humble
                  PRESET_LAUNCH="ros2 launch rds_2p_inference virtual_twin_desktop.launch.py" ;;
  twin-cloud)     TARGET=twin; NPU=0; BUS=cloud; GUI=1; AUDIO_IO=1; SHM=1g
                  PRESET_IMAGE=rds2p/desktop:humble
                  # тело+голос по умолчанию: микрофон/динамик на десктопе, движки на кластере
                  # control_timeout_sec 1.5: rmw_zenoh клиент гонит даже контейнерный
                  # трафик через облачный роутер (hop ~150мс, jitter до 400мс) —
                  # на 0.5с mux-источник «пропадает» и фаза походки сбрасывается.
                  PRESET_LAUNCH="ros2 launch rds_2p virtual_panda_desktop.launch.py include_audio:=true gui:=true control_timeout_sec:=1.5" ;;
  router)         ACTION=router ;;
  -h|--help|help) usage; exit 0 ;;
  *) echo "неизвестный профиль: $PROFILE" >&2; usage >&2; exit 1 ;;
esac

for a in "$@"; do
  case "$a" in
    --image=*) IMAGE="${a#*=}" ;;
    --launch=*) LAUNCH="${a#*=}" ;;
    --bus=*) BUS="${a#*=}" ;;
    --mode=*) ZEN_MODE="${a#*=}" ;;
    --domain=*) ROS_DOMAIN_ID="${a#*=}"; DOMAIN_SET=1; export ROS_DOMAIN_ID ;;
    --gui) GUI=1; AUDIO_IO=1 ;;
    --no-gui) GUI=0 ;;
    --teleop) TELEOP=1 ;;
    --models=*) MODELS_DIR="${a#*=}" ;;
    --shm=*) SHM="${a#*=}" ;;
    --privileged) PRIV=1 ;;
    --live) LIVE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "неизвестный флаг: $a" >&2; exit 1 ;;
  esac
done

# bus=cloud по умолчанию: шина zenoh на domain 0 (не перетирать явные env).
if [ "$BUS" = cloud ]; then
  # локальные креды шины (gitignored) — чтобы не вставлять override руками каждый раз
  _CLOUD_ENV="$ROOT_DIR/docker/zenoh/wolfpackcloud.env"
  if [ -f "$_CLOUD_ENV" ] && [ -z "${ZENOH_CONFIG_OVERRIDE:-}" ] && [ -z "${ZENOH_CONFIG_FILE:-}" ]; then
    # shellcheck disable=SC1090
    . "$_CLOUD_ENV"
    echo "ℹ️  twin-cloud: креды шины из $_CLOUD_ENV (override/TLS)." >&2
  fi
  # Для шины cloud zenoh+domain 0 обязательны: форсим, чтобы ambient-env шелла
  # (RMW=cyclone, domain=1) не протекал в профиль. --domain задаёт явно.
  export RMW_IMPLEMENTATION=rmw_zenoh_cpp
  if [ "${DOMAIN_SET:-0}" != 1 ]; then export ROS_DOMAIN_ID=0; fi
  # Проверенный путь — ноды КЛИЕНТАМИ прямо к удалённому роутеру (mTLS+usrpwd).
  # ВНИМАНИЕ: в rmw_zenoh 0.1.11 локальный federated-router (`run.sh router`) линкуется
  # к кластеру, но ROS-граф через router↔router к локальному клиенту НЕ приходит (0 узлов).
  # Поэтому twin-cloud требует прямой client→remote override (из истории/секрета).
  if [ -z "${ZENOH_CONFIG_OVERRIDE:-}" ] && [ -z "${ZENOH_CONFIG_FILE:-}" ]; then
    cat >&2 <<'HINT'
❌ twin-cloud: задай ZENOH_CONFIG_OVERRIDE (или ZENOH_CONFIG_FILE) — КЛИЕНТ прямо к роутеру, напр.:
   ZENOH_CONFIG_OVERRIDE='mode="client";connect/endpoints=["tls/77.232.130.196:7447"];timestamping/enabled={client:false};transport/auth/usrpwd/user="wpcbot";transport/auth/usrpwd/password="<PW>";transport/link/tls/enable_mtls=true;transport/link/tls/root_ca_certificate="/opt/rds2p/tls/ca.crt";transport/link/tls/connect_certificate="/opt/rds2p/tls/tls.crt";transport/link/tls/connect_private_key="/opt/rds2p/tls/tls.key"'
   плюс ZENOH_TLS_DIR=<каталог с ca.crt/tls.crt/tls.key>
HINT
    exit 1
  fi
fi

IMAGE="${IMAGE:-$PRESET_IMAGE}"
# приоритет launch: явный --launch > LAUNCH_OVERRIDE env > пресет профиля
LAUNCH="${LAUNCH:-${LAUNCH_OVERRIDE:-$PRESET_LAUNCH}}"

# --- общие env из .env моделей (как в обоих прежних скриптах) -----------------
MODELS_ENV_FILE="${MODELS_ENV_FILE:-$ROOT_DIR/ros_packages/.env}"
if [ -f "$MODELS_ENV_FILE" ]; then
  set -a; # shellcheck disable=SC1090
  . "$MODELS_ENV_FILE"; set +a
fi

DDS_PROFILES_FILE="${DDS_PROFILES_FILE:-}"
ZEN_MODE="${ZEN_MODE:-}"

# --- zenoh-router: локальный federated router на ноутбуке ---------------------
# Режим `router` НЕ запускает ROS — он стартует detached zenohd (eclipse/zenoh),
# который слушает 127.0.0.1:7447 (для десктоп-клиентов) и сам подключается к
# кластеру по TLS из ZENOH_CONFIG_OVERRIDE (client→remote). Десктоп-ноды потом
# идут mode="client";connect/endpoints=["tcp/127.0.0.1:7447"] — 50 Гц остаётся
# на ноутбуке, в WAN едет только то, на что есть удалённый подписчик.
if [ "${PROFILE:-}" = router ]; then
  ROUTER_NAME="${ROUTER_NAME:-rds2p-zenoh-router}"
  ROUTER_IMG="${ROUTER_IMG:-eclipse/zenoh:1.10.2}"
  ROUTER_LISTEN="${ROUTER_LISTEN:-tcp/0.0.0.0:7447}"
  : "${ZENOH_CONFIG_OVERRIDE:?нужен ZENOH_CONFIG_OVERRIDE (client→remote, как в twin-cloud)}"
  CFG="$(mktemp /tmp/rds2p-router.XXXXXX.json5)"; chmod 600 "$CFG"
  # flat "a/b=c" -> вложенный json5, mode=router, +listen; остальное (tls/auth/connect) сохраняем.
  python3 - "$ZENOH_CONFIG_OVERRIDE" "$ROUTER_LISTEN" >"$CFG" <<'PY'
import json, sys
flat, listen = sys.argv[1], sys.argv[2]
root = {}
for kv in [x for x in flat.split(";") if x.strip()]:
    k, _, v = kv.partition("=")
    k, v = k.strip(), v.strip()
    cur = root
    parts = k.split("/")
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    try:
        cur[parts[-1]] = json.loads(v)
    except Exception:
        cur[parts[-1]] = v
root["mode"] = "router"
root.setdefault("connect", {})["timeout_ms"] = {"router": -1, "peer": -1, "client": 0}
root.setdefault("listen", {})["endpoints"] = [listen]
# локальные клиенты (твин) должны аутентичаться тем же usrpwd: словарь для
# ВХОДЯЩИХ подключений роутера (user/password выше — это креды ИСХОДЯЩИХ в кластер)
root.setdefault("transport", {}).setdefault("auth", {}).setdefault("usrpwd", {})["dictionary_file"] = "/opt/rds2p/tls/usrpwd.list"
root.pop("scouting", None)      # роутер не слушает multicast-разведку
root.pop("timestamping", None)  # inline-объект из flat-_override не валиден json5 для роутера — не нужен
print(json.dumps(root, ensure_ascii=False, indent=2))
PY
  echo "→ стартовый конфиг локального роутера: $CFG (секреты в нём, режим 600)"
  docker rm -f "$ROUTER_NAME" >/dev/null 2>&1 || true
  TLSARGS=(); [ -n "${ZENOH_TLS_DIR:-}" ] && [ -d "$ZENOH_TLS_DIR" ] && TLSARGS=(-v "$ZENOH_TLS_DIR:/opt/rds2p/tls:ro")
  docker run -d --name "$ROUTER_NAME" --network host "${TLSARGS[@]}" -v "$CFG:/cfg/router.json5:ro" "$ROUTER_IMG" -c /cfg/router.json5
  echo "роутер '$ROUTER_NAME' поднят. Десктоп-ноды: ZENOH_CONFIG_OVERRIDE='mode=\"client\";connect/endpoints=[\"tcp/127.0.0.1:7447\"]' ROS_DOMAIN_ID=0 RMW_IMPLEMENTATION=rmw_zenoh_cpp"
  exit 0
fi

# --- базовые аргументы --------------------------------------------------------
ARGS=(docker run --rm -i --network host --shm-size="$SHM")
# twin: именуем контейнер и сношаем прежний — убитый CLI (SIGKILL без -t) иначе
# оставляет сирот-твинов, которые молотят MuJoCo/zenoh/Pulse пачками.
if [ "$TARGET" = twin ]; then
  TWIN_NAME=rds2p-twin
  if [ -n "$(docker ps -aq -f name="^${TWIN_NAME}$")" ]; then
    echo "ℹ️  останавливаю прежний твин ${TWIN_NAME}" >&2; docker stop -t 3 "$TWIN_NAME" >/dev/null 2>&1 || true
  fi
  ARGS+=(--name "$TWIN_NAME")
fi
if [ "$TARGET" = robot ]; then
  [ "$PRIV" = 1 ] && ARGS+=(--privileged) && ARGS+=(--group-add audio)
  MODELS_DIR="${MODELS_DIR:-${ROS_MODELS_PATH:-}}"
  if [ -z "$MODELS_DIR" ]; then
    echo "❌ robot-профиль требует MODELS_DIR (или ROS_MODELS_PATH)." >&2; exit 1
  fi
  [ -d "$MODELS_DIR" ] || { echo "⚠️  MODELS_DIR=$MODELS_DIR нет — создаю пустой."; mkdir -p "$MODELS_DIR"; }
  ARGS+=(-v "$MODELS_DIR:/models:ro")
fi
[ -f "$MODELS_ENV_FILE" ] && ARGS+=(-v "$MODELS_ENV_FILE:/opt/rds2p/models.env:ro")
if [ -t 0 ]; then ARGS+=(-t); fi

[ -n "${ROS_DOMAIN_ID:-}" ] && ARGS+=(-e "ROS_DOMAIN_ID=${ROS_DOMAIN_ID}")
[ -n "${RMW_IMPLEMENTATION:-}" ] && ARGS+=(-e "RMW_IMPLEMENTATION=${RMW_IMPLEMENTATION}")

# --live: примонтировать launch/скрипты/config из src поверх образа (правка без пересборки)
if [ "${LIVE:-0}" = 1 ] && [ "$TARGET" = twin ]; then
  for pkg in rds_2p rds_2p_audio rds_2p_inference rds_2p_commands; do
    sd="$ROOT_DIR/ros_packages/src/$pkg/launch"
    [ -d "$sd" ] && ARGS+=(-v "$sd:/opt/rds2p/install/$pkg/share/$pkg/launch:ro")
  done
  for pair in \
    "rds_2p_inference/scripts/virtual_twin_node.py:rds_2p_inference/lib/rds_2p_inference/virtual_twin_node.py" \
    "rds_2p_audio/scripts/audio_player_pulse.py:rds_2p_audio/lib/rds_2p_audio/audio_player_pulse.py" \
    "rds_2p_commands/rds_2p_commands/action_handlers/robot_routine_handler.py:rds_2p_commands/lib/python3.10/site-packages/rds_2p_commands/action_handlers/robot_routine_handler.py"; do
    src="${pair%%:*}"; dst="${pair#*:}"
    [ -f "$ROOT_DIR/ros_packages/src/$src" ] && \
      ARGS+=(-v "$ROOT_DIR/ros_packages/src/$src:/opt/rds2p/install/$dst:ro")
  done
  cd_="$ROOT_DIR/ros_packages/src/rds_2p_commands/config"
  [ -d "$cd_" ] && ARGS+=(-v "$cd_:/opt/rds2p/install/rds_2p_commands/share/rds_2p_commands/config:ro")
  echo "ℹ️  --live: launch/скрипты/config из src смонтированы поверх образа." >&2
fi

# --- DDS сетевой профиль ------------------------------------------------------
if [ -n "$DDS_PROFILES_FILE" ]; then
  if [ -f "$DDS_PROFILES_FILE" ]; then
    ARGS+=(-v "$DDS_PROFILES_FILE:/opt/rds2p/dds_profile.xml:ro"
           -e "FASTRTPS_DEFAULT_PROFILES_FILE=/opt/rds2p/dds_profile.xml"
           -e "CYCLONEDDS_URI=file:///opt/rds2p/dds_profile.xml")
  else
    echo "⚠️  DDS_PROFILES_FILE=$DDS_PROFILES_FILE не найден." >&2
  fi
fi

# --- Zenoh (bus=cloud): inline-override или файл -> override; TLS-серты --------
if [ -n "${ZENOH_CONFIG_OVERRIDE:-}" ]; then
  [ -n "$ZEN_MODE" ] && ZENOH_CONFIG_OVERRIDE="${ZENOH_CONFIG_OVERRIDE/mode=\"client\"/mode=\"$ZEN_MODE\"}"
  ARGS+=(-e "ZENOH_CONFIG_OVERRIDE=${ZENOH_CONFIG_OVERRIDE}")
elif [ -n "${ZENOH_CONFIG_FILE:-}" ]; then
  if [ -f "$ZENOH_CONFIG_FILE" ]; then
    ZENOH_OVERRIDE="$(python3 - "$ZENOH_CONFIG_FILE" "$ZEN_MODE" 2>/dev/null <<'PY'
import json, sys
mode = sys.argv[2] if len(sys.argv) > 2 else ""
def flat(prefix, d, out):
    for k, v in d.items():
        key = f"{prefix}/{k}" if prefix else k
        if mode and k == "mode":
            v = mode
        if isinstance(v, dict): flat(key, v, out)
        else: out.append(f"{key}={json.dumps(v, ensure_ascii=False)}")
out = []; flat("", json.load(open(sys.argv[1])), out); print(";".join(out))
PY
)" || ZENOH_OVERRIDE=""
    ARGS+=(-v "$ZENOH_CONFIG_FILE:/opt/rds2p/zenoh_client.json5:ro" -e "ZENOH_CONFIG=/opt/rds2p/zenoh_client.json5")
    if [ -n "$ZENOH_OVERRIDE" ]; then ARGS+=(-e "ZENOH_CONFIG_OVERRIDE=$ZENOH_OVERRIDE"); else
      echo "⚠️  ZENOH_CONFIG_FILE=$ZENOH_CONFIG_FILE не распарсился — только ZENOH_CONFIG." >&2; fi
  else
    echo "⚠️  ZENOH_CONFIG_FILE=$ZENOH_CONFIG_FILE не найден." >&2
  fi
fi
if [ -n "${ZENOH_TLS_DIR:-}" ]; then
  if [ -d "$ZENOH_TLS_DIR" ]; then ARGS+=(-v "$ZENOH_TLS_DIR:/opt/rds2p/tls:ro"); else
    echo "⚠️  ZENOH_TLS_DIR=$ZENOH_TLS_DIR не найден — cert'ы не примонтированы." >&2; fi
fi

# --- rkllm/rknn модели (только robot-npu) -------------------------------------
if [ "$NPU" = 1 ]; then
  [ -n "${RKLLM_MODEL:-}" ] && ARGS+=(-e "RKLLM_MODEL=/models/$(basename "$RKLLM_MODEL")")
  [ -n "${RKNN_ENCODER_MODEL:-}" ] && ARGS+=(-e "RKNN_ENCODER_MODEL=/models/$(basename "$RKNN_ENCODER_MODEL")")
fi

# --- WSLg: дисплей + audio-I/O (только twin) ----------------------------------
if [ "$TARGET" = twin ]; then
  if [ -n "${DISPLAY:-}" ]; then
    ARGS+=(-e "DISPLAY=$DISPLAY")
    [ -d /tmp/.X11-unix ] && ARGS+=(-v /tmp/.X11-unix:/tmp/.X11-unix:rw)
  fi
  if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    ARGS+=(-e "WAYLAND_DISPLAY=$WAYLAND_DISPLAY" -e "XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
           -v "$XDG_RUNTIME_DIR:$XDG_RUNTIME_DIR:rw")
  fi
  if [ "$AUDIO_IO" = 1 ]; then
    # WSLg-официальный путь для контейнеров (microsoft/wslg Containers.md):
    # смонтировать /mnt/wslg целиком и подключаться к нативному unix-сокету
    # pulseaudio — SHM/memfd передаётся через SCM_RIGHTS, PCM идёт без потерь.
    # Проверено: pactl/paplay/pacat и PortAudio-захват работают отсюда.
    # Никаких TCP-модулей/мостов/watchdog на host-pulse не требуется.
    if [ -S /mnt/wslg/PulseServer ]; then
      ARGS+=(-v /mnt/wslg:/mnt/wslg -e "PULSE_SERVER=unix:/mnt/wslg/PulseServer")
      # WSLg нативно отдаёт микрофон Windows как RDPSource (module-rdp-source).
      if PULSE_SERVER=unix:/mnt/wslg/PulseServer pactl list short sources 2>/dev/null | grep -q "RDPSource"; then
        ARGS+=(-e "PULSE_SOURCE=RDPSource")
      else
        echo "ℹ️  RDPSource не найден — capturer пойдёт в default source." >&2
      fi
    elif [ -n "${PULSE_SERVER:-}" ]; then
      ARGS+=(-e "PULSE_SERVER=${PULSE_SERVER}")   # нативный Linux/иной сервер — как есть
    else
      echo "⚠️  Pulse не найден — аудио может не работать (запускай из сессии WSLg)." >&2
    fi
  fi
fi

# twin-launch: телеоп по флагу (иначе как в LAUNCH_OVERRIDE).
if [ "$TARGET" = twin ] && [ "$TELEOP" = 1 ] && [ -z "${LAUNCH_OVERRIDE:-}" ]; then
  LAUNCH="ros2 launch rds_2p virtual_panda_desktop.launch.py include_teleop:=true gui:=$([ "$GUI" = 1 ] && echo true || echo false)"
fi

# ROS-окружение для `docker exec -it <c> bash` прописывает /entrypoint.sh
# в /etc/bash.bashrc при старте контейнера (детерминированно, без таймера).

exec "${ARGS[@]}" "$IMAGE" "$LAUNCH"
