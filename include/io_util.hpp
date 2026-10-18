#pragma once

// Pequenos utilitários de E/S POSIX (Linux) com tratamento de erro.

#include <cerrno>
#include <cstdint>
#include <cstring>
#include <string>

#include <unistd.h>

#include "storage_engine.hpp"

namespace ed2::io {

[[noreturn]] inline void fail(const std::string& what) {
    throw EngineError(what + ": " + std::strerror(errno));
}

// write()/pwrite()/pread() podem transferir menos bytes que o pedido;
// por isso cada função repete a chamada até terminar.
inline void write_fully(int fd, const void* data, size_t len, const char* what) {
    const char* p = static_cast<const char*>(data);
    while (len > 0) {
        ssize_t n = ::write(fd, p, len);
        if (n < 0) fail(what);
        p += n;
        len -= size_t(n);
    }
}

inline void pwrite_fully(int fd, const void* data, size_t len, uint64_t offset, const char* what) {
    const char* p = static_cast<const char*>(data);
    while (len > 0) {
        ssize_t n = ::pwrite(fd, p, len, off_t(offset));
        if (n < 0) fail(what);
        p += n;
        len -= size_t(n);
        offset += uint64_t(n);
    }
}

inline void pread_fully(int fd, void* data, size_t len, uint64_t offset, const char* what) {
    char* p = static_cast<char*>(data);
    while (len > 0) {
        ssize_t n = ::pread(fd, p, len, off_t(offset));
        if (n < 0) fail(what);
        if (n == 0) throw EngineError(std::string(what) + ": unexpected end of file");
        p += n;
        len -= size_t(n);
        offset += uint64_t(n);
    }
}

}  // namespace ed2::io
