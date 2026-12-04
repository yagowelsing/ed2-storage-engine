#!/usr/bin/env python3
# testes.py
# Testes do engine: correção, persistência, valores grandes, integridade do arquivo,
# kill -9, dois processos na mesma pasta e o contrato do run.sh.
#
#   python3 tests/testes.py            (compila o engine se preciso e roda tudo)
#   python3 tests/testes.py --rapido   (versão mais curta)
#
# A ideia principal é comparar o engine com um "oráculo": uma segunda implementação bem
# simples do mesmo comportamento, feita com um dicionário do Python. Se as respostas dos
# dois forem iguais em milhares de operações aleatórias, o engine está certo.

import argparse
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zlib

PASTA_PROJETO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(PASTA_PROJETO, "build", "engine")
GERADOR = os.path.join(PASTA_PROJETO, "tests", "gerador.py")
RUN_SH = os.path.join(PASTA_PROJETO, "run.sh")
PASTA_PUBLICO = os.path.join(PASTA_PROJETO, "tests", "workload-publico")
MAIOR_CHAVE = 2**64 - 1

# Código de saída do engine quando ele se recusa a abrir um store corrompido.
CODIGO_ERRO_EXECUCAO = 3

# Casos escritos à mão: (linha de entrada, resposta esperada).
# Resposta None = linha em branco, que não gera resposta.
# Nas respostas de erro só o status é comparado (o texto do campo "message" pode variar).
CASOS_BASICOS = [
    ('{"id": 1, "op": "put", "key": 91, "value": "abc"}', '{"id":1,"status":"ok"}'),
    ('{"id": 2, "op": "get", "key": 91}', '{"id":2,"status":"ok","value":"abc"}'),
    ('{"id": 3, "op": "put", "key": 91, "value": "novo valor"}', '{"id":3,"status":"ok"}'),
    ('{"id": 4, "op": "get", "key": 91}', '{"id":4,"status":"ok","value":"novo valor"}'),
    ('{"id": 5, "op": "put", "key": 7, "value": ""}', '{"id":5,"status":"ok"}'),
    ('{"id": 6, "op": "get", "key": 7}', '{"id":6,"status":"ok","value":""}'),
    ('{"id": 7, "op": "put", "key": 0, "value": "zero"}', '{"id":7,"status":"ok"}'),
    ('{"id": 8, "op": "put", "key": 18446744073709551615, "value": "máximo \\"u64\\" \\\\ \\n\\t 😀"}',
     '{"id":8,"status":"ok"}'),
    ('{"id": 9, "op": "get", "key": 18446744073709551615}',
     '{"id":9,"status":"ok","value":"máximo \\"u64\\" \\\\ \\n\\t 😀"}'),
    ('{"id": 11, "op": "delete", "key": 91}', '{"id":11,"status":"ok"}'),
    ('{"id": 12, "op": "get", "key": 91}', '{"id":12,"status":"not_found"}'),
    ('{"id": 13, "op": "delete", "key": 91}', '{"id":13,"status":"not_found"}'),
    ('{"id": 16, "op": "get", "key": 12345}', '{"id":16,"status":"not_found"}'),
    ('', None),
    ('this is not json', '{"id":null,"status":"error"}'),
    ('[1, 2, 3]', '{"id":null,"status":"error"}'),
    ('{"id": 20, "op": "fly", "key": 1}', '{"id":20,"status":"error"}'),
    ('{"id": 21, "op": "put", "key": -5, "value": "x"}', '{"id":21,"status":"error"}'),
    ('{"id": 22, "op": "put", "key": 1.5, "value": "x"}', '{"id":22,"status":"error"}'),
    ('{"id": 23, "op": "put", "key": "8", "value": "x"}', '{"id":23,"status":"error"}'),
    ('{"id": 24, "op": "put", "key": 8, "value": 123}', '{"id":24,"status":"error"}'),
    ('{"id": 25, "op": "get"}', '{"id":25,"status":"error"}'),
    ('{"id": 26, "op": "put", "key": 18446744073709551616, "value": "x"}', '{"id":26,"status":"error"}'),
    ('{"op": "get", "key": 7}', '{"id":null,"status":"ok","value":""}'),
    ('{"id": "texto", "op": "get", "key": 0}', '{"id":"texto","status":"ok","value":"zero"}'),
    ('{"id": 29, "op": "put", "key": 91, "value": "voltou"}', '{"id":29,"status":"ok"}'),
    ('{"id": 30, "op": "get", "key": 91}', '{"id":30,"status":"ok","value":"voltou"}'),
    ('{"id": 31, "op": "verify"}', '{"id":31,"status":"ok"}'),
]


