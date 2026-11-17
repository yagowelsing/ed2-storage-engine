#!/usr/bin/env python3
# experimentos.py
# Experimentos E1 a E7 do relatório. Grava as tabelas em relatorio/resultados/*.csv
# e os gráficos em relatorio/figuras/*.pdf.
#
#   python3 tests/experimentos.py               # tudo (demora; E1 a E4 e E6 usam a mediana de 5 execuções)
#   python3 tests/experimentos.py --rapido      # versão pequena só para conferir que roda (não grava nada)
#   python3 tests/experimentos.py --so-graficos # refaz os gráficos a partir dos CSVs (precisa de matplotlib)

# > ============================== O QUE CADA EXPERIMENTO MEDE ==============================
# >   E1 vazão: operações por segundo de PUT, GET e mistura, para 100 mil a 1 milhão de ops.
# >   E2 tamanho do valor: de 64 bytes a 256 KB (ops/s e MB/s).
# >   E3 durabilidade: custo de cada política --sync (always, a cada N, everysec, end).
# >   E4 reabertura e memória: tempo para reconstruir o índice e pico de RAM por chave.
# >   E5 espaço: quanto o log cresce com sobrescritas (o engine não faz compactação).
# >   E6 distribuição: vazão de uma mistura 50/50 em cada distribuição de chaves.
# >   E7 SCAN: custo de um scan que devolve ~50 chaves, com chaves densas e esparsas, comparado ao GET.
# >
# > Como medimos o tempo:
# >   - E1, E2, E3 e E6: tempo "de parede" do processo "engine run" inteiro (abrir o store,
# >     ler e interpretar o JSON, executar e escrever as respostas), medido daqui do Python.
# >   - E4 e E7: os tempos que o próprio engine imprime no fim do run (tempo de abertura e
# >     tempo de execução), para isolar só o custo que queremos observar.
# > Em E1 a E4 e E6, cada ponto é a MEDIANA de 5 execuções: a mediana ignora uma execução
# > que, por acaso, saiu muito lenta porque a máquina estava ocupada com outra coisa. E5
# > (tamanho do arquivo, que não varia) e E7 (o tempo já é a média de muitas consultas
# > dentro de um mesmo run) rodam uma vez só.

import argparse
import csv
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

PASTA_PROJETO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(PASTA_PROJETO, "build", "engine")  # > compilado por run.sh ou por compilar_engine_se_preciso()
GERADOR = os.path.join(PASTA_PROJETO, "tests", "gerador.py")
PASTA_RESULTADOS = os.path.join(PASTA_PROJETO, "relatorio", "resultados")
PASTA_FIGURAS = os.path.join(PASTA_PROJETO, "relatorio", "figuras")

PASTA_TRABALHO = None  # > pasta temporária, criada no main e apagada no fim
workloads_ja_gerados = {}
salvar_arquivos = True  # > False no modo --rapido


# ============================== FUNÇÕES DE APOIO ==============================

def compilar_engine_se_preciso():
    fontes = [os.path.join(PASTA_PROJETO, "src", nome) for nome in ("main.cpp", "engine.cpp", "engine.hpp")]
    if os.path.exists(ENGINE) and all(os.path.getmtime(ENGINE) >= os.path.getmtime(f) for f in fontes):
        return
    print("compilando o engine")
    # > Mesmo comando do run.sh, com o executável em build/engine.
    os.makedirs(os.path.dirname(ENGINE), exist_ok=True)
    subprocess.run(["g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-o", ENGINE,
                    "src/main.cpp", "src/engine.cpp"], cwd=PASTA_PROJETO, check=True)


def gerar_workload(**parametros):
    """Gera (uma única vez) um workload com os parâmetros dados e devolve o caminho do arquivo."""
    # > O mesmo workload é usado em várias repetições; gerar de novo seria perda de tempo.
    identificador = tuple(sorted(parametros.items()))
    if identificador not in workloads_ja_gerados:
        caminho = os.path.join(PASTA_TRABALHO, f"workload{len(workloads_ja_gerados)}.jsonl")
        comando = [sys.executable, GERADOR, "--out", caminho]
        for nome, valor in parametros.items():
            comando += ["--" + nome.replace("_", "-"), str(valor)]
        subprocess.run(comando, check=True)
        workloads_ja_gerados[identificador] = caminho
    return workloads_ja_gerados[identificador]


