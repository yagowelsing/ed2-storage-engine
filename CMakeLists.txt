cmake_minimum_required(VERSION 3.16)
project(ed2_storage_engine LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

add_compile_options(-Wall -Wextra)
set(CMAKE_CXX_FLAGS_RELEASE "-O2")

add_executable(engine
  src/main.cpp
  src/crc32.cpp
  src/storage_engine.cpp
  src/workload_runner.cpp
)
target_include_directories(engine PRIVATE include third_party)

# Teste unitário mínimo do CRC (vetor de teste oficial).
add_executable(crc32_test tests/crc32_test.cpp src/crc32.cpp)
target_include_directories(crc32_test PRIVATE include)
