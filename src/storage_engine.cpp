#include "storage_engine.hpp"

#include <algorithm>
#include <unordered_set>
#include <vector>

#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

#include "io_util.hpp"
#include "log_format.hpp"

namespace ed2 {

using fmt::kFileHeaderSize;
using fmt::kRecordHeaderSize;
using fmt::RecordType;

namespace {

constexpr size_t kFlushThreshold = 1 << 20;  // envia o buffer de escrita ao SO a cada 1 MiB
constexpr size_t kReadChunk = 1 << 20;       // leitura sequencial do log em blocos de 1 MiB

std::string log_path(const std::string& dir) { return dir + "/" + fmt::kLogFileName; }

void mkdir_p(const std::string& dir) {
    for (size_t pos = 1; pos <= dir.size(); ++pos) {
        if (pos != dir.size() && dir[pos] != '/') continue;
        std::string part = dir.substr(0, pos);
        if (::mkdir(part.c_str(), 0755) != 0 && errno != EEXIST) io::fail("mkdir " + part);
    }
}

// Necessário para que a criação/renomeação de um arquivo também seja durável.
void fsync_dir(const std::string& dir) {
    int fd = ::open(dir.c_str(), O_RDONLY | O_DIRECTORY);
    if (fd < 0) io::fail("open dir " + dir);
    if (::fsync(fd) != 0) {
        ::close(fd);
        io::fail("fsync dir " + dir);
    }
    ::close(fd);
}

uint64_t file_size_of(int fd) {
    struct stat st {};
    if (::fstat(fd, &st) != 0) io::fail("fstat");
    return uint64_t(st.st_size);
}

// Abre o log com trava exclusiva: impede dois processos de usarem o mesmo store.
int open_locked(const std::string& path) {
    int fd = ::open(path.c_str(), O_RDWR);
    if (fd < 0) io::fail("open " + path);
    if (::flock(fd, LOCK_EX | LOCK_NB) != 0) {
        ::close(fd);
        throw EngineError("lock " + path + ": already in use by another process");
    }
    return fd;
}

// Leitor sequencial com buffer: evita uma chamada de sistema por registro
// ao percorrer o log inteiro na abertura.
class SeqReader {
public:
    SeqReader(int fd, uint64_t size) : fd_(fd), size_(size) {}

