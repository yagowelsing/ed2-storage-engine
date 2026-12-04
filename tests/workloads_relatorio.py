#!/usr/bin/env python3
# workloads_relatorio.py
# Roda os dois workloads usados no relatório e imprime os resultados em forma de tabela.
#
#   python3 tests/workloads_relatorio.py
#
# Workload 1: o workload público da disciplina (persistence-setup seguido de
#             persistence-restart, em dois processos e com a mesma pasta de dados).
# Workload 2: 100 mil operações geradas pelo tests/gerador.py (chaves com distribuição
#             Zipf, 50% PUT, 40% GET, 10% DELETE), seguidas de uma reabertura que lê
#             todas as chaves de novo e roda o VERIFY.
#
# Em todos os casos, cada resposta do engine é comparada com a resposta esperada.
# As respostas esperadas do workload 2 são calculadas aqui mesmo com um dicionário do Python.

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

PASTA_PROJETO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_SH = os.path.join(PASTA_PROJETO, "run.sh")
PASTA_PUBLICO = os.path.join(PASTA_PROJETO, "tests", "workload-publico")
GERADOR = os.path.join(PASTA_PROJETO, "tests", "gerador.py")


def ler_jsonl(caminho):
    with open(caminho, encoding="utf-8") as f:
        return [json.loads(linha) for linha in f if linha.strip()]


def escrever_jsonl(caminho, objetos):
    with open(caminho, "w", encoding="utf-8") as f:
        for objeto in objetos:
            f.write(json.dumps(objeto, ensure_ascii=False) + "\n")


def executar(pasta_dados, entrada, saida):
    """Roda o run.sh num processo novo. Devolve o tempo total e o tempo de abertura, em segundos.

    O tempo de abertura (reler o store.log e montar o índice) vem do resumo que o engine
    escreve na saída de erro, no trecho "open/recovery X s".
    """
    inicio = time.perf_counter()
    processo = subprocess.run([RUN_SH, "--data-dir", pasta_dados, "--input", entrada, "--output", saida],
                              check=True, stderr=subprocess.PIPE, text=True)
    total = time.perf_counter() - inicio
    achado = re.search(r"open/recovery ([0-9.]+) s", processo.stderr)
    abertura = float(achado.group(1)) if achado else 0.0
    return total, abertura


def respostas_esperadas(operacoes, dados):
    """Simula o engine com um dicionário: devolve a resposta certa de cada operação."""
    esperadas = []
    for op in operacoes:
        tipo, chave = op["op"], op.get("key")
        if tipo == "put":
            dados[chave] = op["value"]
            esperadas.append({"id": op["id"], "status": "ok"})
        elif tipo == "get":
            if chave in dados:
                esperadas.append({"id": op["id"], "status": "ok", "value": dados[chave]})
            else:
                esperadas.append({"id": op["id"], "status": "not_found"})
        elif tipo == "delete":
            if chave in dados:
                del dados[chave]
                esperadas.append({"id": op["id"], "status": "ok"})
            else:
                esperadas.append({"id": op["id"], "status": "not_found"})
        elif tipo == "verify":
            esperadas.append({"id": op["id"], "status": "ok"})
    return esperadas


def conferir(saida, esperadas):
    """Conta quantas respostas do engine são iguais às esperadas."""
    obtidas = ler_jsonl(saida)
    iguais = sum(1 for a, b in zip(obtidas, esperadas) if a == b)
    return iguais, len(esperadas), len(obtidas) == len(esperadas) and iguais == len(esperadas)


def tamanho_do_log(pasta_dados):
    return os.path.getsize(os.path.join(pasta_dados, "store.log"))


def linha(nome, n_ops, tempos, certas, total):
    segundos, abertura = tempos
    print(f"| {nome:<38} | {n_ops:>7} | {segundos * 1000:>9.1f} | {abertura * 1000:>11.1f} | "
          f"{n_ops / segundos:>9.0f} | {certas}/{total} |")


def main():
    # Compila antes, para o tempo de compilação não entrar nas medidas.
    subprocess.run([RUN_SH, "--help"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    pasta = tempfile.mkdtemp(prefix="ed2-relatorio-")
    tudo_certo = True
    try:
        print("| Etapa                                  |     ops |  tempo ms | abertura ms |     ops/s | respostas certas |")
        print("|----------------------------------------|---------|-----------|-------------|-----------|------------------|")

        # ---------------- Workload 1: workload público ----------------
        dados = os.path.join(pasta, "dados-publico")
        for nome in ("persistence-setup", "persistence-restart"):
            entrada = os.path.join(PASTA_PUBLICO, nome + ".jsonl")
            saida = os.path.join(pasta, nome + "-results.jsonl")
            tempos = executar(dados, entrada, saida)
            esperadas = ler_jsonl(os.path.join(PASTA_PUBLICO, nome + ".expected.jsonl"))
            certas, total, ok = conferir(saida, esperadas)
            tudo_certo = tudo_certo and ok
            linha("W1 " + nome, total, tempos, certas, total)
        print(f"W1: store.log com {tamanho_do_log(dados)} bytes no fim")

        # ---------------- Workload 2: 100 mil operações geradas ----------------
        dados = os.path.join(pasta, "dados-gerado")
        entrada = os.path.join(pasta, "w2.jsonl")
        subprocess.run([sys.executable, GERADOR, "--ops", "100000", "--keys", "10000", "--dist", "zipf",
                        "--mix", "put=50,get=40,delete=10", "--value-size", "16-512", "--seed", "7",
                        "--out", entrada], check=True)
        operacoes = ler_jsonl(entrada)
        dicionario = {}
        esperadas = respostas_esperadas(operacoes, dicionario)
        saida = os.path.join(pasta, "w2-results.jsonl")
        tempos = executar(dados, entrada, saida)
        certas, total, ok = conferir(saida, esperadas)
        tudo_certo = tudo_certo and ok
        linha("W2 100 mil ops (1º processo)", total, tempos, certas, total)

        # Reabertura: novo processo lê todas as chaves que já apareceram e roda o VERIFY.
        chaves = sorted({op["key"] for op in operacoes})
        leituras = [{"id": i + 1, "op": "get", "key": k} for i, k in enumerate(chaves)]
        leituras.append({"id": len(leituras) + 1, "op": "verify"})
        entrada2 = os.path.join(pasta, "w2-reabertura.jsonl")
        escrever_jsonl(entrada2, leituras)
        esperadas2 = respostas_esperadas(leituras, dicionario)
        saida2 = os.path.join(pasta, "w2-reabertura-results.jsonl")
        tempos = executar(dados, entrada2, saida2)
        certas, total, ok = conferir(saida2, esperadas2)
        tudo_certo = tudo_certo and ok
        linha("W2 reabertura (GET de tudo + VERIFY)", total, tempos, certas, total)

        bytes_vivos = sum(len(v.encode("utf-8")) for v in dicionario.values())
        print(f"W2: {len(dicionario)} chaves vivas, {bytes_vivos} bytes de valores vivos, "
              f"store.log com {tamanho_do_log(dados)} bytes")
    finally:
        shutil.rmtree(pasta, ignore_errors=True)

    print("RESULTADO:", "tudo certo" if tudo_certo else "HÁ RESPOSTAS ERRADAS")
    sys.exit(0 if tudo_certo else 1)


if __name__ == "__main__":
    main()
