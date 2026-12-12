#!/bin/bash
# Стейджит рантайм-либы paroli-cli в src/paroli_ros/vendor/lib/.
#
# paroli-cli (C++, предсобранный в paroli-tts) линкуется на свой пинованный
# набор либ, которых нет в базовом образе:
#   libonnxruntime.so.1.15.0 — собственный ORT-пин (в образе 1.19.2 для
#       rds_2p_inference; глобальный симлинк версий не вариант — версии
#       должны оставаться изолированными в каталоге пакета);
#   libpiper_phonemize.so.1 — phonemize из официального релиза
#       rhasspy/piper-phonemize 2023.11.14-4 (linux-aarch64) — тот же
#       дистрибутив, что использует paroli (см. README paroli:
#       PIPER_PHONEMIZE_ROOT=piper-phonemize-2023-11-14);
#   librknnrt.so — RKNN-рантайм (копия из rkllm_ros/vendor: тот же рантайм,
#       что у rkllm_node).
# Всё лежит в одном каталоге пакета; tts_node.py добавляет его в
# LD_LIBRARY_PATH только для процесса paroli-cli (не глобально).
# fmt — из apt (libfmt8 в robot.Dockerfile).
# espeak-ng-data (данные фонемизации для --espeak-data) стейдится из того же
# дистрибутива в src/paroli_ros/models/espeak-ng-data/ (gitignore).
#
# Важно: libpiper_phonemize линкуется на СВОЙ ORT 1.14.1 и espeak 1.52
# (RUNPATH $ORIGIN), поэтому они стейдятся рядом из того же релизного
# дистрибутива. Версии ORT изолированы по SONAME и сосуществуют:
#   1.19.2 (глобальный, rds_2p_inference/vision) /
#   1.15.0 (пин paroli-cli, NuGet) / 1.14.1 (пин phonemize, релиз rhasspy).
#
# Источник ORT 1.15.0: официальный NuGet microsoft.ml.onnxruntime
# (github.com/microsoft/onnxruntime недоступен — тот же источник, что
# fetch_onnxruntime.sh для 1.19.2).
#
# Идемпотентен: существующие файлы не перезаписывает.
set -eu
WS="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DEST="$WS/src/paroli_ros/vendor/lib"
NUPKG_URL="https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/1.15.0/microsoft.ml.onnxruntime.1.15.0.nupkg"
NUPKG_NAME="microsoft.ml.onnxruntime.1.15.0.nupkg"
NUPKG_SHA512="Dz3TKObhF0xcXHAwlgKcQ6iTbR6uf5JU8+xsz5t7vFAvBH2HCo6Lq1jJKKd9HI2uXW8O3JvQSkGCJzPhtH9jlQ=="
ORT_SO_SHA256="53af9fa7761e5c56fdaa7bff55b1a9a01a83c2476dd1543fc948179a8f4ab2b6"
ORT_SO="libonnxruntime.so.1.15.0"
CACHE_DIR="${PAROLI_ORT_CACHE_DIR:-$HOME/.cache/paroli-ort}"
PIPER_TARBALL_URL="https://github.com/rhasspy/piper-phonemize/releases/download/2023.11.14-4/piper-phonemize_linux_aarch64.tar.gz"
PIPER_TARBALL_NAME="piper-phonemize_linux_aarch64.tar.gz"
PIPER_TARBALL_SHA256="f216660f6225a165155839110cd387947d69618f014f3d1c56729fdedb6557cc"
PIPER_CACHE_DIR="${PAROLI_PIPER_CACHE_DIR:-$HOME/.cache/paroli-piper}"

sha512_b64() {
  if command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha512 -binary "$1" | openssl base64 -A
  else
    python3 -c 'import base64,hashlib,sys; print(base64.b64encode(hashlib.sha512(open(sys.argv[1],"rb").read()).digest()).decode())' "$1"
  fi
}

mkdir -p "$DEST"

# --- ORT 1.15.0 (linux-arm64) -----------------------------------------
if [ -f "$DEST/$ORT_SO" ]; then
  echo "ℹ️ $ORT_SO уже на месте"
else
  echo "📥 paroli: OnnxRuntime 1.15.0 (linux-arm64) из NuGet..."
  mkdir -p "$CACHE_DIR"
  NUPKG="$CACHE_DIR/$NUPKG_NAME"
  rm -f "$NUPKG.part"
  if [ -f "$NUPKG" ] && [ "$(sha512_b64 "$NUPKG")" != "$NUPKG_SHA512" ]; then
    echo "⚠️ Кэш $NUPKG_NAME повреждён — перекачиваем"
    rm -f "$NUPKG"
  fi
  if [ ! -f "$NUPKG" ]; then
    if ! curl -fL --retry 3 --retry-delay 2 -o "$NUPKG.part" "$NUPKG_URL"; then
      echo "❌ Не удалось скачать $NUPKG_URL" >&2
      rm -f "$NUPKG.part"
      exit 1
    fi
    if [ "$(sha512_b64 "$NUPKG.part")" != "$NUPKG_SHA512" ]; then
      echo "❌ SHA512 $NUPKG_NAME не совпал — скачивание повреждено" >&2
      rm -f "$NUPKG.part"
      exit 1
    fi
    mv "$NUPKG.part" "$NUPKG"
  fi
  TMP="$(mktemp -d)"
  python3 - "$NUPKG" "$TMP" <<'PY'
