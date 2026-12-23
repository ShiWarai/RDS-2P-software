# paroli_ros

ROS 2 узел **Paroli** на **RK3588** (ONNX + RKNN, Piper‑совместимые голоса): обёртка вокруг **`paroli-cli`**, публикация **`audio_common_msgs/AudioStamped`** (например для `audio_common` / `rds_2p_audio`).

## Зависимости в дереве исходников

| Путь | Назначение |
|------|------------|
| **`vendor/paroli-cli`** | Из сборки **paroli-tts** (в git); без него CMake не соберёт пакет. |
| **`vendor/lib/libpiper_phonemize.so.1`** | Phonemize из официального релиза **rhasspy/piper-phonemize 2023.11.14-4** (linux-aarch64) — тот же дистрибутив, что использует paroli. `fetch_paroli_runtime.sh` скачивает в prepare; **не в git**. |
| **`vendor/lib/libonnxruntime.so.1.14.1`** | ORT-пин **phonemize** (его NEEDED, RUNPATH `$ORIGIN`) — из того же релизного дистрибутива; **не в git**. |
| **`vendor/lib/libespeak-ng.so.1`** | espeak 1.52 из того же дистрибутива (детерминированная версия для paroli-cli и phonemize); **не в git**. |
| **`vendor/lib/libonnxruntime.so.1.15.0`** | ORT-пин paroli-cli — `fetch_paroli_runtime.sh` скачивает из официального NuGet (`microsoft.ml.onnxruntime` 1.15.0, linux-arm64) в prepare; **не в git**. |
| **`vendor/lib/librknnrt.so`** | Копия из `rkllm_ros/vendor/lib` (тот же RKNN-рантайм, что у `rkllm_node`) — стейдится тем же скриптом; **не в git**. |
| **`models/`** | В git только **`models/README.md`**; **`models/espeak-ng-data/`** стейджит `fetch_paroli_runtime.sh` из того же релизного дистрибутива (prepare robot-сборки). Голос — внешний **`ROS_PAROLI_MODEL_PATH`** из `.env`. |

**Изоляция версий ORT:** паролли-образ содержит **три** onnxruntime: `1.19.2`
(глобально, для `rds_2p_inference`/`rds_2p_vision`) и в
`lib/paroli_ros/vendor/lib/` — `1.15.0` (пин `paroli-cli`) и `1.14.1` (пин
`libpiper_phonemize`); версии сосуществуют по SONAME. `tts_node` добавляет
этот каталог в `LD_LIBRARY_PATH` **только для процесса `paroli-cli`** —
глобальная версия не затрагивается, симлинки не нужны. Системные зависимости
paroli-cli из apt (`robot.Dockerfile`): `libfmt8`; `libespeak-ng1` —
страховка (основной espeak стейдится из релизного дистрибутива).

Голос: **`$ROS_PAROLI_MODEL_PATH/ruslan/`** (HF **`ShiWarai/paroli-rknn-ru`**) — **`encoder.onnx`**, **`decoder.rknn`**, **`ru_RU-ruslan-medium.onnx.json`**; **`espeak-ng-data`** берётся из пакета. Путь задаётся в `.env` или параметром/launch-аргументом **`model_root`**.

Другой голос: **`model_root`** (каталог с `<voice>/…`) либо параметры **`encoder_path`**, **`decoder_path`**, **`model_config_path`**; **`espeak_data_path`** обычно общий.

**Сервис `/audio/output/speak`** → **`rds_2p_audio/srv/Speak`**: **`text`**, **`volume`** — множитель амплитуды PCM после ресемплинга (`0` — тишина, `1` — без изменений, `>1` — усиление с клипом int16). Если **`volume <= 0`** (поле опущено/ноль), используется параметр ноды **`tts_volume`** (в launch по умолчанию **1.8**); задавай `volume` явно, чтобы не зависеть от него.

**Параметр ноды `tts_volume`** — громкость по умолчанию, если в запросе `volume <= 0`; задать: `ros2 run paroli_ros tts_node.py --ros-args -p tts_volume:=1.5`.

**Сервис `/audio/output/stop_speech`** → **`std_srvs/Trigger`**: аварийно глушит **`paroli-cli`** (обрывает синтез и выдачу в `audio_player`). Узел также **сам слушает `/stop`** (`rds_2p_audio/msg/Stop`, `level >= LEVEL_SPEECH`) — единая шина прерываний, инициатор не нужен.

