#pragma once

// Storage engine da Etapa 1: log append-only em disco + índice hash em RAM
// (arquitetura no estilo Bitcask).
//
//   - PUT/DELETE: acrescentam um registro no fim do log e atualizam o índice.
//   - GET: consulta o índice (chave -> posição no arquivo) e lê só o valor.
//   - Ao abrir: relê o log do início para reconstruir o índice e descarta um
//     registro final incompleto deixado por um crash.

#include <chrono>
#include <cstdint>
#include <functional>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>

namespace ed2 {

// Erro de execução do engine (E/S, arquivo corrompido etc.).
struct EngineError : std::runtime_error {
    explicit EngineError(const std::string& message) : std::runtime_error(message) {}
};

// Quando chamar fdatasync(), que garante os dados até contra queda de energia.
// Contra um crash do processo (kill -9) basta o dado ter chegado ao sistema
// operacional, o que sempre acontece antes de uma resposta ser escrita.
struct EngineOptions {
    uint64_t sync_every_writes = 0;  // N > 0: a cada N escritas (1 = toda escrita)
    uint64_t sync_every_ms = 1000;   // > 0: no máximo a cada X ms (padrão: 1 s)
    // Os dois iguais a 0: só no fim do `run`.
};

// Resultado de uma varredura completa do log (usado ao abrir e no `verify`).
struct LogScan {
    enum class Problem {
        None,
        TornTail,    // último registro incompleto: assinatura de crash, recuperável
        Corruption,  // registro completo mas inválido: dados danificados
    };

    bool header_ok = false;
    uint64_t file_size = 0;
    uint64_t valid_end = 0;  // fim do último registro válido
    uint64_t records = 0, puts = 0, deletes = 0;
    uint64_t live_keys = 0;
    Problem problem = Problem::None;
    uint64_t problem_offset = 0;
    std::string problem_reason;
};

class StorageEngine {
public:
    // Cria o diretório e um log vazio. Se já existir um log válido, mantém os
    // dados (a menos que `force` seja true, que apaga e recria).
    // Retorna false se o store já existia e foi mantido.
    static bool initialize(const std::string& data_dir, bool force);

    // Verificação somente-leitura do log. Não altera nada no disco.
    static LogScan verify(const std::string& data_dir);

    // Reparo manual (verify --repair): corta o log no fim do último registro
    // válido, descartando tudo depois dele. Devolve o diagnóstico de antes.
    static LogScan repair(const std::string& data_dir);

    // Abre (criando se necessário), reconstrói o índice e faz a recuperação.
    explicit StorageEngine(const std::string& data_dir, EngineOptions opts = {});
    ~StorageEngine();  // flush + fsync + fecha

    StorageEngine(const StorageEngine&) = delete;
    StorageEngine& operator=(const StorageEngine&) = delete;

    void put(uint64_t key, std::string_view value);
    std::optional<std::string> get(uint64_t key);
    bool remove(uint64_t key);  // false se a chave não existia

    // Chama visit(chave, valor) para cada chave em [start, end], em ordem crescente.
    // O string_view só é válido durante a chamada.
    void scan(uint64_t start, uint64_t end, const std::function<void(uint64_t, std::string_view)>& visit);

    void flush();  // buffer do programa -> sistema operacional (sobrevive a kill -9)
    void sync();   // flush + fdatasync (sobrevive a queda de energia)

    size_t live_keys() const { return index_.size(); }
    uint64_t log_size() const { return flushed_end_ + wbuf_.size(); }
    uint64_t recovered_bytes() const { return recovered_bytes_; }

private:
    // Onde está o valor de uma chave dentro do arquivo.
    struct Location {
        uint64_t offset;  // posição do primeiro byte do valor
        uint32_t length;
    };

    void append(uint8_t type, uint64_t key, std::string_view value);
    void read_value(const Location& loc, std::string& out);
    void close_noexcept();

    std::string path_;
    EngineOptions opts_;
    int fd_ = -1;
    std::unordered_map<uint64_t, Location> index_;

    // Registros ainda não enviados ao SO. Começam na posição flushed_end_.
    std::string wbuf_;
    uint64_t flushed_end_ = 0;
    uint64_t writes_since_sync_ = 0;
    std::chrono::steady_clock::time_point last_sync_;
    uint64_t recovered_bytes_ = 0;
};

}  // namespace ed2