# ============================== ORÁCULO ==============================

# Usadas pelo oráculo para recusar números que o Python aceita e o engine não.
def recusar_constante(texto):
    raise ValueError("constante inválida em JSON: " + texto)


def ler_decimal_finito(texto):
    numero = float(texto)
    if math.isinf(numero):
        raise ValueError("número grande demais: " + texto)
    return numero


class Oraculo:
    """Executa as operações num dicionário em memória e devolve as respostas corretas."""

    def __init__(self):
        self.dados = {}

    def aplicar(self, linha):
        """Recebe uma linha (bytes ou texto) e devolve a resposta (dict), ou None se a linha é vazia."""
        if isinstance(linha, bytes):
            try:
                linha = linha.decode("utf-8")
            except UnicodeDecodeError:
                return {"id": None, "status": "error"}
        if linha.strip(" \t\r\n") == "":
            return None
        try:
            operacao = json.loads(linha, parse_constant=recusar_constante, parse_float=ler_decimal_finito)
        except ValueError:
            return {"id": None, "status": "error"}
        if not isinstance(operacao, dict):
            return {"id": None, "status": "error"}
        id_operacao = operacao.get("id")
        if isinstance(id_operacao, (dict, list)):
            return {"id": None, "status": "error"}
        try:
            resposta = self.executar(operacao)
        except (KeyError, TypeError, ValueError):
            resposta = {"status": "error"}
        resposta["id"] = id_operacao
        return resposta

    @staticmethod
    def validar_chave(valor):
        if type(valor) is not int or not 0 <= valor <= MAIOR_CHAVE:
            raise ValueError("chave inválida")
        return valor

    def executar(self, operacao):
        nome = operacao.get("op")
        if nome == "put":
            chave = self.validar_chave(operacao["key"])
            valor = operacao["value"]
            if not isinstance(valor, str):
                raise TypeError("valor precisa ser texto")
            self.dados[chave] = valor
            return {"status": "ok"}
        if nome == "get":
            chave = self.validar_chave(operacao["key"])
            if chave in self.dados:
                return {"status": "ok", "value": self.dados[chave]}
            return {"status": "not_found"}
        if nome == "delete":
            chave = self.validar_chave(operacao["key"])
            if chave not in self.dados:
                return {"status": "not_found"}
            del self.dados[chave]
            return {"status": "ok"}
        if nome == "verify":
            return {"status": "ok"}
        raise ValueError("op desconhecida")


def oraculo_depois_de(*arquivos):
    """Oráculo com todos os arquivos de workload aplicados, em ordem."""
    oraculo = Oraculo()
    for arquivo in arquivos:
        with open(arquivo, "rb") as entrada:
            for linha in entrada:
                oraculo.aplicar(linha)
    return oraculo


def respostas_do_oraculo(*arquivos):
    """Lista das respostas que o oráculo dá para os arquivos, em ordem."""
    oraculo = Oraculo()
    respostas = []
    for arquivo in arquivos:
        with open(arquivo, "rb") as entrada:
            for linha in entrada:
                resposta = oraculo.aplicar(linha)
                if resposta is not None:
                    respostas.append(resposta)
    return respostas


def chaves_do_workload(*arquivos):
    """Todas as chaves que aparecem nos arquivos de workload."""
    chaves = set()
    for arquivo in arquivos:
        with open(arquivo, encoding="utf-8") as entrada:
            for linha in entrada:
                if linha.strip():
                    chave = json.loads(linha).get("key")
                    if isinstance(chave, int):
                        chaves.add(chave)
    return chaves


# ============================== COMPARAÇÃO DE RESPOSTAS ==============================

