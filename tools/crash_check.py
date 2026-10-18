#!/usr/bin/env python3
"""Confere o estado do engine depois de um crash (kill -9 no meio de um `run`).

Propriedade verificada (consistência de prefixo):
  1. toda resposta escrita antes do crash está correta;
  2. o estado recuperado é EXATAMENTE o estado após as P primeiras operações do
     workload, para algum P >= número de respostas confirmadas. Ou seja: nada
     confirmado se perdeu e nada "pela metade" ou fora de ordem apareceu.

  crash_check.py --before carga.jsonl --workload w.jsonl \
                 --crashed-output saida_parcial.jsonl --probe estado.jsonl

`--probe` é a saída de um `run` com um único scan de 0 a 2^64-1 feito após o crash.
"""
import argparse
import json
import sys

from oracle import Oracle
from compare import normalize


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", nargs="*", default=[], help="workloads já executados antes")
    ap.add_argument("--workload", required=True)
    ap.add_argument("--crashed-output", required=True)
    ap.add_argument("--probe", required=True)
    ap.add_argument("--require-acked", action="store_true", help="falha se nenhuma resposta foi confirmada")
    a = ap.parse_args()

    oracle = Oracle()
    for path in a.before:
        with open(path, encoding="utf-8") as f:
            for line in f:
                oracle.apply(line)

    # Só linhas completas (com '\n') contam como confirmadas.
    with open(a.crashed_output, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    acked = [json.loads(l) for l in raw.split("\n")[:-1] if l.strip()]

    with open(a.probe, encoding="utf-8") as f:
        probe = json.loads(f.readline())
    target = {r["key"]: r["value"] for r in probe["records"]}

    with open(a.workload, encoding="utf-8") as f:
        ops = [l for l in f if l.strip()]

    # diff = quantas chaves têm valor diferente entre o oracle e o estado recuperado.
    keys = set(oracle.data) | set(target)
    diff = sum(1 for k in keys if oracle.data.get(k) != target.get(k))

    found = None
    for i, line in enumerate(ops + [None]):  # i = operações já aplicadas
        if i >= len(acked) and diff == 0:
            found = i
            break
        if line is None:
            break
        op = json.loads(line)
        k = op.get("key")
        before = oracle.data.get(k)
        resp = oracle.apply(line)
        if i < len(acked) and normalize(resp) != normalize(acked[i]):
            print(f"FAIL: resposta {i + 1} antes do crash está errada:\n  esperado {resp}\n  obtido   {acked[i]}")
            sys.exit(1)
        if k is not None:
            after = oracle.data.get(k)
            diff += (after != target.get(k)) - (before != target.get(k))

    if found is None:
        print(f"FAIL: estado recuperado não corresponde a nenhum prefixo >= {len(acked)} operações")
        sys.exit(1)
    if len(acked) >= len(ops):
        print("FAIL: o run terminou antes do kill (não houve crash para testar)")
        sys.exit(1)
    if a.require_acked and not acked:
        print("FAIL: nenhuma resposta confirmada antes do crash (teste não verificaria nada)")
        sys.exit(1)
    print(f"OK: {len(acked)} respostas confirmadas corretas; estado recuperado = prefixo de {found} "
          f"de {len(ops)} operações ({len(target)} chaves vivas)")


if __name__ == "__main__":
    main()
