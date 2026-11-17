// main.cpp
// Linha de comando do engine e execução dos workloads em JSON Lines.
//
//   engine init     --data-dir PASTA [--force]
//   engine run      --data-dir PASTA --input ARQUIVO --output ARQUIVO [--sync always|everysec|end|N]
//   engine verify   --data-dir PASTA [--repair]
//   engine describe
//
// Códigos de saída: 0 = ok, 1 = verify encontrou corrupção,
//                   2 = uso incorreto, 3 = erro de execução (E/S, store corrompido...).

// > ============================== O QUE ESTE ARQUIVO FAZ ==============================
// > É o "balcão de atendimento" do programa:
// >   1) lê os argumentos da linha de comando e decide qual comando executar;
// >   2) no comando run, lê o arquivo de entrada linha por linha (cada linha é uma
// >      operação em JSON), chama o engine e escreve uma resposta JSON por linha;
// >   3) trata os erros e escolhe o código de saída do programa.
// > Ele não sabe nada do formato do arquivo em disco: isso é assunto do engine.cpp.

#include <chrono>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

#include "engine.hpp"
#include "json.hpp"
// > json.hpp é a biblioteca nlohmann/json (de terceiros, licença MIT). É um único
// > arquivo de cabeçalho: "instalar" a biblioteca é só copiar esse arquivo para cá.

using json = nlohmann::json;  // > apelido, para escrever "json" em vez de "nlohmann::json"

// Códigos de saída do programa.
const int CODIGO_OK = 0;
const int CODIGO_CORROMPIDO = 1;
const int CODIGO_USO_INCORRETO = 2;
const int CODIGO_ERRO_EXECUCAO = 3;

// As respostas são acumuladas num texto e escritas no arquivo de saída em blocos de 64 KiB.
// > Por que acumular aqui, e não escrever direto no ofstream? Por DURABILIDADE. O ofstream
// > tem um buffer próprio e o esvazia sozinho quando enche, num momento que não
// > controlamos. Se isso acontecesse antes de enviar_log_ao_sistema(), um "ok" chegaria
// > ao arquivo de saída antes de o registro chegar ao SO, e um kill -9 nesse instante
// > deixaria uma resposta confirmada de um dado perdido. Guardando as respostas aqui, só
// > escrevemos depois de enviar o log (veja descarregar_respostas). O limite de 64 KiB
// > evita acumular respostas demais na RAM.
const size_t LIMITE_BUFFER_RESPOSTAS = 64 * 1024;

const char* TEXTO_DE_USO =
    "usage:\n"
    "  engine init     --data-dir DIR [--force]\n"
    "  engine run      --data-dir DIR --input FILE --output FILE [--sync always|everysec|end|N]\n"
    "  engine verify   --data-dir DIR [--repair]\n"
    "  engine describe\n";

// > Em C++ dá para lançar (throw) um valor de qualquer tipo, não só std::exception. Usamos
// > duas structs simples só para separar os casos nos "catch":
// >   ErroNaOperacao -> pego em executar_workload: vira {"status":"error"} e o run segue;
// >   ErroDeUso      -> pego no main: mensagem + texto de uso, código 2;
// >   std::exception (erro de E/S, store corrompido...) -> pego no main: código 3.

// Erro de uso da linha de comando (opção desconhecida, opção faltando...) -> código 2.
struct ErroDeUso {
    std::string mensagem;
};

// Erro numa linha do workload -> vira a resposta {"status":"error"} e o run continua.
// > Diferente de um erro de execução (disco cheio, arquivo corrompido), uma linha mal
// > escrita não deve derrubar o programa: só aquela operação recebe "error".
struct ErroNaOperacao {
    std::string mensagem;
};

// As opções que podem aparecer na linha de comando.
struct Argumentos {
    std::string pasta_dados;      // --data-dir
    std::string arquivo_entrada;  // --input  ("-" = entrada padrão)
    std::string arquivo_saida;    // --output ("-" = saída padrão)
    std::string modo_sync = "everysec";  // --sync
    bool forcar = false;          // --force  (init)
    bool reparar = false;         // --repair (verify)
};

