#!/usr/bin/env bash
# Совместимость: делегирует в единый docker/run.sh профиль `robot-npu`
# (образ robot, panda.launch, --privileged + /models + rkllm env). Прежние env
# (IMAGE, LAUNCH_OVERRIDE, ROS_DOMAIN_ID, RMW_IMPLEMENTATION, ZENOH_*,
#  DDS_PROFILES_FILE, MODELS_DIR, RKLLM_MODEL, RKNN_ENCODER_MODEL) — как раньше.
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/run.sh" robot-npu "$@"
