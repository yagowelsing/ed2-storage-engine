# Imagem Linux amd64 com o executável em /engine (formato sugerido no enunciado).
#   docker build --platform linux/amd64 -t ed2-engine .
#   docker run --rm -v "$PWD/data:/data" ed2-engine /engine init --data-dir /data
#   docker run --rm -v "$PWD/data:/data" ed2-engine init --data-dir /data   (também funciona)
#   docker run --rm -v "$PWD/data:/data" -v "$PWD/io:/io" ed2-engine \
#       run --data-dir /data --input /io/workload.jsonl --output /io/results.jsonl

# Etapa de compilação: binário estático, sem dependências em tempo de execução.
FROM gcc:13 AS build
WORKDIR /src
COPY include include
COPY src src
COPY third_party third_party
COPY tests/crc32_test.cpp tests/crc32_test.cpp
RUN g++ -std=c++17 -O2 -Wall -Wextra -Iinclude tests/crc32_test.cpp src/crc32.cpp -o crc32_test && ./crc32_test \
 && g++ -std=c++17 -O2 -Wall -Wextra -Iinclude -Ithird_party src/*.cpp -static -o engine && strip engine

FROM debian:bookworm-slim
COPY --from=build /src/engine /engine
COPY --chmod=755 docker-entrypoint.sh /docker-entrypoint.sh
ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["/engine", "describe"]