def ler_respostas(arquivo):
    """Lê as respostas do engine, exigindo exatamente um objeto JSON por linha.

    Devolve a lista de respostas, ou None se a saída estiver fora do protocolo.
    """
    with open(arquivo, encoding="utf-8") as entrada:
        texto = entrada.read()
    if texto and not texto.endswith("\n"):
        print("         a última linha da saída não termina com '\\n'")
        return None
    respostas = []
    for numero, linha in enumerate(texto.split("\n")[:-1], 1):
        try:
            resposta = json.loads(linha)
        except ValueError:
            print(f"         linha {numero} da saída não é JSON válido")
            return None
        if not isinstance(resposta, dict) or "id" not in resposta or "status" not in resposta:
            print(f"         linha {numero} da saída sem 'id' ou 'status'")
            return None
        if resposta["status"] == "error" and not isinstance(resposta.get("message"), str):
            print(f"         linha {numero} da saída: erro sem o campo 'message'")
            return None
        respostas.append(resposta)
    return respostas


def normalizar(resposta):
    """Nas respostas de erro, ignora o texto do campo "message"."""
    if resposta.get("status") == "error":
        return {"id": resposta.get("id"), "status": "error"}
    return resposta


def respostas_iguais(esperadas, obtidas):
    """Compara duas listas de respostas. Se forem diferentes, imprime a primeira diferença."""
    if obtidas is None:
        print("         saída fora do protocolo")
        return False
    for numero, (esperada, obtida) in enumerate(zip(esperadas, obtidas), 1):
        if normalizar(esperada) != normalizar(obtida):
            print(f"         resposta {numero}: esperado {str(esperada)[:150]}, obtido {str(obtida)[:150]}")
            return False
    if len(esperadas) != len(obtidas):
        print(f"         número de respostas: esperado {len(esperadas)}, obtido {len(obtidas)}")
        return False
    return True


# ============================== EXECUTAR O ENGINE E O GERADOR ==============================

def compilar_engine_se_preciso():
    fontes = [os.path.join(PASTA_PROJETO, "src", nome) for nome in ("main.cpp", "engine.cpp", "engine.hpp")]
    if os.path.exists(ENGINE) and all(os.path.getmtime(ENGINE) >= os.path.getmtime(f) for f in fontes):
        return
    print("== compilando o engine")
    os.makedirs(os.path.dirname(ENGINE), exist_ok=True)
    subprocess.run(["g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-o", ENGINE,
                    "src/main.cpp", "src/engine.cpp"], cwd=PASTA_PROJETO, check=True)


def rodar_engine(pasta, arquivo_entrada, arquivo_saida, texto_entrada=None):
    """Roda o engine e devolve o resultado (returncode, stdout e stderr como texto).

    Com arquivo_entrada = "-", as operações vêm de texto_entrada.
    """
    return subprocess.run([ENGINE, "--data-dir", pasta, "--input", arquivo_entrada, "--output", arquivo_saida],
                          input=texto_entrada, capture_output=True, text=True, encoding="utf-8", timeout=600)


def rodar_workload(pasta, arquivo_entrada, arquivo_saida):
    """Roda um arquivo de workload; devolve True se o engine terminou com código 0."""
    resultado = rodar_engine(pasta, arquivo_entrada, arquivo_saida)
    if resultado.returncode != 0:
        print(f"         o engine falhou: {resultado.stderr.strip()}")
    return resultado.returncode == 0


def estado_do_store(pasta, chaves):
    """Valor de cada chave do conjunto `chaves` (só as que existem), lido com GET.

    Devolve None se o engine não conseguir abrir a pasta.
    """
    chaves = sorted(chaves)
    texto = "".join(json.dumps({"id": i, "op": "get", "key": k}) + "\n" for i, k in enumerate(chaves))
    resultado = rodar_engine(pasta, "-", "-", texto)
    if resultado.returncode != 0:
        return None
    estado = {}
    for chave, linha in zip(chaves, resultado.stdout.splitlines()):
        resposta = json.loads(linha)
        if resposta["status"] == "ok":
            estado[chave] = resposta["value"]
    return estado


