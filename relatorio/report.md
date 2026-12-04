---
title: "Persistent Storage Engine — Relatório"
subtitle: "Estrutura de Dados II · UFRRJ · 2026/2 · Grupo BSY"
author: "Beatriz Fernandes Gama de Lima, Samara Sena Cocivera de Léo, Yago Welsing Rodrigues Pereira"
lang: pt-BR
---

## 1. Objetivo e visão geral

O trabalho pede um *storage engine* chave-valor: um programa que guarda, busca e remove pares (chave `uint64`, valor de tamanho variável) em arquivos criados pelo próprio grupo, e que continua com os dados depois de ser encerrado e aberto de novo. As operações são `PUT`, `GET`, `DELETE` e `VERIFY`, lidas de um arquivo JSON Lines e respondidas uma por linha. O engine foi escrito em C++17, sem nenhuma biblioteca de armazenamento. A única dependência externa é a `nlohmann/json`, usada apenas para ler e escrever o JSON. A execução segue o contrato da disciplina: `./run.sh --data-dir D --input I --output O`.

A solução combina duas ideias vistas em aula. Os dados ficam num **arquivo sequencial** em disco, ao qual só se acrescentam registros (Aula 2). Na memória fica um **índice por tabela hash** (Aula 6) que diz onde está o valor de cada chave. Esse desenho é conhecido como *Bitcask* e foi escolhido por ser o mais simples que atende a todos os requisitos. Escrever é sempre acrescentar no fim, buscar custa uma consulta à tabela hash mais uma leitura no disco, e a persistência fica fácil de garantir, porque nada do que já foi gravado é alterado.

## 2. Arquitetura

O código tem três arquivos. O `main.cpp` cuida da linha de comando e do protocolo: lê cada linha, valida os campos, chama o engine e escreve a resposta. O `engine.hpp` e o `engine.cpp` formam o engine propriamente dito, com o formato do arquivo, o CRC-32, o índice, a abertura e as operações.

**Escrita.** Um `PUT` monta um registro (cabeçalho de 21 bytes seguido do valor), acrescenta esse registro ao fim do `store.log` e atualiza o índice com a posição e o tamanho do novo valor. Um `DELETE` acrescenta um registro especial sem valor, a **lápide** (*tombstone*), e tira a chave do índice. Sobrescrever uma chave é só gravar um registro novo, e a versão antiga vira lixo no arquivo. Reinserir uma chave removida também é só um `PUT` comum, que vem depois da lápide e por isso vale mais que ela.

**Leitura.** O índice é um `std::unordered_map<uint64_t, Posicao>`, uma tabela hash com tratamento de colisões por encadeamento (as "listas de sinônimos" da Aula 6). Um `GET` consulta a tabela e, se a chave existe, faz **uma única leitura** (`pread`) no ponto exato do arquivo. Os valores não ficam na RAM. Só o índice fica, com cerca de 70 bytes por chave viva, e por isso o conjunto de dados pode ser maior que a memória.

**Por que não uma árvore B+?** A Aula 7 mostra a árvore B+ como o índice clássico em disco, e ela daria buscas por intervalo e um índice que não precisa caber na RAM. Em troca, exigiria dividir e juntar páginas e manter o arquivo consistente a cada inserção. Como o enunciado não exige estrutura específica nem buscas por intervalo, preferimos a solução que o grupo consegue explicar e verificar por completo. As consequências dessa escolha estão na seção 6.

## 3. Formato dos arquivos

A pasta de dados tem um único arquivo, `store.log`. Inteiros são gravados em *little-endian* e os CRCs são CRC-32 no padrão IEEE. O arquivo começa com um cabeçalho de 16 bytes, gravado uma vez, que contém a assinatura `ED2E`, a versão do formato (`1`), 4 bytes reservados e o CRC desses 12 bytes. A assinatura impede que o engine abra por engano um arquivo que não é dele. Depois do cabeçalho vem a sequência de registros:

