#!/usr/bin/env python3
"""Compara respostas do engine com as do oracle, linha a linha.

  compare.py esperado.jsonl obtido.jsonl

Respostas de erro só precisam concordar no status (a mensagem pode variar).
Sai com código 1 se houver qualquer diferença.
"""
import json
import sys


def normalize(resp):
    if resp.get("status") == "error":
        return {"id": resp.get("id", "<sem id>"), "status": "error"}
    return resp


def read_responses(path):
    """Lê exatamente uma resposta JSON por linha; linha vazia ou JSON inválido é erro."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if text and not text.endswith("\n"):
        raise ValueError("a última linha não termina com '\\n'")
    lines = text.split("\n")[:-1] if text else []
    out = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            raise ValueError(f"linha {n} vazia")
        resp = json.loads(line)
        if not isinstance(resp, dict) or "id" not in resp or "status" not in resp:
            raise ValueError(f"linha {n} sem 'id' ou 'status'")
        out.append(resp)
    return out


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    expected = read_responses(sys.argv[1])
    try:
        actual = read_responses(sys.argv[2])
    except ValueError as e:
        print(f"FAIL: saída do engine fora do protocolo: {e}")
        sys.exit(1)

    mismatches = 0
    for i, (e, a) in enumerate(zip(expected, actual), 1):
        if normalize(e) != normalize(a):
            mismatches += 1
            if mismatches <= 5:
                print(f"linha {i}:\n  esperado: {json.dumps(e, ensure_ascii=False)[:300]}\n"
                      f"  obtido:   {json.dumps(a, ensure_ascii=False)[:300]}")
    if len(expected) != len(actual):
        print(f"número de respostas diferente: esperado {len(expected)}, obtido {len(actual)}")
        mismatches += 1
    if mismatches:
        print(f"FAIL: {mismatches} diferença(s)")
        sys.exit(1)
    print(f"OK: {len(actual)} respostas idênticas ao oracle")


if __name__ == "__main__":
    main()
