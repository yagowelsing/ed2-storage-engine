// engine.cpp
// Implementação do storage engine: formato do arquivo, CRC-32, leitura do log,
// recuperação de um registro cortado no fim e as operações PUT, GET, DELETE e VERIFY.

#include "engine.hpp"

#include <cerrno>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <stdexcept>

#include <fcntl.h>     // open
#include <sys/file.h>  // flock
#include <unistd.h>    // pread, pwrite, fdatasync, ftruncate, close

// ============================== FORMATO DO ARQUIVO store.log ==============================
//
//   Cabeçalho do arquivo (16 bytes, escrito uma vez, quando o store é criado):
//   | "ED2E" | versão (4 bytes) | reservado (4 bytes) | CRC dos 12 bytes anteriores |
//
//   Depois dele, uma sequência de registros, sempre acrescentados no fim:
//   +----------+------+---------+------------------+--------------+-----------+
//   | CRC cab. | tipo | chave   | tamanho do valor | CRC do valor | valor     |
//   | 4 bytes  | 1    | 8 bytes | 4 bytes          | 4 bytes      | N bytes   |
//   +----------+------+---------+------------------+--------------+-----------+
//   byte 0      4      5         13                 17             21
//
//   - "CRC cab." protege os 17 bytes seguintes (tipo, chave, tamanho e CRC do valor).
//   - "CRC do valor" protege só o valor.
//   - Inteiros em little-endian (o byte menos significativo vem primeiro).
//   - Dois CRCs: com o cabeçalho conferido, o tamanho é confiável, e dá para distinguir um
//     registro cortado por crash (recuperável) de um registro corrompido.
//   - DELETE grava um registro "lápide" (tombstone), sem valor.

const char NOME_ARQUIVO_LOG[] = "store.log";
const char ASSINATURA[4] = {'E', 'D', '2', 'E'};  // "magic number": identifica um store nosso
const uint32_t VERSAO_FORMATO = 1;
const size_t TAMANHO_CABECALHO_ARQUIVO = 16;
const size_t TAMANHO_CABECALHO_REGISTRO = 21;  // 4 + 1 + 8 + 4 + 4
const uint8_t TIPO_PUT = 1;
const uint8_t TIPO_DELETE = 2;
const size_t LIMITE_BUFFER_ESCRITA = 1024 * 1024;  // envia os registros ao SO a cada 1 MiB
const int INTERVALO_SYNC_MS = 1000;                // fdatasync no máximo uma vez por segundo

// ============================== CRC-32 ==============================

// CRC-32 (padrão IEEE, o mesmo do ZIP, do PNG e do Ethernet).
static uint32_t calcular_crc32(const void* dados, size_t tamanho) {
    static uint32_t tabela[256];
    static bool tabela_pronta = false;

    if (!tabela_pronta) {
        for (uint32_t byte = 0; byte < 256; byte++) {
            uint32_t resto = byte;
            for (int bit = 0; bit < 8; bit++) {
                if (resto & 1)
                    resto = (resto >> 1) ^ 0xEDB88320u;
                else
                    resto = resto >> 1;
            }
            tabela[byte] = resto;
        }
        tabela_pronta = true;
    }

    const uint8_t* bytes = (const uint8_t*)dados;
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < tamanho; i++)
        crc = (crc >> 8) ^ tabela[(crc ^ bytes[i]) & 0xFF];
    return crc ^ 0xFFFFFFFFu;
}

// ============================== INTEIROS EM LITTLE-ENDIAN ==============================

// Escrevem/leem inteiros num vetor de bytes, sempre em little-endian.
static void escrever_u32(uint8_t* destino, uint32_t valor) {
    for (int i = 0; i < 4; i++) destino[i] = (uint8_t)(valor >> (8 * i));
}

static void escrever_u64(uint8_t* destino, uint64_t valor) {
    for (int i = 0; i < 8; i++) destino[i] = (uint8_t)(valor >> (8 * i));
}

static uint32_t ler_u32(const uint8_t* origem) {
    uint32_t valor = 0;
    for (int i = 3; i >= 0; i--) valor = (valor << 8) | origem[i];
    return valor;
}

