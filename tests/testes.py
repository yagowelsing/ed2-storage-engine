#!/usr/bin/env python3
# testes.py
# Bateria de testes do engine: correção, persistência, VERIFY, crash, corrupção, concorrência
# e o contrato do run.sh.
#
#   python3 tests/testes.py            (compila o engine se preciso e roda tudo)
#   python3 tests/testes.py --rapido   (versão mais curta)

# > ============================== A IDEIA DOS TESTES ==============================
# > Como saber se o engine responde certo? Comparando com um ORÁCULO: uma segunda
# > implementação, bem mais simples e independente, do mesmo comportamento. Aqui o
# > oráculo é um dicionário do Python em memória (classe Oraculo), onde é quase
# > impossível errar. Se o engine em C++ e o oráculo em Python, escritos de jeitos
# > completamente diferentes, dão as mesmas respostas para centenas de milhares de
# > operações aleatórias, a confiança de que o engine está certo é alta.
# >
# > Os grupos de testes:
# >   1. CRC: os códigos gravados no arquivo conferem com o CRC-32 do zlib (Python).
# >   2. Correção: casos escritos à mão e workloads aleatórios comparados com o oráculo.
# >   3. Persistência: vários runs seguidos na mesma pasta, init sem apagar dados.
# >   4. Valores grandes e muitas sobrescritas.
# >   5. Crash: o engine é morto com kill -9 no meio de um run e o estado é conferido.
# >   6. Integridade: arquivo cortado, fim com zeros, lixo no fim e bits trocados.
# >   7. Varredura exaustiva: corta o log em CADA byte e troca 1 bit em CADA byte.
# >   8. Concorrência: dois processos na mesma pasta.
# >   9. Contrato da entrega: ./run.sh com caminhos relativos, pasta de dados nova,
# >      dois processos seguidos (como a validação pública) e a operação VERIFY.
# > Cada verificação imprime [OK] ou [FALHA]. No fim aparece o total, e o script sai
# > com código 0 só se tudo passou.

import argparse
import bisect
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
ENGINE = os.path.join(PASTA_PROJETO, "build", "engine")  # > compilado por run.sh ou por compilar_engine_se_preciso()
GERADOR = os.path.join(PASTA_PROJETO, "tests", "gerador.py")
RUN_SH = os.path.join(PASTA_PROJETO, "run.sh")
MAIOR_CHAVE = 2**64 - 1

# Um scan de 0 até a maior chave possível: devolve o estado inteiro do store.
LINHA_SCAN_TUDO = '{"id":1,"op":"scan","start":0,"end":18446744073709551615}\n'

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
    ('{"id": 9, "op": "scan", "start": 0, "end": 100}',
     '{"id":9,"status":"ok","records":[{"key":0,"value":"zero"},{"key":7,"value":""},'
     '{"key":91,"value":"novo valor"}]}'),
    ('{"id": 10, "op": "scan", "start": 0, "end": 18446744073709551615}',
     '{"id":10,"status":"ok","records":[{"key":0,"value":"zero"},{"key":7,"value":""},'
     '{"key":91,"value":"novo valor"},{"key":18446744073709551615,"value":"máximo \\"u64\\" \\\\ \\n\\t 😀"}]}'),
    ('{"id": 11, "op": "delete", "key": 91}', '{"id":11,"status":"ok"}'),
    ('{"id": 12, "op": "get", "key": 91}', '{"id":12,"status":"not_found"}'),
    ('{"id": 13, "op": "delete", "key": 91}', '{"id":13,"status":"not_found"}'),
    ('{"id": 14, "op": "scan", "start": 50, "end": 10}', '{"id":14,"status":"ok","records":[]}'),
    ('{"id": 15, "op": "scan", "start": 7, "end": 7}', '{"id":15,"status":"ok","records":[{"key":7,"value":""}]}'),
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
    raise ValueError("constante inválida em JSON: " + texto)  # > NaN, Infinity, -Infinity


def ler_decimal_finito(texto):
    numero = float(texto)
    if math.isinf(numero):  # > ex.: 1e400 não cabe num double e viraria "infinito"
        raise ValueError("número grande demais: " + texto)
    return numero


