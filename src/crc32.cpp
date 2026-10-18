#include "crc32.hpp"

namespace ed2 {
namespace {

constexpr uint32_t kPoly = 0xEDB88320u;  // polinômio 0x04C11DB7 com os bits invertidos

// Tabela clássica de 256 entradas: o CRC de cada valor possível de um byte.
// Com ela o CRC é calculado um byte por vez, em vez de um bit por vez.
struct Table {
    uint32_t t[256];
    Table() {
        for (uint32_t i = 0; i < 256; ++i) {
            uint32_t c = i;
            for (int k = 0; k < 8; ++k) c = (c & 1) ? (c >> 1) ^ kPoly : (c >> 1);
            t[i] = c;
        }
    }
};

const Table kTable;  // montada uma vez, quando o programa começa

}  // namespace

uint32_t crc32(const void* data, size_t len, uint32_t crc) {
    const auto* p = static_cast<const uint8_t*>(data);
    crc = ~crc;
    while (len--) crc = (crc >> 8) ^ kTable.t[(crc ^ *p++) & 0xFF];
    return ~crc;
}

}  // namespace ed2
