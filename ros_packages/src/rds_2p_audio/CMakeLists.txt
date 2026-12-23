cmake_minimum_required(VERSION 3.8)
project(rds_2p_audio)

find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(audio_common_msgs REQUIRED)
find_package(audio_common REQUIRED)
find_package(audio_common_dsp REQUIRED)
find_package(rosidl_default_generators REQUIRED)
find_library(PORTAUDIO_LIB portaudio REQUIRED)
find_library(ALSA_LIB asound REQUIRED)

# Общие интерфейсы распознавания речи и TTS (vosk_ros, gigaam_ros, paroli_ros)
rosidl_generate_interfaces(${PROJECT_NAME}
  "msg/Transcription.msg"
  "msg/GrammarConfig.msg"
  "msg/Stop.msg"
  "action/STT.action"
  "srv/Speak.srv"
)

# C++ плеер (pull-микшер PortAudio). Ресемплер — audio_common_dsp (4.1.0+).
add_executable(audio_player_node
  src/audio_player_node.cpp
)
ament_target_dependencies(audio_player_node
  rclcpp
  audio_common_msgs
)
target_link_libraries(audio_player_node
  ${PORTAUDIO_LIB}
  audio_common_dsp::audio_common_dsp
  ${ALSA_LIB}
)
rosidl_get_typesupport_target(cpp_typesupport_target ${PROJECT_NAME} "rosidl_typesupport_cpp")
target_link_libraries(audio_player_node "${cpp_typesupport_target}")
install(TARGETS
  audio_player_node
  DESTINATION lib/${PROJECT_NAME}
)

install(PROGRAMS
  scripts/music_player.py
  DESTINATION lib/${PROJECT_NAME}
  RENAME music_player.py
)

# WSLg/desktop плеер: pacat --raw (обычный libpulse-клиент, не роняет WSLg-pulse).
install(PROGRAMS
  scripts/audio_player_pulse.py
  DESTINATION lib/${PROJECT_NAME}
  RENAME audio_player_pulse.py
)

# Установка launch файлов
install(DIRECTORY launch
  DESTINATION share/${PROJECT_NAME}
)

ament_export_dependencies(rosidl_default_runtime)
ament_package()
