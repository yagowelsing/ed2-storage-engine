#!/usr/bin/env python3
# gerador.py
# Gera workloads (arquivos de operações em JSON Lines), reprodutíveis pela seed.
#
#   python3 tests/gerador.py --ops 100000 --keys 10000 --dist zipf --mix put=50,get=40,delete=5,scan=5 --seed 1
#   python3 tests/gerador.py --ops 50000 --dist sequential --mix put=100 --value-size 1024 --out carga.jsonl
#
# Distribuições de chave: uniform, sequential, reverse, zipf, hotspot, clustered.

# > ============================== O QUE ESTE SCRIPT FAZ ==============================
# > Escreve uma operação por linha, por exemplo:
# >   {"id":1,"op":"put","key":91,"value":"1:abc"}
# >   {"id":2,"op":"get","key":91}
# > Tudo é sorteado com um gerador de números pseudoaleatórios iniciado pela --seed.
# > Mesma seed + mesmos parâmetros = exatamente o mesmo arquivo, byte a byte. É isso que
# > torna os testes e os experimentos reproduzíveis.
# >
# > As distribuições dizem COMO as chaves são escolhidas (o enunciado cita todas elas):
# >   uniform    -> qualquer chave com a mesma chance
# >   sequential -> 0, 1, 2, 3, ... (e recomeça)
# >   reverse    -> N-1, N-2, ..., 0 (e recomeça)
# >   zipf       -> poucas chaves muito acessadas, muitas chaves pouco acessadas
# >   hotspot    -> 90% dos acessos caem em 10% das chaves
# >   clustered  -> rajadas de 8 a 64 acessos a chaves vizinhas

import argparse
import bisect
import json
import random
import sys

# Caracteres "difíceis" para testar o escape de JSON (aspas, barra, controle, acentos, emoji).
CARACTERES_ESPECIAIS = '"\\\n\t\r\b\f\x01\x1f/éçãü€😀'
ALFABETO = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