class Oraculo:
    """Executa as operações num dicionário em memória e devolve as respostas corretas."""

    # > Vários arquivos podem ser aplicados em sequência no mesmo oráculo, como vários
    # > "engine run" seguidos na mesma pasta.

    def __init__(self):
        self.dados = {}               # > chave -> valor
        self.chaves_ordenadas = []    # > as mesmas chaves, em ordem, para o scan

    def aplicar(self, linha):
        """Recebe uma linha (bytes ou texto) e devolve a resposta (dict), ou None se a linha é vazia."""
        if isinstance(linha, bytes):
            try:
                linha = linha.decode("utf-8")
            except UnicodeDecodeError:
                return {"id": None, "status": "error"}
        if linha.strip(" \t\r\n") == "":
            return None
        # > A biblioteca do engine ignora uma marca BOM (U+FEFF) no começo do texto; o
        # > json.loads do Python daria erro. Tiramos a marca para os dois concordarem.
        linha = linha.removeprefix("\ufeff")
        try:
            # NaN, Infinity e números que estouram (1e400) não são aceitos pelo engine.
            operacao = json.loads(linha, parse_constant=recusar_constante, parse_float=ler_decimal_finito)
            # Um "\ud800" sozinho (meio emoji) não é UTF-8 válido: o engine recusa a linha.
            # > O json.loads aceita; o erro só aparece ao codificar o texto de volta em UTF-8
            # > (UnicodeEncodeError, que é um tipo de ValueError).
            json.dumps(operacao, ensure_ascii=False).encode("utf-8")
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
            # > Campo faltando (KeyError), tipo errado (TypeError) ou valor inválido (ValueError).
            resposta = {"status": "error"}
        resposta["id"] = id_operacao
        return resposta

    @staticmethod
    def validar_chave(valor):
        # > type(...) is int (e não isinstance) para recusar True/False, que no Python
        # > também são inteiros.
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
            if chave not in self.dados:
                bisect.insort(self.chaves_ordenadas, chave)  # > insere mantendo a ordem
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
            self.chaves_ordenadas.pop(bisect.bisect_left(self.chaves_ordenadas, chave))
            return {"status": "ok"}
        if nome == "scan":
            inicio = self.validar_chave(operacao["start"])
            fim = self.validar_chave(operacao["end"])
            # > bisect acha, por busca binária, onde o intervalo começa e termina na lista.
            primeira = bisect.bisect_left(self.chaves_ordenadas, inicio)
            depois_da_ultima = bisect.bisect_right(self.chaves_ordenadas, fim)
            chaves = self.chaves_ordenadas[primeira:depois_da_ultima] if inicio <= fim else []
            return {"status": "ok", "records": [{"key": k, "value": self.dados[k]} for k in chaves]}
        if nome == "verify":
            return {"status": "ok"}  # > num store saudável, o VERIFY sempre responde ok
        raise ValueError("op desconhecida")


def oraculo_depois_de(*arquivos):
    """Oráculo com todos os arquivos de workload aplicados, em ordem."""
    oraculo = Oraculo()
    for arquivo in arquivos:
        # > Lido em bytes para separar as linhas só por "\n", exatamente como o engine.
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
        # > O guia de submissão exige o texto do erro no campo "message".
        if resposta["status"] == "error" and not isinstance(resposta.get("message"), str):
            print(f"         linha {numero} da saída: erro sem o campo 'message'")
            return None
        respostas.append(resposta)
    return respostas


def normalizar(resposta):
    # > Em respostas de erro, só importam o id e o status (a mensagem pode variar).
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
    # > Só recompila se o executável não existe ou é mais antigo que algum fonte.
    fontes = [os.path.join(PASTA_PROJETO, "src", nome) for nome in ("main.cpp", "engine.cpp", "engine.hpp")]
    if os.path.exists(ENGINE) and all(os.path.getmtime(ENGINE) >= os.path.getmtime(f) for f in fontes):
        return
    print("== compilando o engine")
    # > Mesmo comando do run.sh, com o executável em build/engine.
    os.makedirs(os.path.dirname(ENGINE), exist_ok=True)
    subprocess.run(["g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-o", ENGINE,
                    "src/main.cpp", "src/engine.cpp"], cwd=PASTA_PROJETO, check=True)


def rodar_engine(*argumentos, entrada=None):
    """Roda o engine e devolve o resultado (returncode, stdout e stderr como texto)."""
    # > timeout: se um bug deixar o engine num laço infinito, o teste para com erro em vez
    # > de ficar travado para sempre.
    return subprocess.run([ENGINE, *argumentos], input=entrada, capture_output=True,
                          text=True, encoding="utf-8", timeout=600)


def rodar_workload(pasta, arquivo_entrada, arquivo_saida, *opcoes_extras):
    """engine run; devolve True se terminou com código 0."""
    resultado = rodar_engine("run", "--data-dir", pasta, "--input", arquivo_entrada,
                             "--output", arquivo_saida, *opcoes_extras)
    if resultado.returncode != 0:
        print(f"         engine run falhou: {resultado.stderr.strip()}")
    return resultado.returncode == 0


def estado_do_store(pasta):
    """Todas as chaves e valores do store (via um scan completo), ou None se o run falhar."""
    resultado = rodar_engine("run", "--data-dir", pasta, "--input", "-", "--output", "-",
                             entrada=LINHA_SCAN_TUDO)
    if resultado.returncode != 0:
        return None
    try:
        registros = json.loads(resultado.stdout)["records"]
    except (ValueError, KeyError, TypeError):  # > saída que não é a resposta de um scan
        return None
    return {registro["key"]: registro["value"] for registro in registros}


