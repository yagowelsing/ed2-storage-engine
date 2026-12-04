#!/usr/bin/env bash
# run.sh
# Ponto de entrada da entrega, no formato do guia de submissão:
#   ./run.sh --data-dir CAMINHO --input CAMINHO --output CAMINHO
#
# Na primeira vez (ou quando algum arquivo de src/ mudou), compila o engine em
# build/engine. Depois executa o build/engine com os mesmos argumentos.

set -euo pipefail

PASTA_PROJETO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE="$PASTA_PROJETO/build/engine"

precisa_compilar=0
if [ ! -x "$ENGINE" ]; then
    precisa_compilar=1
else
    for fonte in "$PASTA_PROJETO"/src/*.cpp "$PASTA_PROJETO"/src/*.hpp; do
        if [ "$fonte" -nt "$ENGINE" ]; then
            precisa_compilar=1
        fi
    done
fi

if [ "$precisa_compilar" = 1 ]; then
    echo "run.sh: compilando o engine em build/engine..." >&2
    mkdir -p "$PASTA_PROJETO/build"
    g++ -std=c++17 -O2 -Wall -Wextra -o "$ENGINE.tmp" \
        "$PASTA_PROJETO/src/main.cpp" "$PASTA_PROJETO/src/engine.cpp" >&2
    mv "$ENGINE.tmp" "$ENGINE"
fi

exec "$ENGINE" "$@"