def pasta_nova():
    return tempfile.mkdtemp(dir=PASTA_TRABALHO)


def rodar(pasta, workload, *opcoes_extras):
    """Roda "engine run" e devolve os tempos, o pico de memória e o resumo que o engine imprime."""
    inicio = time.perf_counter()
    processo = subprocess.Popen([ENGINE, "run", "--data-dir", pasta, "--input", workload, "--output", os.devnull,
                                 *opcoes_extras], stderr=subprocess.PIPE, text=True)
    # > os.wait4 espera o processo terminar e devolve também o uso de recursos dele;
    # > ru_maxrss é o pico de memória RAM do processo, em KiB.
    # > status_espera é o "status" bruto do wait: 0 quando o processo terminou com código 0.
    _, status_espera, uso_de_recursos = os.wait4(processo.pid, 0)
    tempo_total = time.perf_counter() - inicio
    resumo = processo.stderr.read()
    processo.stderr.close()
    if status_espera != 0:
        raise RuntimeError(f"o engine falhou: {resumo}")

    # > O engine termina com uma linha como:
    # > run: 1000 ops (0 errors) in 0.004012 s (249252 ops/s); open/recovery 0.000081 s; live keys 1000; log 137016 bytes
    encontrado = re.search(r"run: (\d+) ops.*?in ([\d.]+) s.*?open/recovery ([\d.]+) s; "
                           r"live keys (\d+); log (\d+)", resumo)
    return {
        "tempo_total": tempo_total,
        "memoria_pico_mb": uso_de_recursos.ru_maxrss / 1024,
        "tempo_execucao": float(encontrado.group(2)),
        "tempo_abertura": float(encontrado.group(3)),
        "chaves_vivas": int(encontrado.group(4)),
        "bytes_log": int(encontrado.group(5)),
    }


def mediana_de(repeticoes, medir):
    """Chama medir() várias vezes e devolve a mediana de cada número medido."""
    amostras = [medir() for _ in range(repeticoes)]
    # > Ex.: amostras = [{"put": 2.1, "get": 1.3}, {"put": 2.4, "get": 1.2}, ...]
    # >      resultado = {"put": mediana(2.1, 2.4, ...), "get": mediana(1.3, 1.2, ...)}
    return {campo: statistics.median(amostra[campo] for amostra in amostras) for campo in amostras[0]}


def salvar_csv(nome, linhas):
    if not salvar_arquivos:
        return
    os.makedirs(PASTA_RESULTADOS, exist_ok=True)
    caminho = os.path.join(PASTA_RESULTADOS, nome)
    with open(caminho, "w", newline="") as f:
        escritor = csv.DictWriter(f, fieldnames=list(linhas[0]))
        escritor.writeheader()
        escritor.writerows(linhas)
    print(f"  -> {os.path.relpath(caminho, PASTA_PROJETO)}")


def ler_csv(nome):
    with open(os.path.join(PASTA_RESULTADOS, nome)) as f:
        return list(csv.DictReader(f))  # > cada linha vira um dicionário {coluna: texto}


# ============================== OS EXPERIMENTOS ==============================