// Contadores do comando run, impressos no final.
// > unsigned long long porque é o tipo que o %llu do fprintf espera (veja comando_run).
struct Estatisticas {
    unsigned long long operacoes = 0;  // linhas não vazias processadas
    unsigned long long erros = 0;      // respostas com status "error"
};

// ============================== LINHA DE COMANDO ==============================

// Diz se a opção existe para o comando (ex.: --repair só existe no verify).
bool opcao_permitida(const std::string& comando, const std::string& opcao) {
    if (opcao == "--data-dir") return comando != "describe";
    if (opcao == "--force") return comando == "init";
    if (opcao == "--repair") return comando == "verify";
    if (opcao == "--input" || opcao == "--output" || opcao == "--sync") return comando == "run";
    return false;  // opção desconhecida
}

// > argv é a lista de palavras digitadas: argv[0] é o nome do programa, argv[1] o
// > comando (init, run...), e daí em diante vêm as opções. Ex.: para
// >   engine run --data-dir /data --input w.jsonl --output r.jsonl
// > temos argv[2] = "--data-dir", argv[3] = "/data", argv[4] = "--input", ...
// > Recusar opções que não são do comando evita surpresas: "verify --force" daria a
// > impressão de forçar alguma coisa, mas seria ignorado em silêncio.
Argumentos ler_argumentos(const std::string& comando, int argc, char** argv) {
    Argumentos args;
    for (int i = 2; i < argc; i++) {
        std::string opcao = argv[i];
        if (!opcao_permitida(comando, opcao)) throw ErroDeUso{"unknown option " + opcao + " for " + comando};

        // Opções sem valor
        if (opcao == "--force") {
            args.forcar = true;
            continue;
        }
        if (opcao == "--repair") {
            args.reparar = true;
            continue;
        }

        // Opções com valor: o valor é a próxima palavra
        if (i + 1 >= argc) throw ErroDeUso{"missing value for " + opcao};
        std::string valor = argv[i + 1];
        i++;  // > pula o valor, que já foi lido

        if (opcao == "--data-dir") args.pasta_dados = valor;
        if (opcao == "--input") args.arquivo_entrada = valor;
        if (opcao == "--output") args.arquivo_saida = valor;
        if (opcao == "--sync") args.modo_sync = valor;
    }
    return args;
}

// Garante que uma opção obrigatória foi informada.
void exigir(const std::string& valor, const std::string& nome_opcao) {
    if (valor.empty()) throw ErroDeUso{"missing --" + nome_opcao};
}

// Traduz o texto de --sync para a política do engine (veja PoliticaSync em engine.hpp).
PoliticaSync ler_politica_sync(const std::string& modo) {
    PoliticaSync politica;  // > o padrão já é "everysec" (a cada 1000 ms)
    if (modo == "everysec") return politica;

    politica.a_cada_ms = 0;
    if (modo == "always") {
        politica.a_cada_n_escritas = 1;
    } else if (modo == "end") {
        // nada a configurar: só o sync que sempre acontece no fim do run
    } else if (!modo.empty() && modo.size() <= 18 && modo.find_first_not_of("0123456789") == std::string::npos &&
               std::stoull(modo) > 0) {
        // > o texto não é vazio, só tem dígitos (no máximo 18, para caber num uint64) e não
        // > é zero: é um número N
        politica.a_cada_n_escritas = std::stoull(modo);
    } else {
        throw ErroDeUso{"invalid --sync (use always, everysec, end or a number)"};
    }
    return politica;
}

// ============================== PROTOCOLO JSON LINES ==============================

// Texto JSON de uma string, já com aspas e escapes (ex.: a"b vira "a\"b").
// > A biblioteca faz os escapes certos: aspas, barra invertida, quebras de linha e
// > caracteres de controle. Letras acentuadas e emojis (UTF-8) passam como estão.
std::string em_json(const std::string& texto) {
    return json(texto).dump();
}