import sys
import zipfile

nupkg, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(nupkg) as z:
    z.extract("runtimes/linux-arm64/native/libonnxruntime.so", out)
PY
  LIB_SRC="$TMP/runtimes/linux-arm64/native/libonnxruntime.so"
  if [ ! -f "$LIB_SRC" ]; then
    echo "❌ В NuGet-пакете нет runtimes/linux-arm64/native/libonnxruntime.so" >&2
    rm -rf "$TMP"
    exit 1
  fi
  if ! echo "$ORT_SO_SHA256  $LIB_SRC" | sha256sum -c - >/dev/null; then
    echo "❌ SHA256 libonnxruntime.so 1.15.0 не совпал" >&2
    rm -rf "$TMP"
    exit 1
  fi
  cp "$LIB_SRC" "$DEST/$ORT_SO"
  rm -rf "$TMP"
  echo "✅ $DEST/$ORT_SO"
fi

# --- librknnrt.so (копия из rkllm-вендора; он стейдится раньше) ---------
if [ -f "$DEST/librknnrt.so" ]; then
  echo "ℹ️ librknnrt.so уже на месте"
elif [ -f "$WS/src/rkllm_ros/vendor/lib/librknnrt.so" ]; then
  cp -f "$WS/src/rkllm_ros/vendor/lib/librknnrt.so" "$DEST/librknnrt.so"
  echo "📂 librknnrt.so — копия из rkllm_ros/vendor"
else
  echo "⚠️  librknnrt.so недоступен (rkllm-вендор не стейджился) — decoder.rknn paroli не заработает"
fi

# --- libpiper_phonemize + его ORT 1.14.1 + espeak (официальный релиз) ----
# rhasspy/piper-phonemize 2023.11.14-4, linux-aarch64. phonemize требует свой
# ORT 1.14.1 и espeak (RUNPATH $ORIGIN) — берём их из того же дистрибутива,
# чтобы не зависеть от системных версий.
if [ -f "$DEST/libpiper_phonemize.so.1.2.0" ]; then
  echo "ℹ️ libpiper_phonemize уже на месте"
else
  echo "📥 paroli: piper-phonemize (linux-aarch64) из rhasspy 2023.11.14-4..."
  mkdir -p "$PIPER_CACHE_DIR"
  TARBALL="$PIPER_CACHE_DIR/$PIPER_TARBALL_NAME"
  rm -f "$TARBALL.part"
  if [ -f "$TARBALL" ] && [ "$(sha256sum "$TARBALL" | awk '{print $1}')" != "$PIPER_TARBALL_SHA256" ]; then
    echo "⚠️ Кэш $PIPER_TARBALL_NAME повреждён — перекачиваем"
    rm -f "$TARBALL"
  fi
  if [ ! -f "$TARBALL" ]; then
    if ! curl -fL --retry 3 --retry-delay 2 -o "$TARBALL.part" "$PIPER_TARBALL_URL"; then
      echo "❌ Не удалось скачать $PIPER_TARBALL_URL" >&2
      rm -f "$TARBALL.part"
      exit 1
    fi
    if [ "$(sha256sum "$TARBALL.part" | awk '{print $1}')" != "$PIPER_TARBALL_SHA256" ]; then
      echo "❌ SHA256 $PIPER_TARBALL_NAME не совпал — скачивание повреждено" >&2
      rm -f "$TARBALL.part"
      exit 1
    fi
    mv "$TARBALL.part" "$TARBALL"
  fi
  TMP="$(mktemp -d)"
  tar -xzf "$TARBALL" -C "$TMP"
  PLIB="$TMP/piper_phonemize/lib"
  for f in libpiper_phonemize.so.1.2.0 libonnxruntime.so.1.14.1 libespeak-ng.so.1.52.0.1; do
    if [ ! -f "$PLIB/$f" ]; then
      echo "❌ В $PIPER_TARBALL_NAME нет piper_phonemize/lib/$f" >&2
      rm -rf "$TMP"
      exit 1
    fi
    cp -f "$PLIB/$f" "$DEST/$f"
  done
  ln -sf libpiper_phonemize.so.1.2.0 "$DEST/libpiper_phonemize.so.1"
  ln -sf libespeak-ng.so.1.52.0.1 "$DEST/libespeak-ng.so.1"
  echo "✅ $DEST: libpiper_phonemize.so.1, libonnxruntime.so.1.14.1, libespeak-ng.so.1"
  # espeak-ng-data — данные фонемизации для --espeak-data (тот же дистрибутив)
  DATA_SRC="$TMP/piper_phonemize/share/espeak-ng-data"
  DEST_DATA="$WS/src/paroli_ros/models/espeak-ng-data"
  if [ ! -d "$DATA_SRC" ]; then
    echo "❌ В $PIPER_TARBALL_NAME нет piper_phonemize/share/espeak-ng-data" >&2
    rm -rf "$TMP"
    exit 1
  fi
  if [ -d "$DEST_DATA" ]; then
    echo "ℹ️ espeak-ng-data уже на месте"
  else
    mkdir -p "$(dirname "$DEST_DATA")"
    cp -r "$DATA_SRC" "$DEST_DATA"
    echo "✅ $DEST_DATA"
  fi
  rm -rf "$TMP"
fi