static uint64_t ler_u64(const uint8_t* origem) {
    uint64_t valor = 0;
    for (int i = 7; i >= 0; i--) valor = (valor << 8) | origem[i];
    return valor;
}

// ============================== CABEÇALHO DO ARQUIVO ==============================

static void montar_cabecalho_arquivo(uint8_t cabecalho[TAMANHO_CABECALHO_ARQUIVO]) {
    memcpy(cabecalho, ASSINATURA, 4);
    escrever_u32(cabecalho + 4, VERSAO_FORMATO);
    escrever_u32(cabecalho + 8, 0);  // reservado para uso futuro
    escrever_u32(cabecalho + 12, calcular_crc32(cabecalho, 12));
}

static bool cabecalho_arquivo_valido(const uint8_t cabecalho[TAMANHO_CABECALHO_ARQUIVO]) {
    return memcmp(cabecalho, ASSINATURA, 4) == 0 && ler_u32(cabecalho + 4) == VERSAO_FORMATO &&
           ler_u32(cabecalho + 12) == calcular_crc32(cabecalho, 12);
}

// ============================== FUNÇÕES AUXILIARES DE ARQUIVO ==============================

// Lança uma exceção com a descrição do último erro do sistema (ex.: "No space left on device").
static void lancar_erro_do_sistema(const std::string& acao) {
    throw std::runtime_error(acao + ": " + strerror(errno));
}

// Abre o log para leitura e escrita com uma trava exclusiva.
static int abrir_log_com_trava(const std::string& caminho) {
    int descritor = open(caminho.c_str(), O_RDWR);
    if (descritor < 0) lancar_erro_do_sistema("open " + caminho);
    if (flock(descritor, LOCK_EX | LOCK_NB) != 0) {
        close(descritor);
        throw std::runtime_error("lock " + caminho + ": already in use by another process");
    }
    return descritor;
}

// Corta o arquivo no tamanho dado e garante o corte no disco.
static void cortar_arquivo(int descritor, uint64_t novo_tamanho, const std::string& caminho) {
    if (ftruncate(descritor, (off_t)novo_tamanho) != 0) lancar_erro_do_sistema("truncate " + caminho);
    if (fsync(descritor) != 0) lancar_erro_do_sistema("fsync " + caminho);
}

// fsync na PASTA: garante no disco a criação/renomeação de um arquivo dentro dela.
static void sincronizar_pasta(const std::string& pasta) {
    int descritor = open(pasta.c_str(), O_RDONLY | O_DIRECTORY);
    if (descritor < 0) lancar_erro_do_sistema("open dir " + pasta);
    bool deu_certo = (fsync(descritor) == 0);
    int codigo_erro = errno;
    close(descritor);
    if (!deu_certo) throw std::runtime_error("fsync dir " + pasta + ": " + strerror(codigo_erro));
}

// Lê exatamente `quantidade` bytes do arquivo (ou lança erro).
static void ler_bytes(std::ifstream& arquivo, void* destino, size_t quantidade, const std::string& caminho) {
    arquivo.read((char*)destino, quantidade);
    if (arquivo.bad()) throw std::runtime_error("read " + caminho + ": I/O error");
    if (!arquivo) throw std::runtime_error("read " + caminho + ": unexpected end of file");
}

// Confere se do ponto `posicao` até o fim o arquivo só tem bytes zero.
static bool resto_so_tem_zeros(std::ifstream& arquivo, uint64_t posicao, const std::string& caminho) {
    arquivo.clear();
    arquivo.seekg(posicao);
    char bloco[64 * 1024];
    while (arquivo.read(bloco, sizeof(bloco)) || arquivo.gcount() > 0) {
        for (std::streamsize i = 0; i < arquivo.gcount(); i++)
            if (bloco[i] != 0) return false;
    }
    // Erro de leitura não pode ser confundido com "só zeros" (o run cortaria dados bons).
    if (arquivo.bad()) throw std::runtime_error("read " + caminho + ": I/O error");
    return true;
}

// ============================== LEITURA DO LOG INTEIRO ==============================

