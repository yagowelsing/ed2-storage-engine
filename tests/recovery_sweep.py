#!/usr/bin/env python3
"""Teste exaustivo de recuperação e integridade sobre um store pequeno.

1. Corte em TODOS os tamanhos possíveis do log (simula um crash parando a escrita
   em qualquer byte): o engine tem que abrir e o estado tem que ser exatamente o
   estado após algum prefixo das operações, sem perder nenhum registro completo.
2. Troca de 1 bit em CADA byte do log: o `verify` tem que acusar corrupção
   (exit 1) e o `run` tem que se recusar a abrir (exit 3).

  python3 tests/recovery_sweep.py [caminho/do/engine]
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from oracle import Oracle  # noqa: E402

ENGINE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "build", "engine")
PROBE = '{"id":0,"op":"scan","start":0,"end":18446744073709551615}\n'


def engine(*args, stdin=None):
    return subprocess.run([ENGINE, *args], input=stdin, capture_output=True, text=True)


def state_of(data_dir):
    r = engine("run", "--data-dir", data_dir, "--input", "-", "--output", "-", stdin=PROBE)
    if r.returncode != 0:
        return None, r
    return {x["key"]: x["value"] for x in json.loads(r.stdout)["records"]}, r


def main():
    work = tempfile.mkdtemp()
    try:
        # Workload com valores vazios, especiais e de tamanhos variados.
        ops = []
        values = ["", "a", "texto com \"aspas\" e \\barra", "acentuação ção 😀", "x" * 300, "\u0001\u0002\n\t"]
        for i in range(40):
            k = i % 9
            if i % 7 == 6:
                ops.append({"id": i, "op": "delete", "key": k})
            else:
                ops.append({"id": i, "op": "put", "key": k, "value": values[i % len(values)] + str(i)})
        lines = "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in ops)

        base = os.path.join(work, "base")
        r = engine("run", "--data-dir", base, "--input", "-", "--output", "/dev/null", stdin=lines)
        assert r.returncode == 0, r.stderr
        log = open(os.path.join(base, "store.log"), "rb").read()

        # Estados possíveis do oracle após cada prefixo de operações que escrevem.
        oracle, prefix_states = Oracle(), [{}]
        for o in ops:
            before = dict(oracle.data)
            oracle.apply(json.dumps(o))
            if oracle.data != before or o["op"] == "put":
                prefix_states.append(dict(oracle.data))

        # Onde termina cada registro completo do log (cabeçalho de 21 bytes + valor;
        # o tamanho do valor fica nos bytes 13..16 do cabeçalho).
        ends, off = [], 16
        while off < len(log):
            value_len = int.from_bytes(log[off + 13:off + 17], "little")
            off += 21 + value_len
            ends.append(off)
        assert len(ends) == len(prefix_states) - 1, "um registro por operação que escreve"

        failures = 0
        # 1) corte em cada byte: o estado tem que ser exatamente o dos registros
        #    completos que sobraram (nenhum registro inteiro pode se perder).
        for size in range(16, len(log) + 1):
            d = os.path.join(work, "cut")
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            with open(os.path.join(d, "store.log"), "wb") as f:
                f.write(log[:size])
            st, r = state_of(d)
            complete = sum(1 for e in ends if e <= size)
            if st is None:
                failures += 1
                print(f"FAIL corte em {size} bytes: run falhou: {r.stderr.strip()}")
            elif st != prefix_states[complete]:
                failures += 1
                print(f"FAIL corte em {size} bytes: esperava o estado após {complete} registros")
        print(f"cortes: {len(log) - 15} tamanhos testados, {len(ends)} registros no log")

        # 2) 1 bit trocado em cada byte
        for pos in range(len(log)):
            d = os.path.join(work, "flip")
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            data = bytearray(log)
            data[pos] ^= 0x10
            with open(os.path.join(d, "store.log"), "wb") as f:
                f.write(data)
            v = engine("verify", "--data-dir", d)
            st, r = state_of(d)
            if v.returncode != 1 or r.returncode != 3:
                failures += 1
                print(f"FAIL bit trocado no byte {pos}: verify rc={v.returncode}, run rc={r.returncode}")
        print(f"bits trocados: {len(log)} posições testadas")

        print("OK" if failures == 0 else f"FAIL: {failures} problema(s)")
        sys.exit(1 if failures else 0)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
