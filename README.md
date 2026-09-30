# ed2-storage-engine

Storage engine chave-valor persistente em C++ (PUT/GET/DELETE/SCAN), com verificação de integridade, recuperação após crash e índices adaptativos. Trabalho de Estrutura de Dados 2 — UFRRJ 2026/2.

> **Adaptive Storage Engine Challenge**

---

## 📌 Visão geral

Um programa que **guarda, recupera, remove e consulta pares `(chave, valor)` em disco**:

- chave: `uint64` · valor: tamanho variável
- `PUT` numa chave existente **substitui** o valor
- os dados sobrevivem a encerramento, reinício e **crash**
- os datasets podem ser **maiores que a RAM** disponível
- ❌ proibido usar SQLite, RocksDB, LevelDB ou similares como armazenamento
- ✅ bibliotecas de propósito geral são permitidas (ex.: JSON)

| Entrega | Tema | Peso | Data | Status |
|---|---|---|---|---|
| 1 | Persistent Storage Engine | 25% | a definir | 🚧 em andamento |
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
- [ ] Estrutura de pastas (`src/`, `include/`, `tests/`, `tools/`, `docs/`, `bench/`)
- [ ] `CMakeLists.txt` compilando com `-O2 -Wall -Wextra`
- [ ] Incluir lib de JSON (`nlohmann/json`, header único)
- [ ] `.gitignore` (build/, dados de teste, resultados)
- [ ] Definir padrão de código e divisão de tarefas no grupo
- [ ] Acompanhar publicações da disciplina (ED2Bench, JSON Schema, Docker, limites de recursos, datas)

### Etapa 1 — Persistent Storage Engine (25%)

**Formato em disco**
- [ ] Definir layout do registro: `[CRC32 | tipo (PUT/DEL) | chave u64 | tam. valor u32 | valor]`
- [ ] Cabeçalho do arquivo (magic number + versão) criado no `init`
- [ ] Implementar CRC32

**Operações**
- [ ] `PUT(key, value)` — append no log + atualiza índice
- [ ] `GET(key)` — busca no índice → lê valor do disco
- [ ] `DELETE(key)` — grava *tombstone* + remove do índice
- [ ] Valores de tamanho variável (incluindo valores grandes)
- [ ] `not_found` para chave inexistente/removida

**Persistência e recuperação**
- [ ] Ao abrir: reler o log e reconstruir o índice hash
- [ ] Política de `fsync` definida e documentada (quando garantimos durabilidade)
- [ ] Recuperação: detectar registro final incompleto/corrompido (CRC) e truncar
- [ ] Comando `verify`: percorrer o log validando CRC e estrutura, reportar problemas

**CLI**
- [ ] `init`, `run`, `verify`, `describe`
- [ ] Parser JSONL de entrada + escrita JSONL de saída
- [ ] Tratamento de erros (linha malformada, op desconhecida)

**Testes**
- [ ] Gerador de workloads (seed, nº de ops, distribuição uniforme / sequencial / Zipf)
- [ ] Oracle simples (ex.: `std::map` em memória) para comparar respostas
- [ ] Teste de persistência: rodar → encerrar → reabrir → conferir
- [ ] Teste de crash: matar o processo (`kill -9`) no meio / corromper fim do arquivo → reabrir → conferir
- [ ] Teste com valores grandes e muitas sobrescritas

**Documentação e experimentos**
- [ ] `docs/etapa1.md`: arquitetura, formato do registro, justificativa das escolhas, limitações
- [ ] Medições: throughput de PUT/GET, tamanho em disco, uso de memória
- [ ] Discutir limitação conhecida: índice inteiro em RAM e log crescendo sem compactação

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

## 📁 Estrutura do repositório (planejada)

```
ed2-storage-engine/
├── CMakeLists.txt
├── include/        # headers
├── src/            # engine + CLI
├── tests/          # testes de correção, persistência e crash
├── tools/          # gerador de workload, oracle
├── bench/          # scripts de benchmark e resultados
└── docs/           # documentação de cada etapa
```

## 🔧 Build

```bash
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
./build/engine describe
```

## 👥 Grupo

- Beatriz Fernandes Gama de Lima
- Samara Sena Cocivera de Léo
- Yago Welsing Rodrigues Pereira

## 📄 License

MIT License — do whatever you want, just don't blame us if you `DELETE` a key and it rises from the tombstone. (Actually, do blame us. That's not a zombie, that's a bug. Open an issue.)
