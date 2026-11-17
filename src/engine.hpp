// engine.hpp
// Declarações do storage engine: log em disco + índice hash em RAM.

// > ============================== COMO LER OS COMENTÁRIOS ==============================
// > Linhas que começam com "// >" são comentários de estudo: explicam a lógica em
// > detalhe para quem está aprendendo o código. Podem ser apagadas antes da entrega
// > (o script remover_comentarios_de_estudo.py, que acompanha o guia, apaga todas de
// > uma vez). Comentários sem o ">"
// > são os comentários "normais", curtos, que podem ficar no código entregue.
// >
// > ============================== A IDEIA DO ENGINE EM POUCAS LINHAS ==============================
// > O engine guarda pares (chave, valor) em UM arquivo chamado store.log.
// > - Toda escrita (PUT ou DELETE) é ACRESCENTADA no fim do arquivo. Nada é sobrescrito.
// >   Isso é um "arquivo sequencial" / "log append-only" (estilo Bitcask).
// > - Na memória RAM existe um índice (tabela hash) que diz, para cada chave viva,
// >   em que posição do arquivo está o valor mais recente e quantos bytes ele tem.
// >   Com essa posição em mãos, um GET lê o valor com uma única leitura no arquivo
// >   ("acesso direto", como na Aula 6).
// > - Quando o programa abre, ele relê o arquivo do começo ao fim para reconstruir o
// >   índice (a RAM é perdida quando o programa termina; o arquivo não).
// > - Cada registro do arquivo tem códigos de verificação (CRC). Assim, ao reabrir,
// >   dá para saber se o último registro foi gravado pela metade por causa de um
// >   crash (e descartá-lo) ou se algum byte foi corrompido.

#pragma once
// > "#pragma once" impede que este arquivo seja incluído duas vezes na mesma
// > compilação (o que causaria erro de "definição repetida").

#include <chrono>
#include <cstdint>
#include <string>
#include <unordered_map>
#include <vector>
// > <cstdint> traz os inteiros de tamanho exato: uint8_t (1 byte), uint32_t (4 bytes)
// > e uint64_t (8 bytes). Tamanho exato é essencial para gravar números em disco
// > num formato fixo. <unordered_map> é a tabela hash da biblioteca padrão.

// Maior valor aceito num PUT. Um campo "tamanho" maior que isso no arquivo só pode ser lixo.
const uint32_t TAMANHO_MAXIMO_VALOR = 512u * 1024 * 1024;  // 512 MiB

// Quando chamar fdatasync() (gravação garantida no disco, mesmo com queda de energia).
// --sync always: n = 1 | --sync N: n = N | everysec (padrão): ms = 1000 | end: os dois 0 (só no fim do run).
// > O que acontece quando o programa "escreve no arquivo":
// >   1) os bytes saem do nosso programa e vão para o sistema operacional (SO);
// >   2) o SO guarda os bytes num cache em RAM e grava no disco "quando puder".
// > Se só o PROCESSO morrer (kill -9), o que já foi entregue ao SO é gravado mesmo
// > assim. Se o COMPUTADOR desligar, o cache do SO se perde. fdatasync() força o SO a
// > gravar de verdade no disco e espera terminar, mas é lento (~0,14 ms por chamada na
// > máquina dos experimentos; num HD comum pode passar de 10 ms).
// > Por isso a frequência é configurável pela opção --sync do comando run:
// >   --sync always   -> a_cada_n_escritas = 1        (toda escrita)
// >   --sync N        -> a_cada_n_escritas = N        (a cada N escritas)
// >   --sync everysec -> a_cada_ms = 1000             (no máximo 1 sync por segundo; PADRÃO)
// >   --sync end      -> os dois iguais a 0           (só no fim do run)
struct PoliticaSync {
    uint64_t a_cada_n_escritas = 0;  // sync depois de N escritas (0 = critério desligado)
    uint64_t a_cada_ms = 1000;       // sync na 1ª escrita depois de X ms (0 = critério desligado)
};

// Onde está o valor de uma chave dentro do store.log.
// > É isto que o índice guarda para cada chave: 8 + 4 = 12 bytes de informação (na
// > memória a struct ocupa 16, porque o compilador alinha os campos de 8 em 8 bytes).
struct LocalDoValor {
    uint64_t posicao;  // posição (em bytes, a partir do início do arquivo) do 1º byte do valor
    uint32_t tamanho;  // tamanho do valor em bytes
};

// Tipos de problema que a leitura do log pode encontrar.
// > FINAL_INCOMPLETO: o último registro está cortado (ou o fim do arquivo só tem
// >   zeros). É o rastro normal de um crash no meio de uma escrita. É recuperável:
// >   basta descartar esse pedaço final.
// > REGISTRO_CORROMPIDO (também usado quando o cabeçalho do arquivo é inválido):
// >   um registro está inteiro no arquivo, mas os CRCs não
// >   conferem. Isso não é rastro de crash, é dano nos dados. O engine se recusa a
// >   abrir e o usuário decide (verify --repair corta o arquivo a partir desse ponto).
enum TipoProblema {
    SEM_PROBLEMA,
    FINAL_INCOMPLETO,     // último registro cortado por um crash: descartado ao abrir
    REGISTRO_CORROMPIDO,  // registro completo com CRC errado: o run se recusa a abrir
};

