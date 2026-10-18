# ed2-storage-engine

Storage engine chave-valor persistente em C++ (PUT/GET/DELETE/SCAN), com verificação de integridade, recuperação após crash e índices adaptativos. Trabalho de Estrutura de Dados 2 — UFRRJ 2026/2.

> **Adaptive Storage Engine Challenge**

---

## 📌 Visão geral

Um programa que **guarda, recupera, remove e consulta pares `(chave, valor)` em disco**:

- chave: `uint64` · valor: tamanho variável
- `PUT` numa chave existente **substitui** o valor
- os dados sobrevivem a encerramento, reinício e **crash**
- os datasets podem ser **maiores que a RAM** disponível (na Etapa 1 os valores ficam só no disco, mas o índice ainda fica todo na RAM: cerca de 70 bytes por chave)
- ❌ proibido usar SQLite, RocksDB, LevelDB ou similares como armazenamento
- ✅ bibliotecas de propósito geral são permitidas (ex.: JSON)

| Entrega | Tema | Peso | Data | Status |
|---|---|---|---|---|
| 1 | Persistent Storage Engine | 25% | 20 ou 22/10 | ✅ implementada |
| 2 | Indexed Storage Engine | 30% | a definir | ⏳ não iniciada |
| 3 | Adaptive Storage Engine | 45% | a definir | ⏳ não iniciada |

**Correção é pré-requisito para desempenho**: resposta errada num workload = zero de desempenho naquele workload.

---

## 🧱 Arquitetura planejada

| Etapa | Arquitetura |
|---|---|
| 1 | **Log append-only** com CRC por registro + **índice hash em RAM** (estilo Bitcask) |
| 2 | Log vira **WAL** de uma **LSM Tree**: memtable ordenada → arquivos ordenados em disco (SSTables) com índice esparso → `SCAN` |
| 3 | Bloom filters, cache adaptativo, compactação, compressão, ajustes dinâmicos por workload |

Por que esse caminho: é a forma mais simples de ser robusto a crash (nunca sobrescrevemos dados) e cada etapa reaproveita a anterior.

---

## 💻 Interface (CLI)

```bash
/engine init     --data-dir /data
/engine run      --data-dir /data --input /input/workload.jsonl --output /output/results.jsonl
/engine verify   --data-dir /data
/engine describe
```

Protocolo em **JSON Lines** (um objeto por linha, UTF-8). Cada resposta repete o `id` da operação.

```jsonl
{"id": 1, "op": "put", "key": 91, "value": "abc"}
{"id": 2, "op": "get", "key": 91}
{"id": 3, "op": "delete", "key": 91}
{"id": 4, "op": "scan", "start": 0, "end": 100}
```

```jsonl
{"id": 1, "status": "ok"}
{"id": 2, "status": "ok", "value": "abc"}
{"id": 3, "status": "ok"}
{"id": 4, "status": "ok", "records": [{"key": 91, "value": "abc"}]}
{"id": 10, "status": "not_found"}
```

`SCAN`: intervalo inclusivo (`start <= key <= end`), estritamente ordenado por chave, sem duplicatas.

---

## ✅ Checklist

### Etapa 0 — Setup

- [ ] Criar repositório e adicionar os 3 membros
- [x] Estrutura de pastas (`src/`, `include/`, `tests/`, `tools/`, `docs/`, `bench/`)
- [x] `CMakeLists.txt` compilando com `-O2 -Wall -Wextra`
- [x] Incluir lib de JSON (`nlohmann/json`, header único)
- [x] `.gitignore` (build/, dados de teste, resultados)
- [ ] Definir padrão de código e divisão de tarefas no grupo
- [ ] Acompanhar publicações da disciplina (ED2Bench, JSON Schema, Docker, limites de recursos, datas)

### Etapa 1 — Persistent Storage Engine (25%)

**Formato em disco**
- [x] Definir layout do registro: `[CRC cabeçalho | tipo (PUT/DEL) | chave u64 | tam. valor u32 | CRC valor | valor]`
- [x] Cabeçalho do arquivo (magic number + versão) criado no `init`
- [x] Implementar CRC32

**Operações**
- [x] `PUT(key, value)` — append no log + atualiza índice
- [x] `GET(key)` — busca no índice → lê valor do disco
- [x] `DELETE(key)` — grava *tombstone* + remove do índice
- [x] Valores de tamanho variável (incluindo valores grandes)
- [x] `not_found` para chave inexistente/removida

**Persistência e recuperação**
- [x] Ao abrir: reler o log e reconstruir o índice hash
- [x] Política de `fsync` definida e documentada (quando garantimos durabilidade)
- [x] Recuperação: registro final incompleto (crash) é truncado; registro completo com CRC errado é corrupção (`run` recusa, `verify --repair` corta)
- [x] Comando `verify`: percorrer o log validando CRC e estrutura, reportar problemas

**CLI**
- [x] `init`, `run`, `verify`, `describe`
- [x] Parser JSONL de entrada + escrita JSONL de saída
- [x] Tratamento de erros (linha malformada, op desconhecida)

**Testes**
- [x] Gerador de workloads (seed, nº de ops, distribuição uniforme / sequencial / Zipf)
- [x] Oracle independente (`tools/oracle.py`, dicionário em Python) para comparar respostas
- [x] Teste de persistência: rodar → encerrar → reabrir → conferir
- [x] Teste de crash: matar o processo (`kill -9`) no meio / corromper fim do arquivo → reabrir → conferir
- [x] Teste com valores grandes e muitas sobrescritas

**Documentação e experimentos**
- [x] `docs/etapa1.tex`: arquitetura, formato do registro, justificativa das escolhas, limitações
- [x] Medições: throughput de PUT/GET, tamanho em disco, uso de memória
- [x] Discutir limitação conhecida: índice inteiro em RAM e log crescendo sem compactação