// Lê um campo que deve ser uma chave uint64 (0 a 2^64-1).
uint64_t ler_chave(const json& operacao, const std::string& campo) {
    if (!operacao.contains(campo)) throw ErroNaOperacao{"missing field '" + campo + "'"};
    const json& numero = operacao.at(campo);
    // > A biblioteca guarda inteiros não negativos como "unsigned" (0 a 2^64-1).
    // > Negativos, números com casas decimais, textos e números grandes demais caem
    // > no erro.
    if (numero.is_number_unsigned()) return numero.get<uint64_t>();
    // "-0" é aceito como 0 (é JSON válido, e o oráculo em Python também aceita).
    if (numero.is_number_integer() && numero.get<int64_t>() == 0) return 0;
    throw ErroNaOperacao{"field '" + campo + "' must be an integer between 0 and 2^64-1"};
}

// Escreve as respostas acumuladas. O log vai para o SO ANTES das respostas: toda resposta
// "ok" escrita corresponde a um registro que já sobrevive a kill -9.
// > Esta é a REGRA DE OURO DA DURABILIDADE. Se uma resposta "ok" aparece no arquivo de
// > saída, a operação correspondente já foi entregue ao SO, que a grava mesmo que o nosso
// > processo morra (kill -9). Então um kill -9 nunca deixa resposta confirmada de um dado
// > perdido. (Uma queda de energia é outra história: o que ainda não passou por um
// > fdatasync pode se perder; é para isso que serve o --sync.) E o inverso: um
// > registro cortado por um crash nunca teve resposta escrita, então descartá-lo na
// > recuperação não "desmente" nada que o usuário tenha visto.
void descarregar_respostas(StorageEngine& engine, std::string& respostas, std::ostream& saida) {
    engine.enviar_log_ao_sistema();
    saida.write(respostas.data(), respostas.size());
    if (!saida) throw std::runtime_error("error writing output");
    respostas.clear();
}

// Executa uma operação já convertida de JSON e acrescenta a resposta em `respostas`.
// > `id` já vem como texto JSON (ex.: 7 ou "abc"), pronto para ser colado na resposta.
// > Toda validação acontece ANTES de escrever qualquer pedaço da resposta; assim,
// > quando um ErroNaOperacao é lançado, não sobra resposta pela metade.
void executar_operacao(StorageEngine& engine, const json& operacao, const std::string& id, std::string& respostas,
                       std::ostream& saida) {
    if (!operacao.contains("op") || !operacao.at("op").is_string())
        throw ErroNaOperacao{"missing or invalid field 'op'"};
    std::string nome_operacao = operacao.at("op").get<std::string>();
    // > As respostas são montadas como texto, e não com um objeto json + dump() (como no
    // > verify): é bem mais rápido (são milhões de respostas) e mantém os campos na ordem
    // > do enunciado (id, status, value); o dump() escreveria em ordem alfabética. Os
    // > textos passam por em_json() para receber aspas e escapes.
    std::string comeco_resposta = "{\"id\":" + id + ",\"status\":";

    if (nome_operacao == "put") {
        uint64_t chave = ler_chave(operacao, "key");
        if (!operacao.contains("value") || !operacao.at("value").is_string())
            throw ErroNaOperacao{"field 'value' must be a string"};
        std::string valor = operacao.at("value").get<std::string>();
        if (valor.size() > TAMANHO_MAXIMO_VALOR) throw ErroNaOperacao{"value too large"};
        engine.gravar(chave, valor);
        respostas += comeco_resposta + "\"ok\"}\n";

    } else if (nome_operacao == "get") {
        uint64_t chave = ler_chave(operacao, "key");
        std::string valor;
        if (engine.buscar(chave, valor))
            respostas += comeco_resposta + "\"ok\",\"value\":" + em_json(valor) + "}\n";
        else
            respostas += comeco_resposta + "\"not_found\"}\n";

    } else if (nome_operacao == "delete") {
        uint64_t chave = ler_chave(operacao, "key");
        if (engine.apagar(chave))
            respostas += comeco_resposta + "\"ok\"}\n";
        else
            respostas += comeco_resposta + "\"not_found\"}\n";

    } else if (nome_operacao == "scan") {
        uint64_t inicio = ler_chave(operacao, "start");
        uint64_t fim = ler_chave(operacao, "end");
        std::vector<uint64_t> chaves = engine.chaves_no_intervalo(inicio, fim);

        // > Resposta: {"id":..,"status":"ok","records":[{"key":..,"value":..},...]}
        respostas += comeco_resposta + "\"ok\",\"records\":[";
        std::string valor;
        for (size_t i = 0; i < chaves.size(); i++) {
            if (i > 0) respostas += ",";
            engine.buscar(chaves[i], valor);
            respostas += "{\"key\":" + std::to_string(chaves[i]) + ",\"value\":" + em_json(valor) + "}";
            // > Um SCAN pode devolver milhões de registros. Esvaziar o buffer no meio do
            // > caminho evita que a resposta inteira precise caber na memória.
            if (respostas.size() >= LIMITE_BUFFER_RESPOSTAS) descarregar_respostas(engine, respostas, saida);
        }
        respostas += "]}\n";

    } else if (nome_operacao == "verify") {
        // > VERIFY: confere a integridade do store.log e se o índice em RAM bate com ele
        // > (veja StorageEngine::verificar_integridade). Um problema vira a resposta de
        // > erro normal, com a descrição no campo "message".
        std::string problema = engine.verificar_integridade();
        if (!problema.empty()) throw ErroNaOperacao{problema};
        respostas += comeco_resposta + "\"ok\"}\n";

    } else {
        throw ErroNaOperacao{"unknown op '" + nome_operacao + "'"};
    }
}