    // Garante que os bytes [off, off+n) estão no buffer e devolve um ponteiro
    // para eles. Quem chama garante que o intervalo está dentro do arquivo.
    const uint8_t* fetch(uint64_t off, size_t n) {
        if (off >= start_ && off + n <= start_ + len_) return buf_.data() + (off - start_);
        size_t want = size_t(std::min<uint64_t>(std::max(n, kReadChunk), size_ - off));
        if (buf_.size() < want) buf_.resize(want);
        io::pread_fully(fd_, buf_.data(), want, off, "read log");
        start_ = off;
        len_ = want;
        return buf_.data();
    }

private:
    int fd_;
    uint64_t size_;
    std::vector<uint8_t> buf_;
    uint64_t start_ = 0;
    size_t len_ = 0;
};

struct RecordView {
    RecordType type;
    uint64_t key;
    uint64_t value_offset;
    uint32_t value_len;
};

enum class Parse { Ok, Incomplete, Corrupt };

// Decodifica o registro que começa em `off`.
//   Ok:         registro válido (preenche `rec`).
//   Incomplete: o registro passa do fim do arquivo. É o que um crash no meio de
//               uma escrita deixa: o arquivo termina num pedaço do último registro.
//   Corrupt:    o registro está inteiro no arquivo mas não confere (CRC etc.).
Parse parse_record(SeqReader& rd, uint64_t off, uint64_t file_size, RecordView& rec, const char*& why) {
    if (file_size - off < kRecordHeaderSize) {
        why = "incomplete record header";
        return Parse::Incomplete;
    }
    const uint8_t* h = rd.fetch(off, kRecordHeaderSize);
    if (!fmt::record_header_crc_ok(h)) {
        why = "record header CRC mismatch";
        return Parse::Corrupt;
    }
    fmt::RecordHeader hdr = fmt::decode_record_header(h);
    if (!fmt::valid_type(hdr.type) || (hdr.type == uint8_t(RecordType::Delete) && hdr.value_len != 0) ||
        hdr.value_len > fmt::kMaxValueSize) {
        why = "invalid record header";
        return Parse::Corrupt;
    }
    // O cabeçalho é íntegro, então o tamanho é confiável: se não cabe, o valor foi cortado.
    if (hdr.value_len > file_size - off - kRecordHeaderSize) {
        why = "incomplete record (value cut short)";
        return Parse::Incomplete;
    }
    const uint8_t* value = hdr.value_len ? rd.fetch(off + kRecordHeaderSize, hdr.value_len) : nullptr;
    if (crc32(value, hdr.value_len) != hdr.value_crc) {
        why = "value CRC mismatch";
        return Parse::Corrupt;
    }
    rec = {RecordType(hdr.type), hdr.key, off + kRecordHeaderSize, hdr.value_len};
    return Parse::Ok;
}

// Um final de arquivo só com zeros também é assinatura de crash: após uma queda
// de energia, o sistema de arquivos pode ter aumentado o tamanho do arquivo sem
// ter gravado os dados.
bool only_zeros_until_eof(SeqReader& rd, uint64_t off, uint64_t file_size) {
    while (off < file_size) {
        size_t n = size_t(std::min<uint64_t>(kReadChunk, file_size - off));
        const uint8_t* p = rd.fetch(off, n);
        if (std::any_of(p, p + n, [](uint8_t b) { return b != 0; })) return false;
        off += n;
    }
    return true;
}

// Percorre o log do início ao fim chamando on_record() para cada registro válido.
// Para no primeiro registro inválido e classifica o problema.
LogScan scan_log(int fd, const std::function<void(const RecordView&)>& on_record) {
    LogScan r;
    r.file_size = file_size_of(fd);
    SeqReader rd(fd, r.file_size);

    if (r.file_size < kFileHeaderSize || !fmt::file_header_ok(rd.fetch(0, kFileHeaderSize))) {
        r.problem = LogScan::Problem::Corruption;
        r.problem_reason = "invalid file header (not an ed2 store?)";
        return r;
    }
    r.header_ok = true;

    uint64_t off = kFileHeaderSize;
    RecordView rec;
    const char* why = nullptr;
    while (off < r.file_size) {
        Parse p = parse_record(rd, off, r.file_size, rec, why);
        if (p != Parse::Ok) {
            r.problem_offset = off;
            r.problem_reason = why;
            bool torn = p == Parse::Incomplete || only_zeros_until_eof(rd, off, r.file_size);
            r.problem = torn ? LogScan::Problem::TornTail : LogScan::Problem::Corruption;
            break;
        }
        ++r.records;
        if (rec.type == RecordType::Put)
            ++r.puts;
        else
            ++r.deletes;
        on_record(rec);
        off += kRecordHeaderSize + rec.value_len;
    }
    r.valid_end = off;
    return r;
}

}  // namespace

// ---------------------------------------------------------------- init / verify / repair

bool StorageEngine::initialize(const std::string& data_dir, bool force) {
    mkdir_p(data_dir);
    const std::string path = log_path(data_dir);

    int existing = ::open(path.c_str(), O_RDONLY);
    if (existing >= 0) {
        uint8_t h[kFileHeaderSize];
        uint64_t size = file_size_of(existing);
        bool valid = size >= kFileHeaderSize &&
                     ::pread(existing, h, kFileHeaderSize, 0) == ssize_t(kFileHeaderSize) && fmt::file_header_ok(h);
        ::close(existing);
        if (!force) {
            if (valid) return false;  // já inicializado: preserva os dados
            if (size >= kFileHeaderSize)
                throw EngineError(path + " exists but is not an ed2 store (use --force to overwrite)");
        }
    } else if (errno != ENOENT) {
        io::fail("open " + path);
    }

    // Escreve o cabeçalho num arquivo temporário e renomeia: um crash no meio
    // do init nunca deixa um store.log pela metade.
    const std::string tmp = path + ".tmp";
    int fd = ::open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) io::fail("create " + tmp);
    uint8_t h[kFileHeaderSize];
    fmt::encode_file_header(h);
    try {
        io::pwrite_fully(fd, h, sizeof h, 0, "write header");
        if (::fsync(fd) != 0) io::fail("fsync " + tmp);
    } catch (...) {
        ::close(fd);
        throw;
    }
    ::close(fd);
    if (::rename(tmp.c_str(), path.c_str()) != 0) io::fail("rename " + tmp);
    fsync_dir(data_dir);
    return true;
}