def e1_vazao(tamanhos, repeticoes):
    linhas = []
    for n in tamanhos:
        # > Três workloads na mesma pasta: carga só com PUT, depois só GET, depois mistura.
        carga = gerar_workload(ops=n, keys=n, dist="uniform", mix="put=100", value_size=100, seed=1)
        leituras = gerar_workload(ops=n, keys=n, dist="uniform", mix="get=100", seed=2, start_id=n + 1)
        mistura = gerar_workload(ops=n, keys=n, dist="zipf", mix="put=50,get=50", value_size=100, seed=3,
                                 start_id=2 * n + 1)

        # > medir é criada DENTRO do laço para enxergar n, carga, leituras e mistura desta
        # > volta sem recebê-las como parâmetro; mediana_de a chama várias vezes.
        def medir():
            pasta = pasta_nova()
            tempo_put = rodar(pasta, carga)["tempo_total"]
            tempo_get = rodar(pasta, leituras)["tempo_total"]
            tempo_misto = rodar(pasta, mistura)["tempo_total"]
            shutil.rmtree(pasta)
            return {"put": n / tempo_put, "get": n / tempo_get, "misto": n / tempo_misto}

        medianas = mediana_de(repeticoes, medir)
        linhas.append({"operacoes": n, "put_por_s": round(medianas["put"]), "get_por_s": round(medianas["get"]),
                       "misto_por_s": round(medianas["misto"])})
        print(f"  E1 {linhas[-1]}")
    salvar_csv("e1_vazao.csv", linhas)
    return linhas


def e2_tamanho_valor(tamanhos, bytes_por_ponto, repeticoes):
    linhas = []
    for tamanho in tamanhos:
        # > Mesma quantidade de bytes em cada ponto (limitada a 200 mil operações).
        n = max(200, min(200_000, bytes_por_ponto // tamanho))
        carga = gerar_workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=tamanho, seed=4)
        leituras = gerar_workload(ops=n, keys=n, dist="uniform", mix="get=100", seed=5, start_id=n + 1)

        def medir():
            pasta = pasta_nova()
            tempo_put = rodar(pasta, carga)["tempo_total"]
            tempo_get = rodar(pasta, leituras)["tempo_total"]
            shutil.rmtree(pasta)
            return {"put": tempo_put, "get": tempo_get}

        medianas = mediana_de(repeticoes, medir)
        megabytes = n * tamanho / 1e6
        linhas.append({"bytes_valor": tamanho, "operacoes": n,
                       "put_por_s": round(n / medianas["put"]), "put_mb_s": round(megabytes / medianas["put"], 1),
                       "get_por_s": round(n / medianas["get"]), "get_mb_s": round(megabytes / medianas["get"], 1)})
        print(f"  E2 {linhas[-1]}")
    salvar_csv("e2_tamanho_valor.csv", linhas)
    return linhas


def e3_sync(n, repeticoes):
    carga = gerar_workload(ops=n, keys=n, dist="uniform", mix="put=100", value_size=100, seed=6)
    linhas = []
    for modo in ["always", "10", "100", "1000", "everysec", "end"]:
        def medir():
            pasta = pasta_nova()
            tempo = rodar(pasta, carga, "--sync", modo)["tempo_total"]
            shutil.rmtree(pasta)
            return {"tempo": tempo}

        medianas = mediana_de(repeticoes, medir)
        linhas.append({"sync": modo, "put_por_s": round(n / medianas["tempo"])})
        print(f"  E3 {linhas[-1]}")
    salvar_csv("e3_sync.csv", linhas)
    return linhas


def e4_reabertura_memoria(tamanhos, repeticoes):
    linhas = []
    # > Depois de carregar n chaves, cada medição é um run com UM único GET: quase todo o
    # > tempo e toda a memória vêm de reabrir o store (reler o log e montar o índice).
    um_get = os.path.join(PASTA_TRABALHO, "um_get.jsonl")
    with open(um_get, "w") as f:
        f.write('{"id":1,"op":"get","key":0}\n')
    for n in tamanhos:
        pasta = pasta_nova()
        rodar(pasta, gerar_workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=7))
        medianas = mediana_de(repeticoes, lambda: rodar(pasta, um_get))
        bytes_log = os.path.getsize(os.path.join(pasta, "store.log"))
        shutil.rmtree(pasta)
        linhas.append({"chaves": n, "log_mb": round(bytes_log / 1e6, 1),
                       "reabertura_s": round(medianas["tempo_abertura"], 3),
                       "memoria_pico_mb": round(medianas["memoria_pico_mb"], 1),
                       "bytes_por_chave": round(medianas["memoria_pico_mb"] * 1024 * 1024 / n, 1)})
        print(f"  E4 {linhas[-1]}")
    salvar_csv("e4_reabertura_memoria.csv", linhas)
    return linhas