def gerar(arquivo, **parametros):
    """Chama o gerador.py. Ex.: gerar("w.jsonl", ops=1000, keys=50, dist="zipf")."""
    comando = [sys.executable, GERADOR, "--out", arquivo]
    for nome, valor in parametros.items():
        comando += ["--" + nome.replace("_", "-"), str(valor)]  # > value_size -> --value-size
    subprocess.run(comando, check=True)


def trocar_um_bit(arquivo, posicao, mascara=0x40):
    """Inverte um bit do byte na posição dada (simula corrupção no disco)."""
    with open(arquivo, "r+b") as f:
        f.seek(posicao)
        byte = f.read(1)[0]
        f.seek(posicao)
        f.write(bytes([byte ^ mascara]))  # > XOR com a máscara inverte só aquele bit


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


def workload_confere_com_oraculo(pasta, arquivo_workload, arquivo_saida, *opcoes_extras):
    """Roda o workload no engine e compara cada resposta com a do oráculo."""
    if not rodar_workload(pasta, arquivo_workload, arquivo_saida, *opcoes_extras):
        return False
    return respostas_iguais(respostas_do_oraculo(arquivo_workload), ler_respostas(arquivo_saida))


# ============================== 1. CRC ==============================

def testar_crc(pasta_trabalho):
    print("== CRC-32")
    # > Grava alguns registros e confere, no próprio arquivo, cada CRC calculado pelo
    # > engine contra o zlib.crc32 do Python (o mesmo CRC-32 do padrão IEEE/ZIP).
    pasta = os.path.join(pasta_trabalho, "crc")
    workload = os.path.join(pasta_trabalho, "crc.jsonl")
    gerar(workload, ops=500, keys=100, dist="uniform", mix="put=80,delete=20", value_size="0-300", seed=1)
    if not rodar_workload(pasta, workload, os.devnull):
        conferir(False, "CRC-32: o run que grava os registros falhou")
        return
    with open(os.path.join(pasta, "store.log"), "rb") as f:
        log = f.read()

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
    pasta_basico = os.path.join(pasta_trabalho, "basico")
    rodar_engine("init", "--data-dir", pasta_basico)  # > init antes do primeiro run (o run.sh não precisa dele)
    passou = rodar_workload(pasta_basico, entrada_basica, saida)
    passou = passou and respostas_iguais(esperadas, ler_respostas(saida))
    conferir(passou, "casos básicos e de erro (escritos à mão)")
    conferir(respostas_iguais(esperadas, respostas_do_oraculo(entrada_basica)),
              "oráculo concorda com as respostas escritas à mão")

    for distribuicao in ["uniform", "sequential", "reverse", "zipf", "hotspot", "clustered"]:
        workload = os.path.join(pasta_trabalho, f"aleatorio-{distribuicao}.jsonl")
        gerar(workload, ops=n, keys=2000, dist=distribuicao, mix="put=45,get=40,delete=10,scan=5,verify=0.1",
              fancy=0.2, seed=7)
        conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "aleatorio-" + distribuicao), workload,
                                               os.path.join(pasta_trabalho, "aleatorio.out")),
                  f"aleatório {distribuicao} ({n} ops) = oráculo")

    workload = os.path.join(pasta_trabalho, "grande.jsonl")
    gerar(workload, ops=n * 10, keys=200000, dist="zipf", mix="put=50,get=30,delete=15,scan=5", scan_len=50,
          fancy=0.1, value_size="0-300", seed=8)
    conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "grande"), workload,
                                           os.path.join(pasta_trabalho, "grande.out")),
              f"workload grande ({n * 10} ops, 200 mil chaves possíveis) = oráculo")


# ============================== 3. PERSISTÊNCIA ==============================

def testar_persistencia(pasta_trabalho, n):
    print("== persistência")
    pasta = os.path.join(pasta_trabalho, "persistencia")
    partes = []
    saidas_ok = True
    for parte in (1, 2, 3):
        # > Cada parte é um processo novo: o engine fecha, reabre e reconstrói o índice.
        workload = os.path.join(pasta_trabalho, f"parte{parte}.jsonl")
        gerar(workload, ops=n, keys=3000, dist="uniform", mix="put=50,get=35,delete=10,scan=5", seed=parte,
              start_id=(parte - 1) * n + 1)
        partes.append(workload)
        saidas_ok &= rodar_workload(pasta, workload, os.path.join(pasta_trabalho, f"parte{parte}.out"))
    obtidas = []
    for parte in (1, 2, 3):
        respostas_da_parte = ler_respostas(os.path.join(pasta_trabalho, f"parte{parte}.out"))
        if respostas_da_parte is None:  # > saída fora do protocolo
            saidas_ok = False
        else:
            obtidas += respostas_da_parte
    conferir(saidas_ok and respostas_iguais(respostas_do_oraculo(*partes), obtidas),
              "3 execuções seguidas na mesma pasta = oráculo")

    rodar_engine("init", "--data-dir", pasta)
    conferir(estado_do_store(pasta) == oraculo_depois_de(*partes).dados,
              "init em store existente preserva todos os dados")

    rodar_engine("init", "--data-dir", pasta, "--force")
    conferir(estado_do_store(pasta) == {}, "init --force recria o store vazio")

    entrada_basica = os.path.join(pasta_trabalho, "basico.jsonl")
    saida = os.path.join(pasta_trabalho, "sem-init.out")
    esperadas = [json.loads(resposta) for _, resposta in CASOS_BASICOS if resposta is not None]
    passou = rodar_workload(os.path.join(pasta_trabalho, "sem-init"), entrada_basica, saida)
    conferir(passou and respostas_iguais(esperadas, ler_respostas(saida)),
              "run sem init cria o store automaticamente")


