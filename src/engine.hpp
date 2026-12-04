// engine.hpp
// Declarações do storage engine: log em disco + índice hash em RAM.

#pragma once

#include <chrono>
#include <cstdint>
#include <string>
#include <unordered_map>

// Maior valor aceito num PUT. Um campo "tamanho" maior que isso no arquivo só pode ser lixo.
const uint32_t TAMANHO_MAXIMO_VALOR = 512u * 1024 * 1024;  // 512 MiB

// Onde está o valor de uma chave dentro do store.log.
struct LocalDoValor {
    uint64_t posicao;  // posição (em bytes, a partir do início do arquivo) do 1º byte do valor
    uint32_t tamanho;  // tamanho do valor em bytes
};

// Tipos de problema que a leitura do log pode encontrar.
enum TipoProblema {
    SEM_PROBLEMA,
    FINAL_INCOMPLETO,     // último registro cortado por um crash: descartado ao abrir
    REGISTRO_CORROMPIDO,  // registro completo com CRC errado: o run se recusa a abrir
};

// Resultado de uma leitura completa do log (usado ao abrir o store e no VERIFY).
struct LaudoDoLog {
    bool cabecalho_valido = false;  // os 16 primeiros bytes são de um store nosso?
    uint64_t tamanho_arquivo = 0;
    uint64_t fim_valido = 0;        // posição logo depois do último registro válido
    TipoProblema problema = SEM_PROBLEMA;  // se houver problema, ele começa em fim_valido
    std::string motivo_problema;
};

class StorageEngine {
public:
    // Abre o store (criando se não existir), reconstrói o índice e faz a recuperação.
    explicit StorageEngine(const std::string& pasta_dados);
    ~StorageEngine();

    // Proíbe copiar um engine: duas cópias fechariam o mesmo arquivo duas vezes.
    StorageEngine(const StorageEngine&) = delete;
    StorageEngine& operator=(const StorageEngine&) = delete;

    void gravar(uint64_t chave, const std::string& valor);  // PUT
    bool buscar(uint64_t chave, std::string& valor);        // GET (false = não existe)
    bool apagar(uint64_t chave);                            // DELETE (false = não existia)

    void enviar_log_ao_sistema();  // buffer do programa -> SO (sobrevive a kill -9)
    void sincronizar_com_disco();  // envia ao SO e chama fdatasync (sobrevive a queda de energia)

    // VERIFY: relê o store.log do disco, confere todos os CRCs e compara com o índice.
    // Devolve "" se está tudo certo, ou a descrição do problema.
    std::string verificar_integridade();

    size_t quantidade_de_chaves() const { return indice.size(); }
    uint64_t tamanho_do_log() const { return posicao_fim_enviado + buffer_escrita.size(); }

    uint64_t bytes_descartados_na_abertura = 0;  // cortados do fim do log pela recuperação

private:
    void acrescentar_registro(uint8_t tipo, uint64_t chave, const std::string& valor);
    void ler_valor_do_arquivo(const LocalDoValor& local, std::string& valor);

    std::string caminho_log;  // ex.: "/data/store.log"
    int descritor_log = -1;   // store.log aberto para leitura e escrita

    // O índice: para cada chave viva, onde está o valor mais recente no arquivo.
    std::unordered_map<uint64_t, LocalDoValor> indice;

    // Registros já aceitos mas ainda não entregues ao SO.
    std::string buffer_escrita;

    uint64_t posicao_fim_enviado = 0;  // bytes do log já entregues ao SO; o buffer continua daqui

    uint64_t escritas_desde_ultimo_sync = 0;
    std::chrono::steady_clock::time_point momento_ultimo_sync;
};