def e5_espaco(chaves, rodadas, puts_por_rodada):
    linhas = []
    pasta = pasta_nova()
    tamanho_valor = 100
    puts_acumulados = 0
    for rodada in range(rodadas):
        workload = gerar_workload(ops=puts_por_rodada, keys=chaves, dist="uniform", mix="put=100",
                                  value_size=tamanho_valor, seed=100 + rodada, start_id=rodada * puts_por_rodada + 1)
        resultado = rodar(pasta, workload)
        puts_acumulados += puts_por_rodada
        # > "Dados vivos" = o tamanho que o log teria se guardasse só a última versão de
        # > cada chave: cabeçalho do arquivo + um registro (21 bytes + valor) por chave viva.
        bytes_vivos = 16 + resultado["chaves_vivas"] * (21 + tamanho_valor)
        linhas.append({"puts": puts_acumulados, "chaves_vivas": resultado["chaves_vivas"],
                       "log_mb": round(resultado["bytes_log"] / 1e6, 2), "vivos_mb": round(bytes_vivos / 1e6, 2),
                       "amplificacao": round(resultado["bytes_log"] / bytes_vivos, 2)})
        print(f"  E5 {linhas[-1]}")
    shutil.rmtree(pasta)
    salvar_csv("e5_espaco.csv", linhas)
    return linhas


def e6_distribuicoes(n, chaves, repeticoes):
    linhas = []
    for distribuicao in ["uniform", "sequential", "reverse", "zipf", "hotspot", "clustered"]:
        workload = gerar_workload(ops=n, keys=chaves, dist=distribuicao, mix="put=50,get=50", value_size=100, seed=11)

        def medir():
            pasta = pasta_nova()
            tempo = rodar(pasta, workload)["tempo_total"]
            shutil.rmtree(pasta)
            return {"tempo": tempo}

        medianas = mediana_de(repeticoes, medir)
        linhas.append({"distribuicao": distribuicao, "ops_por_s": round(n / medianas["tempo"])})
        print(f"  E6 {linhas[-1]}")
    salvar_csv("e6_distribuicoes.csv", linhas)
    return linhas


def e7_scan(tamanhos, consultas):
    # > Denso: chaves 0, 1, 2, ... e scans de largura até 100 (cobrem ~50 chaves).
    # > Esparso: chaves 0, 1000, 2000, ... e scans 1000 vezes mais largos, que cobrem as
    # > mesmas ~50 chaves. A resposta tem o mesmo tamanho, mas o custo muda muito,
    # > porque a hash não guarda ordem (veja chaves_no_intervalo no engine.cpp).
    espacamento = 1000
    linhas = []
    for n in tamanhos:
        pasta = pasta_nova()
        rodar(pasta, gerar_workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=8))
        scans = gerar_workload(ops=consultas, keys=n, dist="uniform", mix="scan=100", scan_len=100, seed=9,
                               start_id=n + 1)
        gets = gerar_workload(ops=consultas, keys=n, dist="uniform", mix="get=100", seed=10, start_id=n + 1)
        tempo_scan_denso = rodar(pasta, scans)["tempo_execucao"]
        tempo_get = rodar(pasta, gets)["tempo_execucao"]
        shutil.rmtree(pasta)

        pasta = pasta_nova()
        rodar(pasta, gerar_workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=8,
                                    key_stride=espacamento))
        scans_esparsos = gerar_workload(ops=consultas, keys=n, dist="uniform", mix="scan=100",
                                        scan_len=100 * espacamento, seed=9, start_id=n + 1, key_stride=espacamento)
        tempo_scan_esparso = rodar(pasta, scans_esparsos)["tempo_execucao"]
        shutil.rmtree(pasta)

        linhas.append({"chaves": n, "scan_denso_ms": round(tempo_scan_denso / consultas * 1e3, 4),
                       "scan_esparso_ms": round(tempo_scan_esparso / consultas * 1e3, 4),
                       "get_ms": round(tempo_get / consultas * 1e3, 4)})
        print(f"  E7 {linhas[-1]}")
    salvar_csv("e7_scan.csv", linhas)
    return linhas


