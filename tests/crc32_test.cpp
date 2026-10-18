// Confere o CRC32 contra o vetor de teste padrão e contra a versão byte-a-byte.
#include <cstdio>
#include <cstring>
#include <string>

#include "crc32.hpp"

static uint32_t crc32_slow(const unsigned char* p, size_t n) {
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < n; ++i) {
        c ^= p[i];
        for (int k = 0; k < 8; ++k) c = (c & 1) ? (c >> 1) ^ 0xEDB88320u : c >> 1;
    }
    return ~c;
}

int main() {
    int failures = 0;
    if (ed2::crc32("123456789", 9) != 0xCBF43926u) {
        std::puts("FAIL: crc32(\"123456789\") != 0xCBF43926");
        ++failures;
    }
    std::string data;
    for (int i = 0; i < 5000; ++i) data += char((i * 131 + 7) & 0xFF);
    for (size_t len = 0; len < data.size(); len += 37) {
        auto* p = reinterpret_cast<const unsigned char*>(data.data());
        if (ed2::crc32(p, len) != crc32_slow(p, len)) {
            std::printf("FAIL: length %zu\n", len);
            ++failures;
        }
        // cálculo em dois pedaços deve dar o mesmo resultado
        size_t half = len / 3;
        if (ed2::crc32(p + half, len - half, ed2::crc32(p, half)) != crc32_slow(p, len)) {
            std::printf("FAIL: incremental length %zu\n", len);
            ++failures;
        }
    }
    std::puts(failures ? "crc32_test: FAILED" : "crc32_test: OK");
    return failures ? 1 : 0;
}