LogScan StorageEngine::verify(const std::string& data_dir) {
    const std::string path = log_path(data_dir);
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) io::fail("open " + path);
    std::unordered_set<uint64_t> live;
    LogScan r;
    try {
        r = scan_log(fd, [&](const RecordView& rec) {
            if (rec.type == RecordType::Put)
                live.insert(rec.key);
            else
                live.erase(rec.key);
        });
    } catch (...) {
        ::close(fd);
        throw;
    }
    ::close(fd);
    r.live_keys = live.size();
    return r;
}

LogScan StorageEngine::repair(const std::string& data_dir) {
    const std::string path = log_path(data_dir);
    int fd = open_locked(path);
    LogScan r;
    try {
        r = scan_log(fd, [](const RecordView&) {});
        if (!r.header_ok) throw EngineError(path + ": " + r.problem_reason + "; cannot repair");
        if (r.problem != LogScan::Problem::None) {
            if (::ftruncate(fd, off_t(r.valid_end)) != 0) io::fail("truncate " + path);
            if (::fsync(fd) != 0) io::fail("fsync " + path);
        }
    } catch (...) {
        ::close(fd);
        throw;
    }
    ::close(fd);
    return r;
}

// ---------------------------------------------------------------- abrir / fechar

StorageEngine::StorageEngine(const std::string& data_dir, EngineOptions opts)
    : path_(log_path(data_dir)), opts_(opts), last_sync_(std::chrono::steady_clock::now()) {
    if (::access(path_.c_str(), F_OK) != 0) initialize(data_dir, false);  // `run` sem `init` também funciona

    fd_ = open_locked(path_);
    try {
        // Reconstrói o índice relendo o log: o último registro de cada chave vence.
        LogScan s = scan_log(fd_, [&](const RecordView& rec) {
            if (rec.type == RecordType::Put)
                index_[rec.key] = Location{rec.value_offset, rec.value_len};
            else
                index_.erase(rec.key);
        });

        if (!s.header_ok) throw EngineError(path_ + ": " + s.problem_reason);
        if (s.problem == LogScan::Problem::Corruption)
            throw EngineError(path_ + ": corrupted record at offset " + std::to_string(s.problem_offset) + " (" +
                              s.problem_reason + "); refusing to open. Run `engine verify` for details, or "
                              "`engine verify --repair` to discard everything from that point on.");
        if (s.problem == LogScan::Problem::TornTail) {
            // Recuperação: descarta o registro final incompleto deixado por um crash.
            if (::ftruncate(fd_, off_t(s.valid_end)) != 0) io::fail("truncate " + path_);
            if (::fsync(fd_) != 0) io::fail("fsync " + path_);
            recovered_bytes_ = s.file_size - s.valid_end;
        }
        flushed_end_ = s.valid_end;
    } catch (...) {
        ::close(fd_);
        fd_ = -1;
        throw;
    }
}

StorageEngine::~StorageEngine() { close_noexcept(); }

void StorageEngine::close_noexcept() {
    if (fd_ < 0) return;
    try {
        sync();
    } catch (...) {
        // destrutor não pode lançar; quem precisa saber do erro chama sync() antes
    }
    ::close(fd_);
    fd_ = -1;
}