// Resultado de uma leitura completa do log (usado ao abrir o store e no verify).
// > Funciona como um "laudo": quantos registros foram lidos, onde termina a parte
// > válida do arquivo e, se houver, qual foi o problema e em que posição.
struct LaudoDoLog {
    bool cabecalho_valido = false;  // os 16 primeiros bytes são de um store nosso?
    uint64_t tamanho_arquivo = 0;
    uint64_t fim_valido = 0;        // posição logo depois do último registro válido
    uint64_t total_registros = 0;
    uint64_t total_puts = 0;
    uint64_t total_deletes = 0;
    uint64_t chaves_vivas = 0;
    TipoProblema problema = SEM_PROBLEMA;  // se houver problema, ele começa em fim_valido
    std::string motivo_problema;
};

// Comandos que mexem no store sem mantê-lo aberto.
// > Ficam fora da classe porque não precisam de um engine aberto (nem do índice).
bool inicializar_store(const std::string& pasta_dados, bool forcar);  // false = já existia
LaudoDoLog verificar_store(const std::string& pasta_dados);            // só lê, não altera nada
LaudoDoLog reparar_store(const std::string& pasta_dados);              // corta o lixo do fim

class StorageEngine {
public:
    // Abre o store (criando se não existir), reconstrói o índice e faz a recuperação.
    StorageEngine(const std::string& pasta_dados, PoliticaSync politica);
    ~StorageEngine();

    // Proíbe copiar um engine: duas cópias fechariam o mesmo arquivo duas vezes.
    StorageEngine(const StorageEngine&) = delete;
    StorageEngine& operator=(const StorageEngine&) = delete;

    // > As operações do protocolo, com nomes em português (o VERIFY está mais abaixo).
    // >
    // > buscar() tem dois resultados: o bool (achou ou não) e o valor, que volta pelo
    // > parâmetro "std::string& valor". O & faz a função escrever na própria variável de
    // > quem chamou, em vez de numa cópia. Uso:
    // >   std::string valor;
    // >   if (engine.buscar(7, valor)) { ... usa valor ... }
    void gravar(uint64_t chave, const std::string& valor);                     // PUT
    bool buscar(uint64_t chave, std::string& valor);                           // GET (false = não existe)
    bool apagar(uint64_t chave);                                               // DELETE (false = não existia)
    std::vector<uint64_t> chaves_no_intervalo(uint64_t inicio, uint64_t fim);  // SCAN, em ordem crescente

    void enviar_log_ao_sistema();  // buffer do programa -> SO (sobrevive a kill -9)
    void sincronizar_com_disco();  // envia ao SO e chama fdatasync (sobrevive a queda de energia)

    // VERIFY: relê o store.log do disco, confere todos os CRCs e compara com o índice.
    // Devolve "" se está tudo certo, ou a descrição do problema.
    std::string verificar_integridade();

    // > O "const" depois dos parênteses promete que o método só lê o objeto, sem alterá-lo.
    size_t quantidade_de_chaves() const { return indice.size(); }
    uint64_t tamanho_do_log() const { return posicao_fim_enviado + buffer_escrita.size(); }

    uint64_t bytes_descartados_na_abertura = 0;  // cortados do fim do log pela recuperação

private:
    void acrescentar_registro(uint8_t tipo, uint64_t chave, const std::string& valor);
    void ler_valor_do_arquivo(const LocalDoValor& local, std::string& valor);

    std::string caminho_log;  // ex.: "/data/store.log"
    // > "Descritor" (file descriptor, fd) é o número inteiro que o Linux usa para
    // > identificar um arquivo aberto. Todas as chamadas de E/S recebem esse número.
    int descritor_log = -1;   // store.log aberto para leitura e escrita
    PoliticaSync politica_sync;

    // O índice: para cada chave viva, onde está o valor mais recente no arquivo.
    // > unordered_map é uma tabela hash: busca, inserção e remoção custam O(1) em média.
    // > A implementação do GCC usa encadeamento (cada posição da tabela tem uma lista
    // > das chaves que colidiram), a mesma técnica da Aula 6.
    std::unordered_map<uint64_t, LocalDoValor> indice;

    // Registros já aceitos mas ainda não entregues ao SO.
    // > Mandar cada registro ao SO separadamente custaria uma chamada de sistema por
    // > operação (lento). Então os registros vão se acumulando aqui e são enviados de
    // > uma vez quando o buffer passa de 1 MiB, ou antes de escrever as respostas.
    std::string buffer_escrita;

    // > O buffer de escrita "continua" o arquivo a partir daqui, então um registro novo
    // > começa na posição posicao_fim_enviado + buffer_escrita.size().
    uint64_t posicao_fim_enviado = 0;  // bytes do log já entregues ao SO; o buffer continua daqui

    // > Contadores da política de sync: quantas escritas e quanto tempo desde o último.
    uint64_t escritas_desde_ultimo_sync = 0;
    std::chrono::steady_clock::time_point momento_ultimo_sync;
};