| Bytes | Campo | Tamanho | Conteúdo |
|---|---|---|---|
| 0–3 | CRC do cabeçalho | 4 | CRC-32 dos bytes 4 a 20 |
| 4 | tipo | 1 | `1` = PUT, `2` = DELETE (lápide) |
| 5–12 | chave | 8 | `uint64` |
| 13–16 | tamanho do valor | 4 | `uint32` (`0` numa lápide) |
| 17–20 | CRC do valor | 4 | CRC-32 dos bytes do valor |
| 21… | valor | N | texto em UTF-8 |

Usamos dois CRCs, e não um, para distinguir dois problemas diferentes. Se o CRC do cabeçalho confere, o campo "tamanho" é confiável. Então, se o arquivo acaba antes do fim do valor, o registro foi apenas cortado no meio de uma escrita. Já se o valor está inteiro e o CRC dele não confere, os dados foram danificados.

## 4. Estratégia de persistência e integridade

**Ordem das escritas.** Os registros passam por um buffer de 1 MiB no programa e são entregues ao sistema operacional *antes* de a resposta correspondente ir para o arquivo de saída. Assim, toda resposta `ok` que aparece na saída corresponde a um registro que já está no `store.log`. Além disso, o engine chama `fdatasync` no máximo uma vez por segundo e sempre no fim da execução, para forçar a gravação física no disco.

**Reinicialização.** O índice existe só na RAM. Ao abrir a pasta de dados, o engine lê o `store.log` do começo ao fim, confere os CRCs de cada registro e reconstrói o índice: para cada chave vale o último registro, e uma lápide remove a chave. É isso que faz os dados "sobreviverem" ao fim do programa. Se o último registro estiver incompleto, o arquivo é cortado no fim do último registro válido. Se um registro completo estiver corrompido, o engine se recusa a abrir e explica o motivo, em vez de responder com dados errados. Um segundo processo na mesma pasta é recusado por uma trava (`flock`).

**VERIFY.** A operação relê o arquivo inteiro, confere o cabeçalho e os dois CRCs de cada registro, monta um índice temporário e compara esse índice com o que está na memória: as mesmas chaves, apontando para as mesmas posições. Se tudo bate, responde `{"status": "ok"}`. Se não, responde `error` com a descrição do problema no campo `message`. Toda operação inválida (JSON quebrado, operação desconhecida, chave fora do intervalo) também gera `error` com `message`, e a execução continua na linha seguinte, sem encerramento silencioso.

## 5. Resultados de dois workloads

Os números abaixo saem do script `tests/workloads_relatorio.py`, que roda os dois workloads e compara **cada resposta** do engine com a resposta esperada. Ambiente: máquina virtual Linux (kernel 6.18, 4 vCPUs Intel Xeon 2,3 GHz, disco ext4), g++ 13.3 com `-O2` e Python 3.13. Os tempos são de uma execução típica (três execuções deram valores parecidos), incluem iniciar o processo e servem como ordem de grandeza.

**Workload 1 — workload público da disciplina.** O `persistence-setup.jsonl` (8 operações: dois `PUT`, sobrescrita, `DELETE`, `GET` da chave removida e `VERIFY`) roda numa pasta vazia. Depois, *em outro processo* e na mesma pasta, roda o `persistence-restart.jsonl` (5 operações: lê o valor sobrescrito, confirma que a chave removida continua removida, reinsere essa chave e termina com `VERIFY`). As 13 respostas foram idênticas às esperadas, e o `store.log` final tem 151 bytes: o cabeçalho de 16 bytes mais cinco registros.

**Workload 2 — 100 mil operações geradas.** Gerado com `tests/gerador.py` (semente 7), com 10 mil chaves possíveis sorteadas pela distribuição Zipf (poucas chaves muito usadas, como numa aplicação real), 50 141 `PUT`, 39 937 `GET` e 9 922 `DELETE`, e valores de 16 a 512 bytes. Depois, um **novo processo** reabre a pasta, faz `GET` de todas as 7 405 chaves que apareceram e termina com `VERIFY`.

