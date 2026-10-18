// Interface de linha de comando:
//
//   engine init     --data-dir DIR [--force]
//   engine run      --data-dir DIR --input FILE --output FILE [--sync MODO]
//   engine verify   --data-dir DIR [--repair]
//   engine describe
//
// --sync controla quando chamar fdatasync (durabilidade contra queda de energia):
//   everysec (padrão) = no máximo a cada 1 s | always = a cada escrita
//   end = só no fim do run                   | N = a cada N escritas
//
// Códigos de saída: 0 = ok, 1 = verify encontrou corrupção,
//                   2 = uso incorreto, 3 = erro de execução (E/S, store corrompido...)

#include <chrono>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <string>

#include <fcntl.h>
#include <unistd.h>

#include <nlohmann/json.hpp>

#include "storage_engine.hpp"
#include "workload_runner.hpp"

using json = nlohmann::json;

namespace {

constexpr int kExitOk = 0, kExitCorrupt = 1, kExitUsage = 2, kExitError = 3;

const char* kUsage =
    "usage:\n"
    "  engine init     --data-dir DIR [--force]\n"
    "  engine run      --data-dir DIR --input FILE --output FILE [--sync always|everysec|end|N]\n"
    "  engine verify   --data-dir DIR [--repair]\n"
    "  engine describe\n";

struct UsageError {
    std::string message;
};

// Aceita "--opcao valor" e "--opcao=valor". Opções sem valor: --force, --repair.
// Qualquer opção fora de `allowed` é erro (evita erros de digitação silenciosos).
std::map<std::string, std::string> parse_options(int argc, char** argv, const std::set<std::string>& allowed) {
    std::map<std::string, std::string> opts;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg.substr(0, 2) != "--") throw UsageError{"unexpected argument '" + arg + "'"};
        arg = arg.substr(2);
        std::string name = arg.substr(0, arg.find('='));
        if (!allowed.count(name)) throw UsageError{"unknown option --" + name};
        size_t eq = arg.find('=');
        if (eq != std::string::npos) {
            opts[name] = arg.substr(eq + 1);
        } else if (arg == "force" || arg == "repair") {
            opts[arg] = "1";
        } else {
            if (i + 1 >= argc) throw UsageError{"missing value for --" + arg};
            opts[arg] = argv[++i];
        }
    }
    return opts;
}

std::string require(const std::map<std::string, std::string>& opts, const std::string& name) {
    auto it = opts.find(name);
    if (it == opts.end() || it->second.empty()) throw UsageError{"missing --" + name};
    return it->second;
}

int cmd_init(const std::map<std::string, std::string>& opts) {
    std::string dir = require(opts, "data-dir");
    bool created = ed2::StorageEngine::initialize(dir, opts.count("force") > 0);
    std::cerr << (created ? "initialized empty store in " : "store already initialized, data kept: ") << dir
              << "\n";
    return kExitOk;
}

