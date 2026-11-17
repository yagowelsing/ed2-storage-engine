#!/usr/bin/env bash
# run.sh
# Ponto de entrada da entrega, no formato do guia de submissão:
#   ./run.sh --data-dir CAMINHO --input CAMINHO --output CAMINHO [--sync always|everysec|end|N]
#
# Na primeira vez (ou quando algum arquivo de src/ mudou), compila o engine em
# build/engine. Depois executa "build/engine run" com os mesmos argumentos.

# > set -e: o script para no primeiro comando que falhar (por exemplo, um erro de compilação).
# > set -u: usar uma variável que não existe vira erro, em vez de virar texto vazio.
# > set -o pipefail: num "a | b", a falha de "a" também conta como falha.
set -euo pipefail

# > Descobre a pasta onde este script está, para ele funcionar chamado de qualquer lugar
# > (./run.sh, ../projeto/run.sh, /caminho/completo/run.sh). O "cd" acontece só dentro do
# > $( ... ), que roda num processo separado: o diretório atual de quem chamou NÃO muda.
# > Isso importa porque os caminhos de --data-dir, --input e --output são relativos ao
# > diretório de onde o usuário chamou o run.sh, e eles são repassados sem alteração.
PASTA_PROJETO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE="$PASTA_PROJETO/build/engine"

precisa_compilar=0
if [ ! -x "$ENGINE" ]; then
    precisa_compilar=1
else
    for fonte in "$PASTA_PROJETO"/src/*.cpp "$PASTA_PROJETO"/src/*.hpp; do
        # > -nt = "newer than": o fonte foi modificado depois do executável.
        if [ "$fonte" -nt "$ENGINE" ]; then
            precisa_compilar=1
        fi
    done
fi

if [ "$precisa_compilar" = 1 ]; then
    # > As mensagens vão para a saída de erro (>&2), para não se misturarem com a saída
    # > do engine quando o usuário usa --output -.
    echo "run.sh: compilando o engine em build/engine..." >&2
    mkdir -p "$PASTA_PROJETO/build"
    # > Compila num arquivo temporário e só depois renomeia: se a compilação for
    # > interrompida no meio, não sobra um build/engine quebrado que pareça atualizado.
    g++ -std=c++17 -O2 -Wall -Wextra -o "$ENGINE.tmp" \
        "$PASTA_PROJETO/src/main.cpp" "$PASTA_PROJETO/src/engine.cpp" >&2
    mv "$ENGINE.tmp" "$ENGINE"
fi

# > exec substitui este script pelo engine. Assim o código de saída do engine vira o
# > código de saída do run.sh, e um Ctrl+C ou kill chega direto ao engine.
exec "$ENGINE" run "$@"