def gerar(arquivo, **parametros):
    """Chama o gerador.py. Ex.: gerar("w.jsonl", ops=1000, keys=50, dist="zipf")."""
    comando = [sys.executable, GERADOR, "--out", arquivo]
    for nome, valor in parametros.items():
        comando += ["--" + nome.replace("_", "-"), str(valor)]
    subprocess.run(comando, check=True)


def trocar_um_bit(arquivo, posicao, mascara=0x40):
    """Inverte um bit do byte na posição dada (simula um dano no disco)."""
    with open(arquivo, "r+b") as f:
        f.seek(posicao)
        byte = f.read(1)[0]
        f.seek(posicao)
        f.write(bytes([byte ^ mascara]))


# ============================== CONTAGEM DOS RESULTADOS ==============================

total_ok = 0
total_falhas = 0


def conferir(passou, descricao):
    """Registra o resultado de uma verificação e imprime [OK] ou [FALHA]."""
    global total_ok, total_falhas
    if passou:
        total_ok += 1
        print(f"  [OK]    {descricao}")
    else:
        total_falhas += 1
        print(f"  [FALHA] {descricao}")


def workload_confere_com_oraculo(pasta, arquivo_workload, arquivo_saida):
    """Roda o workload no engine e compara cada resposta com a do oráculo."""
    if not rodar_workload(pasta, arquivo_workload, arquivo_saida):
        return False
    return respostas_iguais(respostas_do_oraculo(arquivo_workload), ler_respostas(arquivo_saida))


# ============================== 1. CRC ==============================

def testar_crc(pasta_trabalho):
    print("== CRC-32")
    pasta = os.path.join(pasta_trabalho, "crc")
    workload = os.path.join(pasta_trabalho, "crc.jsonl")
    gerar(workload, ops=500, keys=100, dist="uniform", mix="put=80,delete=20", value_size="0-300", seed=1)
    if not rodar_workload(pasta, workload, os.devnull):
        conferir(False, "CRC-32: a execução que grava os registros falhou")
        return
    with open(os.path.join(pasta, "store.log"), "rb") as f:
        log = f.read()

    # Recalcula com o zlib.crc32 do Python os CRCs que o engine gravou.
    tudo_confere = zlib.crc32(log[0:12]) == int.from_bytes(log[12:16], "little")
    posicao = 16
    registros = 0
    while posicao < len(log):
        cabecalho = log[posicao:posicao + 21]
        tamanho_valor = int.from_bytes(cabecalho[13:17], "little")
        valor = log[posicao + 21:posicao + 21 + tamanho_valor]
        tudo_confere &= zlib.crc32(cabecalho[4:21]) == int.from_bytes(cabecalho[0:4], "little")
        tudo_confere &= zlib.crc32(valor) == int.from_bytes(cabecalho[17:21], "little")
        posicao += 21 + tamanho_valor
        registros += 1
    conferir(tudo_confere and registros > 0, f"CRC-32 do engine = zlib.crc32 em todos os {registros} registros")


# ============================== 2. CORREÇÃO ==============================

def testar_correcao(pasta_trabalho, n):
    print("== correção")
    entrada_basica = os.path.join(pasta_trabalho, "basico.jsonl")
    with open(entrada_basica, "w", encoding="utf-8") as f:
        for linha, _ in CASOS_BASICOS:
            f.write(linha + "\n")
    esperadas = [json.loads(resposta) for _, resposta in CASOS_BASICOS if resposta is not None]

    saida = os.path.join(pasta_trabalho, "basico.out")
    passou = rodar_workload(os.path.join(pasta_trabalho, "basico"), entrada_basica, saida)
    passou = passou and respostas_iguais(esperadas, ler_respostas(saida))
    conferir(passou, "casos básicos e de erro (escritos à mão)")
    conferir(respostas_iguais(esperadas, respostas_do_oraculo(entrada_basica)),
             "oráculo concorda com as respostas escritas à mão")

    for distribuicao in ["uniform", "sequential", "reverse", "zipf", "hotspot", "clustered"]:
        workload = os.path.join(pasta_trabalho, f"aleatorio-{distribuicao}.jsonl")
        gerar(workload, ops=n, keys=2000, dist=distribuicao, mix="put=45,get=45,delete=10,verify=0.1",
              fancy=0.2, seed=7)
        conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "aleatorio-" + distribuicao), workload,
                                              os.path.join(pasta_trabalho, "aleatorio.out")),
                 f"aleatório {distribuicao} ({n} ops) = oráculo")

    workload = os.path.join(pasta_trabalho, "grande.jsonl")
    gerar(workload, ops=n * 10, keys=200000, dist="zipf", mix="put=50,get=35,delete=15",
          fancy=0.1, value_size="0-300", seed=8)
    conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "grande"), workload,
                                          os.path.join(pasta_trabalho, "grande.out")),
             f"workload grande ({n * 10} ops, 200 mil chaves possíveis) = oráculo")