class SorteadorDeChaves:
    """Sorteia o próximo índice de chave (de 0 a total_chaves-1) conforme a distribuição."""

    # > Uma classe aqui só serve para guardar o "estado" entre um sorteio e outro: o
    # > contador do sequential/reverse, a tabela da Zipf e a rajada atual do clustered.

    def __init__(self, distribuicao, total_chaves, gerador_aleatorio, expoente_zipf):
        self.distribuicao = distribuicao
        self.total_chaves = total_chaves
        self.aleatorio = gerador_aleatorio
        self.expoente_zipf = expoente_zipf
        self.contador = 0             # > quantas chaves já foram sorteadas (sequential/reverse)
        self.acumulada_zipf = None    # > montada só no primeiro sorteio (veja proximo_indice)
        self.permutacao_zipf = None   # > idem
        self.rajada_inicio = 0        # > clustered: primeira chave da rajada atual
        self.rajada_tamanho = 0       # > clustered: tamanho da rajada atual
        self.rajada_posicao = 0       # > clustered: quantas chaves da rajada já saíram

    def proximo_indice(self):
        n = self.total_chaves
        aleatorio = self.aleatorio

        if self.distribuicao == "uniform":
            return aleatorio.randrange(n)  # > inteiro de 0 a n-1, todos com a mesma chance

        if self.distribuicao == "sequential":
            indice = self.contador % n
            self.contador += 1
            return indice

        if self.distribuicao == "reverse":
            indice = n - 1 - self.contador % n
            self.contador += 1
            return indice

        if self.distribuicao == "zipf":
            # > Na Zipf, a chave de "posição" r no ranking tem peso 1 / r^s. Para sortear
            # > com esses pesos, montamos a soma acumulada dos pesos uma vez e, a cada
            # > sorteio, buscamos (busca binária) onde cai um número aleatório entre 0 e
            # > o total. As posições são embaralhadas para que as chaves mais populares
            # > não sejam justamente 0, 1, 2...
            if self.acumulada_zipf is None:
                pesos = [1.0 / (posicao ** self.expoente_zipf) for posicao in range(1, n + 1)]
                self.acumulada_zipf = []
                soma = 0.0
                for peso in pesos:
                    soma += peso
                    self.acumulada_zipf.append(soma)
                self.permutacao_zipf = list(range(n))
                aleatorio.shuffle(self.permutacao_zipf)
            total = self.acumulada_zipf[-1]
            posicao = bisect.bisect_left(self.acumulada_zipf, aleatorio.random() * total)
            return self.permutacao_zipf[min(posicao, n - 1)]

        if self.distribuicao == "hotspot":
            chaves_quentes = max(1, n // 10)  # > os 10% "quentes"
            if aleatorio.random() < 0.9:
                return aleatorio.randrange(chaves_quentes)
            return aleatorio.randrange(n)

        if self.distribuicao == "clustered":
            # > Quando a rajada atual acaba, sorteia onde começa a próxima e quantas
            # > chaves vizinhas ela terá (8 a 64).
            if self.rajada_posicao == self.rajada_tamanho:
                self.rajada_inicio = aleatorio.randrange(n)
                self.rajada_tamanho = aleatorio.randint(8, 64)
                self.rajada_posicao = 0
            indice = (self.rajada_inicio + self.rajada_posicao) % n
            self.rajada_posicao += 1
            return indice


def ler_mistura(texto):
    """Converte "put=50,get=40" em {"put": 50.0, "get": 40.0}."""
    mistura = {}
    for parte in texto.split(","):
        nome, peso = parte.split("=")
        if nome not in ("put", "get", "delete", "scan", "verify"):
            raise SystemExit(f"op desconhecida no --mix: {nome}")
        mistura[nome] = float(peso)
    return mistura


def main():
    parser = argparse.ArgumentParser(description="Gerador de workloads em JSON Lines.")
    parser.add_argument("--ops", type=int, default=10000, help="número de operações")
    parser.add_argument("--keys", type=int, default=1000, help="quantas chaves diferentes podem aparecer")
    parser.add_argument("--key-base", type=int, default=0, help="menor chave gerada")
    parser.add_argument("--key-stride", type=int, default=1, help="espaçamento entre chaves (chaves esparsas)")
    parser.add_argument("--dist", default="uniform", help="distribuição das chaves",
                        choices=["uniform", "sequential", "reverse", "zipf", "hotspot", "clustered"])
    parser.add_argument("--zipf-s", type=float, default=1.1, help="expoente da Zipf")
    parser.add_argument("--mix", default="put=50,get=40,delete=5,scan=5", help="proporção de cada operação")
    parser.add_argument("--value-size", default="8-64", help="tamanho do valor: N ou MIN-MAX")
    parser.add_argument("--fancy", type=float, default=0.0, help="fração de valores com caracteres especiais")
    parser.add_argument("--scan-len", type=int, default=100, help="largura máxima do intervalo de um scan")
    parser.add_argument("--seed", type=int, default=42, help="semente do sorteio")
    parser.add_argument("--start-id", type=int, default=1, help="id da primeira operação")
    parser.add_argument("--out", default="-", help="arquivo de saída (- = tela)")
    args = parser.parse_args()

    aleatorio = random.Random(args.seed)  # > gerador próprio, iniciado pela seed

    # > "--value-size 100" vira mínimo = máximo = 100; "--value-size 0-300" vira 0 e 300.
    texto_minimo, _, texto_maximo = args.value_size.partition("-")
    tamanho_minimo = int(texto_minimo)
    tamanho_maximo = int(texto_maximo) if texto_maximo else tamanho_minimo

    mistura = ler_mistura(args.mix)
    nomes_operacoes = list(mistura)
    pesos_operacoes = list(mistura.values())
    sorteador = SorteadorDeChaves(args.dist, args.keys, aleatorio, args.zipf_s)

    def proxima_chave():
        # > Converte o índice sorteado (0..keys-1) na chave real: base + índice * espaçamento.
        return args.key_base + sorteador.proximo_indice() * args.key_stride

    # > Um texto aleatório grande, sorteado uma vez só. Cada valor é um pedaço dele:
    # > recortar um pedaço é muito mais rápido do que sortear caractere por caractere.
    texto_base = "".join(aleatorio.choice(ALFABETO) for _ in range(max(4096, 2 * tamanho_maximo)))

    def gerar_valor(id_operacao):
        tamanho = aleatorio.randint(tamanho_minimo, tamanho_maximo)
        inicio = aleatorio.randrange(len(texto_base) - tamanho + 1)
        # > O id no começo deixa cada valor diferente dos outros: se o engine devolver um
        # > valor antigo ou de outra chave, a comparação com o oráculo percebe.
        valor = (f"{id_operacao}:" + texto_base[inicio:inicio + tamanho])[:tamanho]
        if args.fancy and tamanho > 0 and aleatorio.random() < args.fancy:
            posicao = aleatorio.randrange(tamanho)
            valor = valor[:posicao] + aleatorio.choice(CARACTERES_ESPECIAIS) + valor[posicao + 1:]
        return valor

    saida = sys.stdout if args.out == "-" else open(args.out, "w", encoding="utf-8")
    for id_operacao in range(args.start_id, args.start_id + args.ops):
        # > Sorteia qual operação será, respeitando os pesos do --mix.
        operacao = aleatorio.choices(nomes_operacoes, pesos_operacoes)[0]
        # > A ordem dos sorteios importa para a reprodutibilidade: a chave é sorteada
        # > antes do valor.
        if operacao == "put":
            chave = proxima_chave()
            registro = {"id": id_operacao, "op": "put", "key": chave, "value": gerar_valor(id_operacao)}
        elif operacao == "verify":
            registro = {"id": id_operacao, "op": "verify"}  # > não sorteia chave
        elif operacao == "scan":
            inicio = proxima_chave()
            registro = {"id": id_operacao, "op": "scan", "start": inicio,
                        "end": inicio + aleatorio.randrange(args.scan_len)}
        else:
            registro = {"id": id_operacao, "op": operacao, "key": proxima_chave()}
        # > ensure_ascii=False mantém acentos e emojis como UTF-8; separators tira os espaços.
        saida.write(json.dumps(registro, ensure_ascii=False, separators=(",", ":")) + "\n")
    if saida is not sys.stdout:
        saida.close()


if __name__ == "__main__":
    main()