# ============================== 4. VALORES GRANDES E SOBRESCRITAS ==============================

def testar_valores_grandes(pasta_trabalho, n):
    print("== valores grandes e sobrescritas")
    pasta = os.path.join(pasta_trabalho, "grandes")
    carga = os.path.join(pasta_trabalho, "grandes.jsonl")
    gerar(carga, ops=300, keys=40, dist="uniform", mix="put=60,get=40", value_size="0-2000000", seed=3)
    conferir(workload_confere_com_oraculo(pasta, carga, os.path.join(pasta_trabalho, "grandes.out")),
              "valores de até 2 MB")

    # > Reabre a mesma pasta e só lê: os valores grandes têm que vir do disco intactos.
    leituras = os.path.join(pasta_trabalho, "grandes-leitura.jsonl")
    gerar(leituras, ops=300, keys=40, dist="uniform", mix="get=100", seed=4, start_id=1000)
    saida = os.path.join(pasta_trabalho, "grandes-leitura.out")
    passou = rodar_workload(pasta, leituras, saida)
    esperadas = respostas_do_oraculo(carga, leituras)[-300:]  # > só as respostas das leituras
    conferir(passou and respostas_iguais(esperadas, ler_respostas(saida)), "valores grandes após reabrir")

    workload = os.path.join(pasta_trabalho, "sobrescritas.jsonl")
    gerar(workload, ops=n * 2, keys=10, dist="uniform", mix="put=80,get=15,delete=5", seed=5)
    conferir(workload_confere_com_oraculo(os.path.join(pasta_trabalho, "sobrescritas"), workload,
                                           os.path.join(pasta_trabalho, "sobrescritas.out")),
              f"{n * 2} operações (80% PUT) em 10 chaves")


# ============================== 5. CRASH (kill -9) ==============================

def estado_e_prefixo_valido(arquivo_carga, workload, saida_parcial, estado_recuperado):
    """Confere a "consistência de prefixo" depois de um crash.

    1. toda resposta escrita antes do crash está correta;
    2. o estado recuperado é EXATAMENTE o estado depois das P primeiras operações do
       workload, para algum P >= número de respostas confirmadas.
    Devolve (True/False, explicação).
    """
    # > Por que isso é a propriedade certa: o que foi confirmado (resposta escrita) não
    # > pode ter se perdido, e não pode aparecer nada "pela metade" ou fora de ordem.
    # > O que estava em andamento no momento do kill pode ou não ter entrado; tanto faz,
    # > desde que o resultado seja o de um prefixo das operações.
    oraculo = oraculo_depois_de(arquivo_carga)

    # Só linhas completas (terminadas em "\n") contam como respostas confirmadas.
    with open(saida_parcial, encoding="utf-8", errors="replace") as f:
        texto = f.read()
    try:
        confirmadas = [json.loads(linha) for linha in texto.split("\n")[:-1] if linha.strip()]
    except ValueError:
        return False, "a saída escrita antes do crash tem uma linha que não é JSON"

    with open(workload, encoding="utf-8") as f:
        operacoes = [linha for linha in f if linha.strip()]
    if len(confirmadas) >= len(operacoes):
        return False, "o run terminou antes do kill (não houve crash para testar)"
    if not confirmadas:
        return False, "nenhuma resposta confirmada antes do crash (o teste não verificaria nada)"

    # > Queremos achar um P tal que "oráculo depois de P operações" == estado_recuperado.
    # > Comparar os dois dicionários inteiros a cada P seria lento demais (400 mil passos
    # > x 50 mil chaves). Então guardamos um CONTADOR: diferencas = quantas chaves têm
    # > valor diferente nos dois lados. Cada operação mexe em UMA chave só, então basta ver
    # > se ela passou a bater (-1), deixou de bater (+1) ou nada mudou (0). Em Python, True
    # > vale 1 e False vale 0, por isso "(depois != recuperado) - (antes != recuperado)"
    # > dá -1, 0 ou +1. Quando diferencas == 0 (e já passamos de todas as respostas
    # > confirmadas), os estados são iguais: achamos o prefixo P.
    todas_as_chaves = set(oraculo.dados) | set(estado_recuperado)
    diferencas = sum(1 for k in todas_as_chaves if oraculo.dados.get(k) != estado_recuperado.get(k))

    for aplicadas in range(len(operacoes) + 1):
        if aplicadas >= len(confirmadas) and diferencas == 0:
            return True, (f"{len(confirmadas)} respostas confirmadas corretas; estado = prefixo de "
                          f"{aplicadas} de {len(operacoes)} operações")
        if aplicadas == len(operacoes):
            break
        linha = operacoes[aplicadas]
        chave = json.loads(linha).get("key")  # > scan não tem "key" e não muda o estado
        valor_antes = oraculo.dados.get(chave)
        resposta = oraculo.aplicar(linha)
        if aplicadas < len(confirmadas) and normalizar(resposta) != normalizar(confirmadas[aplicadas]):
            return False, f"resposta {aplicadas + 1} antes do crash está errada"
        if chave is not None:
            # > Atualiza a contagem só para a chave que mudou (bem mais rápido que recontar tudo).
            valor_depois = oraculo.dados.get(chave)
            diferencas += (valor_depois != estado_recuperado.get(chave)) - (valor_antes != estado_recuperado.get(chave))
    return False, f"o estado recuperado não corresponde a nenhum prefixo >= {len(confirmadas)} operações"


