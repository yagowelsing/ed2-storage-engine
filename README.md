# ed2-storage-engine

Storage engine chave-valor persistente escrito em C++17, no estilo *Bitcask*: um log em disco onde só se acrescenta no fim, com CRC-32 em cada registro, um índice hash em memória e recuperação automática depois de um crash. Suporta as operações `PUT`, `GET`, `DELETE` e `VERIFY`, recebidas em JSON Lines.

Projeto feito na disciplina de Estrutura de Dados 2, UFRRJ, 2026/2.

## 📌 O que o projeto faz

O engine guarda pares `(chave, valor)` em disco. A chave é um inteiro sem sinal de 64 bits e o valor é um texto de tamanho variável. Um `PUT` numa chave que já existe substitui o valor anterior, e os dados continuam disponíveis depois que o programa termina e é executado de novo com a mesma pasta de dados, inclusive se ele for interrompido no meio (`kill -9`).

Não há banco de dados nem biblioteca de armazenamento por baixo: o formato do arquivo, o índice, a recuperação e a verificação de integridade foram escritos do zero. A única biblioteca de terceiros é a [nlohmann/json](https://github.com/nlohmann/json) 3.11.3, usada só para ler e escrever JSON. Ela é um único arquivo de cabeçalho, já incluído em `src/json.hpp`.

## 🧱 Como funciona

```
            RAM                                   disco (store.log)
  ┌──────────────────────┐        ┌────────┬─────────────┬─────────────┬────────────────┬───────────┐
  │ índice hash          │        │ cabeç. │ PUT 10 alfa │ PUT 20 beta │ PUT 10 alfa-v2 │ DELETE 20 │ → só cresce
  │ 10 → (posição, tam.) ├───────────────────────────────────────────────▶               │           │
  └──────────────────────┘        └────────┴─────────────┴─────────────┴────────────────┴───────────┘
```

A ideia central é a de um **arquivo sequencial com acesso direto por índice**. Toda escrita é **acrescentada no fim** de um único arquivo, o `store.log`, e nada do que já foi gravado é sobrescrito. Na memória fica só um **índice hash** que diz, para cada chave viva, em que posição do arquivo está o valor mais recente e quantos bytes ele tem.

**Escrita.** Um `PUT` monta um registro (cabeçalho de 21 bytes mais o valor), acrescenta esse registro ao fim do log e atualiza o índice com a posição do novo valor. Um `DELETE` acrescenta um registro "lápide" (*tombstone*), sem valor, e tira a chave do índice. Os registros passam por um buffer de 1 MiB antes de irem para o sistema operacional, para não gastar uma chamada de sistema por operação.

**Leitura.** Um `GET` procura a chave no índice e, se ela existe, lê o valor com um único `pread` na posição guardada. Os valores não ficam na RAM: o conjunto de dados pode ser maior que a memória, e o que precisa caber nela é só o índice.

**Índice.** O índice é um `std::unordered_map<uint64_t, posição>`, uma tabela hash com tratamento de colisões por encadeamento. Quando o número de chaves passa o número de compartimentos (fator de carga 1), a tabela dobra e redistribui as chaves, o que mantém a busca em tempo constante na média. Cada chave viva ocupa cerca de 50 bytes de RAM (medido: ~49 MB para 1 milhão de chaves).

**Durabilidade.** Uma resposta só é escrita na saída **depois** que os registros correspondentes foram entregues ao sistema operacional. Por isso, se o processo for morto no meio, toda resposta `ok` já emitida corresponde a um dado que está no `store.log`. Além disso, o engine chama `fdatasync` (que obriga o sistema a gravar fisicamente no disco) no máximo uma vez por segundo e sempre no fim da execução. Numa queda de energia, o pior caso é perder o último segundo de escritas.

**Reabertura.** O índice vive na RAM e se perde quando o programa termina. Ao abrir a pasta de dados, o engine relê o log do começo ao fim, confere o CRC de cada registro e reconstrói o índice: para cada chave vale o último registro, e uma lápide remove a chave.

**Recuperação após crash.** Se o último registro estiver incompleto (o programa morreu no meio de uma escrita), ele é descartado e o arquivo é cortado no fim do último registro válido. Se um registro **completo** estiver com o CRC errado, isso não é rastro de crash, é dano nos dados: o engine se recusa a abrir (código de saída 3) e informa a posição do problema, em vez de responder com dados possivelmente errados.

**Um processo por pasta.** O `store.log` é travado com `flock` enquanto o engine está aberto, então um segundo processo na mesma pasta é recusado e os registros dos dois nunca se misturam.

## 📨 Operações

A entrada e a saída usam JSON Lines: um objeto JSON por linha, em UTF-8. Cada resposta repete o `id` da operação correspondente.

| Operação | Campos | Resposta |
|---|---|---|
| `put` | `key` (inteiro de 0 a 2^64−1), `value` (texto, até 512 MiB) | `ok` |
| `get` | `key` | `ok` com `value`, ou `not_found` |
| `delete` | `key` | `ok`, ou `not_found` se a chave não existia |
| `verify` | nenhum | `ok` se o arquivo está íntegro; senão `error` com a descrição em `message` |

```jsonl
{"id": 1, "op": "put", "key": 91, "value": "abc"}
{"id": 2, "op": "get", "key": 91}
{"id": 3, "op": "delete", "key": 91}
{"id": 4, "op": "get", "key": 91}
{"id": 5, "op": "verify"}
{"id": 6, "op": "fly", "key": 1}
```

```jsonl
{"id":1,"status":"ok"}
{"id":2,"status":"ok","value":"abc"}
{"id":3,"status":"ok"}
{"id":4,"status":"not_found"}
{"id":5,"status":"ok"}
{"id":6,"status":"error","message":"unknown op 'fly'"}
```

O `VERIFY` relê o `store.log` inteiro, confere os CRCs de todos os registros e compara o resultado com o índice que está na memória: as mesmas chaves, apontando para as mesmas posições. Como lê o arquivo todo, ele é pensado para ser chamado de vez em quando, e não a cada operação.

Qualquer falha numa operação (JSON inválido, operação desconhecida, campo faltando, chave fora do intervalo, valor que não é texto) gera `{"id": ..., "status": "error", "message": "..."}` e a execução continua na linha seguinte. Se a linha nem é um JSON válido, o `id` da resposta é `null`. Linhas em branco são ignoradas.

## 💾 Formato do arquivo

A pasta de dados contém um único arquivo, `store.log`. Todos os inteiros são little-endian e os CRCs são CRC-32 no padrão IEEE (o mesmo do `zlib` e do formato ZIP).

O arquivo começa com um cabeçalho de 16 bytes:

| Bytes | Campo | Conteúdo |
|---|---|---|
| 0–3 | assinatura | os caracteres `ED2E` |
| 4–7 | versão do formato | `1` |
| 8–11 | reservado | `0` |
| 12–15 | CRC | CRC-32 dos bytes 0 a 11 |

Depois vem a sequência de registros:

| Bytes | Campo | Tamanho | Conteúdo |
|---|---|---|---|
| 0–3 | CRC do cabeçalho | 4 | CRC-32 dos bytes 4 a 20 |
| 4 | tipo | 1 | `1` = PUT, `2` = DELETE (lápide) |
| 5–12 | chave | 8 | `uint64` |
| 13–16 | tamanho do valor | 4 | `uint32`, sempre `0` num DELETE |
| 17–20 | CRC do valor | 4 | CRC-32 do valor |
| 21… | valor | N | os bytes do texto, em UTF-8 |

Há dois CRCs por registro por um motivo prático. Quando o CRC do cabeçalho confere, o campo "tamanho" é confiável, e dá para saber se o arquivo tem bytes suficientes para o valor. Se não tem, o registro foi cortado por um crash e pode ser descartado. Se tem e o CRC do valor não confere, os dados foram corrompidos. Com um CRC único para o registro inteiro, os dois casos seriam indistinguíveis.

## 🚀 Como compilar e rodar

**Pré-requisitos:** Linux (no Windows, pelo [WSL](https://learn.microsoft.com/windows/wsl/install)), `bash`, `g++` com suporte a C++17 e, para os testes, `python3`. No Ubuntu ou Debian:

```bash
sudo apt install g++ python3
```

O ponto de entrada é o `run.sh`:

```bash
./run.sh --data-dir CAMINHO --input CAMINHO --output CAMINHO
```

Na primeira execução, e sempre que algum arquivo de `src/` mudar, o `run.sh` compila o engine sozinho em `build/engine` e depois o executa. Para compilar à mão:

```bash
g++ -std=c++17 -O2 -Wall -Wextra -o build/engine src/main.cpp src/engine.cpp
```

O valor `-` em `--input` ou `--output` significa a entrada ou a saída padrão. A pasta de dados é criada se não existir, e rodar de novo com a mesma pasta reabre os dados gravados antes. Um exemplo com o workload público incluído no repositório, em dois processos seguidos:

```bash
chmod +x run.sh   # só se o arquivo perdeu a permissão de execução
./run.sh --data-dir dados --input tests/workload-publico/persistence-setup.jsonl --output -
./run.sh --data-dir dados --input tests/workload-publico/persistence-restart.jsonl --output -
```

Uma operação avulsa:

```bash
echo '{"id":1,"op":"get","key":10}' | ./run.sh --data-dir dados --input - --output -
```

**Códigos de saída:** `0` execução normal, `2` uso incorreto (opção faltando ou desconhecida), `3` erro de execução (por exemplo, `store.log` corrompido ou disco cheio). Erros numa operação do workload não encerram o programa: viram uma resposta com `"status": "error"`.

## 🧪 Testes

```bash
python3 tests/testes.py                # bateria completa: 29 verificações, cerca de 30 segundos
python3 tests/testes.py --rapido       # versão curta: 25 verificações
python3 tests/workloads_relatorio.py   # workload público + carga de 100 mil operações
```

Os testes compilam o engine quando necessário e comparam cada resposta com um **oráculo**, uma segunda implementação bem simples do mesmo comportamento feita com um dicionário do Python. Eles cobrem:

- casos de erro escritos à mão e o CRC-32 do engine comparado com o `zlib.crc32`;
- workloads aleatórios com seis distribuições de chaves (uniforme, sequencial, reversa, Zipf, hotspot e clustered) e um workload de 300 mil operações;
- persistência entre execuções e valores de até 2 MB;
- arquivo cortado no fim, lixo no fim e um bit trocado no meio do arquivo;
- o `VERIFY` detectando um bit trocado com o engine aberto;
- `kill -9` em momentos aleatórios da execução;
- dois processos na mesma pasta;
- o `run.sh` com o workload público, comparado byte a byte com a saída esperada.

Cada verificação imprime `[OK]` ou `[FALHA]`, e o script termina com código 0 só se tudo passar. Para gerar outros workloads:

```bash
python3 tests/gerador.py --ops 1000 --keys 100 --dist zipf --mix put=50,get=40,delete=10 --seed 1 --out w.jsonl
```

## 📊 Resultados

| Medição | Resultado |
|---|---|
| Bateria de testes (`tests/testes.py`) | 29 de 29 verificações ok |
| Workload público (setup + restart) | 13 de 13 respostas idênticas às esperadas |
| 100 mil operações (50% PUT, 40% GET, 10% DELETE, 10 mil chaves, Zipf) | ~0,3 s, cerca de 330 mil operações por segundo |
| Reabrir a pasta depois dessas 100 mil operações | ~35 ms |
| Tamanho do `store.log` × dados vivos | 14,5 MB de log para 1,3 MB de valores vivos (sem compactação) |
| Memória do índice | ~49 MB para 1 milhão de chaves |
| Processo limitado a ~40 MB de memória, 1 milhão de PUTs | 586 888 PUTs confirmados antes de faltar memória; ao reabrir, exatamente 586 888 chaves e `VERIFY` ok |

Os tempos foram medidos numa máquina virtual com Xeon de 2,1 GHz e variam entre execuções. O `tests/workloads_relatorio.py` refaz as medições de carga.

## ⚠️ Limitações e próximos passos

- **O índice inteiro fica na RAM.** O número de chaves é limitado pela memória. Um índice em disco, como uma árvore B+, tiraria esse limite.
- **Não há compactação.** Valores sobrescritos e lápides continuam ocupando espaço, então o arquivo só cresce. O próximo passo seria reescrever só as versões vivas num arquivo novo (o *merge* do Bitcask).
- **A abertura relê o log inteiro.** O tempo para reabrir cresce com o tamanho do arquivo. Um *hint file*, com o índice salvo em disco, evitaria isso.
- **Não há consulta por faixa (SCAN).** A tabela hash não guarda as chaves em ordem; uma busca por intervalo pediria um índice ordenado.
- **O `GET` não confere o CRC do valor.** O CRC é conferido ao abrir e no `VERIFY`, então um dano que aconteça com o engine já aberto só aparece nesses dois momentos.
- **Valores são texto.** Como o protocolo é JSON, o valor precisa ser uma string UTF-8 válida.

## 📁 Estrutura do projeto

```
ed2-storage-engine/
├── README.md
├── LICENSE
├── run.sh                  # ponto de entrada: compila (se preciso) e executa o engine
├── src/
│   ├── main.cpp            # linha de comando e protocolo JSON Lines
│   ├── engine.hpp          # declarações do engine
│   ├── engine.cpp          # log em disco, CRC-32, índice hash, recuperação e VERIFY
│   └── json.hpp            # nlohmann/json 3.11.3 (terceiros, licença MIT)
├── tests/
│   ├── testes.py           # bateria de testes com oráculo
│   ├── gerador.py          # gerador de workloads
│   ├── workloads_relatorio.py  # medições de carga
│   └── workload-publico/   # workload público da disciplina e respostas esperadas
├── relatorio/
│   ├── report.pdf          # relatório técnico
│   ├── report.md           # fonte do relatório
│   ├── estilo.css
│   └── gerar_pdf.sh        # gera o PDF a partir do .md (pandoc + Chromium)
├── .gitignore
└── .gitattributes          # mantém o fim de linha do Linux nos scripts .sh
```

## 👥 Autores

- Beatriz Fernandes Gama de Lima · [GitHub](https://github.com/USUARIO_DA_BEATRIZ)
- Samara Sena Cocivera de Léo · [GitHub](https://github.com/samarasenx)
- Yago Welsing Rodrigues Pereira · [GitHub](https://github.com/yagowelsing)

## 📄 License

MIT License — do whatever you want, just don't blame us if you `DELETE` a key and it rises from the tombstone. (Actually, do blame us. That's not a zombie, that's a bug. Open an issue.)

Veja o arquivo [LICENSE](LICENSE).
