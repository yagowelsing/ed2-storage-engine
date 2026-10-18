#!/usr/bin/env python3
"""Gerador de workloads em JSON Lines, reprodutível por seed.

Exemplos:
  gen_workload.py --ops 100000 --keys 10000 --dist zipf --mix put=50,get=40,delete=5,scan=5 --seed 1
  gen_workload.py --ops 50000 --dist sequential --mix put=100 --value-size 1024 > load.jsonl

Distribuições de chave: uniform, sequential, reverse, zipf, hotspot, clustered.
"""
import argparse
import bisect
import itertools
import json
import random
import sys

# Caracteres "difíceis" para testar o escape de JSON (aspas, barra, controle, acentos, emoji).
FANCY = '"\\\n\t\r\b\f\x01\x1f/éçãü€😀'


def key_generator(dist, keys, rng, zipf_s, base):
    if dist == "uniform":
        while True:
            yield base + rng.randrange(keys)
    elif dist == "sequential":
        for i in itertools.count():
            yield base + i % keys
    elif dist == "reverse":
        for i in itertools.count():
            yield base + (keys - 1 - i % keys)
    elif dist == "zipf":
        # P(rank r) ~ 1 / r^s ; ranks são embaralhados para não serem chaves vizinhas.
        weights = [1.0 / (r ** zipf_s) for r in range(1, keys + 1)]
        cdf = list(itertools.accumulate(weights))
        total = cdf[-1]
        perm = list(range(keys))
        rng.shuffle(perm)
        while True:
            r = bisect.bisect_left(cdf, rng.random() * total)
            yield base + perm[min(r, keys - 1)]
    elif dist == "hotspot":
        # 90% dos acessos em 10% das chaves.
        hot = max(1, keys // 10)
        while True:
            if rng.random() < 0.9:
                yield base + rng.randrange(hot)
            else:
                yield base + rng.randrange(keys)
    elif dist == "clustered":
        # Rajadas de acessos a chaves próximas (ex.: blocos de 64 chaves).
        while True:
            start = rng.randrange(keys)
            for i in range(rng.randint(8, 64)):
                yield base + (start + i) % keys
    else:
        raise SystemExit(f"distribuição desconhecida: {dist}")


def parse_mix(text):
    mix = {}
    for part in text.split(","):
        name, weight = part.split("=")
        if name not in ("put", "get", "delete", "scan"):
            raise SystemExit(f"op desconhecida no --mix: {name}")
        mix[name] = float(weight)
    return mix


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ops", type=int, default=10000)
    ap.add_argument("--keys", type=int, default=1000, help="tamanho do espaço de chaves")
    ap.add_argument("--key-base", type=int, default=0, help="menor chave gerada")
    ap.add_argument("--key-stride", type=int, default=1, help="espaçamento entre chaves (chaves esparsas)")
    ap.add_argument("--dist", default="uniform")
    ap.add_argument("--zipf-s", type=float, default=1.1)
    ap.add_argument("--mix", default="put=50,get=40,delete=5,scan=5")
    ap.add_argument("--value-size", default="8-64", help="N ou MIN-MAX (bytes/caracteres)")
    ap.add_argument("--fancy", type=float, default=0.0, help="fração de valores com caracteres especiais")
    ap.add_argument("--scan-len", type=int, default=100, help="largura máxima do intervalo de scan")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start-id", type=int, default=1)
    ap.add_argument("--out", default="-")
    a = ap.parse_args()

    rng = random.Random(a.seed)
    vmin, _, vmax = a.value_size.partition("-")
    vmin = int(vmin)
    vmax = int(vmax) if vmax else vmin
    mix = parse_mix(a.mix)
    ops, weights = list(mix), list(mix.values())
    raw_keys = key_generator(a.dist, a.keys, rng, a.zipf_s, 0)
    keygen = (a.key_base + k * a.key_stride for k in raw_keys)

    # Fatiar um "pool" pré-gerado é muito mais rápido que sortear caractere a caractere.
    pool = "".join(rng.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
                   for _ in range(max(4096, 2 * vmax)))

    def value(i):
        # O id no início deixa cada valor diferente (ajuda a detectar valor antigo/trocado).
        n = rng.randint(vmin, vmax)
        start = rng.randrange(len(pool) - n + 1)
        v = (f"{i}:" + pool[start:start + n])[:n]
        if a.fancy and n > 0 and rng.random() < a.fancy:
            pos = rng.randrange(n)
            v = v[:pos] + rng.choice(FANCY) + v[pos + 1:]
        return v

    out = sys.stdout if a.out == "-" else open(a.out, "w", encoding="utf-8")
    dumps = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    for i in range(a.start_id, a.start_id + a.ops):
        op = rng.choices(ops, weights)[0]
        if op == "put":
            rec = {"id": i, "op": "put", "key": next(keygen), "value": value(i)}
        elif op == "scan":
            start = next(keygen)
            rec = {"id": i, "op": "scan", "start": start, "end": start + rng.randrange(a.scan_len)}
        else:
            rec = {"id": i, "op": op, "key": next(keygen)}
        out.write(dumps(rec) + "\n")
    if out is not sys.stdout:
        out.close()


if __name__ == "__main__":
    main()
