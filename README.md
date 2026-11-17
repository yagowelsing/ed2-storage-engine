# ed2-storage-engine

Storage engine chave-valor persistente escrito em C++17, com as operações `PUT`, `GET`, `DELETE` e `VERIFY`. Trabalho de Estrutura de Dados 2, UFRRJ 2026/2, entrega única **Persistent Storage Engine** (prazo: 07/12/2026, apresentação em 08/12/2026).

## 👥 Integrantes

- Beatriz Fernandes Gama de Lima
- Samara Sena Cocivera de Léo
- Yago Welsing Rodrigues Pereira

## 📌 Visão geral

O engine guarda pares `(chave, valor)` em disco. A chave é um inteiro sem sinal de 64 bits e o valor é um texto de tamanho variável. Um `PUT` numa chave que já existe substitui o valor anterior, e os dados continuam disponíveis depois que o programa termina e é executado de novo com o mesmo `--data-dir`.

A ideia central é a de um **arquivo sequencial com acesso direto por índice**. Toda escrita (`PUT` ou `DELETE`) é **acrescentada no fim** de um único arquivo, o `store.log`, e nada do que já foi gravado é sobrescrito. Na memória fica só um **índice hash** que diz, para cada chave viva, em que posição do arquivo está o valor mais recente e quantos bytes ele tem. Assim um `GET` custa uma consulta à tabela hash mais **uma única leitura** no disco. Os valores **não ficam na RAM**: o conjunto de dados pode ser bem maior que a memória, e o que precisa caber nela é só o índice, que ocupa cerca de 70 bytes por chave viva. Esse desenho é conhecido como *Bitcask*.