// Linha vazia ou só com espaços: é pulada (não gera resposta).
bool linha_em_branco(const std::string& linha) {
    for (char caractere : linha)
        if (caractere != ' ' && caractere != '\t' && caractere != '\r') return false;
    return true;
}

// Lê o workload linha por linha, executa cada operação e escreve as respostas.
Estatisticas executar_workload(StorageEngine& engine, std::istream& entrada, std::ostream& saida) {
    Estatisticas estatisticas;
    std::string respostas;  // > respostas que ainda não foram escritas no arquivo
    std::string linha;

    while (std::getline(entrada, linha)) {
        if (linha_em_branco(linha)) continue;
        estatisticas.operacoes++;
        std::string id = "null";  // > se a linha não tiver "id", a resposta usa null

        try {
            // > parse(texto, nullptr, false): o "false" pede para NÃO lançar exceção
            // > em JSON inválido; nesse caso o resultado vem marcado como "discarded".
            json operacao = json::parse(linha, nullptr, false);
            if (operacao.is_discarded()) throw ErroNaOperacao{"invalid JSON"};
            if (!operacao.is_object()) throw ErroNaOperacao{"operation must be a JSON object"};
            if (operacao.contains("id")) {
                // > Só aceitamos ids simples (número, texto, true/false, null).
                if (!operacao.at("id").is_primitive())
                    throw ErroNaOperacao{"field 'id' must not be an object or an array"};
                id = operacao.at("id").dump();
            }
            executar_operacao(engine, operacao, id, respostas, saida);
        } catch (const ErroNaOperacao& erro) {
            estatisticas.erros++;
            // > O guia de submissão pede o texto do erro no campo "message".
            respostas += "{\"id\":" + id + ",\"status\":\"error\",\"message\":" + em_json(erro.mensagem) + "}\n";
        }

        if (respostas.size() >= LIMITE_BUFFER_RESPOSTAS) descarregar_respostas(engine, respostas, saida);
    }
    if (entrada.bad()) throw std::runtime_error("error reading input");

    // Fim do workload: escreve o que sobrou e garante tudo no disco.
    descarregar_respostas(engine, respostas, saida);
    saida.flush();
    if (!saida) throw std::runtime_error("error writing output");
    engine.sincronizar_com_disco();
    return estatisticas;
}

// ============================== OS QUATRO COMANDOS ==============================

