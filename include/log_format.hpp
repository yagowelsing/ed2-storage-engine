#pragma once

// Formato binário do arquivo de log (store.log).
//
//   Cabeçalho do arquivo (16 bytes, escrito uma vez no init):
//   | magic "ED2E" | versão u32 | reservado u32 | CRC32 dos 12 bytes anteriores |
//
//   Cada registro (21 bytes + valor), sempre acrescentado no FIM do arquivo:
//   +-----------+------+---------+------------+-----------+-----------+
//   | CRC cab.  | tipo | chave   | tam. valor | CRC valor | valor     |
//   | u32       | u8   | u64     | u32        | u32       | N bytes   |
//   +-----------+------+---------+------------+-----------+-----------+
//   - "CRC cab." cobre os 17 bytes seguintes (tipo, chave, tamanho, CRC valor).
//   - "CRC valor" cobre só o valor.
//   Ter um CRC só para o cabeçalho permite confiar no campo "tamanho" antes de
//   ler o valor: assim sabemos distinguir um registro cortado por um crash
//   (cabeçalho íntegro, valor incompleto) de um registro corrompido.
//   Inteiros são gravados em little-endian, independente da máquina.

#include <cstdint>
#include <cstring>
#include <string>
#include <string_view>

#include "crc32.hpp"

namespace ed2::fmt {

constexpr char kLogFileName[] = "store.log";

constexpr uint8_t kMagic[4] = {'E', 'D', '2', 'E'};
constexpr uint32_t kVersion = 1;
constexpr size_t kFileHeaderSize = 16;

constexpr size_t kRecordHeaderSize = 21;  // crc_cab(4) + tipo(1) + chave(8) + tamanho(4) + crc_valor(4)

// Limite de sanidade: um campo "tamanho" maior que isso só pode ser lixo.
constexpr uint32_t kMaxValueSize = 512u << 20;  // 512 MiB

enum class RecordType : uint8_t {
    Put = 1,
    Delete = 2,  // "tombstone": marca que a chave foi apagada
};

inline bool valid_type(uint8_t t) { return t == uint8_t(RecordType::Put) || t == uint8_t(RecordType::Delete); }

inline void put_u32(uint8_t* p, uint32_t v) {
    for (int i = 0; i < 4; ++i) p[i] = uint8_t(v >> (8 * i));
}
inline void put_u64(uint8_t* p, uint64_t v) {
    for (int i = 0; i < 8; ++i) p[i] = uint8_t(v >> (8 * i));
}
inline uint32_t get_u32(const uint8_t* p) {
    uint32_t v = 0;
    for (int i = 3; i >= 0; --i) v = (v << 8) | p[i];
    return v;
}
inline uint64_t get_u64(const uint8_t* p) {
    uint64_t v = 0;
    for (int i = 7; i >= 0; --i) v = (v << 8) | p[i];
    return v;
}

// Campos de um cabeçalho de registro já decodificado.
struct RecordHeader {
    uint32_t header_crc;
    uint8_t type;
    uint64_t key;
    uint32_t value_len;
    uint32_t value_crc;
};

inline RecordHeader decode_record_header(const uint8_t h[kRecordHeaderSize]) {
    return {get_u32(h), h[4], get_u64(h + 5), get_u32(h + 13), get_u32(h + 17)};
}

inline bool record_header_crc_ok(const uint8_t h[kRecordHeaderSize]) {
    return crc32(h + 4, kRecordHeaderSize - 4) == get_u32(h);
}

inline void encode_file_header(uint8_t out[kFileHeaderSize]) {
    std::memcpy(out, kMagic, 4);
    put_u32(out + 4, kVersion);
    put_u32(out + 8, 0);
    put_u32(out + 12, crc32(out, 12));
}

inline bool file_header_ok(const uint8_t h[kFileHeaderSize]) {
    return std::memcmp(h, kMagic, 4) == 0 && get_u32(h + 4) == kVersion && get_u32(h + 12) == crc32(h, 12);
}

// Acrescenta um registro completo (cabeçalho + valor) ao final de `out`.
inline void append_record(std::string& out, RecordType type, uint64_t key, std::string_view value) {
    uint8_t h[kRecordHeaderSize];
    h[4] = uint8_t(type);
    put_u64(h + 5, key);
    put_u32(h + 13, uint32_t(value.size()));
    put_u32(h + 17, crc32(value.data(), value.size()));
    put_u32(h, crc32(h + 4, kRecordHeaderSize - 4));
    out.append(reinterpret_cast<const char*>(h), kRecordHeaderSize);
    out.append(value.data(), value.size());
}

}  // namespace ed2::fmt