// ---------------------------------------------------------------- operações

void StorageEngine::put(uint64_t key, std::string_view value) {
    if (value.size() > fmt::kMaxValueSize) throw EngineError("value larger than the maximum supported size");
    append(uint8_t(RecordType::Put), key, value);
}

std::optional<std::string> StorageEngine::get(uint64_t key) {
    auto it = index_.find(key);
    if (it == index_.end()) return std::nullopt;
    std::string value;
    read_value(it->second, value);
    return value;
}

bool StorageEngine::remove(uint64_t key) {
    if (index_.find(key) == index_.end()) return false;
    append(uint8_t(RecordType::Delete), key, {});
    return true;
}

void StorageEngine::scan(uint64_t start, uint64_t end, const std::function<void(uint64_t, std::string_view)>& visit) {
    if (start > end) return;
    std::string value;  // reaproveitado para não alocar um valor por chave

    // A hash não guarda ordem. Duas estratégias, ambas corretas:
    if (end - start < index_.size()) {
        // Intervalo estreito: procura cada chave do intervalo na hash. O(largura),
        // e as chaves já saem em ordem.
        for (uint64_t k = start;; ++k) {
            auto it = index_.find(k);
            if (it != index_.end()) {
                read_value(it->second, value);
                visit(k, value);
            }
            if (k == end) break;  // evita estouro quando end = 2^64-1
        }
        return;
    }
    // Intervalo largo: filtra todas as chaves e ordena. O(n log n).
    // A Etapa 2 troca isso por uma estrutura ordenada em disco.
    std::vector<uint64_t> keys;
    for (const auto& entry : index_)
        if (entry.first >= start && entry.first <= end) keys.push_back(entry.first);
    std::sort(keys.begin(), keys.end());
    for (uint64_t k : keys) {
        read_value(index_.at(k), value);
        visit(k, value);
    }
}

void StorageEngine::append(uint8_t type, uint64_t key, std::string_view value) {
    const uint64_t record_start = flushed_end_ + wbuf_.size();
    fmt::append_record(wbuf_, RecordType(type), key, value);

    if (type == uint8_t(RecordType::Put))
        index_[key] = Location{record_start + kRecordHeaderSize, uint32_t(value.size())};
    else
        index_.erase(key);

    ++writes_since_sync_;
    if (wbuf_.size() >= kFlushThreshold) flush();

    // Política de durabilidade (ver EngineOptions).
    bool due = opts_.sync_every_writes != 0 && writes_since_sync_ >= opts_.sync_every_writes;
    if (!due && opts_.sync_every_ms != 0) {
        auto elapsed = std::chrono::steady_clock::now() - last_sync_;
        due = elapsed >= std::chrono::milliseconds(opts_.sync_every_ms);
    }
    if (due) sync();
}

void StorageEngine::read_value(const Location& loc, std::string& out) {
    out.resize(loc.length);
    if (loc.offset >= flushed_end_) {
        // Ainda está no buffer de escrita (não foi enviado ao SO).
        wbuf_.copy(out.data(), loc.length, size_t(loc.offset - flushed_end_));
    } else if (loc.length > 0) {
        io::pread_fully(fd_, out.data(), loc.length, loc.offset, "read value");
    }
}

void StorageEngine::flush() {
    if (wbuf_.empty()) return;
    io::pwrite_fully(fd_, wbuf_.data(), wbuf_.size(), flushed_end_, "write log");
    flushed_end_ += wbuf_.size();
    wbuf_.clear();
    if (wbuf_.capacity() > 16 * kFlushThreshold) wbuf_.shrink_to_fit();  // depois de um valor enorme
}

void StorageEngine::sync() {
    flush();
    if (writes_since_sync_ == 0) return;
    if (::fdatasync(fd_) != 0) io::fail("fsync " + path_);
    writes_since_sync_ = 0;
    last_sync_ = std::chrono::steady_clock::now();
}

}  // namespace ed2
