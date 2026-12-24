"""Запуск голосового RAG-помощника: транскрипция → RAG → TTS.

    # прежний HTTP RAG API (по умолчанию)
    ros2 launch mirea_rag_ros mirea_rag.launch.py

    # локальный стек: ROS OSM (system-one) + RKLLM action
    ros2 launch mirea_rag_ros mirea_rag.launch.py backend:=local

    # локальный стек целиком: ROS OSM + RKLLM + BM25 по bundle
    ros2 launch mirea_rag_ros mirea_rag.launch.py \
      backend:=local local_search_backend:=bundle
"""
import os
from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    share = Path(get_package_share_directory("mirea_rag_ros"))
    commands_share = Path(get_package_share_directory("rds_2p_commands"))
    env_file = os.environ.get(
        "MIREA_RAG_ENV",
        str(Path.home() / ".config" / "mirea_rag" / "mirea_rag.env"),
    )
    bundle = os.environ.get("MIREA_RAG_BUNDLE", str(share / "bundle"))

    topic = LaunchConfiguration("transcription_topic")
    service = LaunchConfiguration("speak_service")
    volume = LaunchConfiguration("tts_volume")
    backend = LaunchConfiguration("backend")
    local_osm_service = LaunchConfiguration("local_osm_service")
    local_osm_service_type = LaunchConfiguration("local_osm_service_type")
    local_osm_model = LaunchConfiguration("local_osm_model")
    local_osm_timeout = LaunchConfiguration("local_osm_timeout")
    local_osm_max_state_chars = LaunchConfiguration(
        "local_osm_max_state_chars")
    local_llm_action = LaunchConfiguration("local_llm_action")
    local_llm_clear_kv_service = LaunchConfiguration(
        "local_llm_clear_kv_service")
    local_llm_keep_history = LaunchConfiguration("local_llm_keep_history")
    local_llm_clear_kv_before_query = LaunchConfiguration(
        "local_llm_clear_kv_before_query")
    local_llm_max_new_tokens = LaunchConfiguration(
        "local_llm_max_new_tokens")
    local_llm_system_prompt = LaunchConfiguration("local_llm_system_prompt")
    local_llm_wait_server_sec = LaunchConfiguration(
        "local_llm_wait_server_sec")
    local_llm_timeout = LaunchConfiguration("local_llm_timeout")
    local_bundle_dir = LaunchConfiguration("local_bundle_dir")
    local_search_backend = LaunchConfiguration("local_search_backend")
    filler_enabled = LaunchConfiguration("filler_enabled")
    filler_text = LaunchConfiguration("filler_text")
    filler_wav = LaunchConfiguration("filler_wav")
    warmup_on_start = LaunchConfiguration("warmup_on_start")
    warmup_wait_search = LaunchConfiguration("warmup_wait_search")
    osm_gate_enabled = LaunchConfiguration("osm_gate_enabled")
    command_filter_enabled = LaunchConfiguration("command_filter_enabled")
    command_filter_config = LaunchConfiguration("command_filter_config")
    stream_tts = LaunchConfiguration("stream_tts")
    tts_min_chunk_chars = LaunchConfiguration("tts_min_chunk_chars")
    announce_ready = LaunchConfiguration("announce_ready")
    ready_sound = LaunchConfiguration("ready_sound")
    ready_sound_gain = LaunchConfiguration("ready_sound_gain")
    ready_phrase = LaunchConfiguration("ready_phrase")

    # Локальный энкодер Qwen3-Embedding грузится с диска. Запрещаем
    # huggingface_hub/transformers ходить в сеть (offline-режим), иначе при
    # обрыве Wi-Fi загрузка модели виснет на сетевых таймаутах/ретраях и
    # прогрев/первый вопрос тормозят. Локальный путь модели пробрасываем из
    # окружения (ros_packages/.env), если он задан; иначе нода сама возьмёт его
    # из ~/.config/mirea_rag/mirea_rag.env.
    extra_env = {
        "MIREA_RAG_ENV": env_file,
        "MIREA_RAG_BUNDLE": bundle,
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
    }
    if os.environ.get("MIREA_RAG_EMBEDDING_MODEL"):
        extra_env["MIREA_RAG_EMBEDDING_MODEL"] = os.environ[
            "MIREA_RAG_EMBEDDING_MODEL"]

    return LaunchDescription([
        DeclareLaunchArgument("transcription_topic",
                              default_value="/audio/input/transcription"),
        DeclareLaunchArgument("speak_service",
                              default_value="/audio/output/speak"),
        DeclareLaunchArgument("tts_volume", default_value="3.0"),

        DeclareLaunchArgument(
            "backend",
            default_value=os.environ.get("MIREA_RAG_BACKEND", "api"),
            description="api (HTTP RAG API) | local (ROS OSM + RKLLM)"),
        DeclareLaunchArgument(
            "local_osm_service", default_value="",
            description="Сервис OSM; пусто — авто /system_one/ask (legacy /system_one/systemone)"),
        DeclareLaunchArgument(
            "local_osm_service_type", default_value="auto",
            description="auto | ask | systemone"),
        DeclareLaunchArgument("local_osm_model", default_value="kev-0.8b"),
        DeclareLaunchArgument("local_osm_timeout", default_value="10.0"),
        DeclareLaunchArgument("local_osm_max_state_chars", default_value="0",
                              description="0 — потолок по модели"),
        DeclareLaunchArgument("local_llm_action",
                              default_value="/rkllm_ros/complete"),
        DeclareLaunchArgument(
            "local_llm_clear_kv_service",
            default_value="/rkllm_ros/clear_kv_cache"),
        DeclareLaunchArgument("local_llm_keep_history", default_value="true"),
        DeclareLaunchArgument(
            "local_llm_clear_kv_before_query", default_value="false"),
        DeclareLaunchArgument("local_llm_max_new_tokens", default_value="0"),
        DeclareLaunchArgument(
            "local_llm_system_prompt", default_value="",
            description="Пусто — встроенная персона панады"),
        DeclareLaunchArgument("local_llm_wait_server_sec",
                              default_value="5.0"),
        DeclareLaunchArgument("local_llm_timeout", default_value="180.0"),
        DeclareLaunchArgument(
            "local_bundle_dir",
            default_value=os.environ.get("MIREA_RAG_BUNDLE", ""),
            description="Путь к bundle; пусто — share/mirea_rag_ros/bundle"),
        DeclareLaunchArgument(
            "local_search_backend", default_value="bundle",
            description="bundle/bm25 — локальный BM25; api — удалённый "
                        "/search; none — без ретривала"),
        DeclareLaunchArgument(
            "filler_enabled", default_value="true",
            description="Говорить короткое «Хм...» параллельно с расчётом LLM"),
        DeclareLaunchArgument("filler_text", default_value="Хм..."),
        DeclareLaunchArgument(
            "filler_wav", default_value="",
            description="WAV (PCM16 mono) «Хм...» вместо TTS-синтеза; "
                        "пусто — share/mirea_rag_ros/sounds/hm.wav"),
        DeclareLaunchArgument(
            "warmup_on_start", default_value="true",
            description="Прогреть OSM, RAG-поиск и LLM при старте"),
        DeclareLaunchArgument(
            "warmup_wait_search", default_value="true",
            description="Ждать готовности RAG-поиска перед объявлением "
                        "«готовность»; false — объявлять после OSM/LLM, "
                        "поиск догрузится в фоне"),
        DeclareLaunchArgument(
            "osm_gate_enabled", default_value="true",
            description="true — OSM-гат «это про МИРЭА?»; false — быстрый путь "
                        "по уверенности локального поиска"),
        DeclareLaunchArgument(
            "command_filter_enabled", default_value="true",
            description="Не отвечать RAG-ом на фразы команд Панды"),
        DeclareLaunchArgument(
            "command_filter_config", default_value="",
            description="YAML с options[].examples; пусто — panda_commands.yaml "
                        "из share/rds_2p_commands"),
        DeclareLaunchArgument(
            "stream_tts", default_value="true",
            description="true:Speak по кускам (стрим); false:весь ответ одним вызовом. "
                        "На живой панде плеер локален — стрим бесшовен; на desktop-WAN могут "
                        "быть дыры -> там предпочтительнее false или буферize плеера"),
        DeclareLaunchArgument(
            "tts_min_chunk_chars", default_value="60",
            description="Мягкая пунктуация (запятые) режет потоковый кусок только "
                        "от этой длины; конец предложения — от 20 символов"),
        DeclareLaunchArgument(
            "announce_ready", default_value="true",
            description="Объявлять готовность после прогрева моделей (звук/фраза)"),
        DeclareLaunchArgument(
            "ready_sound",
            default_value=str(
                commands_share / "data" / "sounds" / "bleat2.wav"),
            description="WAV/MP3 «готовности» (music_player); файл нет — фраза"),
        DeclareLaunchArgument(
            "ready_sound_gain", default_value="0.8",
            description="Громкость звука готовности (0..1+)"),
        DeclareLaunchArgument(
            "ready_phrase", default_value="Я готов.",
            description="Фраза готовности (TTS), если ready_sound не найден"),

        Node(
            package="mirea_rag_ros",
            executable="mirea_rag_node",
            name="mirea_rag",
            output="screen",
            emulate_tty=True,
            additional_env=extra_env,
            parameters=[{
                "transcription_topic": topic,
                "speak_service": service,
                "backend": backend,
                "local_osm_service": local_osm_service,
                "local_osm_service_type": local_osm_service_type,
                "local_osm_model": local_osm_model,
                "local_osm_timeout": ParameterValue(
                    local_osm_timeout, value_type=float),
                "local_osm_max_state_chars": ParameterValue(
                    local_osm_max_state_chars, value_type=int),
                "local_llm_action": local_llm_action,
                "local_llm_clear_kv_service": local_llm_clear_kv_service,
                "local_llm_keep_history": ParameterValue(
                    local_llm_keep_history, value_type=bool),
                "local_llm_clear_kv_before_query": ParameterValue(
                    local_llm_clear_kv_before_query, value_type=bool),
                "local_llm_max_new_tokens": ParameterValue(
                    local_llm_max_new_tokens, value_type=int),
                "local_llm_system_prompt": local_llm_system_prompt,
                "local_llm_wait_server_sec": ParameterValue(
                    local_llm_wait_server_sec, value_type=float),
                "local_llm_timeout": ParameterValue(
                    local_llm_timeout, value_type=float),
                "local_bundle_dir": local_bundle_dir,
                "local_search_backend": local_search_backend,
                "filler_enabled": ParameterValue(
                    filler_enabled, value_type=bool),
                "filler_text": filler_text,
                "filler_wav": filler_wav,
                "warmup_on_start": ParameterValue(
                    warmup_on_start, value_type=bool),
                "warmup_wait_search": ParameterValue(
                    warmup_wait_search, value_type=bool),
                "osm_gate_enabled": ParameterValue(
                    osm_gate_enabled, value_type=bool),
                "command_filter_enabled": ParameterValue(
                    command_filter_enabled, value_type=bool),
                "command_filter_config": command_filter_config,
                "stream_tts": ParameterValue(stream_tts, value_type=bool),
                "tts_min_chunk_chars": ParameterValue(
                    tts_min_chunk_chars, value_type=int),
                "announce_ready": ParameterValue(
                    announce_ready, value_type=bool),
                "ready_sound": ready_sound,
                "ready_sound_gain": ParameterValue(
                    ready_sound_gain, value_type=float),
                "ready_phrase": ready_phrase,
            }],
        ),
    ])