**Зависимости runtime:** `python3-numpy`, `python3-scipy` (ресемплинг WAV от `paroli-cli` под `output_sample_rate`) — см. **`package.xml`**.

## Модели

Голос скачивается из HF в `ROS_PAROLI_MODEL_PATH` (см. `.env`):

```bash
set -a; source ros_packages/.env; set +a
hf download ShiWarai/paroli-rknn-ru --local-dir "$ROS_PAROLI_MODEL_PATH"
# или
git clone https://huggingface.co/ShiWarai/paroli-rknn-ru "$ROS_PAROLI_MODEL_PATH"
```

`espeak-ng-data` остаётся в пакете (`models/espeak-ng-data/`). Если модели лежат в другом месте:

```bash
ros2 launch paroli_ros tts.launch.py model_root:=/path/to/paroli-rknn-ru
```

## Запуск

```bash
source /opt/ros/humble/setup.bash
source install/setup.bash

# опционально плеер:
ros2 launch rds_2p_audio audio.launch.py enable_capturer:=false

ros2 launch paroli_ros tts.launch.py

ros2 service call /audio/output/speak rds_2p_audio/srv/Speak "{text: 'Привет.', volume: 1.0}"

# громче на этом вызове
ros2 service call /audio/output/speak rds_2p_audio/srv/Speak "{text: 'Привет.', volume: 1.5}"
```

В **bash** с **`!`** в тексте не используйте внешние двойные кавычки (история подставок). Надёжно:

```bash
ros2 service call /audio/output/speak rds_2p_audio/srv/Speak '{text: "Привет, как дела!", volume: 1.0}'
```

### Параметры ноды (`tts_node.py`)

| Параметр | По умолчанию | Заметка |
|----------|----------------|---------|
| `output_topic` | `/audio/output` | Совпадение rate с `audio_player`. |
| `frame_id` | `tts.paroli` | Непустой `frame_id` обязателен для микшера. |
| `output_sample_rate` | `44100` | |
| `chunk_frames` | `4096` | Размер куска AudioStamped (mono кадров). |
| `force_stereo` | `false` | `true` — дублирование mono в L=R (как у сценариев с `audio_output_force_stereo`). |
| `use_stdbuf` | `true` | `stdbuf -o0 -i0` для `paroli-cli`. |
| `qos_depth` | `50` | QoS publisher. |
| `speaker_id` | `-1` | `>=0` — уходит в JSON в stdin. |
| `wav_extra_wait_after_segment_sec` | `0` | Редкий случай нескольких WAV в одном ответе. |
| `split_sentences_for_synthesis` | **`false`** | **`true`** — обход без пересобранного `paroli-cli` (см. ниже). |
| `between_sentence_silence_sec` | `0.12` | Пауза между частями при split. |
| `paroli_cli_path`, `paroli_ld_library_path` | из префикса пакета | |
| `model_root` | `ROS_PAROLI_MODEL_PATH` из `.env` | Каталог HF-модели; внутри `ruslan/`. |
| `encoder_path`, `decoder_path`, `model_config_path`, `espeak_data_path` | из `model_root` / `share` | Явные пути переопределяют. |
| `accelerator` | `''` | Опционально для ONNX (`--accelerator`). |
| `length_scale` | **`-1`** | **`≥0`** → `--length-scale` (Piper: меньше 1 — быстрее, больше 1 — медленнее). **`-1`** — не задавать (дефолт из конфига модели). |
| `noise_scale` | **`-1`** | **`≥0`** → `--noise-scale`; **`-1`** — не задавать. |
| `noise_w` | **`-1`** | **`≥0`** → `--noise-w`; **`-1`** — не задавать. |
| `tts_volume` | **`1.0`** в ноде, **`1.8`** в launch | Громкость по умолчанию, если `volume` в запросе **`/audio/output/speak`** `<= 0`; иначе берётся поле `volume`. |
| `voice_pitch` | **`0.0`** | Войсморфинг: высота в полутонах (−12…12). `>0` выше/«детский», `<0` ниже/«бас». Длительность сохраняется. |
| `voice_formant` | **`0.0`** | Войсморфинг: форманты в полутонах (−12…12). Меняет тембр/«размер голоса» **без смены высоты** (эффект «другой человек»). |
| `voice_tempo` | **`1.0`** | Войсморфинг: темп (0.5…2.0). `>1` быстрее, `<1` медленнее; высота не меняется. |