def testar_crash(pasta_trabalho, quantidade_crashes):
    print("== crash (kill -9 em momentos aleatórios do run)")
    carga = os.path.join(pasta_trabalho, "crash-carga.jsonl")
    workload = os.path.join(pasta_trabalho, "crash.jsonl")
    gerar(carga, ops=20000, keys=50000, dist="sequential", mix="put=100", seed=11)
    gerar(workload, ops=400000, keys=50000, dist="zipf", mix="put=50,get=30,delete=15,scan=5", scan_len=20,
          fancy=0.1, value_size="10-300", seed=12, start_id=100000)
    modos_sync = ["everysec", "end", "always", "100"]

    for tentativa in range(1, quantidade_crashes + 1):
        pasta = os.path.join(pasta_trabalho, f"crash{tentativa}")
        modo = modos_sync[(tentativa - 1) % 4]
        # > "always" faz fdatasync a cada escrita (bem mais lento): espera mais para haver respostas.
        # > random sem seed, de propósito: cada execução testa momentos de kill diferentes.
        espera_ms = (600 if modo == "always" else 150) + random.randrange(600)
        descricao = f"crash {tentativa} (--sync {modo}, kill após {espera_ms / 1000:.3f}s)"

        if not rodar_workload(pasta, carga, os.devnull):
            conferir(False, descricao)
            continue
        saida_parcial = os.path.join(pasta_trabalho, "crash.out")
        # > Popen inicia o engine em segundo plano (sem esperar ele terminar).
        processo = subprocess.Popen([ENGINE, "run", "--data-dir", pasta, "--input", workload,
                                     "--output", saida_parcial, "--sync", modo], stderr=subprocess.DEVNULL)
        time.sleep(espera_ms / 1000)
        if processo.poll() is not None:  # > poll() != None: o processo já terminou sozinho
            conferir(False, descricao + ": o engine terminou antes do kill")
            continue
        os.kill(processo.pid, signal.SIGKILL)  # > o mesmo que "kill -9" no terminal
        processo.wait()
        # > returncode negativo = processo morto por um sinal; -9 = -SIGKILL. Outro valor
        # > significaria que o engine saiu sozinho.
        if processo.returncode != -signal.SIGKILL:
            conferir(False, descricao + f": código de saída inesperado {processo.returncode}")
            continue

        resultado_verify = rodar_engine("verify", "--data-dir", pasta)
        if resultado_verify.returncode != 0:
            conferir(False, descricao + ": verify acusou corrupção")
            continue
        estado = estado_do_store(pasta)
        if estado is None:
            conferir(False, descricao + ": o store não abriu depois do crash")
            continue
        passou, explicacao = estado_e_prefixo_valido(carga, workload, saida_parcial, estado)
        conferir(passou, f"{descricao}: {explicacao}")


# ============================== 6. INTEGRIDADE DO ARQUIVO ==============================