int cmd_run(const std::map<std::string, std::string>& opts) {
    std::string dir = require(opts, "data-dir");
    std::string input = require(opts, "input");
    std::string output = require(opts, "output");

    ed2::EngineOptions eo;  // padrão: everysec
    if (opts.count("sync")) {
        const std::string& mode = opts.at("sync");
        eo.sync_every_ms = 0;
        if (mode == "always") {
            eo.sync_every_writes = 1;
        } else if (mode == "everysec") {
            eo.sync_every_ms = 1000;
        } else if (mode == "end") {
            // nada: só o sync final do run
        } else if (!mode.empty() && mode.find_first_not_of("0123456789") == std::string::npos) {
            eo.sync_every_writes = std::stoull(mode);
        } else {
            throw UsageError{"invalid --sync (use always, everysec, end or a number)"};
        }
    }

    std::ifstream file_in;
    std::istream* in = &std::cin;
    if (input != "-") {
        file_in.open(input, std::ios::binary);
        if (!file_in) throw ed2::EngineError("cannot open input " + input);
        in = &file_in;
    }
    int out_fd = 1;
    if (output != "-") {
        out_fd = ::open(output.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (out_fd < 0) throw ed2::EngineError("cannot open output " + output);
    }

    auto t0 = std::chrono::steady_clock::now();
    ed2::StorageEngine engine(dir, eo);
    auto t1 = std::chrono::steady_clock::now();
    if (engine.recovered_bytes() > 0)
        std::cerr << "recovery: discarded " << engine.recovered_bytes()
                  << " bytes of an incomplete/corrupted record at the end of the log\n";

    ed2::RunStats st = ed2::run_workload(engine, *in, out_fd);
    auto t2 = std::chrono::steady_clock::now();
    if (out_fd != 1) ::close(out_fd);

    double open_s = std::chrono::duration<double>(t1 - t0).count();
    double run_s = std::chrono::duration<double>(t2 - t1).count();
    std::fprintf(stderr,
                 "run: %llu ops (%llu errors) in %.3f s (%.0f ops/s); open/recovery %.3f s; "
                 "live keys %zu; log %llu bytes\n",
                 (unsigned long long)st.operations, (unsigned long long)st.errors, run_s,
                 run_s > 0 ? st.operations / run_s : 0.0, open_s, engine.live_keys(),
                 (unsigned long long)engine.log_size());
    return kExitOk;
}

int cmd_verify(const std::map<std::string, std::string>& opts) {
    std::string dir = require(opts, "data-dir");
    bool repair = opts.count("repair") > 0;
    ed2::LogScan s = repair ? ed2::StorageEngine::repair(dir) : ed2::StorageEngine::verify(dir);

    // Um último registro incompleto é o rastro normal de um crash: o próximo
    // `run` o descarta sozinho. Já um registro completo que não confere é
    // corrupção: o `run` se recusa a abrir até alguém rodar `verify --repair`.
    const char* status = s.problem == ed2::LogScan::Problem::None       ? "ok"
                         : s.problem == ed2::LogScan::Problem::TornTail ? "ok_recoverable"
                                                                        : "corrupted";
    json report = {
        {"status", status},         {"file_bytes", s.file_size}, {"valid_bytes", s.valid_end},
        {"records", s.records},     {"puts", s.puts},            {"deletes", s.deletes},
        {"live_keys", s.live_keys},
    };
    if (s.problem != ed2::LogScan::Problem::None) {
        report["problem"] = {{"offset", s.problem_offset},
                             {"reason", s.problem_reason},
                             {"discardable_bytes", s.file_size - s.valid_end}};
    }
    if (repair) report["repaired"] = s.problem != ed2::LogScan::Problem::None;
    std::cout << report.dump(2) << "\n";
    if (repair) return kExitOk;
    return s.problem == ed2::LogScan::Problem::Corruption ? kExitCorrupt : kExitOk;
}

int cmd_describe() {
    json d = {
        {"name", "ed2-storage-engine"},
        {"version", "1.0.0"},
        {"stage", 1},
        {"language", "C++17"},
        {"architecture", "append-only log with per-record CRC32 + in-memory hash index (Bitcask-style)"},
        {"operations", {"put", "get", "delete", "scan"}},
        {"record_format",
         "[header_crc u32][type u8][key u64][value_len u32][value_crc u32][value bytes], little-endian"},
        {"durability",
         "log records reach the OS before any response is written (survives kill -9); fdatasync at most "
         "every second (--sync everysec, default; also always|end|N) and at the end of every run"},
        {"recovery",
         "on open, the log is replayed to rebuild the index; an incomplete last record (torn write) is "
         "truncated; a complete record that fails its CRC is reported as corruption"},
        {"authors",
         {"Beatriz Fernandes Gama de Lima", "Samara Sena Cocivera de Leo", "Yago Welsing Rodrigues Pereira"}},
    };
    std::cout << d.dump(2) << "\n";
    return kExitOk;
}

}  // namespace

int main(int argc, char** argv) {
    std::ios::sync_with_stdio(false);
    if (argc < 2) {
        std::cerr << kUsage;
        return kExitUsage;
    }
    std::string cmd = argv[1];
    try {
        if (cmd == "init") return cmd_init(parse_options(argc, argv, {"data-dir", "force"}));
        if (cmd == "run") return cmd_run(parse_options(argc, argv, {"data-dir", "input", "output", "sync"}));
        if (cmd == "verify") return cmd_verify(parse_options(argc, argv, {"data-dir", "repair"}));
        if (cmd == "describe") {
            parse_options(argc, argv, {"data-dir"});  // --data-dir é aceito e ignorado
            return cmd_describe();
        }
        throw UsageError{"unknown command '" + cmd + "'"};
    } catch (const UsageError& e) {
        std::cerr << "error: " << e.message << "\n" << kUsage;
        return kExitUsage;
    } catch (const std::exception& e) {
        std::cerr << "error: " << e.what() << "\n";
        return kExitError;
    }
}
