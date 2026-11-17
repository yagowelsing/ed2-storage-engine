// engine.cpp
// Implementação do storage engine: formato do arquivo, CRC-32, leitura do log,
// recuperação após crash e as operações PUT, GET, DELETE e SCAN.

#include "engine.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <stdexcept>

#include <fcntl.h>     // open
#include <sys/file.h>  // flock
#include <unistd.h>    // pread, pwrite, fdatasync, ftruncate, close
// > Os três últimos são cabeçalhos do sistema operacional (família Unix), não do C++.
// > Eles dão acesso direto às chamadas de sistema que controlam exatamente quando os
// > dados chegam ao disco (fdatasync), travam o arquivo (flock) e leem/escrevem numa
// > posição exata (pread/pwrite). É por causa deles que o projeto só compila em Linux
// > (o ambiente de referência da disciplina): o Windows não tem essas funções, e o macOS
// > não tem fdatasync.

// ============================== FORMATO DO ARQUIVO store.log ==============================
//
//   Cabeçalho do arquivo (16 bytes, escrito uma vez pelo init):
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
// >
// > Por que DOIS CRCs e não um só? Se o CRC do cabeçalho confere, o campo "tamanho" é
// > confiável. Aí dá para perguntar: o arquivo tem bytes suficientes para esse valor?
// >   - Não tem -> o registro foi CORTADO no meio da escrita (crash). Recuperável.
// >   - Tem, mas o CRC do valor não confere -> os bytes foram CORROMPIDOS. Grave.
// > Com um CRC único para o registro inteiro, essas duas situações seriam idênticas.
// >
// > Um DELETE não apaga nada do arquivo: ele grava um registro do tipo DELETE (uma
// > "lápide", ou tombstone) com valor vazio, que diz "daqui em diante a chave não existe".

const char NOME_ARQUIVO_LOG[] = "store.log";
const char ASSINATURA[4] = {'E', 'D', '2', 'E'};  // "magic number": identifica um store nosso
const uint32_t VERSAO_FORMATO = 1;
const size_t TAMANHO_CABECALHO_ARQUIVO = 16;
const size_t TAMANHO_CABECALHO_REGISTRO = 21;  // 4 + 1 + 8 + 4 + 4
const uint8_t TIPO_PUT = 1;
const uint8_t TIPO_DELETE = 2;
const size_t LIMITE_BUFFER_ESCRITA = 1024 * 1024;  // envia os registros ao SO a cada 1 MiB

// ============================== CRC-32 ==============================