### Etapa 2 — Indexed Storage Engine (30%)

- [ ] `SCAN(start, end)` ordenado, inclusivo, sem duplicatas
- [ ] Memtable ordenada em RAM (limite de tamanho configurável)
- [ ] Flush da memtable para arquivo ordenado imutável (SSTable)
- [ ] Índice esparso por bloco em cada SSTable (busca binária)
- [ ] Log vira WAL: descartar trecho já persistido após flush
- [ ] Manifesto: lista de SSTables ativas, atualizado de forma atômica (escreve temp + `rename`)
- [ ] `GET` consultando memtable → SSTables (mais nova → mais antiga)
- [ ] Tombstones respeitados em `GET` e `SCAN` (merge de múltiplas fontes)
- [ ] Compactação básica (merge de SSTables — intercalação de N caminhos, Aula 5)
- [ ] Funcionar com dataset maior que a RAM
- [ ] `verify` cobrindo SSTables e manifesto
- [ ] Testes de SCAN (intervalos vazios, extremos, `start == end`, após deletes)
- [ ] Recuperação após crash durante flush / compactação
- [ ] Experimentos: GET pontual vs. SCAN curto/longo; comparar com a Etapa 1
- [ ] `docs/etapa2.md`: por que LSM (e alternativas: B+ Tree, hashing extensível)

### Etapa 3 — Adaptive Storage Engine (45%)

- [ ] Coletar estatísticas do workload (proporção leitura/escrita, tamanho de scans, skew)
- [ ] Bloom filter por SSTable (evitar leituras desnecessárias em GET)
- [ ] Cache de blocos com política adaptativa (LRU / ARC / etc.)
- [ ] Estratégia de compactação ajustável (leveled vs. tiered) conforme workload
- [ ] Compressão de blocos (ex.: Huffman da Aula 10 ou lib geral)
- [ ] Prefetch em scans sequenciais
- [ ] Respeitar limites de memória e disco (pressão de armazenamento)
- [ ] (opcional) Paralelismo em flush/compactação
- [ ] Bateria de experimentos: uniforme, sequencial, reversa, Zipf, hotspot, clustered, valores grandes, mudança de fase, pouca memória, crash
- [ ] Mostrar a evolução do engine com gráficos (Etapa 1 → 2 → 3)
- [ ] `docs/etapa3.md` + seção **AI-Assisted Engineering**

---

## 📁 Estrutura do repositório

```
ed2-storage-engine/
├── CMakeLists.txt
├── include/        # headers
├── src/            # engine + CLI
├── third_party/    # nlohmann/json (header único)
├── tests/          # testes de correção, persistência e crash
├── tools/          # gerador de workload, oracle
├── bench/          # scripts de benchmark e resultados
└── docs/           # documentação de cada etapa
```

## 🔧 Build e uso

Pré-requisitos: Linux, `cmake` ≥ 3.10 e `g++` com C++17 (GCC 9 ou mais novo), `python3` para os testes, `matplotlib` para os gráficos dos experimentos, `latexmk`/`pdflatex` para o relatório e, opcionalmente, Docker.

```bash
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
./build/engine describe

./build/engine init   --data-dir data
./build/engine run    --data-dir data --input tests/data/basic.jsonl --output saida.jsonl
./build/engine verify --data-dir data
```

Opções:

- `run --sync MODO`: quando chamar `fdatasync` (proteção contra queda de energia). `everysec` (padrão, no máximo a cada 1 s), `always` (toda escrita), `end` (só no fim do run) ou um número N (a cada N escritas). Contra `kill -9` os dados já estão seguros em todos os modos.
- `verify --repair`: corta o log no último registro válido (só para corrupção real; o final cortado por crash é recuperado sozinho pelo `run`).
- `init --force`: apaga e recria o store.

Códigos de saída: `0` ok · `1` `verify` encontrou corrupção · `2` uso incorreto · `3` erro de execução.

Docker (imagem Linux amd64 com o executável em `/engine`, como sugerido no enunciado):

```bash
docker build --platform linux/amd64 -t ed2-engine .
docker run --rm -v "$PWD/data:/data" -v "$PWD/io:/io" ed2-engine \
    /engine run --data-dir /data --input /io/workload.jsonl --output /io/results.jsonl
```

Também funciona sem o `/engine` (`... ed2-engine run --data-dir ...`) e com `docker exec`.

## 🧪 Testes e experimentos

```bash
./tests/run_tests.sh                 # correção, persistência, crash (kill -9), corrupção
python3 tests/recovery_sweep.py      # corte do log em cada byte e 1 bit trocado em cada byte
python3 bench/run_bench.py           # experimentos -> bench/results/*.csv e docs/figures/*.pdf
python3 bench/run_bench.py --plots-only  # só refaz os gráficos a partir dos CSVs (precisa de matplotlib)
cd docs && latexmk -pdf etapa1.tex   # relatório da Etapa 1
```

Ferramentas: `tools/gen_workload.py` (gerador com seed e distribuições uniforme, sequencial, reversa, Zipf, hotspot, clustered), `tools/oracle.py` (oracle independente em Python), `tools/compare.py` (compara respostas) e `tools/crash_check.py` (confere o estado após um crash).

## 👥 Grupo

- Beatriz Fernandes Gama de Lima
- Samara Sena Cocivera de Léo
- Yago Welsing Rodrigues Pereira

## 📄 License

MIT License — do whatever you want, just don't blame us if you `DELETE` a key and it rises from the tombstone. (Actually, do blame us. That's not a zombie, that's a bug. Open an issue.)
