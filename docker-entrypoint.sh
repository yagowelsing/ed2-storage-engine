#!/bin/sh
# Ponto de entrada da imagem. Aceita as duas formas de chamar o engine:
#   docker run IMAGEM init --data-dir /data            (só o subcomando)
#   docker run IMAGEM /engine init --data-dir /data    (como no enunciado)
# Qualquer outro comando (sh, sleep...) é executado normalmente.
case "$1" in
    init|run|verify|describe) exec /engine "$@" ;;
    *) exec "$@" ;;
esac