int comando_init(const Argumentos& args) {
    exigir(args.pasta_dados, "data-dir");
    bool criou = inicializar_store(args.pasta_dados, args.forcar);
    // > Mensagens informativas vão para a saída de erro (cerr), para não se misturarem
    // > com resultados que alguém queira capturar da saída padrão (cout).
    if (criou)
        std::cerr << "initialized empty store in " << args.pasta_dados << "\n";
    else
        std::cerr << "store already initialized, data kept: " << args.pasta_dados << "\n";
    return CODIGO_OK;
}

int comando_run(const Argumentos& args) {
    exigir(args.pasta_dados, "data-dir");
    exigir(args.arquivo_entrada, "input");
    exigir(args.arquivo_saida, "output");
    PoliticaSync politica = ler_politica_sync(args.modo_sync);

    // > Entrada e saída podem ser arquivos ou "-" (teclado/pipe e tela). Os ponteiros
    // > apontam para o fluxo escolhido; daqui em diante o código não precisa saber qual é.
    std::ifstream arquivo_entrada;
    std::istream* entrada = &std::cin;
    if (args.arquivo_entrada != "-") {
        arquivo_entrada.open(args.arquivo_entrada, std::ios::binary);
        if (!arquivo_entrada) throw std::runtime_error("cannot open input " + args.arquivo_entrada);
        entrada = &arquivo_entrada;
    }
    std::ofstream arquivo_saida;
    std::ostream* saida = &std::cout;
    if (args.arquivo_saida != "-") {
        arquivo_saida.open(args.arquivo_saida, std::ios::binary | std::ios::trunc);
        if (!arquivo_saida) throw std::runtime_error("cannot open output " + args.arquivo_saida);
        saida = &arquivo_saida;
    }

    auto momento_inicio = std::chrono::steady_clock::now();
    StorageEngine engine(args.pasta_dados, politica);  // > abre, reconstrói o índice e recupera
    auto momento_aberto = std::chrono::steady_clock::now();
    if (engine.bytes_descartados_na_abertura > 0)
        std::cerr << "recovery: discarded " << engine.bytes_descartados_na_abertura
                  << " bytes of an incomplete/corrupted record at the end of the log\n";

    Estatisticas estatisticas = executar_workload(engine, *entrada, *saida);
    auto momento_fim = std::chrono::steady_clock::now();

    // Resumo no stderr. scripts/experimentos.py lê este formato: mudar aqui exige mudar lá.
    // > fprintf é seguro aqui mesmo com sync_with_stdio(false) (veja o main): o stderr não
    // > tem buffer, então nada sai fora de ordem. Usamos fprintf porque "%.6f" é bem mais
    // > curto que std::fixed << std::setprecision(6).
    double segundos_abertura = std::chrono::duration<double>(momento_aberto - momento_inicio).count();
    double segundos_execucao = std::chrono::duration<double>(momento_fim - momento_aberto).count();
    double operacoes_por_segundo = segundos_execucao > 0 ? estatisticas.operacoes / segundos_execucao : 0.0;
    fprintf(stderr,
            "run: %llu ops (%llu errors) in %.6f s (%.0f ops/s); open/recovery %.6f s; live keys %zu; log %llu bytes\n",
            estatisticas.operacoes, estatisticas.erros, segundos_execucao, operacoes_por_segundo, segundos_abertura,
            engine.quantidade_de_chaves(), (unsigned long long)engine.tamanho_do_log());
    return CODIGO_OK;
}

