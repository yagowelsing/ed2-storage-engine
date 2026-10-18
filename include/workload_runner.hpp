#pragma once

// Executa um workload em JSON Lines: lê uma operação por linha e escreve
// uma resposta por linha, repetindo o "id" da operação.

#include <cstdint>
#include <istream>

#include "storage_engine.hpp"

namespace ed2 {

struct RunStats {
    uint64_t operations = 0;  // linhas não vazias processadas
    uint64_t errors = 0;      // respostas com status "error"
};

// `out_fd` é o descritor do arquivo de saída (ou 1 para stdout).
RunStats run_workload(StorageEngine& engine, std::istream& in, int out_fd);

}  // namespace ed2
