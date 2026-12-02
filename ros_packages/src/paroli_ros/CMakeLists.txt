cmake_minimum_required(VERSION 3.8)
project(paroli_ros)

find_package(ament_cmake REQUIRED)
find_package(rds_2p_audio REQUIRED)

if(NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/vendor/paroli-cli")
  message(
    FATAL_ERROR
    "Нет vendor/paroli-cli. Скопируйте paroli-cli из сборки paroli-tts (см. README.md); "
    "vendor/lib стейдится fetch_paroli_runtime.sh в prepare.")
endif()

install(PROGRAMS
  scripts/tts_node.py
  vendor/paroli-cli
  DESTINATION lib/${PROJECT_NAME})

# vendor/lib (рантайм-либы paroli-cli: ORT-пины, phonemize, rknnrt) стейджит
# fetch_paroli_runtime.sh в prepare robot-сборки (официальные релизы);
# на десктопе .so не стейдится — ставим интерфейс и ноду без них (озвучка не запустится)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/vendor/lib")
  install(DIRECTORY vendor/lib/
    DESTINATION lib/${PROJECT_NAME}/vendor/lib)
else()
  message(WARNING
    "Нет vendor/lib/ (рантайм-либы paroli-cli) — паркуем интерфейс и ноду без них; "
    "на этом устройстве paroli-cli/озвучка работать не будет.")
endif()

install(DIRECTORY launch DESTINATION share/${PROJECT_NAME})

install(DIRECTORY models/
  DESTINATION share/${PROJECT_NAME}/models)

ament_package()
