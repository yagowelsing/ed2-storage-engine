#include "workload_runner.hpp"

#include <cstdio>
#include <string>
#include <string_view>

#include <nlohmann/json.hpp>

#include "io_util.hpp"
#include "log_format.hpp"

namespace ed2 {

using json = nlohmann::json;

namespace {

// Respostas acumulam num buffer e são gravadas em blocos.
// Regra de ouro: antes de gravar qualquer resposta, os registros do log vão
// para o SO (engine.flush()). Assim, se uma resposta "ok" existe no arquivo
// de saída, a operação correspondente sobrevive a um kill -9.
class ResponseWriter {
public:
    ResponseWriter(StorageEngine& engine, int fd) : engine_(engine), fd_(fd) {}

    std::string& buffer() { return buf_; }

    void maybe_flush() {
        if (buf_.size() >= (64 << 10)) flush();  // a cada 64 KiB de respostas
    }

    void flush() {
        engine_.flush();
        io::write_fully(fd_, buf_.data(), buf_.size(), "write output");
        buf_.clear();
    }

private:
    StorageEngine& engine_;
    int fd_;
    std::string buf_;
};

void append_json_string(std::string& out, std::string_view s) {
    out += '"';
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char esc[8];
                    std::snprintf(esc, sizeof esc, "\\u%04x", c);
                    out += esc;
                } else {
                    out += char(c);  // bytes UTF-8 passam direto
                }
        }
    }
    out += '"';
}

// Erro de validação de uma linha: vira uma resposta {"status":"error"}.
struct BadRequest {
    std::string message;
};

uint64_t require_key(const json& op, const char* field) {
    auto it = op.find(field);
    if (it == op.end()) throw BadRequest{std::string("missing field '") + field + "'"};
    // O parser guarda inteiros não negativos como "unsigned" (0..2^64-1).
    // "-0" chega como inteiro com sinal igual a 0 e também é aceito.
    if (it->is_number_unsigned()) return it->get<uint64_t>();
    if (it->is_number_integer() && it->get<int64_t>() == 0) return 0;
    throw BadRequest{std::string("field '") + field + "' must be an integer between 0 and 2^64-1"};
}

void begin_response(std::string& out, const std::string& id, const char* status) {
    out += "{\"id\":";
    out += id;
    out += ",\"status\":\"";
    out += status;
    out += '"';
}

// Executa uma operação já parseada e escreve a resposta (sem o '}' final).
void execute(StorageEngine& engine, ResponseWriter& writer, const json& op, const std::string& id) {
    std::string& out = writer.buffer();
    auto op_it = op.find("op");
    if (op_it == op.end() || !op_it->is_string()) throw BadRequest{"missing or invalid field 'op'"};
    const std::string& name = op_it->get_ref<const std::string&>();

    if (name == "put") {
        uint64_t key = require_key(op, "key");
        auto v = op.find("value");
        if (v == op.end() || !v->is_string()) throw BadRequest{"field 'value' must be a string"};
        const std::string& value = v->get_ref<const std::string&>();
        if (value.size() > fmt::kMaxValueSize) throw BadRequest{"value too large"};
        engine.put(key, value);
        begin_response(out, id, "ok");
    } else if (name == "get") {
        uint64_t key = require_key(op, "key");
        if (auto value = engine.get(key)) {
            begin_response(out, id, "ok");
            out += ",\"value\":";
            append_json_string(out, *value);
        } else {
            begin_response(out, id, "not_found");
        }
    } else if (name == "delete") {
        uint64_t key = require_key(op, "key");
        // ASSUMIDO: apagar chave inexistente responde "not_found" (o enunciado não define).
        begin_response(out, id, engine.remove(key) ? "ok" : "not_found");
    } else if (name == "scan") {
        uint64_t start = require_key(op, "start");
        uint64_t end = require_key(op, "end");
        begin_response(out, id, "ok");
        out += ",\"records\":[";
        bool first = true;
        // Os registros vão direto para o buffer de saída, que é esvaziado aos
        // poucos: um scan enorme não precisa caber inteiro na memória.
        engine.scan(start, end, [&](uint64_t key, std::string_view value) {
            if (!first) out += ',';
            first = false;
            out += "{\"key\":";
            out += std::to_string(key);
            out += ",\"value\":";
            append_json_string(out, value);
            out += '}';
            writer.maybe_flush();
        });
        out += ']';
    } else {
        throw BadRequest{"unknown op '" + name + "'"};
    }
}

bool is_blank(const std::string& line) {
    for (char c : line)
        if (c != ' ' && c != '\t' && c != '\r') return false;
    return true;
}

}  // namespace

RunStats run_workload(StorageEngine& engine, std::istream& in, int out_fd) {
    RunStats stats;
    ResponseWriter writer(engine, out_fd);
    std::string line;

    while (std::getline(in, line)) {
        if (is_blank(line)) continue;
        ++stats.operations;
        std::string& out = writer.buffer();

        json op = json::parse(line, nullptr, /*allow_exceptions=*/false);
        std::string id = "null";
        const size_t mark = out.size();
        try {
            if (op.is_discarded()) throw BadRequest{"invalid JSON"};
            if (!op.is_object()) throw BadRequest{"operation must be a JSON object"};
            if (op.contains("id")) {
                // Só ids simples (número, texto, null); objetos/listas são rejeitados.
                if (!op["id"].is_primitive()) throw BadRequest{"field 'id' must not be an object or an array"};
                id = op["id"].dump();
            }
            execute(engine, writer, op, id);
        } catch (const BadRequest& e) {
            out.resize(mark);  // descarta resposta parcial
            ++stats.errors;
            begin_response(out, id, "error");
            out += ",\"error\":";
            append_json_string(out, e.message);
        }
        out += "}\n";
        writer.maybe_flush();
    }
    if (in.bad()) throw EngineError("error reading input");

    writer.flush();
    engine.sync();  // fim do run: tudo durável em disco
    return stats;
}

}  // namespace ed2
