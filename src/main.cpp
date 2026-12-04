// main.cpp
// Programa principal: lê o workload em JSON Lines, executa cada operação no engine
// e escreve uma resposta JSON por linha.
//
//   engine --data-dir PASTA --input ARQUIVO --output ARQUIVO
//
// ("-" no lugar de um arquivo = entrada ou saída padrão.)
// Códigos de saída: 0 = ok, 2 = uso incorreto, 3 = erro de execução (E/S, store corrompido...).

#include <chrono>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <string>

#include "engine.hpp"
#include "json.hpp"

using json = nlohmann::json;

// Códigos de saída do programa.
const int CODIGO_OK = 0;
const int CODIGO_USO_INCORRETO = 2;
const int CODIGO_ERRO_EXECUCAO = 3;

// As respostas são acumuladas num texto e escritas no arquivo de saída em blocos de 64 KiB.
const size_t LIMITE_BUFFER_RESPOSTAS = 64 * 1024;

const char* TEXTO_DE_USO = "usage: engine --data-dir DIR --input FILE --output FILE\n";

// Erro de uso da linha de comando (opção desconhecida, opção faltando...) -> código 2.
struct ErroDeUso {
    std::string mensagem;
};

// Erro numa linha do workload -> vira a resposta {"status":"error"} e o run continua.
struct ErroNaOperacao {
    std::string mensagem;
};

// As opções que podem aparecer na linha de comando.
struct Argumentos {
    std::string pasta_dados;      // --data-dir
    std::string arquivo_entrada;  // --input  ("-" = entrada padrão)
    std::string arquivo_saida;    // --output ("-" = saída padrão)
};

// Contadores da execução, impressos no final.
struct Estatisticas {
    unsigned long long operacoes = 0;  // linhas não vazias processadas
    unsigned long long erros = 0;      // respostas com status "error"
};

// ============================== LINHA DE COMANDO ==============================

Argumentos ler_argumentos(int argc, char** argv) {
    Argumentos args;
    for (int i = 1; i < argc; i += 2) {
        std::string opcao = argv[i];
        if (opcao != "--data-dir" && opcao != "--input" && opcao != "--output")
            throw ErroDeUso{"unknown option " + opcao};
        if (i + 1 >= argc) throw ErroDeUso{"missing value for " + opcao};
        std::string valor = argv[i + 1];

        if (opcao == "--data-dir") args.pasta_dados = valor;
        if (opcao == "--input") args.arquivo_entrada = valor;
        if (opcao == "--output") args.arquivo_saida = valor;
    }
    return args;
}

// Garante que uma opção obrigatória foi informada.
void exigir(const std::string& valor, const std::string& nome_opcao) {
    if (valor.empty()) throw ErroDeUso{"missing --" + nome_opcao};
}

// ============================== PROTOCOLO JSON LINES ==============================

// Texto JSON de uma string, já com aspas e escapes (ex.: a"b vira "a\"b").
std::string em_json(const std::string& texto) {
    return json(texto).dump();
}

// Lê um campo que deve ser uma chave uint64 (0 a 2^64-1).
uint64_t ler_chave(const json& operacao, const std::string& campo) {
    if (!operacao.contains(campo)) throw ErroNaOperacao{"missing field '" + campo + "'"};
    const json& numero = operacao.at(campo);
    if (numero.is_number_unsigned()) return numero.get<uint64_t>();
    // "-0" é aceito como 0 (é JSON válido, e o oráculo em Python também aceita).
    if (numero.is_number_integer() && numero.get<int64_t>() == 0) return 0;
    throw ErroNaOperacao{"field '" + campo + "' must be an integer between 0 and 2^64-1"};
}

// Escreve as respostas acumuladas. O log vai para o SO ANTES das respostas: toda resposta
// "ok" escrita corresponde a um registro que já sobrevive a kill -9.
void descarregar_respostas(StorageEngine& engine, std::string& respostas, std::ostream& saida) {
    engine.enviar_log_ao_sistema();
    saida.write(respostas.data(), respostas.size());
    if (!saida) throw std::runtime_error("error writing output");
    respostas.clear();
}

// Executa uma operação já convertida de JSON e acrescenta a resposta em `respostas`.
void executar_operacao(StorageEngine& engine, const json& operacao, const std::string& id, std::string& respostas) {
    if (!operacao.contains("op") || !operacao.at("op").is_string())
        throw ErroNaOperacao{"missing or invalid field 'op'"};
    std::string nome_operacao = operacao.at("op").get<std::string>();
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

    } else if (nome_operacao == "verify") {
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
    std::string respostas;
    std::string linha;

    while (std::getline(entrada, linha)) {
        if (linha_em_branco(linha)) continue;
        estatisticas.operacoes++;
        std::string id = "null";

        try {
            json operacao = json::parse(linha, nullptr, false);
            if (operacao.is_discarded()) throw ErroNaOperacao{"invalid JSON"};
            if (!operacao.is_object()) throw ErroNaOperacao{"operation must be a JSON object"};
            if (operacao.contains("id")) {
                if (!operacao.at("id").is_primitive())
                    throw ErroNaOperacao{"field 'id' must not be an object or an array"};
                id = operacao.at("id").dump();
            }
            executar_operacao(engine, operacao, id, respostas);
        } catch (const ErroNaOperacao& erro) {
            estatisticas.erros++;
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

// ============================== EXECUÇÃO ==============================

int executar(const Argumentos& args) {
    exigir(args.pasta_dados, "data-dir");
    exigir(args.arquivo_entrada, "input");
    exigir(args.arquivo_saida, "output");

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
    StorageEngine engine(args.pasta_dados);
    auto momento_aberto = std::chrono::steady_clock::now();
    if (engine.bytes_descartados_na_abertura > 0)
        std::cerr << "recovery: discarded " << engine.bytes_descartados_na_abertura
                  << " bytes of an incomplete/corrupted record at the end of the log\n";

    Estatisticas estatisticas = executar_workload(engine, *entrada, *saida);
    auto momento_fim = std::chrono::steady_clock::now();

    // Resumo no stderr. tests/workloads_relatorio.py lê o tempo de abertura daqui.
    double segundos_abertura = std::chrono::duration<double>(momento_aberto - momento_inicio).count();
    double segundos_execucao = std::chrono::duration<double>(momento_fim - momento_aberto).count();
    double operacoes_por_segundo = segundos_execucao > 0 ? estatisticas.operacoes / segundos_execucao : 0.0;
    fprintf(stderr,
            "run: %llu ops (%llu errors) in %.6f s (%.0f ops/s); open/recovery %.6f s; live keys %zu; log %llu bytes\n",
            estatisticas.operacoes, estatisticas.erros, segundos_execucao, operacoes_por_segundo, segundos_abertura,
            engine.quantidade_de_chaves(), (unsigned long long)engine.tamanho_do_log());
    return CODIGO_OK;
}

// ============================== MAIN ==============================

int main(int argc, char** argv) {
    std::ios::sync_with_stdio(false);

    if (argc < 2) {
        std::cerr << TEXTO_DE_USO;
        return CODIGO_USO_INCORRETO;
    }
    try {
        return executar(ler_argumentos(argc, argv));
    } catch (const ErroDeUso& erro) {
        std::cerr << "error: " << erro.mensagem << "\n" << TEXTO_DE_USO;
        return CODIGO_USO_INCORRETO;
    } catch (const std::exception& erro) {
        std::cerr << "error: " << erro.what() << "\n";
        return CODIGO_ERRO_EXECUCAO;
    }
}