| Etapa | Operações | Tempo total | Abertura do log | Respostas certas |
|---|---:|---:|---:|---:|
| W1 setup (cria o store.log) | 8 | ≈ 10 ms | ≈ 1,5 ms | 8/8 |
| W1 restart (novo processo) | 5 | ≈ 9 ms | < 0,1 ms | 5/5 |
| W2 100 mil operações | 100 000 | ≈ 0,3 s | ≈ 1 ms | 100 000/100 000 |
| W2 reabertura + `GET` de tudo + `VERIFY` | 7 406 | ≈ 0,1 s | ≈ 35 ms | 7 406/7 406 |

O workload 2 processou cerca de 330 mil operações por segundo, todas corretas, e depois da reabertura as 4 982 chaves vivas voltaram com os valores certos. O número que mais chama atenção é o de espaço: os valores vivos somam **1,3 MB**, mas o `store.log` tem **14,5 MB**. A diferença são as versões antigas e as lápides, que nunca são apagadas porque o arquivo só cresce. Esse mesmo tamanho explica os 35 ms da reabertura, que é o tempo de reler 14,5 MB para remontar o índice.

## 6. Limitações

- **O índice fica inteiro na RAM.** Os valores ficam no disco, mas cada chave viva custa cerca de 70 bytes de memória (10 milhões de chaves pedem uns 700 MB). Com muitas chaves pequenas, um índice em disco, como uma árvore B+, seria necessário.
- **Não há compactação.** Como o workload 2 mostrou, o arquivo acumula versões antigas e lápides. A solução natural seria reescrever periodicamente um arquivo novo só com os registros vivos.
- **Reabrir custa ler o log inteiro.** O tempo cresce com o tamanho do arquivo, e não com o número de chaves vivas. O `VERIFY` também lê o arquivo todo.
- **O `GET` não confere o CRC.** O CRC é conferido na abertura e no `VERIFY`, de modo que um dano no disco com o engine já aberto só é percebido por um desses dois.
- **Só Linux, um processo por pasta, e valores em texto UTF-8**, porque o protocolo é JSON.

## 7. Testes

Além dos dois workloads acima, `tests/testes.py` traz 29 verificações automáticas (25 na versão `--rapido`). A principal ideia é comparar o engine com um "oráculo" em Python (um dicionário) em milhares de operações aleatórias. Os testes cobrem também casos de erro escritos à mão, persistência entre execuções, valores de até 2 MB, arquivo cortado ou com bits trocados, o `VERIFY` detectando um dano com o engine aberto, `kill -9` no meio da execução e o `run.sh` com o workload público. Todas passam.

## 8. Contribuição de cada integrante

- **Beatriz Fernandes Gama de Lima:** formato do arquivo (`store.log`, cabeçalho e registros, CRC-32), escrita dos registros e parte do relatório.
- **Samara Sena Cocivera de Léo:** índice hash, `GET`, reabertura (reconstrução do índice) e `VERIFY`.
- **Yago Welsing Rodrigues Pereira:** protocolo JSON Lines e `run.sh`, testes e workloads, README, integração e organização do repositório.

Todos os integrantes participaram da escolha da arquitetura, da revisão do código e da preparação da apresentação.

## 9. Nota sobre o uso de IA

O grupo usou o assistente de IA Claude (Anthropic) ao longo do trabalho: para discutir alternativas de arquitetura, gerar e revisar trechos de código e de testes, encontrar erros e redigir a documentação e este relatório. Todo o código foi lido, executado e testado pelo grupo, que estudou cada parte da solução para conseguir explicá-la e modificá-la. A responsabilidade pela correção e pelo entendimento do trabalho é do grupo.