def testar_integridade(pasta_trabalho):
    print("== integridade e recuperação do arquivo")
    pasta = os.path.join(pasta_trabalho, "cortado")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "cortado.jsonl")
    gerar(workload, ops=1000, keys=100000, dist="sequential", mix="put=100", seed=21)
    rodar_workload(pasta, workload, os.devnull)
    primeiros_999 = os.path.join(pasta_trabalho, "cortado-999.jsonl")
    with open(workload) as f:
        linhas = f.readlines()
    with open(primeiros_999, "w") as f:
        f.writelines(linhas[:999])
    estado_esperado = oraculo_depois_de(primeiros_999).dados

    # Último registro cortado (simula um crash no meio da escrita).
    os.truncate(log, os.path.getsize(log) - 5)
    resultado_verify = rodar_engine("verify", "--data-dir", pasta)
    conferir(resultado_verify.returncode == 0 and "ok_recoverable" in resultado_verify.stdout,
              "verify: último registro cortado = recuperável (exit 0)")
    conferir(estado_do_store(pasta) == estado_esperado, "final cortado: só o último PUT se perde")
    conferir('"status": "ok"' in rodar_engine("verify", "--data-dir", pasta).stdout,
              "depois do run, verify = ok (o run cortou o pedaço incompleto)")

    # Fim só com zeros (queda de energia com o arquivo já aumentado).
    with open(log, "ab") as f:
        f.write(bytes(4096))
    resultado_verify = rodar_engine("verify", "--data-dir", pasta)
    conferir("ok_recoverable" in resultado_verify.stdout and estado_do_store(pasta) == estado_esperado,
              "final só com zeros é tratado como crash e descartado")

    # Lixo aleatório no fim: não é rastro de crash, é corrupção.
    with open(log, "rb") as f:
        antes_do_lixo = f.read()
    with open(log, "ab") as f:
        f.write(random.Random(1).randbytes(3000))
    resultado_verify = rodar_engine("verify", "--data-dir", pasta)
    conferir(resultado_verify.returncode == 1 and '"corrupted"' in resultado_verify.stdout,
              "verify: lixo aleatório no fim = corrompido (exit 1)")
    execucao = rodar_engine("run", "--data-dir", pasta, "--input", "-", "--output", os.devnull,
                            entrada=LINHA_SCAN_TUDO)
    conferir(execucao.returncode == 3 and "refusing to open" in execucao.stderr,
              "run se recusa a abrir store corrompido (exit 3)")
    reparo = rodar_engine("verify", "--data-dir", pasta, "--repair")
    with open(log, "rb") as f:
        depois_do_reparo = f.read()
    conferir(reparo.returncode == 0 and depois_do_reparo == antes_do_lixo and
              estado_do_store(pasta) == estado_esperado,
              "verify --repair corta o lixo e o store volta a abrir")

    # 1 bit trocado no último registro (completo).
    trocar_um_bit(log, os.path.getsize(log) - 1)
    resultado_verify = rodar_engine("verify", "--data-dir", pasta)
    conferir(resultado_verify.returncode == 1 and "value CRC mismatch" in resultado_verify.stdout,
              "verify detecta 1 bit trocado no último registro")

    # 1 bit trocado no meio do arquivo.
    pasta = os.path.join(pasta_trabalho, "meio")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "meio.jsonl")
    gerar(workload, ops=1000, keys=100000, dist="sequential", mix="put=100", seed=22)
    rodar_workload(pasta, workload, os.devnull)
    trocar_um_bit(log, os.path.getsize(log) // 2)
    resultado_verify = rodar_engine("verify", "--data-dir", pasta)
    conferir(resultado_verify.returncode == 1 and '"corrupted"' in resultado_verify.stdout,
              "verify detecta 1 bit trocado no meio (exit 1)")
    execucao = rodar_engine("run", "--data-dir", pasta, "--input", "-", "--output", os.devnull,
                            entrada=LINHA_SCAN_TUDO)
    conferir(execucao.returncode == 3 and "refusing to open" in execucao.stderr,
              "run se recusa a abrir log corrompido no meio (exit 3)")


    # VERIFY (a operação do protocolo) com o engine aberto: um bit é trocado no arquivo
    # depois que o engine já leu tudo; o VERIFY tem de perceber.
    # > O engine fica esperando a entrada pelo pipe. Enquanto isso, o "disco" é estragado
    # > por fora; só então a linha do VERIFY é enviada.
    pasta = os.path.join(pasta_trabalho, "verify-aberto")
    log = os.path.join(pasta, "store.log")
    workload = os.path.join(pasta_trabalho, "verify-aberto.jsonl")
    gerar(workload, ops=200, keys=1000, dist="sequential", mix="put=100", value_size=100, seed=23)
    rodar_workload(pasta, workload, os.devnull)
    processo = subprocess.Popen([ENGINE, "run", "--data-dir", pasta, "--input", "-", "--output", "-"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.5)  # > tempo para o engine abrir o store
    trocar_um_bit(log, os.path.getsize(log) - 10)
    saida, _ = processo.communicate('{"id":1,"op":"verify"}\n{"id":2,"op":"get","key":0}\n', timeout=60)
    linhas = [json.loads(linha) for linha in saida.splitlines()]
    conferir(processo.returncode == 0 and len(linhas) == 2 and linhas[0]["status"] == "error" and
             "CRC" in linhas[0].get("message", "") and linhas[1]["status"] == "ok",
             "operação VERIFY detecta 1 bit trocado com o engine aberto (resposta error + message)")


# ============================== 7. VARREDURA EXAUSTIVA ==============================

def testar_varredura_exaustiva(pasta_trabalho):
    # > Num store pequeno (40 operações), testa TODOS os casos possíveis:
    # >   a) o log cortado em cada tamanho possível (crash parando em qualquer byte):
    # >      o engine tem que abrir, e o estado tem que ser exatamente o dos registros
    # >      completos que sobraram;
    # >   b) 1 bit trocado em cada byte do log: o verify tem que acusar corrupção
    # >      (exit 1) e o run tem que se recusar a abrir (exit 3).
    valores = ["", "a", 'texto com "aspas" e \\barra', "acentuação ção 😀", "x" * 300, "\u0001\u0002\n\t"]
    operacoes = []
    for i in range(40):
        chave = i % 9
        if i % 7 == 6:
            operacoes.append({"id": i, "op": "delete", "key": chave})
        else:
            operacoes.append({"id": i, "op": "put", "key": chave, "value": valores[i % len(valores)] + str(i)})
    texto_workload = "".join(json.dumps(op, ensure_ascii=False) + "\n" for op in operacoes)

    pasta_base = os.path.join(pasta_trabalho, "varredura-base")
    resultado = rodar_engine("run", "--data-dir", pasta_base, "--input", "-", "--output", os.devnull,
                             entrada=texto_workload)
    if resultado.returncode != 0:
        conferir(False, "varredura: o run que cria o log de base falhou")
        return
    with open(os.path.join(pasta_base, "store.log"), "rb") as f:
        log = f.read()

    # Estado esperado depois de cada quantidade de registros completos.
    # > Cada operação que muda o store (put, ou delete de chave existente) vira 1 registro.
    oraculo = Oraculo()
    estados_por_registros = [{}]
    for operacao in operacoes:
        antes = dict(oraculo.dados)
        oraculo.aplicar(json.dumps(operacao))
        if oraculo.dados != antes or operacao["op"] == "put":
            estados_por_registros.append(dict(oraculo.dados))

    # Onde termina cada registro no arquivo (o tamanho do valor fica nos bytes 13-16 do cabeçalho).
    fins_dos_registros = []
    posicao = 16
    while posicao < len(log):
        posicao += 21 + int.from_bytes(log[posicao + 13:posicao + 17], "little")
        fins_dos_registros.append(posicao)

    if len(fins_dos_registros) != len(estados_por_registros) - 1:
        conferir(False, "varredura: o log não tem um registro por operação que escreve")
        return

    problemas = 0

    pasta = os.path.join(pasta_trabalho, "varredura")
    for tamanho in range(16, len(log) + 1):
        shutil.rmtree(pasta, ignore_errors=True)
        os.makedirs(pasta)
        with open(os.path.join(pasta, "store.log"), "wb") as f:
            f.write(log[:tamanho])
        registros_completos = sum(1 for fim in fins_dos_registros if fim <= tamanho)
        if estado_do_store(pasta) != estados_por_registros[registros_completos]:
            problemas += 1
            print(f"         corte em {tamanho} bytes: estado errado")

    for posicao in range(len(log)):
        shutil.rmtree(pasta, ignore_errors=True)
        os.makedirs(pasta)
        dados = bytearray(log)
        dados[posicao] ^= 0x10
        with open(os.path.join(pasta, "store.log"), "wb") as f:
            f.write(dados)
        codigo_verify = rodar_engine("verify", "--data-dir", pasta).returncode
        codigo_run = rodar_engine("run", "--data-dir", pasta, "--input", "-", "--output", os.devnull,
                                  entrada=LINHA_SCAN_TUDO).returncode
        if codigo_verify != 1 or codigo_run != 3:
            problemas += 1
            print(f"         bit trocado no byte {posicao}: verify={codigo_verify}, run={codigo_run}")

    conferir(problemas == 0, f"log cortado em cada um dos {len(log) - 15} tamanhos possíveis e 1 bit trocado "
                              f"em cada um dos {len(log)} bytes ({len(fins_dos_registros)} registros)")


# ============================== 8. CONCORRÊNCIA ==============================

def testar_concorrencia(pasta_trabalho):
    print("== concorrência")
    pasta = os.path.join(pasta_trabalho, "trava")
    rodar_engine("init", "--data-dir", pasta)
    # > O primeiro engine fica parado esperando a entrada (que nunca chega) e, enquanto
    # > isso, segura a trava do store.log.
    primeiro = subprocess.Popen([ENGINE, "run", "--data-dir", pasta, "--input", "-", "--output", os.devnull],
                                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    segundo = rodar_engine("run", "--data-dir", pasta, "--input", "-", "--output", os.devnull,
                           entrada=LINHA_SCAN_TUDO)
    primeiro.stdin.close()  # > fim da entrada: o primeiro engine termina normalmente
    primeiro.wait()
    conferir(segundo.returncode == 3 and "already in use" in segundo.stderr,
              "segundo processo na mesma pasta é recusado")


# ============================== 9. CONTRATO DA ENTREGA (run.sh) ==============================

def testar_contrato_run_sh(pasta_trabalho):
    print("== contrato do run.sh")
    # > Reproduz a validação pública do guia de submissão: dois processos separados,
    # > a mesma pasta de dados, caminhos relativos ao diretório atual e uma pasta de
    # > dados que ainda não existe (o run.sh tem de criá-la).
    diretorio_atual = os.path.join(pasta_trabalho, "contrato")
    os.makedirs(diretorio_atual)
    setup = [
        {"id": 1, "op": "put", "key": 10, "value": "dez"},
        {"id": 2, "op": "put", "key": 20, "value": "vinte"},
        {"id": 3, "op": "put", "key": 30, "value": "trinta"},
        {"id": 4, "op": "put", "key": 20, "value": "vinte (novo)"},
        {"id": 5, "op": "delete", "key": 30},
        {"id": 6, "op": "delete", "key": 99},
        {"id": 7, "op": "get", "key": 10},
        {"id": 8, "op": "fly", "key": 1},
        {"id": 9, "op": "verify"},
    ]
    restart = [
        {"id": 101, "op": "get", "key": 10},
        {"id": 102, "op": "get", "key": 20},
        {"id": 103, "op": "get", "key": 30},
        {"id": 104, "op": "verify"},
    ]
    for nome, operacoes in (("setup.jsonl", setup), ("restart.jsonl", restart)):
        with open(os.path.join(diretorio_atual, nome), "w", encoding="utf-8") as f:
            for operacao in operacoes:
                f.write(json.dumps(operacao, ensure_ascii=False) + "\n")

    def rodar_run_sh(entrada, saida):
        return subprocess.run([RUN_SH, "--data-dir", "./dados/publica", "--input", entrada, "--output", saida],
                              cwd=diretorio_atual, capture_output=True, text=True, timeout=600)

    primeiro = rodar_run_sh("setup.jsonl", "setup-results.jsonl")
    respostas_setup = ler_respostas(os.path.join(diretorio_atual, "setup-results.jsonl")) \
        if primeiro.returncode == 0 else None
    esperadas_setup = [
        {"id": 1, "status": "ok"}, {"id": 2, "status": "ok"}, {"id": 3, "status": "ok"},
        {"id": 4, "status": "ok"}, {"id": 5, "status": "ok"}, {"id": 6, "status": "not_found"},
        {"id": 7, "status": "ok", "value": "dez"}, {"id": 8, "status": "error"}, {"id": 9, "status": "ok"},
    ]
    conferir(respostas_setup is not None and respostas_iguais(esperadas_setup, respostas_setup),
             "./run.sh com caminhos relativos cria a pasta de dados e responde certo (inclusive VERIFY)")
    conferir(respostas_setup is not None and respostas_setup[7].get("message") == "unknown op 'fly'",
             "erro traz o campo \"message\" com a descrição")

    segundo = rodar_run_sh("restart.jsonl", "restart-results.jsonl")
    respostas_restart = ler_respostas(os.path.join(diretorio_atual, "restart-results.jsonl")) \
        if segundo.returncode == 0 else None
    esperadas_restart = [
        {"id": 101, "status": "ok", "value": "dez"}, {"id": 102, "status": "ok", "value": "vinte (novo)"},
        {"id": 103, "status": "not_found"}, {"id": 104, "status": "ok"},
    ]
    conferir(respostas_restart is not None and respostas_iguais(esperadas_restart, respostas_restart),
             "segundo processo na mesma pasta enxerga os dados do primeiro")


# ============================== MAIN ==============================

def main():
    parser = argparse.ArgumentParser(description="Bateria de testes do engine.")
    parser.add_argument("--rapido", action="store_true", help="versão mais curta")
    args = parser.parse_args()
    n = 5000 if args.rapido else 30000
    quantidade_crashes = 4 if args.rapido else 12

    compilar_engine_se_preciso()
    pasta_trabalho = tempfile.mkdtemp(prefix="ed2-testes-")  # > pasta temporária, apagada no fim
    try:
        testar_crc(pasta_trabalho)
        testar_correcao(pasta_trabalho, n)
        testar_persistencia(pasta_trabalho, n)
        testar_valores_grandes(pasta_trabalho, n)
        testar_crash(pasta_trabalho, quantidade_crashes)
        testar_integridade(pasta_trabalho)
        testar_varredura_exaustiva(pasta_trabalho)
        testar_concorrencia(pasta_trabalho)
        testar_contrato_run_sh(pasta_trabalho)
    finally:
        shutil.rmtree(pasta_trabalho, ignore_errors=True)

    print()
    print(f"resultado: {total_ok} ok, {total_falhas} falha(s)")
    sys.exit(0 if total_falhas == 0 else 1)


if __name__ == "__main__":
    main()
