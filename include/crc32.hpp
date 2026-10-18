#pragma once

#include <cstddef>
#include <cstdint>

namespace ed2 {

// CRC-32 (IEEE 802.3, o mesmo do zip/PNG/Ethernet).
// Detecta qualquer alteração de 1 bit e qualquer rajada de erros de até 32 bits.
// O parâmetro `crc` permite calcular em pedaços: crc32(b, nb, crc32(a, na)).
uint32_t crc32(const void* data, size_t len, uint32_t crc = 0);

}  // namespace ed2