# ============================== GRÁFICOS ==============================

def desenhar_graficos():
    # > Os gráficos são feitos a partir dos CSVs, então dá para refazê-los sem medir de novo.
    import matplotlib
    matplotlib.use("Agg")  # > desenha direto em arquivo, sem abrir janela
    import matplotlib.pyplot as plt

    os.makedirs(PASTA_FIGURAS, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "figure.figsize": (5.2, 3.2), "axes.grid": True,
                         "grid.alpha": 0.3, "savefig.bbox": "tight"})
    azul, laranja, verde = "#2a6fbb", "#e07b28", "#3a9a5b"

    def salvar_figura(nome):
        caminho = os.path.join(PASTA_FIGURAS, nome)
        plt.savefig(caminho)
        plt.close()
        print(f"  -> {os.path.relpath(caminho, PASTA_PROJETO)}")

    def coluna(linhas, nome, divisor=1.0):
        return [float(linha[nome]) / divisor for linha in linhas]

    e1 = ler_csv("e1_vazao.csv")
    x = coluna(e1, "operacoes")
    plt.plot(x, coluna(e1, "put_por_s", 1e3), "o-", color=azul, label="PUT")
    plt.plot(x, coluna(e1, "get_por_s", 1e3), "s-", color=laranja, label="GET")
    plt.plot(x, coluna(e1, "misto_por_s", 1e3), "^-", color=verde, label="misto 50/50 (Zipf)")
    plt.xscale("log")
    plt.ylim(bottom=0)
    plt.xlabel("operações no workload")
    plt.ylabel("mil ops/s")
    plt.legend()
    salvar_figura("e1_vazao.pdf")

    e2 = ler_csv("e2_tamanho_valor.csv")
    x = coluna(e2, "bytes_valor")
    plt.plot(x, coluna(e2, "put_mb_s"), "o-", color=azul, label="PUT")
    plt.plot(x, coluna(e2, "get_mb_s"), "s-", color=laranja, label="GET")
    plt.xscale("log")
    plt.ylim(bottom=0)
    plt.xlabel("tamanho do valor (bytes)")
    plt.ylabel("MB/s")
    plt.legend()
    salvar_figura("e2_tamanho_valor.pdf")

    e3 = ler_csv("e3_sync.csv")
    plt.bar([linha["sync"] for linha in e3], coluna(e3, "put_por_s", 1e3), color=azul)
    plt.xlabel("política --sync")
    plt.ylabel("mil PUTs/s")
    salvar_figura("e3_sync.pdf")

    e4 = ler_csv("e4_reabertura_memoria.csv")
    figura, (esquerda, direita) = plt.subplots(1, 2, figsize=(7.2, 2.9))  # > dois gráficos lado a lado
    x = coluna(e4, "chaves", 1e6)
    esquerda.plot(x, coluna(e4, "reabertura_s"), "o-", color=azul)
    esquerda.set_xlabel("chaves no store (milhões)")
    esquerda.set_ylabel("reabertura (s)")
    esquerda.set_ylim(bottom=0)
    direita.plot(x, coluna(e4, "memoria_pico_mb"), "s-", color=laranja)
    direita.set_xlabel("chaves no store (milhões)")
    direita.set_ylabel("memória, pico (MB)")
    direita.set_ylim(bottom=0)
    figura.tight_layout()
    salvar_figura("e4_reabertura_memoria.pdf")

    e5 = ler_csv("e5_espaco.csv")
    x = coluna(e5, "puts", 1e3)
    plt.plot(x, coluna(e5, "log_mb"), "o-", color=azul, label="tamanho do log")
    plt.plot(x, coluna(e5, "vivos_mb"), "s-", color=verde, label="dados vivos")
    plt.xlabel("PUTs acumulados (mil)")
    plt.ylabel("MB")
    plt.legend()
    salvar_figura("e5_espaco.pdf")

    e6 = ler_csv("e6_distribuicoes.csv")
    plt.bar([linha["distribuicao"] for linha in e6], coluna(e6, "ops_por_s", 1e3), color=azul)
    plt.xlabel("distribuição das chaves")
    plt.ylabel("mil ops/s")
    salvar_figura("e6_distribuicoes.pdf")

    e7 = ler_csv("e7_scan.csv")
    x = coluna(e7, "chaves")
    plt.plot(x, coluna(e7, "scan_denso_ms"), "o-", color=azul, label="SCAN ~50 chaves (denso)")
    plt.plot(x, coluna(e7, "scan_esparso_ms"), "^-", color=verde, label="SCAN ~50 chaves (esparso)")
    plt.plot(x, coluna(e7, "get_ms"), "s-", color=laranja, label="GET")
    plt.xscale("log")
    plt.yscale("log")
    plt.xlabel("chaves no store")
    plt.ylabel("ms por operação")
    plt.legend(loc="upper center", bbox_to_anchor=(0.5, -0.22), ncol=3, fontsize=8, frameon=False)
    salvar_figura("e7_scan.pdf")