# ============================== 3. PERSISTÊNCIA ==============================

def testar_persistencia(pasta_trabalho, n):
    print("== persistência")
    pasta = os.path.join(pasta_trabalho, "persistencia")
    partes = []
    obtidas = []
    tudo_rodou = True
    for parte in (1, 2, 3):
        workload = os.path.join(pasta_trabalho, f"parte{parte}.jsonl")
        saida = os.path.join(pasta_trabalho, f"parte{parte}.out")
        gerar(workload, ops=n, keys=3000, dist="uniform", mix="put=50,get=40,delete=10", seed=parte,
              start_id=(parte - 1) * n + 1)
        partes.append(workload)
        if rodar_workload(pasta, workload, saida) and ler_respostas(saida) is not None:
            obtidas += ler_respostas(saida)
        else:
            tudo_rodou = False
    conferir(tudo_rodou and respostas_iguais(respostas_do_oraculo(*partes), obtidas),
             "3 execuções seguidas na mesma pasta = oráculo (cada uma reabre os dados da anterior)")

    estado = estado_do_store(pasta, chaves_do_workload(*partes))
    conferir(estado == oraculo_depois_de(*partes).dados, "depois de reabrir, todas as chaves têm o valor certo")


# ============================== 4. VALORES GRANDES E SOBRESCRITAS ==============================

def testar_valores_grandes(pasta_trabalho, n):
    print("== valores grandes e sobrescritas")
    pasta = os.path.join(pasta_trabalho, "grandes")
    carga = os.path.join(pasta_trabalho, "grandes.jsonl")
    gerar(carga, ops=300, keys=40, dist="uniform", mix="put=60,get=40", value_size="0-2000000", seed=3)
    conferir(workload_confere_com_oraculo(pasta, carga, os.path.join(pasta_trabalho, "grandes.out")),
             "valores de até 2 MB")
    conferir(estado_do_store(pasta, chaves_do_workload(carga)) == oraculo_depois_de(carga).dados,
             "valores grandes continuam certos depois de reabrir")

    workload = os.path.join(pasta_trabalho, "sobrescritas.jsonl")
    gerar(workload, ops=n * 2, keys=10, dist="uniform", mix="put=80,get=15,delete=5", seed=5)
    conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "sobrescritas"), workload,
                                          os.path.join(pasta_trabalho, "sobrescritas.out")),
             f"{n * 2} operações (80% PUT) em só 10 chaves")


# ============================== 5. INTEGRIDADE DO ARQUIVO ==============================