// Lê o log do início ao fim, preenchendo o índice com cada registro válido.
// Para no primeiro registro inválido e diz no laudo o que encontrou.
static LaudoDoLog ler_log_inteiro(const std::string& caminho, std::unordered_map<uint64_t, LocalDoValor>& indice) {
    LaudoDoLog laudo;
    std::ifstream arquivo(caminho, std::ios::binary);
    if (!arquivo) lancar_erro_do_sistema("open " + caminho);
    laudo.tamanho_arquivo = std::filesystem::file_size(caminho);

    // Cabeçalho do arquivo
    uint8_t cabecalho_arquivo[TAMANHO_CABECALHO_ARQUIVO];
    bool leu_cabecalho = (laudo.tamanho_arquivo >= TAMANHO_CABECALHO_ARQUIVO) &&
                         arquivo.read((char*)cabecalho_arquivo, TAMANHO_CABECALHO_ARQUIVO);
    if (arquivo.bad()) throw std::runtime_error("read " + caminho + ": I/O error");
    if (!leu_cabecalho || !cabecalho_arquivo_valido(cabecalho_arquivo)) {
        laudo.problema = REGISTRO_CORROMPIDO;
        laudo.motivo_problema = "invalid file header (not an ed2 store?)";
        return laudo;
    }
    laudo.cabecalho_valido = true;

    uint64_t posicao = TAMANHO_CABECALHO_ARQUIVO;
    uint8_t cabecalho[TAMANHO_CABECALHO_REGISTRO];
    std::string valor;

    while (posicao < laudo.tamanho_arquivo) {
        uint64_t bytes_restantes = laudo.tamanho_arquivo - posicao;

        if (bytes_restantes < TAMANHO_CABECALHO_REGISTRO) {
            laudo.problema = FINAL_INCOMPLETO;
            laudo.motivo_problema = "incomplete record header";
            break;
        }
        ler_bytes(arquivo, cabecalho, TAMANHO_CABECALHO_REGISTRO, caminho);

        if (calcular_crc32(cabecalho + 4, TAMANHO_CABECALHO_REGISTRO - 4) != ler_u32(cabecalho)) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "record header CRC mismatch";
            break;
        }
        uint8_t tipo = cabecalho[4];
        uint64_t chave = ler_u64(cabecalho + 5);
        uint32_t tamanho_valor = ler_u32(cabecalho + 13);
        uint32_t crc_valor = ler_u32(cabecalho + 17);

        bool tipo_valido = (tipo == TIPO_PUT) || (tipo == TIPO_DELETE && tamanho_valor == 0);
        if (!tipo_valido || tamanho_valor > TAMANHO_MAXIMO_VALOR) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "invalid record header";
            break;
        }

        if (tamanho_valor > bytes_restantes - TAMANHO_CABECALHO_REGISTRO) {
            laudo.problema = FINAL_INCOMPLETO;
            laudo.motivo_problema = "incomplete record (value cut short)";
            break;
        }

        valor.resize(tamanho_valor);
        ler_bytes(arquivo, &valor[0], tamanho_valor, caminho);
        if (calcular_crc32(valor.data(), tamanho_valor) != crc_valor) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "value CRC mismatch";
            break;
        }

        // Registro válido: aplica no índice.
        if (tipo == TIPO_PUT)
            indice[chave] = LocalDoValor{posicao + TAMANHO_CABECALHO_REGISTRO, tamanho_valor};
        else
            indice.erase(chave);
        posicao += TAMANHO_CABECALHO_REGISTRO + tamanho_valor;
    }

    laudo.fim_valido = posicao;

    if (laudo.problema == REGISTRO_CORROMPIDO && resto_so_tem_zeros(arquivo, posicao, caminho))
        laudo.problema = FINAL_INCOMPLETO;

    return laudo;
}

// ============================== CRIAR UM STORE VAZIO ==============================