int comando_verify(const Argumentos& args) {
    exigir(args.pasta_dados, "data-dir");
    LaudoDoLog laudo;
    if (args.reparar)
        laudo = reparar_store(args.pasta_dados);
    else
        laudo = verificar_store(args.pasta_dados);

    // > Último registro incompleto = rastro normal de crash; o próximo run o descarta
    // > sozinho ("ok_recoverable"). Registro completo que não confere = corrupção: o run
    // > se recusa a abrir até alguém rodar verify --repair ("corrupted").
    std::string status = "ok";
    if (laudo.problema == FINAL_INCOMPLETO) status = "ok_recoverable";
    if (laudo.problema == REGISTRO_CORROMPIDO) status = "corrupted";

    // > Monta o resultado como um objeto JSON. A biblioteca imprime as chaves em ordem
    // > alfabética.
    json resultado_json;
    resultado_json["status"] = status;
    resultado_json["file_bytes"] = laudo.tamanho_arquivo;
    resultado_json["valid_bytes"] = laudo.fim_valido;
    resultado_json["records"] = laudo.total_registros;
    resultado_json["puts"] = laudo.total_puts;
    resultado_json["deletes"] = laudo.total_deletes;
    resultado_json["live_keys"] = laudo.chaves_vivas;
    if (laudo.problema != SEM_PROBLEMA) {
        resultado_json["problem"]["offset"] = laudo.fim_valido;  // > o registro ruim começa onde a parte válida acaba
        resultado_json["problem"]["reason"] = laudo.motivo_problema;
        resultado_json["problem"]["discardable_bytes"] = laudo.tamanho_arquivo - laudo.fim_valido;
    }
    if (args.reparar) resultado_json["repaired"] = (laudo.problema != SEM_PROBLEMA);
    std::cout << resultado_json.dump(2) << "\n";  // > dump(2) = JSON indentado com 2 espaços

    if (args.reparar) return CODIGO_OK;
    if (laudo.problema == REGISTRO_CORROMPIDO) return CODIGO_CORROMPIDO;
    return CODIGO_OK;
}

int comando_describe() {
    json descricao;
    descricao["name"] = "ed2-storage-engine";
    descricao["version"] = "1.1.0";
    descricao["language"] = "C++17";
    descricao["architecture"] = "append-only log with per-record CRC32 + in-memory hash index (Bitcask-style)";
    descricao["operations"] = {"put", "get", "delete", "verify", "scan"};
    descricao["record_format"] =
        "[header_crc u32][type u8][key u64][value_len u32][value_crc u32][value bytes], little-endian";
    descricao["durability"] =
        "log records reach the OS before any response is written (survives kill -9); fdatasync at most "
        "every second (--sync everysec, default; also always|end|N) and at the end of every run";
    descricao["recovery"] =
        "on open, the log is replayed to rebuild the index; an incomplete last record (torn write) is "
        "truncated; a complete record that fails its CRC is reported as corruption";
    descricao["authors"] = {"Beatriz Fernandes Gama de Lima", "Samara Sena Cocivera de Leo",
                            "Yago Welsing Rodrigues Pereira"};
    std::cout << descricao.dump(2) << "\n";
    return CODIGO_OK;
}

// ============================== MAIN ==============================

int main(int argc, char** argv) {
    // > Desliga a sincronização entre os fluxos do C++ (cin/cout) e os do C (scanf/printf).
    // > Deixa a leitura e a escrita bem mais rápidas.
    std::ios::sync_with_stdio(false);

    if (argc < 2) {
        std::cerr << TEXTO_DE_USO;
        return CODIGO_USO_INCORRETO;
    }
    std::string comando = argv[1];

    // > Qualquer erro em qualquer ponto do programa "sobe" até aqui como exceção, e é
    // > aqui que ele vira mensagem na tela e código de saída.
    try {
        // > O comando é conferido antes das opções: assim "engine inti --data-dir x" acusa
        // > o comando errado, e não a opção.
        if (comando != "init" && comando != "run" && comando != "verify" && comando != "describe")
            throw ErroDeUso{"unknown command '" + comando + "'"};
        Argumentos args = ler_argumentos(comando, argc, argv);
        if (comando == "init") return comando_init(args);
        if (comando == "run") return comando_run(args);
        if (comando == "verify") return comando_verify(args);
        return comando_describe();
    } catch (const ErroDeUso& erro) {
        std::cerr << "error: " << erro.mensagem << "\n" << TEXTO_DE_USO;
        return CODIGO_USO_INCORRETO;
    } catch (const std::exception& erro) {
        // > std::exception é a "mãe" de todas as exceções da biblioteca padrão, incluindo
        // > as std::runtime_error que o engine lança.
        std::cerr << "error: " << erro.what() << "\n";
        return CODIGO_ERRO_EXECUCAO;
    }
}