# ============================== MAIN ==============================

def main():
    global salvar_arquivos, PASTA_TRABALHO
    parser = argparse.ArgumentParser(description="Experimentos do relatório.")
    parser.add_argument("--rapido", action="store_true", help="versão pequena, só para conferir que roda")
    parser.add_argument("--so-graficos", action="store_true", help="só refaz os gráficos a partir dos CSVs")
    args = parser.parse_args()

    if args.so_graficos:
        desenhar_graficos()
        return

    compilar_engine_se_preciso()
    PASTA_TRABALHO = tempfile.mkdtemp(prefix="ed2-experimentos-")
    rapido = args.rapido
    salvar_arquivos = not rapido  # > o modo rápido não sobrescreve os resultados do relatório
    repeticoes = 1 if rapido else 5

    with open("/proc/cpuinfo") as f:
        processador = f.read().split("model name")[1].split("\n")[0].strip(": \t")
    ambiente = {"data": time.strftime("%Y-%m-%d %H:%M"), "processador": processador,
                "nucleos": os.cpu_count(), "repeticoes": repeticoes}
    print("ambiente:", ambiente)

    try:
        print("E1 vazão")
        e1_vazao([10_000, 50_000] if rapido else [100_000, 300_000, 1_000_000], repeticoes)
        print("E2 tamanho do valor")
        e2_tamanho_valor([64, 1024, 16384, 262144], 8_000_000 if rapido else 128_000_000, repeticoes)
        print("E3 durabilidade (--sync)")
        e3_sync(2_000 if rapido else 50_000, repeticoes)
        print("E4 reabertura e memória")
        e4_reabertura_memoria([10_000, 100_000] if rapido else [100_000, 300_000, 1_000_000, 3_000_000], repeticoes)
        print("E5 espaço")
        e5_espaco(1_000 if rapido else 10_000, 4 if rapido else 8, 5_000 if rapido else 50_000)
        print("E6 distribuições")
        e6_distribuicoes(20_000 if rapido else 300_000, 5_000 if rapido else 100_000, repeticoes)
        print("E7 scan")
        e7_scan([1_000, 10_000] if rapido else [10_000, 100_000, 1_000_000], 200 if rapido else 2_000)
        if salvar_arquivos:
            with open(os.path.join(PASTA_RESULTADOS, "ambiente.json"), "w") as f:
                json.dump(ambiente, f, indent=2, ensure_ascii=False)
            print("gráficos")
            desenhar_graficos()
    finally:
        shutil.rmtree(PASTA_TRABALHO, ignore_errors=True)


if __name__ == "__main__":
    main()