// Cria o store.log só com o cabeçalho. Escreve num arquivo temporário e depois renomeia:
// assim nunca fica um store.log pela metade se o programa parar no meio.
static void criar_store_vazio(const std::string& pasta_dados, const std::string& caminho) {
    std::filesystem::create_directories(pasta_dados);

    std::string caminho_temporario = caminho + ".tmp";
    int descritor = open(caminho_temporario.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (descritor < 0) lancar_erro_do_sistema("create " + caminho_temporario);
    uint8_t cabecalho[TAMANHO_CABECALHO_ARQUIVO];
    montar_cabecalho_arquivo(cabecalho);
    ssize_t escritos = write(descritor, cabecalho, sizeof(cabecalho));
    if (escritos < 0) lancar_erro_do_sistema("write " + caminho_temporario);
    if (escritos != (ssize_t)sizeof(cabecalho))
        throw std::runtime_error("write " + caminho_temporario + ": incomplete write (disk full?)");
    if (fsync(descritor) != 0) lancar_erro_do_sistema("fsync " + caminho_temporario);
    close(descritor);

    std::filesystem::rename(caminho_temporario, caminho);
    sincronizar_pasta(pasta_dados);
}

// ============================== ABRIR E FECHAR O ENGINE ==============================

StorageEngine::StorageEngine(const std::string& pasta_dados) {
    caminho_log = pasta_dados + "/" + NOME_ARQUIVO_LOG;

    if (!std::filesystem::exists(caminho_log)) criar_store_vazio(pasta_dados, caminho_log);

    descritor_log = abrir_log_com_trava(caminho_log);

    // Reconstrói o índice relendo o log inteiro.
    LaudoDoLog laudo = ler_log_inteiro(caminho_log, indice);

    // Se o construtor lança exceção, o destrutor não roda: fecha o arquivo antes de cada throw.
    if (!laudo.cabecalho_valido) {
        close(descritor_log);
        throw std::runtime_error(caminho_log + ": " + laudo.motivo_problema);
    }
    if (laudo.problema == REGISTRO_CORROMPIDO) {
        close(descritor_log);
        throw std::runtime_error(caminho_log + ": corrupted record at offset " +
                                 std::to_string(laudo.fim_valido) + " (" + laudo.motivo_problema +
                                 "); refusing to open the data directory");
    }
    if (laudo.problema == FINAL_INCOMPLETO) {
        // Recuperação: descarta o pedaço final deixado por um crash.
        cortar_arquivo(descritor_log, laudo.fim_valido, caminho_log);
        bytes_descartados_na_abertura = laudo.tamanho_arquivo - laudo.fim_valido;
    }

    posicao_fim_enviado = laudo.fim_valido;
    momento_ultimo_sync = std::chrono::steady_clock::now();
}

StorageEngine::~StorageEngine() {
    if (descritor_log >= 0) close(descritor_log);
}

// ============================== AS OPERAÇÕES ==============================

// PUT
void StorageEngine::gravar(uint64_t chave, const std::string& valor) {
    if (valor.size() > TAMANHO_MAXIMO_VALOR) throw std::runtime_error("value larger than the maximum supported size");
    acrescentar_registro(TIPO_PUT, chave, valor);
}

// GET
bool StorageEngine::buscar(uint64_t chave, std::string& valor) {
    auto encontrado = indice.find(chave);
    if (encontrado == indice.end()) return false;
    ler_valor_do_arquivo(encontrado->second, valor);
    return true;
}

// DELETE
bool StorageEngine::apagar(uint64_t chave) {
    // Chave inexistente: responde not_found e não grava nada no log.
    if (indice.count(chave) == 0) return false;
    acrescentar_registro(TIPO_DELETE, chave, "");
    return true;
}

// ============================== ESCRITA E LEITURA NO ARQUIVO ==============================

// Monta um registro, acrescenta no buffer de escrita e atualiza o índice.
void StorageEngine::acrescentar_registro(uint8_t tipo, uint64_t chave, const std::string& valor) {
    uint64_t inicio_do_registro = posicao_fim_enviado + buffer_escrita.size();

    uint8_t cabecalho[TAMANHO_CABECALHO_REGISTRO];
    cabecalho[4] = tipo;
    escrever_u64(cabecalho + 5, chave);
    escrever_u32(cabecalho + 13, (uint32_t)valor.size());
    escrever_u32(cabecalho + 17, calcular_crc32(valor.data(), valor.size()));
    escrever_u32(cabecalho + 0, calcular_crc32(cabecalho + 4, TAMANHO_CABECALHO_REGISTRO - 4));

    buffer_escrita.append((const char*)cabecalho, TAMANHO_CABECALHO_REGISTRO);
    buffer_escrita.append(valor);

    if (tipo == TIPO_PUT)
        indice[chave] = LocalDoValor{inicio_do_registro + TAMANHO_CABECALHO_REGISTRO, (uint32_t)valor.size()};
    else
        indice.erase(chave);

    escritas_desde_ultimo_sync++;
    if (buffer_escrita.size() >= LIMITE_BUFFER_ESCRITA) enviar_log_ao_sistema();

    // Durabilidade: se já passou 1 segundo desde o último fdatasync, faz outro agora.
    auto tempo_passado = std::chrono::steady_clock::now() - momento_ultimo_sync;
    if (tempo_passado >= std::chrono::milliseconds(INTERVALO_SYNC_MS)) sincronizar_com_disco();
}

// Copia o valor guardado em `local` para `valor`.
void StorageEngine::ler_valor_do_arquivo(const LocalDoValor& local, std::string& valor) {
    // Valor ainda no buffer (não enviado ao SO): copia do buffer.
    if (local.posicao >= posicao_fim_enviado) {
        valor = buffer_escrita.substr(local.posicao - posicao_fim_enviado, local.tamanho);
        return;
    }
    valor.resize(local.tamanho);
    if (local.tamanho == 0) return;
    ssize_t lidos = pread(descritor_log, &valor[0], local.tamanho, (off_t)local.posicao);
    if (lidos < 0) lancar_erro_do_sistema("read " + caminho_log);
    if (lidos != (ssize_t)local.tamanho) throw std::runtime_error("read " + caminho_log + ": unexpected end of file");
}

// Entrega o buffer de escrita ao sistema operacional.
void StorageEngine::enviar_log_ao_sistema() {
    if (buffer_escrita.empty()) return;
    ssize_t escritos = pwrite(descritor_log, buffer_escrita.data(), buffer_escrita.size(), (off_t)posicao_fim_enviado);
    if (escritos < 0) lancar_erro_do_sistema("write " + caminho_log);
    if (escritos != (ssize_t)buffer_escrita.size())
        throw std::runtime_error("write " + caminho_log + ": incomplete write (disk full?)");
    posicao_fim_enviado += buffer_escrita.size();
    buffer_escrita.clear();
}

// Envia ao SO e força a gravação física no disco.
void StorageEngine::sincronizar_com_disco() {
    enviar_log_ao_sistema();
    if (escritas_desde_ultimo_sync == 0) return;
    if (fdatasync(descritor_log) != 0) lancar_erro_do_sistema("fsync " + caminho_log);
    escritas_desde_ultimo_sync = 0;
    momento_ultimo_sync = std::chrono::steady_clock::now();
}

// ============================== VERIFY ==============================

// Relê o log inteiro (conferindo os CRCs de todos os registros) num índice temporário e
// compara com o índice em memória: mesmas chaves, apontando para as mesmas posições.
std::string StorageEngine::verificar_integridade() {
    enviar_log_ao_sistema();

    std::unordered_map<uint64_t, LocalDoValor> indice_do_disco;
    LaudoDoLog laudo = ler_log_inteiro(caminho_log, indice_do_disco);

    if (laudo.problema != SEM_PROBLEMA)
        return "store.log: " + laudo.motivo_problema + " at offset " + std::to_string(laudo.fim_valido);
    if (laudo.fim_valido != posicao_fim_enviado)
        return "store.log: file has " + std::to_string(laudo.fim_valido) + " valid bytes, engine expected " +
               std::to_string(posicao_fim_enviado);
    if (indice_do_disco.size() != indice.size())
        return "index mismatch: " + std::to_string(indice_do_disco.size()) + " live keys on disk, " +
               std::to_string(indice.size()) + " in memory";
    for (const auto& par : indice_do_disco) {
        auto encontrado = indice.find(par.first);
        if (encontrado == indice.end() || encontrado->second.posicao != par.second.posicao ||
            encontrado->second.tamanho != par.second.tamanho)
            return "index mismatch at key " + std::to_string(par.first);
    }
    return "";
}