Não usamos nenhum banco de dados nem biblioteca de armazenamento. A única biblioteca de terceiros é a [nlohmann/json](https://github.com/nlohmann/json) 3.11.3, usada para ler e escrever JSON. Ela é um único arquivo de cabeçalho, já incluído em `src/json.hpp`, então não há nada para baixar.

## 🔧 Pré-requisitos

| Ferramenta | Versão | Para quê |
|---|---|---|
| Linux | qualquer distribuição atual | o engine usa chamadas do sistema (`pread`, `pwrite`, `fdatasync`, `flock`) que só existem em sistemas Unix |
| `bash` | a que vem com o Linux | executar o `run.sh` |
| `g++` | 9 ou mais novo, com C++17 (testado com 13.3.0) | compilar o engine |
| `python3` | 3.9 ou mais novo (testado com 3.13) | testes do grupo e gerador de workloads |
| `matplotlib` | opcional | só para refazer os gráficos dos experimentos |

No Ubuntu ou Debian, o compilador e o Python saem com:

```bash
sudo apt install g++ python3
```

## 🚀 Como executar

O ponto de entrada é o `run.sh`, no formato pedido no guia de submissão:

```bash
./run.sh --data-dir CAMINHO --input CAMINHO --output CAMINHO
```

Na primeira execução, e sempre que algum arquivo de `src/` mudar, o `run.sh` **compila o engine sozinho** em `build/engine`, com o comando abaixo, e depois o executa. As mensagens da compilação vão para a saída de erro, e não para o arquivo de respostas.

```bash
g++ -std=c++17 -O2 -Wall -Wextra -o build/engine src/main.cpp src/engine.cpp
```

O script cria a pasta de dados se ela não existir, processa as operações na ordem em que aparecem e escreve exatamente uma resposta JSON por linha no arquivo de saída. Os caminhos podem ser relativos ao diretório de onde o script é chamado. Rodar de novo com o mesmo `--data-dir` reabre os dados gravados antes.

Exemplo, na raiz do projeto:

```bash
./run.sh --data-dir ./dados --input workload.jsonl --output respostas.jsonl
```

Se o shell responder `Permission denied`, o arquivo perdeu a permissão de execução (acontece ao extrair o zip no Windows, por exemplo). Basta rodar `chmod +x run.sh`.

### Validação pública

Com os arquivos de validação da disciplina (`workloads/public/` e `scripts/check_results.py`) copiados para a raiz do projeto, a validação é feita em dois processos seguidos, com a mesma pasta de dados. Os dois devem imprimir `PASS`.

```bash
./run.sh --data-dir ./data-publica --input workloads/public/persistence-setup.jsonl --output setup-results.jsonl
python scripts/check_results.py workloads/public/persistence-setup.expected.jsonl setup-results.jsonl

./run.sh --data-dir ./data-publica --input workloads/public/persistence-restart.jsonl --output restart-results.jsonl
python scripts/check_results.py workloads/public/persistence-restart.expected.jsonl restart-results.jsonl
```

### Opção extra do `run.sh`

`--sync MODO` controla quando o engine chama `fdatasync`, que obriga o sistema operacional a gravar os dados fisicamente no disco. Os modos são `everysec` (padrão, no máximo uma vez por segundo), `always` (a cada escrita, o mais seguro e o mais lento), `end` (só no fim da execução) ou um número `N` (a cada N escritas). Qualquer que seja o modo, ao terminar a execução o engine sempre sincroniza o que ainda faltava.

## 📨 Protocolo (JSON Lines)

A entrada e a saída usam JSON Lines: um objeto JSON por linha, em UTF-8. Cada resposta repete o `id` da operação correspondente.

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

| Operação | Campos | Resposta |
|---|---|---|
| `put` | `key` (inteiro de 0 a 2^64−1), `value` (texto, até 512 MiB) | `ok` |
| `get` | `key` | `ok` com `value`, ou `not_found` |
| `delete` | `key` | `ok`, ou `not_found` se a chave não existia |
| `verify` | nenhum | `ok` se o arquivo está íntegro; senão `error` com a descrição do problema em `message` |

Qualquer falha numa operação (JSON inválido, operação desconhecida, campo faltando, chave negativa ou fora do intervalo, valor que não é texto) gera `{"id": ..., "status": "error", "message": "..."}` e a execução **continua** na linha seguinte. Se a linha nem chega a ser um JSON válido, o `id` da resposta é `null`. Linhas em branco são ignoradas e não geram resposta.

O `VERIFY` relê o `store.log` inteiro, confere os códigos de verificação (CRC) de todos os registros e compara o resultado com o índice que está na memória: as mesmas chaves, apontando para as mesmas posições. Por ler o arquivo todo, ele é pensado para ser chamado de vez em quando, e não a cada operação.

Além do que o enunciado pede, o engine aceita `{"op": "scan", "start": A, "end": B}`, que devolve em `records` as chaves do intervalo `A <= key <= B` em ordem crescente. O `SCAN` não é requisito desta entrega e ficou porque já estava pronto e testado.

## 🧱 Arquitetura

O código tem três arquivos:

- `src/main.cpp` é a linha de comando e o protocolo: lê cada linha do workload, valida os campos, chama o engine e monta a resposta.
- `src/engine.hpp` e `src/engine.cpp` são o engine propriamente dito: formato do arquivo, CRC-32, índice, abertura e recuperação, as operações e o `VERIFY`.

**Escrita.** Um `PUT` monta um registro (cabeçalho de 21 bytes mais o valor) e o acrescenta ao fim do log, e depois atualiza o índice com a posição do novo valor. Um `DELETE` acrescenta um registro "lápide" (*tombstone*) sem valor e tira a chave do índice. Os registros passam por um buffer de 1 MiB no programa antes de irem para o sistema operacional, para não gastar uma chamada de sistema por operação.

**Leitura.** Um `GET` procura a chave no índice (`std::unordered_map`, uma tabela hash com encadeamento) e, se ela existe, lê o valor com um único `pread` na posição guardada.

**Durabilidade.** Uma resposta só é escrita no arquivo de saída **depois** que os registros correspondentes foram entregues ao sistema operacional. Por isso, se o processo for morto no meio (`kill -9`), toda resposta `ok` que chegou ao arquivo de saída corresponde a um dado que está no `store.log`. Contra queda de energia, o que vale é a política de `fdatasync` escolhida com `--sync`.

**Reinicialização.** O índice vive na RAM e se perde quando o programa termina. Ao abrir a pasta de dados, o engine relê o log do começo ao fim, confere o CRC de cada registro e reconstrói o índice: para cada chave vale o último registro, e uma lápide remove a chave.

**Recuperação.** Se o último registro estiver incompleto (o programa morreu no meio de uma escrita), ele é descartado e o arquivo é cortado no fim do último registro válido. Se um registro **completo** estiver com o CRC errado, isso não é rastro de crash, é dano nos dados, e o engine se recusa a abrir (código de saída 3) em vez de responder com dados possivelmente errados. Um arquivo `store.log` é usado por um processo de cada vez: um segundo processo na mesma pasta é recusado (trava `flock`).

## 💾 Formato do arquivo persistente

A pasta de dados contém um único arquivo, `store.log`. Todos os inteiros são gravados em little-endian e os CRCs são CRC-32 no padrão IEEE (o mesmo do `zlib` e do formato ZIP).

O arquivo começa com um cabeçalho de 16 bytes, escrito uma única vez:

| Bytes | Campo | Conteúdo |
|---|---|---|
| 0–3 | assinatura | os caracteres `ED2E` |
| 4–7 | versão do formato | `1` |
| 8–11 | reservado | `0` |
| 12–15 | CRC | CRC-32 dos bytes 0 a 11 |

Depois vem uma sequência de registros, sempre acrescentados no fim:

| Bytes | Campo | Tamanho | Conteúdo |
|---|---|---|---|
| 0–3 | CRC do cabeçalho | 4 | CRC-32 dos bytes 4 a 20 |
| 4 | tipo | 1 | `1` = PUT, `2` = DELETE (lápide) |
| 5–12 | chave | 8 | `uint64` |
| 13–16 | tamanho do valor | 4 | `uint32`, sempre `0` num DELETE |
| 17–20 | CRC do valor | 4 | CRC-32 do valor |
| 21… | valor | N | os bytes do texto, em UTF-8 |

Há dois CRCs por registro, e não um, por um motivo prático. Quando o CRC do cabeçalho confere, o campo "tamanho" é confiável, e dá para saber se o arquivo tem bytes suficientes para o valor. Se não tem, o registro foi cortado por um crash e é recuperável. Se tem e o CRC do valor não confere, os dados foram corrompidos. Com um CRC único para o registro inteiro, os dois casos seriam indistinguíveis.

## 🧪 Testes do grupo

```bash
python3 tests/testes.py            # bateria completa: 45 verificações, cerca de 1 minuto
python3 tests/testes.py --rapido   # versão curta: 37 verificações
```

Os testes compilam o engine sozinhos quando necessário e comparam cada resposta com um **oráculo**, uma segunda implementação bem simples do mesmo comportamento feita com um dicionário do Python. Eles cobrem os casos de erro escritos à mão, workloads aleatórios com seis distribuições de chaves (uniforme, sequencial, reversa, Zipf, hotspot e clustered), persistência entre execuções, valores de até 2 MB, `kill -9` em momentos aleatórios, arquivo cortado e bits trocados em cada byte do arquivo, o `VERIFY` detectando um bit trocado com o engine aberto, dois processos na mesma pasta e o contrato do `run.sh` reproduzindo a validação pública (caminhos relativos, pasta de dados nova e dois processos seguidos). Cada verificação imprime `[OK]` ou `[FALHA]`, e o script termina com código 0 só se tudo passar.

Outros scripts em `tests/`:

```bash
python3 tests/gerador.py --ops 1000 --keys 100 --dist zipf --mix put=50,get=40,delete=10 --seed 1 --out w.jsonl
python3 tests/experimentos.py      # medições usadas no relatório (relatorio/resultados e relatorio/figuras)
```

## 🛠️ Comandos extras do engine

O executável `build/engine` (criado pelo `run.sh`) tem outros comandos, úteis para depurar:

```bash
build/engine verify   --data-dir PASTA            # confere o store.log e imprime um laudo em JSON
build/engine verify   --data-dir PASTA --repair   # corta o arquivo no último registro válido
build/engine init     --data-dir PASTA [--force]  # cria o store vazio (--force apaga o que existia)
build/engine describe                             # resumo do engine em JSON
```

Códigos de saída: `0` ok, `1` o `verify` encontrou corrupção, `2` uso incorreto, `3` erro de execução (por exemplo, store corrompido ou disco cheio).

## ⚠️ Limitações conhecidas

- **O índice inteiro fica na RAM.** Os valores ficam no disco, mas cada chave viva ocupa cerca de 70 bytes de memória. Dez milhões de chaves vivas pedem uns 700 MB.
- **Não há compactação.** Valores sobrescritos e lápides continuam ocupando espaço no `store.log`, então o arquivo só cresce, mesmo que o número de chaves vivas não mude.
- **A abertura relê o log inteiro.** O tempo para reabrir a pasta de dados cresce com o tamanho do arquivo, e não com o número de chaves vivas. O `VERIFY` também lê o arquivo todo e, enquanto roda, monta um segundo índice temporário na memória.
- **O `GET` não confere o CRC do valor.** O CRC é conferido ao abrir e no `VERIFY`. Um dano no disco que aconteça com o engine já aberto só é percebido por um desses dois.
- **Só Linux, e um processo por pasta.** O engine depende de chamadas do sistema Unix e trava o `store.log` enquanto está aberto.
- **Valores são texto.** O protocolo é JSON, então o valor precisa ser uma string UTF-8 válida.

## 📁 Estrutura do projeto

```
ed2-storage-engine/
├── README.md
├── run.sh              # ponto de entrada: compila (se preciso) e executa o engine
├── src/
│   ├── main.cpp        # linha de comando e protocolo JSON Lines
│   ├── engine.hpp      # declarações do engine
│   ├── engine.cpp      # log em disco, CRC-32, índice hash, recuperação e VERIFY
│   └── json.hpp        # nlohmann/json 3.11.3 (terceiros, licença MIT)
├── tests/
│   ├── testes.py       # bateria de testes com oráculo
│   ├── gerador.py      # gerador de workloads
│   └── experimentos.py # experimentos do relatório
├── relatorio/          # fontes do report.pdf, figuras e tabelas dos experimentos
├── report.pdf          # relatório (2 a 4 páginas)
├── .gitignore          # build/, pastas de dados e respostas geradas
└── .gitattributes      # run.sh sempre com fim de linha do Linux
```

## 📦 Entrega

A entrega é um único arquivo `ED2_2026_2_grupo-XX.zip` (XX = número do grupo) com `README.md`, `run.sh`, `src/`, `tests/` e `report.pdf` na raiz, sem executáveis, pastas de dados ou arquivos gerados. Criado num Linux, o zip guarda a permissão de execução do `run.sh`:

```bash
zip -r ED2_2026_2_grupo-XX.zip README.md run.sh src tests report.pdf -x '*/__pycache__/*'
```

## 📄 License

MIT License — do whatever you want, just don't blame us if you `DELETE` a key and it rises from the tombstone. (Actually, do blame us. That's not a zombie, that's a bug. Open an issue.)
