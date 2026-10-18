#!/usr/bin/env python3
"""Oracle: executa workloads num dicionário em memória e gera as respostas corretas.

É uma implementação independente (Python, sem disco) da mesma semântica do engine,
usada para conferir as respostas dele. Vários arquivos de entrada são executados em
sequência sobre o mesmo estado, como várias chamadas de `engine run` na mesma pasta.

  oracle.py parte1.jsonl parte2.jsonl > esperado.jsonl

Regras de leitura (iguais às do engine):
  - linhas separadas por '\\n' ('\\r' no fim da linha é ignorado);
  - linha só com espaço/tab/'\\r' é pulada (sem resposta);
  - JSON estrito: NaN/Infinity, números que estouram double, surrogates soltos e
    UTF-8 inválido são "invalid JSON"; um BOM UTF-8 no início da linha é ignorado.
"""
import bisect
import json
import math
import re
import sys

U64_MAX = 2**64 - 1
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _reject_constant(name):
    raise ValueError(f"invalid JSON constant {name}")


def _strict_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def _strict_loads(text):
    obj = json.loads(text, parse_constant=_reject_constant, parse_float=_strict_float)

    def check(o):  # rejeita surrogates soltos em qualquer string
        if isinstance(o, str):
            if _LONE_SURROGATE.search(o):
                raise ValueError("lone surrogate")
        elif isinstance(o, list):
            for x in o:
                check(x)
        elif isinstance(o, dict):
            for k, v in o.items():
                check(k)
                check(v)
    check(obj)
    return obj


def _is_scalar(v):
    return v is None or isinstance(v, (bool, int, float, str))


class Oracle:
    def __init__(self):
        self.data = {}
        self.sorted_keys = []  # mantida ordenada para o scan

    def apply(self, raw):
        """Recebe uma linha (bytes ou str, sem '\\n') e devolve a resposta (dict),
        ou None se a linha é vazia."""
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "surrogatepass")
        raw = raw.rstrip(b"\n")
        if not raw.strip(b" \t\r"):
            return None
        try:
            text = raw.decode("utf-8")
            if text.startswith("﻿"):
                text = text[1:]
            op = _strict_loads(text)
        except (ValueError, UnicodeDecodeError):
            return {"id": None, "status": "error"}
        if not isinstance(op, dict):
            return {"id": None, "status": "error"}
        rid = op.get("id")
        if not _is_scalar(rid):
            return {"id": None, "status": "error"}
        try:
            return {"id": rid, **self._execute(op)}
        except (KeyError, TypeError, ValueError):
            return {"id": rid, "status": "error"}

    @staticmethod
    def _key(op, field):
        k = op[field]
        if type(k) is not int or not 0 <= k <= U64_MAX:
            raise ValueError(field)
        return k

    def _execute(self, op):
        name = op.get("op")
        if name == "put":
            key = self._key(op, "key")
            value = op["value"]
            if not isinstance(value, str):
                raise TypeError("value")
            if key not in self.data:
                bisect.insort(self.sorted_keys, key)
            self.data[key] = value
            return {"status": "ok"}
        if name == "get":
            key = self._key(op, "key")
            if key in self.data:
                return {"status": "ok", "value": self.data[key]}
            return {"status": "not_found"}
        if name == "delete":
            key = self._key(op, "key")
            if key not in self.data:
                return {"status": "not_found"}
            del self.data[key]
            self.sorted_keys.pop(bisect.bisect_left(self.sorted_keys, key))
            return {"status": "ok"}
        if name == "scan":
            start, end = self._key(op, "start"), self._key(op, "end")
            lo = bisect.bisect_left(self.sorted_keys, start)
            hi = bisect.bisect_right(self.sorted_keys, end)
            keys = self.sorted_keys[lo:hi] if start <= end else []
            return {"status": "ok", "records": [{"key": k, "value": self.data[k]} for k in keys]}
        raise ValueError("op")


def read_lines(path):
    """Lê um arquivo como o engine: em bytes, separando só por '\\n'."""
    f = sys.stdin.buffer if path == "-" else open(path, "rb")
    for line in f:
        yield line


def main():
    oracle = Oracle()
    dumps = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    out = sys.stdout
    for path in sys.argv[1:] or ["-"]:
        for line in read_lines(path):
            resp = oracle.apply(line)
            if resp is not None:
                out.write(dumps(resp) + "\n")


if __name__ == "__main__":
    main()