// CRC-32 (padrão IEEE, o mesmo do ZIP, do PNG e do Ethernet).
// > O CRC é uma "impressão digital" de 4 bytes de um bloco de dados: praticamente
// > qualquer mudança no bloco muda o CRC. Ele detecta com certeza qualquer erro de 1 bit e qualquer
// > rajada de erros de até 32 bits seguidos; erros maiores escapam com chance de
// > ~1 em 4 bilhões. É a mesma ideia do dígito verificador do CPF, só que bem mais forte.
// >
// > Como funciona: os dados são tratados como um polinômio enorme, e o CRC é o resto da
// > divisão por um polinômio fixo (0x04C11DB7). A forma direta de calcular processa um
// > bit por vez (8 passos por byte). A tabela abaixo guarda, para cada um dos 256
// > valores possíveis de um byte, o efeito desses 8 passos já calculado. Assim o
// > cálculo anda um byte por vez.
// >
// > "static" ANTES de uma função (fora de classe) quer dizer: esta função só existe neste
// > .cpp; o main.cpp não a enxerga. É o jeito de marcar funções auxiliares internas. Não
// > confundir com o "static" DENTRO da função, logo abaixo, que tem outro significado.
static uint32_t calcular_crc32(const void* dados, size_t tamanho) {
    // > "static" dentro da função: a tabela e a flag são criadas uma única vez e
    // > continuam existindo entre uma chamada e outra.
    static uint32_t tabela[256];
    static bool tabela_pronta = false;

    if (!tabela_pronta) {
        for (uint32_t byte = 0; byte < 256; byte++) {
            uint32_t resto = byte;
            for (int bit = 0; bit < 8; bit++) {
                // > 0xEDB88320 é o polinômio 0x04C11DB7 com os bits em ordem invertida,
                // > porque o padrão processa os bits do menos para o mais significativo.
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
    // > O padrão manda começar com todos os bits em 1 e inverter tudo no final.
    uint32_t crc = 0xFFFFFFFFu;
    // > (crc ^ byte) & 0xFF junta o byte novo com os 8 bits mais baixos do resto atual (os
    // > 8 bits que "sairiam" nos 8 passos da divisão); a tabela dá o efeito desses 8 passos,
    // > e crc >> 8 é o resto que sobra, já deslocado.
    for (size_t i = 0; i < tamanho; i++)
        crc = (crc >> 8) ^ tabela[(crc ^ bytes[i]) & 0xFF];
    return crc ^ 0xFFFFFFFFu;
}

// ============================== INTEIROS EM LITTLE-ENDIAN ==============================

// Escrevem/leem inteiros num vetor de bytes, sempre em little-endian.
// > Um número de vários bytes pode ser guardado começando pelo byte menos significativo
// > (little-endian) ou pelo mais significativo (big-endian). Processadores Intel/AMD
// > usam little-endian, mas o formato do arquivo não deve depender da máquina, então
// > fazemos byte a byte com deslocamentos: (valor >> (8 * i)) pega o i-ésimo byte.
// > Exemplo: a chave 91 (0x5B) fica no arquivo como 5B 00 00 00 00 00 00 00.
static void escrever_u32(uint8_t* destino, uint32_t valor) {
    for (int i = 0; i < 4; i++) destino[i] = (uint8_t)(valor >> (8 * i));
}

static void escrever_u64(uint8_t* destino, uint64_t valor) {
    for (int i = 0; i < 8; i++) destino[i] = (uint8_t)(valor >> (8 * i));
}

static uint32_t ler_u32(const uint8_t* origem) {
    uint32_t valor = 0;
    // > Começa pelo byte mais significativo (o último) e vai "empurrando" para a esquerda.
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
    // > Assinatura, versão e CRC precisam conferir. Assim um arquivo qualquer que por
    // > acaso se chame store.log nunca é confundido com um store nosso.
    return memcmp(cabecalho, ASSINATURA, 4) == 0 && ler_u32(cabecalho + 4) == VERSAO_FORMATO &&
           ler_u32(cabecalho + 12) == calcular_crc32(cabecalho, 12);
}

// ============================== FUNÇÕES AUXILIARES DE ARQUIVO ==============================

// Lança uma exceção com a descrição do último erro do sistema (ex.: "No space left on device").
// > Quando uma chamada do Linux falha, ela devolve -1 e guarda o código do erro na
// > variável errno. strerror(errno) transforma esse código em texto.
static void lancar_erro_do_sistema(const std::string& acao) {
    throw std::runtime_error(acao + ": " + strerror(errno));
}

// Abre o log para leitura e escrita com uma trava exclusiva.
// > flock(LOCK_EX | LOCK_NB) pede uma trava exclusiva sem esperar (NB = non-blocking).
// > Se outro processo já está usando o mesmo store, a chamada falha na hora. Isso evita
// > o pior cenário para um log: dois processos acrescentando bytes no mesmo arquivo ao
// > mesmo tempo. O Linux solta a trava sozinho quando o arquivo é fechado ou quando o
// > processo morre (inclusive com kill -9), então ela nunca fica "presa".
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
// > fsync x fdatasync: os dois esperam o disco confirmar. fsync grava também metadados que
// > não importam para ler os dados (ex.: data de modificação); fdatasync pula esses e é um
// > pouco mais rápido. Nos syncs frequentes do run usamos fdatasync; nas operações raras
// > (init, corte do arquivo) usamos fsync, o mais completo, porque ali a velocidade não importa.
static void cortar_arquivo(int descritor, uint64_t novo_tamanho, const std::string& caminho) {
    if (ftruncate(descritor, (off_t)novo_tamanho) != 0) lancar_erro_do_sistema("truncate " + caminho);
    if (fsync(descritor) != 0) lancar_erro_do_sistema("fsync " + caminho);
}

// fsync na PASTA: garante no disco a criação/renomeação de um arquivo dentro dela.
// > No Linux, criar ou renomear um arquivo é uma alteração na pasta (a "lista de nomes"
// > dela), não no arquivo. Só o fsync da pasta garante que essa alteração sobrevive a
// > uma queda de energia.
static void sincronizar_pasta(const std::string& pasta) {
    int descritor = open(pasta.c_str(), O_RDONLY | O_DIRECTORY);
    if (descritor < 0) lancar_erro_do_sistema("open dir " + pasta);
    bool deu_certo = (fsync(descritor) == 0);
    int codigo_erro = errno;  // > guardado antes do close(), que poderia mudar o errno
    close(descritor);
    if (!deu_certo) throw std::runtime_error("fsync dir " + pasta + ": " + strerror(codigo_erro));
}

// Lê exatamente `quantidade` bytes do arquivo (ou lança erro).
static void ler_bytes(std::ifstream& arquivo, void* destino, size_t quantidade, const std::string& caminho) {
    arquivo.read((char*)destino, quantidade);
    // > bad() = erro de leitura do disco; só !arquivo (sem bad) = o arquivo acabou antes.
    if (arquivo.bad()) throw std::runtime_error("read " + caminho + ": I/O error");
    if (!arquivo) throw std::runtime_error("read " + caminho + ": unexpected end of file");
}

// Confere se do ponto `posicao` até o fim o arquivo só tem bytes zero.
// > Depois de uma queda de energia, o sistema de arquivos pode ter aumentado o tamanho
// > do arquivo sem ter gravado os dados novos; esse trecho aparece cheio de zeros.
// > Então "fim só com zeros" também é rastro de crash, não corrupção.
static bool resto_so_tem_zeros(std::ifstream& arquivo, uint64_t posicao, const std::string& caminho) {
    arquivo.clear();  // > limpa eventuais flags de erro/fim de arquivo antes de reposicionar
    arquivo.seekg(posicao);
    char bloco[64 * 1024];
    // > read() lê até 64 KiB; gcount() diz quantos bytes vieram de fato. O laço para
    // > quando uma leitura não traz mais nada: fim do arquivo ou erro de leitura.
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
// > É usada em três lugares: ao abrir o store (para reconstruir o índice), no verify
// > (só para conferir) e no verify --repair (para saber onde cortar).
// >
// > A leitura é sequencial, do primeiro ao último registro, como num arquivo sequencial
// > das aulas. O std::ifstream já lê o disco em blocos e guarda num buffer interno,
// > então ler 21 bytes por vez aqui não vira uma chamada ao disco por registro.
// >
// > Regra do índice: o ÚLTIMO registro de cada chave vence. Um PUT grava/atualiza a
// > posição da chave; um DELETE tira a chave do índice. No fim, o índice tem
// > exatamente as chaves vivas, cada uma apontando para o seu valor mais recente.
static LaudoDoLog ler_log_inteiro(const std::string& caminho, std::unordered_map<uint64_t, LocalDoValor>& indice) {
    LaudoDoLog laudo;
    // > Por que aqui std::ifstream e no resto do engine o descritor (open/pread/pwrite)?
    // > Esta leitura é sequencial e o ifstream já faz buffer sozinho. pread, pwrite,
    // > fdatasync e flock não existem no ifstream, por isso o engine também usa o descritor.
    std::ifstream arquivo(caminho, std::ios::binary);
    if (!arquivo) lancar_erro_do_sistema("open " + caminho);
    laudo.tamanho_arquivo = std::filesystem::file_size(caminho);

    // Cabeçalho do arquivo
    uint8_t cabecalho_arquivo[TAMANHO_CABECALHO_ARQUIVO];
    // > arquivo.read() devolve o próprio arquivo, que "vira" true se a leitura deu certo;
    // > o && só tenta ler se o arquivo tem pelo menos 16 bytes.
    bool leu_cabecalho = (laudo.tamanho_arquivo >= TAMANHO_CABECALHO_ARQUIVO) &&
                         arquivo.read((char*)cabecalho_arquivo, TAMANHO_CABECALHO_ARQUIVO);
    if (arquivo.bad()) throw std::runtime_error("read " + caminho + ": I/O error");
    if (!leu_cabecalho || !cabecalho_arquivo_valido(cabecalho_arquivo)) {
        laudo.problema = REGISTRO_CORROMPIDO;
        laudo.motivo_problema = "invalid file header (not an ed2 store?)";
        return laudo;
    }
    laudo.cabecalho_valido = true;

    uint64_t posicao = TAMANHO_CABECALHO_ARQUIVO;  // > início do registro que está sendo lido
    uint8_t cabecalho[TAMANHO_CABECALHO_REGISTRO];
    std::string valor;  // > reaproveitado em todos os registros, para não alocar memória toda vez

    while (posicao < laudo.tamanho_arquivo) {
        uint64_t bytes_restantes = laudo.tamanho_arquivo - posicao;

        // > Passo 1: o cabeçalho de 21 bytes cabe no que sobrou do arquivo?
        // > Se não cabe, o arquivo terminou no meio de um registro: crash.
        if (bytes_restantes < TAMANHO_CABECALHO_REGISTRO) {
            laudo.problema = FINAL_INCOMPLETO;
            laudo.motivo_problema = "incomplete record header";
            break;
        }
        ler_bytes(arquivo, cabecalho, TAMANHO_CABECALHO_REGISTRO, caminho);

        // > Passo 2: o CRC do cabeçalho (bytes 0-3) confere com os bytes 4 a 20?
        if (calcular_crc32(cabecalho + 4, TAMANHO_CABECALHO_REGISTRO - 4) != ler_u32(cabecalho)) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "record header CRC mismatch";
            break;
        }
        uint8_t tipo = cabecalho[4];
        uint64_t chave = ler_u64(cabecalho + 5);
        uint32_t tamanho_valor = ler_u32(cabecalho + 13);
        uint32_t crc_valor = ler_u32(cabecalho + 17);

        // > Passo 3: os campos fazem sentido? (tipo conhecido, DELETE sem valor,
        // > tamanho dentro do limite)
        bool tipo_valido = (tipo == TIPO_PUT) || (tipo == TIPO_DELETE && tamanho_valor == 0);
        if (!tipo_valido || tamanho_valor > TAMANHO_MAXIMO_VALOR) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "invalid record header";
            break;
        }

        // > Passo 4: o cabeçalho é confiável, então o tamanho também é. Se o valor não
        // > cabe no que sobrou do arquivo, ele foi cortado pelo crash.
        if (tamanho_valor > bytes_restantes - TAMANHO_CABECALHO_REGISTRO) {
            laudo.problema = FINAL_INCOMPLETO;
            laudo.motivo_problema = "incomplete record (value cut short)";
            break;
        }

        // > Passo 5: lê o valor e confere o CRC dele.
        valor.resize(tamanho_valor);
        ler_bytes(arquivo, &valor[0], tamanho_valor, caminho);
        if (calcular_crc32(valor.data(), tamanho_valor) != crc_valor) {
            laudo.problema = REGISTRO_CORROMPIDO;
            laudo.motivo_problema = "value CRC mismatch";
            break;
        }

        // Registro válido: aplica no índice.
        if (tipo == TIPO_PUT) {
            // > O índice guarda onde o VALOR começa (logo depois dos 21 bytes de cabeçalho).
            indice[chave] = LocalDoValor{posicao + TAMANHO_CABECALHO_REGISTRO, tamanho_valor};
            laudo.total_puts++;
        } else {
            indice.erase(chave);
            laudo.total_deletes++;
        }
        laudo.total_registros++;
        posicao += TAMANHO_CABECALHO_REGISTRO + tamanho_valor;  // > pula para o próximo registro
    }

    // > Se o laço parou num problema, "posicao" é onde o registro problemático começa,
    // > ou seja, o fim da parte válida do arquivo. Se não parou, é o fim do arquivo.
    laudo.fim_valido = posicao;

    // > Um registro "corrompido" que, do seu primeiro byte até o fim do arquivo, só tem
    // > zeros é, na verdade, o rastro de uma queda de energia (veja resto_so_tem_zeros).
    if (laudo.problema == REGISTRO_CORROMPIDO && resto_so_tem_zeros(arquivo, posicao, caminho))
        laudo.problema = FINAL_INCOMPLETO;

    laudo.chaves_vivas = indice.size();
    return laudo;
}

// ============================== INIT, VERIFY E REPAIR ==============================

bool inicializar_store(const std::string& pasta_dados, bool forcar) {
    // > Cria a pasta e as intermediárias que faltarem (como "mkdir -p" no terminal).
    std::filesystem::create_directories(pasta_dados);
    std::string caminho = pasta_dados + "/" + NOME_ARQUIVO_LOG;

    // Se já existe um store válido, mantém os dados (a menos que venha --force).
    if (std::filesystem::exists(caminho) && !forcar) {
        // > Arquivo com menos de 16 bytes (vazio, ou criado à mão): não há dado a perder, e
        // > ele é recriado abaixo. Um init interrompido não deixa isso: com o .tmp + rename
        // > abaixo, o store.log ou existe inteiro, ou não existe.
        if (std::filesystem::file_size(caminho) >= TAMANHO_CABECALHO_ARQUIVO) {
            std::ifstream existente(caminho, std::ios::binary);
            if (!existente) lancar_erro_do_sistema("open " + caminho);
            uint8_t cabecalho[TAMANHO_CABECALHO_ARQUIVO];
            ler_bytes(existente, cabecalho, TAMANHO_CABECALHO_ARQUIVO, caminho);
            if (cabecalho_arquivo_valido(cabecalho)) return false;
            throw std::runtime_error(caminho + " exists but is not an ed2 store (use --force to overwrite)");
        }
    }

    // Escreve o cabeçalho num arquivo temporário e depois renomeia.
    // > Por quê: rename() troca o nome de forma atômica (ou acontece inteiro, ou não
    // > acontece). Se houver um crash no meio do init, o que sobra é um store.log.tmp
    // > pela metade, e nunca um store.log pela metade.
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
    return true;
}

LaudoDoLog verificar_store(const std::string& pasta_dados) {
    // > Só lê. O índice montado aqui é descartado no fim; serve para contar as chaves vivas.
    std::unordered_map<uint64_t, LocalDoValor> indice_temporario;
    return ler_log_inteiro(pasta_dados + "/" + NOME_ARQUIVO_LOG, indice_temporario);
}

LaudoDoLog reparar_store(const std::string& pasta_dados) {
    std::string caminho = pasta_dados + "/" + NOME_ARQUIVO_LOG;
    // > Com trava: ninguém pode estar escrevendo no log enquanto ele é cortado.
    int descritor = abrir_log_com_trava(caminho);
    std::unordered_map<uint64_t, LocalDoValor> indice_temporario;
    LaudoDoLog laudo = ler_log_inteiro(caminho, indice_temporario);

    if (!laudo.cabecalho_valido) {
        close(descritor);
        throw std::runtime_error(caminho + ": " + laudo.motivo_problema + "; cannot repair");
    }
    // > Corta o arquivo logo depois do último registro válido. Tudo o que vinha depois
    // > (o registro ruim e o que estiver atrás dele) é descartado.
    if (laudo.problema != SEM_PROBLEMA) cortar_arquivo(descritor, laudo.fim_valido, caminho);
    close(descritor);
    return laudo;
}

// ============================== ABRIR E FECHAR O ENGINE ==============================

StorageEngine::StorageEngine(const std::string& pasta_dados, PoliticaSync politica) {
    caminho_log = pasta_dados + "/" + NOME_ARQUIVO_LOG;
    politica_sync = politica;

    // > "run" sem "init" antes também funciona: o store é criado aqui.
    if (!std::filesystem::exists(caminho_log)) inicializar_store(pasta_dados, false);

    descritor_log = abrir_log_com_trava(caminho_log);

    // Reconstrói o índice relendo o log inteiro.
    LaudoDoLog laudo = ler_log_inteiro(caminho_log, indice);

    // Se o construtor lança exceção, o destrutor não roda: fecha o arquivo antes de cada throw.
    // > (Se a exceção vier de dentro de ler_log_inteiro ou cortar_arquivo, o arquivo fica
    // > aberto. Não faz mal: nesse caso o programa termina logo em seguida com erro, e o
    // > Linux fecha tudo o que o processo tinha aberto.)
    if (!laudo.cabecalho_valido) {
        close(descritor_log);
        throw std::runtime_error(caminho_log + ": " + laudo.motivo_problema);
    }
    if (laudo.problema == REGISTRO_CORROMPIDO) {
        close(descritor_log);
        throw std::runtime_error(caminho_log + ": corrupted record at offset " +
                                 std::to_string(laudo.fim_valido) + " (" + laudo.motivo_problema +
                                 "); refusing to open. Run `engine verify` for details, or "
                                 "`engine verify --repair` to discard everything from that point on.");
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
    // > Só fecha o arquivo. Quem usa o engine chama sincronizar_com_disco() no fim do
    // > run. Se o programa sair por erro antes disso, os registros que ainda estavam no
    // > buffer se perdem, mas nenhum deles tinha resposta escrita (veja main.cpp).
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
    // > find() devolve um "iterador" que aponta para o par (chave, local) dentro da
    // > tabela hash, ou indice.end() se a chave não está lá. ->second é o LocalDoValor.
    auto encontrado = indice.find(chave);
    if (encontrado == indice.end()) return false;
    ler_valor_do_arquivo(encontrado->second, valor);
    return true;
}

// DELETE
bool StorageEngine::apagar(uint64_t chave) {
    // Chave inexistente: responde not_found e não grava nada no log.
    // > Decisão nossa: o enunciado não define esse caso.
    if (indice.count(chave) == 0) return false;
    acrescentar_registro(TIPO_DELETE, chave, "");
    return true;
}

// SCAN: devolve as chaves vivas entre inicio e fim (inclusive), em ordem crescente.
// A hash não tem ordem: intervalo estreito -> testa cada número; largo -> filtra o índice e ordena.
// > A tabela hash não guarda ordem nenhuma. Por isso há duas estratégias, e usamos a
// > mais barata para cada pedido:
// >   - Intervalo ESTREITO (fim - inicio menor que o número de chaves no índice):
// >     testa cada número do intervalo na hash. Custo proporcional à largura do
// >     intervalo, e as chaves já saem em ordem.
// >   - Intervalo LARGO: percorre o índice inteiro, separa as chaves do intervalo e
// >     ordena só as que foram separadas. Custo proporcional ao número total de chaves
// >     (mais a ordenação das encontradas).
std::vector<uint64_t> StorageEngine::chaves_no_intervalo(uint64_t inicio, uint64_t fim) {
    std::vector<uint64_t> chaves;
    if (inicio > fim) return chaves;  // > intervalo vazio

    if (fim - inicio < indice.size()) {
        for (uint64_t chave = inicio;; chave++) {
            if (indice.count(chave) > 0) chaves.push_back(chave);
            // Teste no fim do laço: com fim = 2^64-1, "chave <= fim" nunca seria falso.
            // > (chave++ daria a volta para 0 e o laço nunca terminaria.)
            if (chave == fim) break;
        }
    } else {
        for (const auto& par : indice)  // > par.first = chave, par.second = LocalDoValor
            if (par.first >= inicio && par.first <= fim) chaves.push_back(par.first);
        std::sort(chaves.begin(), chaves.end());
    }
    return chaves;
}

// ============================== ESCRITA E LEITURA NO ARQUIVO ==============================

// Monta um registro, acrescenta no buffer de escrita e atualiza o índice.
void StorageEngine::acrescentar_registro(uint8_t tipo, uint64_t chave, const std::string& valor) {
    // > Onde este registro vai ficar no arquivo: depois de tudo que já foi enviado ao SO
    // > e de tudo que já está esperando no buffer.
    uint64_t inicio_do_registro = posicao_fim_enviado + buffer_escrita.size();

    uint8_t cabecalho[TAMANHO_CABECALHO_REGISTRO];
    cabecalho[4] = tipo;
    escrever_u64(cabecalho + 5, chave);
    escrever_u32(cabecalho + 13, (uint32_t)valor.size());
    escrever_u32(cabecalho + 17, calcular_crc32(valor.data(), valor.size()));
    // > O CRC do cabeçalho é calculado por último, porque ele cobre o CRC do valor.
    escrever_u32(cabecalho + 0, calcular_crc32(cabecalho + 4, TAMANHO_CABECALHO_REGISTRO - 4));

    buffer_escrita.append((const char*)cabecalho, TAMANHO_CABECALHO_REGISTRO);
    buffer_escrita.append(valor);

    if (tipo == TIPO_PUT)
        indice[chave] = LocalDoValor{inicio_do_registro + TAMANHO_CABECALHO_REGISTRO, (uint32_t)valor.size()};
    else
        indice.erase(chave);

    escritas_desde_ultimo_sync++;
    if (buffer_escrita.size() >= LIMITE_BUFFER_ESCRITA) enviar_log_ao_sistema();

    // Política de durabilidade (veja PoliticaSync em engine.hpp).
    bool precisa_sincronizar = false;
    if (politica_sync.a_cada_n_escritas > 0 && escritas_desde_ultimo_sync >= politica_sync.a_cada_n_escritas)
        precisa_sincronizar = true;
    if (politica_sync.a_cada_ms > 0) {
        auto tempo_passado = std::chrono::steady_clock::now() - momento_ultimo_sync;
        if (tempo_passado >= std::chrono::milliseconds(politica_sync.a_cada_ms)) precisa_sincronizar = true;
    }
    // > Atenção: o tempo só é conferido aqui, quando chega uma ESCRITA; não há relógio
    // > rodando em paralelo. Se depois de um PUT o workload só fizer GETs, esse PUT fica
    // > sem fdatasync até a próxima escrita ou o fim do run. Ou seja, "everysec" garante no
    // > máximo UM fdatasync por segundo, e não "no máximo 1 s de dados perdidos" numa
    // > queda de energia. (Contra kill -9 nada confirmado se perde: veja
    // > descarregar_respostas no main.cpp.)
    if (precisa_sincronizar) sincronizar_com_disco();
}

// Copia o valor guardado em `local` para `valor`.
void StorageEngine::ler_valor_do_arquivo(const LocalDoValor& local, std::string& valor) {
    // Valor ainda no buffer (não enviado ao SO): copia do buffer.
    // > Ele ainda não está no arquivo, então um pread não o encontraria.
    if (local.posicao >= posicao_fim_enviado) {
        valor = buffer_escrita.substr(local.posicao - posicao_fim_enviado, local.tamanho);
        return;
    }
    valor.resize(local.tamanho);
    if (local.tamanho == 0) return;
    // > pread lê `tamanho` bytes a partir de uma posição exata do arquivo, sem precisar
    // > mover um "cursor" antes. É o equivalente a fseek + fread das aulas de arquivos,
    // > numa chamada só. Este é o acesso direto: uma única leitura por GET, sem percorrer
    // > nada (se o trecho estiver no cache do SO, nem chega a ir ao disco).
    ssize_t lidos = pread(descritor_log, &valor[0], local.tamanho, (off_t)local.posicao);
    if (lidos < 0) lancar_erro_do_sistema("read " + caminho_log);
    if (lidos != (ssize_t)local.tamanho) throw std::runtime_error("read " + caminho_log + ": unexpected end of file");
}

// Entrega o buffer de escrita ao sistema operacional.
// > Depois disto os registros sobrevivem a um kill -9 (o SO grava no disco mesmo que o
// > nosso processo morra), mas ainda não a uma queda de energia.
void StorageEngine::enviar_log_ao_sistema() {
    if (buffer_escrita.empty()) return;
    // > pwrite escreve numa posição exata: logo depois do que já foi enviado antes.
    // > Normalmente ela escreve tudo de uma vez. Com o disco cheio, pode escrever só uma
    // > parte ou dar erro; os dois casos viram erro aqui (e nenhuma resposta é escrita).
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
    if (escritas_desde_ultimo_sync == 0) return;  // > nada novo desde o último sync
    // > fdatasync só volta quando o disco confirma que os dados estão gravados.
    if (fdatasync(descritor_log) != 0) lancar_erro_do_sistema("fsync " + caminho_log);
    escritas_desde_ultimo_sync = 0;
    momento_ultimo_sync = std::chrono::steady_clock::now();
}

// ============================== VERIFY ==============================

// Relê o log inteiro (conferindo os CRCs de todos os registros) num índice temporário e
// compara com o índice em memória: mesmas chaves, apontando para as mesmas posições.
// > É a mesma leitura que o construtor faz ao abrir o store. A diferença é que, aqui, o
// > resultado não substitui nada: só serve de "segunda opinião". Se o arquivo em disco e
// > o índice em RAM contam a mesma história, o store está íntegro.
// > Custo: uma leitura sequencial do log inteiro e, enquanto ela dura, um segundo índice
// > na memória. Por isso o VERIFY é para ser chamado de vez em quando, não a cada operação.
std::string StorageEngine::verificar_integridade() {
    enviar_log_ao_sistema();  // > o que ainda está no buffer precisa estar no arquivo para ser conferido

    std::unordered_map<uint64_t, LocalDoValor> indice_do_disco;
    LaudoDoLog laudo = ler_log_inteiro(caminho_log, indice_do_disco);

    if (laudo.problema != SEM_PROBLEMA)
        return "store.log: " + laudo.motivo_problema + " at offset " + std::to_string(laudo.fim_valido);
    // > O arquivo tem de terminar exatamente onde o engine acha que ele termina.
    if (laudo.fim_valido != posicao_fim_enviado)
        return "store.log: file has " + std::to_string(laudo.fim_valido) + " valid bytes, engine expected " +
               std::to_string(posicao_fim_enviado);
    if (indice_do_disco.size() != indice.size())
        return "index mismatch: " + std::to_string(indice_do_disco.size()) + " live keys on disk, " +
               std::to_string(indice.size()) + " in memory";
    for (const auto& par : indice_do_disco) {  // > par.first = chave, par.second = LocalDoValor
        auto encontrado = indice.find(par.first);
        if (encontrado == indice.end() || encontrado->second.posicao != par.second.posicao ||
            encontrado->second.tamanho != par.second.tamanho)
            return "index mismatch at key " + std::to_string(par.first);
    }
    return "";
}