Смена **`length_scale` / `noise_*` / путей модели** вызывает **перезапуск `paroli-cli`** перед следующим синтезом.

Пример быстрой речи: `ros2 launch paroli_ros tts.launch.py length_scale:=0.88`

### Войсморфинг
Пост-обработка синтезированного PCM (фазовый вокодер, `numpy`/`scipy`), **длительность сохраняется**.
Параметры нейтральны по умолчанию → на обычном TTS нулевой оверхед. Применяется после ресемплинга,
до громкости; `paroli-cli` не трогается. Морфинг — это DSP-эффект, не смена диктора модели.

```bash
# ниже/«крупнее» голос
ros2 launch paroli_ros tts.launch.py voice_pitch:=-5 voice_formant:=-3
# выше/«меньше» голос
ros2 launch paroli_ros tts.launch.py voice_pitch:=6 voice_formant:=4
# только тембр (высота та же)
ros2 launch paroli_ros tts.launch.py voice_formant:=-6
```
Менять на лету: `ros2 param set /paroli_ros voice_pitch -7.0` (без перезапуска — читается при каждом синтезе).

**`tts.launch.py`** пробрасывает: **`model_root`**, `output_topic`, `frame_id`, `output_sample_rate`, `chunk_frames`, `force_stereo`, `use_stdbuf`, **`length_scale`**, **`noise_scale`**, **`noise_w`**, **`voice_pitch`**, **`voice_formant`**, **`voice_tempo`**. Громкость **`/speak`** — только поле **`volume`** в **`Speak`**; **`tts_volume`** и прочее — через `ros2 run … --ros-args -p …`.

### Несколько предложений / «пропало начало или конец текста»

**Причина в движке Piper (у тебя это `paroli-tts/piper/piper.cpp`):** в ветке «короткого» выхода энкодера выполнялось `audioBuffer = decoder->infer(...)`, то есть **буфер целиком перезаписывался на каждом фрагменте** (второе предложение стирает первое). В `main.cpp` один вызов `textToWavFile` на строку — проблема не в разборе JSON, а в этом присваивании.

**Исправление в C++:** пересобрать `paroli-cli` с патчем `audioBuffer.insert(..., decoded.begin(), decoded.end())` (см. репозиторий `~/paroli-tts`) и скопировать бинарник в `paroli_ros/vendor/`.

**Обход без пересборки:** параметр **`split_sentences_for_synthesis`** (по умолчанию **false**) — при **true** в stdin уходит **несколько JSON-строк** по предложениям; нужно только со **старым** `paroli-cli` до патча `piper.cpp`. **`between_sentence_silence_sec`** (по умолчанию **0.12**) — пауза между частями при split.

Раньше мы читали несколько RIFF из одного ответа — у `paroli-cli` за одну строку на stdout приходит **один** WAV; «несколько WAV» было следствием других сценариев, не корневая причина «только последнее предложение».

Параметр **`wav_extra_wait_after_segment_sec`**: если second WAV приходит вторым `write` с задержкой — можно поднять до `0.05`…`0.15`.

Скрипт **`scripts/tts_node.py`** в репозитории должен быть исполняемым (`chmod +x`), иначе при **`colcon build --symlink-install`** launch не увидит executable.

**`.so`:** нода добавляет в **`LD_LIBRARY_PATH`** каталог **`lib/paroli_ros/vendor/lib`**. При желании можно пропатчить **`RUNPATH`** у **`paroli-cli`** через **`patchelf`**.

Если **`ros2 service` / `ros2 topic`** падают с **`!rclpy.ok()`**, попробуйте **`ros2 daemon stop`** и повторите команду.

### Сборка: `Could not create symlink` / `File exists` в `models/espeak-ng-data`

Типично при **`colcon build --symlink-install`**: в **`install/`** уже лежат обычные файлы, а CMake хочет заменить их симлинками на **`src/`**. Удалите установленные модели и пересоберите:

```bash
rm -rf install/paroli_ros/share/paroli_ros/models
colcon build --packages-select paroli_ros
```

Либо один раз соберите этот пакет **без** symlink-install; либо очистите весь префикс **`install/paroli_ros`**.