def testar_integridade(pasta_trabalho):
    print("== integridade do arquivo")
    pasta = os.path.join(pasta_trabalho, "cortado")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "cortado.jsonl")
    gerar(workload, ops=1000, keys=100000, dist="sequential", mix="put=100", seed=21)
    rodar_workload(pasta, workload, os.devnull)
    chaves = chaves_do_workload(workload)

    # Estado esperado se o último PUT se perder.
    primeiros_999 = os.path.join(pasta_trabalho, "cortado-999.jsonl")
    with open(workload) as f:
        linhas = f.readlines()
    with open(primeiros_999, "w") as f:
        f.writelines(linhas[:999])
    estado_esperado = oraculo_depois_de(primeiros_999).dados

    # Último registro cortado no meio (como se o programa tivesse parado durante a escrita).
    os.truncate(log, os.path.getsize(log) - 5)
    conferir(estado_do_store(pasta, chaves) == estado_esperado,
             "último registro cortado: o engine abre e só o último PUT se perde")

    # Lixo aleatório no fim: não é um registro cortado, é dano nos dados.
    with open(log, "ab") as f:
        f.write(random.Random(1).randbytes(3000))
    execucao = rodar_engine(pasta, "-", os.devnull, "")
    conferir(execucao.returncode == CODIGO_ERRO_EXECUCAO and "refusing to open" in execucao.stderr,
             "lixo no fim do arquivo: o engine se recusa a abrir e explica o motivo")

    # 1 bit trocado no meio do arquivo.
    pasta = os.path.join(pasta_trabalho, "meio")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "meio.jsonl")
    gerar(workload, ops=1000, keys=100000, dist="sequential", mix="put=100", seed=22)
    rodar_workload(pasta, workload, os.devnull)
    trocar_um_bit(log, os.path.getsize(log) // 2)
    execucao = rodar_engine(pasta, "-", os.devnull, "")
    conferir(execucao.returncode == CODIGO_ERRO_EXECUCAO and "CRC" in execucao.stderr,
             "1 bit trocado no meio do arquivo: o CRC acusa e o engine não abre")

    # Operação VERIFY com o engine já aberto: um bit é trocado no arquivo depois que o
    # engine já leu tudo, e o VERIFY tem de perceber.
    pasta = os.path.join(pasta_trabalho, "verify-aberto")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "verify-aberto.jsonl")
    gerar(workload, ops=200, keys=1000, dist="sequential", mix="put=100", value_size=100, seed=23)
    rodar_workload(pasta, workload, os.devnull)
    processo = subprocess.Popen([ENGINE, "--data-dir", pasta, "--input", "-", "--output", "-"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.5)
    trocar_um_bit(log, os.path.getsize(log) - 10)
    saida, _ = processo.communicate('{"id":1,"op":"verify"}\n{"id":2,"op":"get","key":0}\n', timeout=60)
    linhas = [json.loads(linha) for linha in saida.splitlines()]
    conferir(processo.returncode == 0 and len(linhas) == 2 and linhas[0]["status"] == "error" and
             "CRC" in linhas[0].get("message", "") and linhas[1]["status"] == "ok",
             "VERIFY detecta 1 bit trocado com o engine aberto (responde error com message)")


# ============================== 6. KILL -9 NO MEIO DA EXECUÇÃO ==============================

def testar_kill(pasta_trabalho, quantidade):
    print("== kill -9 no meio da execução")
    # Primeiro grava uma carga e termina normalmente. Depois roda outro workload, com
    # OUTRAS chaves, e mata o processo no meio. A carga tem de continuar intacta.
    carga = os.path.join(pasta_trabalho, "kill-carga.jsonl")
    workload = os.path.join(pasta_trabalho, "kill.jsonl")
    gerar(carga, ops=20000, keys=20000, dist="sequential", mix="put=100", seed=11)
    gerar(workload, ops=400000, keys=50000, key_base=1000000, dist="zipf", mix="put=50,get=35,delete=15",
          value_size="10-300", seed=12, start_id=100000)
    chaves_carga = chaves_do_workload(carga)
    estado_carga = oraculo_depois_de(carga).dados

    for tentativa in range(1, quantidade + 1):
        pasta = os.path.join(pasta_trabalho, f"kill{tentativa}")
        espera_ms = 150 + random.randrange(600)
        descricao = f"kill -9 depois de {espera_ms / 1000:.3f}s"
        if not rodar_workload(pasta, carga, os.devnull):
            conferir(False, descricao + ": a carga inicial falhou")
            continue

        processo = subprocess.Popen([ENGINE, "--data-dir", pasta, "--input", workload, "--output", os.devnull],
                                    stderr=subprocess.DEVNULL)
        time.sleep(espera_ms / 1000)
        if processo.poll() is not None:
            conferir(False, descricao + ": o engine terminou antes do kill")
            continue
        os.kill(processo.pid, signal.SIGKILL)
        processo.wait()

        verificacao = rodar_engine(pasta, "-", "-", '{"id":1,"op":"verify"}\n')
        abriu_ok = verificacao.returncode == 0 and '"status":"ok"' in verificacao.stdout
        conferir(abriu_ok and estado_do_store(pasta, chaves_carga) == estado_carga,
                 descricao + ": reabre, VERIFY ok e a carga anterior continua intacta")


# ============================== 7. DOIS PROCESSOS NA MESMA PASTA ==============================

def testar_trava(pasta_trabalho):
    print("== dois processos na mesma pasta")
    pasta = os.path.join(pasta_trabalho, "trava")
    primeiro = subprocess.Popen([ENGINE, "--data-dir", pasta, "--input", "-", "--output", os.devnull],
                                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    segundo = rodar_engine(pasta, "-", os.devnull, "")
    primeiro.stdin.close()
    primeiro.wait()
    conferir(segundo.returncode == CODIGO_ERRO_EXECUCAO and "already in use" in segundo.stderr,
             "segundo processo na mesma pasta é recusado")


# ============================== 8. CONTRATO DA ENTREGA (run.sh) ==============================

def testar_contrato_run_sh(pasta_trabalho):
    print("== contrato do run.sh (workload público da disciplina)")
    diretorio_atual = os.path.join(pasta_trabalho, "contrato")
    os.makedirs(os.path.join(diretorio_atual, "workloads"))
    shutil.copytree(PASTA_PUBLICO, os.path.join(diretorio_atual, "workloads", "public"))

    # Os mesmos comandos do guia de submissão: caminhos relativos, dois processos, mesma pasta.
    for nome, saida in (("persistence-setup", "setup-results.jsonl"),
                        ("persistence-restart", "restart-results.jsonl")):
        execucao = subprocess.run([RUN_SH, "--data-dir", "./data-publica",
                                   "--input", f"workloads/public/{nome}.jsonl", "--output", saida],
                                  cwd=diretorio_atual, capture_output=True, text=True, timeout=600)
        with open(os.path.join(diretorio_atual, "workloads", "public", nome + ".expected.jsonl")) as f:
            esperado = [json.loads(linha) for linha in f if linha.strip()]
        obtido = ler_respostas(os.path.join(diretorio_atual, saida)) if execucao.returncode == 0 else None
        conferir(obtido == esperado, f"./run.sh com {nome}.jsonl = {nome}.expected.jsonl")

    # Um erro precisa vir com o campo "message".
    entrada = os.path.join(diretorio_atual, "erro.jsonl")
    with open(entrada, "w") as f:
        f.write('{"id": 1, "op": "fly", "key": 1}\n')
    subprocess.run([RUN_SH, "--data-dir", "./data-publica", "--input", "erro.jsonl", "--output", "erro.out"],
                   cwd=diretorio_atual, capture_output=True, timeout=600)
    respostas = ler_respostas(os.path.join(diretorio_atual, "erro.out"))
    conferir(respostas == [{"id": 1, "status": "error", "message": "unknown op 'fly'"}],
             "erro traz o campo \"message\" com a descrição")


# ============================== MAIN ==============================

def main():
    parser = argparse.ArgumentParser(description="Testes do engine.")
    parser.add_argument("--rapido", action="store_true", help="versão mais curta")
    args = parser.parse_args()
    n = 5000 if args.rapido else 30000
    quantidade_kills = 2 if args.rapido else 6

    compilar_engine_se_preciso()
    pasta_trabalho = tempfile.mkdtemp(prefix="ed2-testes-")
    try:
        testar_crc(pasta_trabalho)
        testar_correcao(pasta_trabalho, n)
        testar_persistencia(pasta_trabalho, n)
        testar_valores_grandes(pasta_trabalho, n)
        testar_integridade(pasta_trabalho)
        testar_kill(pasta_trabalho, quantidade_kills)
        testar_trava(pasta_trabalho)
        testar_contrato_run_sh(pasta_trabalho)
    finally:
        shutil.rmtree(pasta_trabalho, ignore_errors=True)

    print()
    print(f"resultado: {total_ok} ok, {total_falhas} falha(s)")
    sys.exit(0 if total_falhas == 0 else 1)


if __name__ == "__main__":
    main()
