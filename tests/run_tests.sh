#!/usr/bin/env bash
# Bateria de testes da Etapa 1: correção, persistência, crash e corrupção.
#
#   ./tests/run_tests.sh            (compila se preciso e roda tudo)
#   QUICK=1 ./tests/run_tests.sh    (versão mais curta)
set -u
cd "$(dirname "$0")/.."
ROOT=$(pwd)
ENGINE="$ROOT/build/engine"
TOOLS="$ROOT/tools"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

N=${QUICK:+5000}
N=${N:-30000}
CRASHES=${QUICK:+4}
CRASHES=${CRASHES:-12}
PASS=0
FAIL=0

ok()    { echo "  [OK]   $1"; PASS=$((PASS + 1)); }
bad()   { echo "  [FAIL] $1"; FAIL=$((FAIL + 1)); }
check() { if "$@" > "$WORK/check.log" 2>&1; then return 0; else cat "$WORK/check.log"; return 1; fi; }
gen()   { python3 "$TOOLS/gen_workload.py" "$@"; }
# Executa o engine; qualquer código de saída != 0 conta como falha do teste.
run() {
    if ! "$ENGINE" run --data-dir "$1" --input "$2" --output "$3" "${@:4}" 2> "$WORK/engine.err"; then
        bad "engine run falhou ($2):"; cat "$WORK/engine.err"; return 1
    fi
}
probe() {  # estado completo via scan de 0 a 2^64-1
    echo '{"id":1,"op":"scan","start":0,"end":18446744073709551615}' > "$WORK/probe.in"
    run "$1" "$WORK/probe.in" "$2"
}
# Compara o estado do store (via probe) com o estado do oracle após os workloads dados.
state_equals() {
    local dir=$1; shift
    probe "$dir" "$WORK/state.probe" || return 1
    python3 - "$WORK/state.probe" "$@" <<'EOF'
import json, sys
sys.path.insert(0, "tools")
from oracle import Oracle
got = {r["key"]: r["value"] for r in json.loads(open(sys.argv[1]).readline())["records"]}
o = Oracle()
for path in sys.argv[2:]:
    for line in open(path, "rb"):
        o.apply(line)
sys.exit(0 if got == o.data else 1)
EOF
}
flip_byte() { python3 -c "
import sys
with open(sys.argv[1], 'r+b') as f:
    f.seek(int(sys.argv[2])); b = f.read(1); f.seek(int(sys.argv[2])); f.write(bytes([b[0] ^ 0x40]))" "$1" "$2"; }

echo "== build"
cmake -B build -DCMAKE_BUILD_TYPE=Release > /dev/null && cmake --build build -j > /dev/null || { echo "build falhou"; exit 1; }
check ./build/crc32_test && ok "CRC32 (vetor de teste oficial + versão lenta)" || bad "CRC32"

echo "== correção"
D="$WORK/basic"; "$ENGINE" init --data-dir "$D" 2> /dev/null
run "$D" tests/data/basic.jsonl "$WORK/basic.out" && \
check python3 "$TOOLS/compare.py" tests/data/basic.expected.jsonl "$WORK/basic.out" \
    && ok "casos básicos e de erro (escrito à mão)" || bad "casos básicos e de erro"
python3 "$TOOLS/oracle.py" tests/data/basic.jsonl > "$WORK/basic.oracle" && \
check python3 "$TOOLS/compare.py" tests/data/basic.expected.jsonl "$WORK/basic.oracle" \
    && ok "oracle concorda com o esperado escrito à mão" || bad "oracle vs esperado"

for dist in uniform sequential reverse zipf hotspot clustered; do
    D="$WORK/rand-$dist"; W="$WORK/rand-$dist.jsonl"
    gen --ops "$N" --keys 2000 --dist "$dist" --mix put=45,get=40,delete=10,scan=5 --fancy 0.2 --seed 7 --out "$W"
    python3 "$TOOLS/oracle.py" "$W" > "$WORK/rand.exp"
    run "$D" "$W" "$WORK/rand.out" && check python3 "$TOOLS/compare.py" "$WORK/rand.exp" "$WORK/rand.out" \
        && ok "aleatório $dist ($N ops) = oracle" || bad "aleatório $dist"
done

D="$WORK/large"; W="$WORK/large.jsonl"
gen --ops $((N * 10)) --keys 200000 --dist zipf --mix put=50,get=30,delete=15,scan=5 --scan-len 50 \
    --fancy 0.1 --value-size 0-300 --seed 8 --out "$W"
python3 "$TOOLS/oracle.py" "$W" > "$WORK/large.exp"
run "$D" "$W" "$WORK/large.out" && check python3 "$TOOLS/compare.py" "$WORK/large.exp" "$WORK/large.out" \
    && ok "workload grande ($((N * 10)) ops, 200 mil chaves possíveis) = oracle" || bad "workload grande"

echo "== persistência"
D="$WORK/persist"
for p in 1 2 3; do
    gen --ops "$N" --keys 3000 --dist uniform --mix put=50,get=35,delete=10,scan=5 --seed "$p" \
        --start-id $(( (p - 1) * N + 1 )) --out "$WORK/part$p.jsonl"
    run "$D" "$WORK/part$p.jsonl" "$WORK/part$p.out"   # um processo novo por parte
done
cat "$WORK"/part{1,2,3}.out > "$WORK/persist.out"
python3 "$TOOLS/oracle.py" "$WORK"/part{1,2,3}.jsonl > "$WORK/persist.exp"
check python3 "$TOOLS/compare.py" "$WORK/persist.exp" "$WORK/persist.out" \
    && ok "3 execuções seguidas na mesma pasta = oracle" || bad "persistência entre execuções"

"$ENGINE" init --data-dir "$D" 2> /dev/null
state_equals "$D" "$WORK"/part{1,2,3}.jsonl && ok "init em store existente preserva todos os dados" \
    || bad "init preserva dados"
"$ENGINE" init --data-dir "$D" --force 2> /dev/null
probe "$D" "$WORK/p.out"
grep -q '"records":\[\]' "$WORK/p.out" && ok "init --force recria store vazio" || bad "init --force"

D="$WORK/noinit"
run "$D" tests/data/basic.jsonl "$WORK/noinit.out" && \
check python3 "$TOOLS/compare.py" tests/data/basic.expected.jsonl "$WORK/noinit.out" \
    && ok "run sem init cria o store automaticamente" || bad "run sem init"

echo "== valores grandes e sobrescritas"
D="$WORK/big"; W="$WORK/big.jsonl"
gen --ops 300 --keys 40 --dist uniform --mix put=60,get=40 --value-size 0-2000000 --seed 3 --out "$W"
python3 "$TOOLS/oracle.py" "$W" > "$WORK/big.exp"
run "$D" "$W" "$WORK/big1.out" && check python3 "$TOOLS/compare.py" "$WORK/big.exp" "$WORK/big1.out" \
    && ok "valores de até 2 MB" || bad "valores grandes"
gen --ops 300 --keys 40 --dist uniform --mix get=100 --seed 4 --start-id 1000 --out "$WORK/big2.jsonl"
python3 "$TOOLS/oracle.py" "$W" "$WORK/big2.jsonl" | tail -n 300 > "$WORK/big2.exp"
run "$D" "$WORK/big2.jsonl" "$WORK/big2.out" && check python3 "$TOOLS/compare.py" "$WORK/big2.exp" "$WORK/big2.out" \
    && ok "valores grandes após reabrir" || bad "valores grandes após reabrir"

D="$WORK/over"; W="$WORK/over.jsonl"
gen --ops $((N * 2)) --keys 10 --dist uniform --mix put=80,get=15,delete=5 --seed 5 --out "$W"
python3 "$TOOLS/oracle.py" "$W" > "$WORK/over.exp"
run "$D" "$W" "$WORK/over.out" && check python3 "$TOOLS/compare.py" "$WORK/over.exp" "$WORK/over.out" \
    && ok "$((N * 2)) operações (80% PUT) em 10 chaves" || bad "muitas sobrescritas"

echo "== crash (kill -9 em momentos aleatórios do run)"
gen --ops 20000 --keys 50000 --dist sequential --mix put=100 --seed 11 --out "$WORK/load.jsonl"
gen --ops 400000 --keys 50000 --dist zipf --mix put=50,get=30,delete=15,scan=5 --scan-len 20 \
    --fancy 0.1 --value-size 10-300 --seed 12 --start-id 100000 --out "$WORK/crash.jsonl"
modes=(everysec end always 100)
for attempt in $(seq 1 "$CRASHES"); do
    D="$WORK/crash$attempt"
    mode=${modes[$(( (attempt - 1) % 4 ))]}
    # "always" faz fdatasync a cada escrita (bem mais lento): espera mais para haver respostas.
    if [ "$mode" = always ]; then base=600; else base=150; fi
    delay_ms=$(( base + RANDOM % 600 ))
    delay=$(printf '%d.%03d' $((delay_ms / 1000)) $((delay_ms % 1000)))
    run "$D" "$WORK/load.jsonl" "$WORK/load.out" || continue
    "$ENGINE" run --data-dir "$D" --input "$WORK/crash.jsonl" --output "$WORK/crash.out" --sync "$mode" 2> /dev/null &
    pid=$!
    sleep "$delay"
    if ! kill -0 "$pid" 2> /dev/null; then
        wait "$pid"; bad "crash $attempt: o engine terminou sozinho antes do kill (rc=$?)"; continue
    fi
    kill -9 "$pid"
    wait "$pid" 2> /dev/null; rc=$?
    [ $rc -eq 137 ] || { bad "crash $attempt: esperado rc 137 (SIGKILL), obtido $rc"; continue; }
    if ! "$ENGINE" verify --data-dir "$D" > "$WORK/verify.json"; then
        bad "crash $attempt: verify acusou corrupção"; cat "$WORK/verify.json"; continue
    fi
    probe "$D" "$WORK/crash.probe" || continue
    if check python3 "$TOOLS/crash_check.py" --before "$WORK/load.jsonl" --workload "$WORK/crash.jsonl" \
        --crashed-output "$WORK/crash.out" --probe "$WORK/crash.probe" --require-acked; then
        ok "crash $attempt (--sync $mode, kill após ${delay}s): $(sed 's/^OK: //' "$WORK/check.log")"
    else
        bad "crash $attempt (--sync $mode, kill após ${delay}s)"
    fi
done

echo "== integridade e recuperação do arquivo"
D="$WORK/torn"; W="$WORK/torn.jsonl"
gen --ops 1000 --keys 100000 --dist sequential --mix put=100 --seed 21 --out "$W"
run "$D" "$W" /dev/null
L="$D/store.log"
head -n 999 "$W" > "$WORK/torn999.jsonl"
truncate -s -5 "$L"   # simula escrita interrompida do último registro
"$ENGINE" verify --data-dir "$D" > "$WORK/v.json"; rc=$?
[ $rc -eq 0 ] && grep -q ok_recoverable "$WORK/v.json" && ok "verify: último registro cortado = recuperável (exit 0)" \
    || bad "verify em final cortado (rc=$rc)"
state_equals "$D" "$WORK/torn999.jsonl" && ok "final cortado: só o último PUT se perde" || bad "recuperação de final cortado"
"$ENGINE" verify --data-dir "$D" | grep -q '"status": "ok"' && ok "depois do run, verify = ok (log truncado)" \
    || bad "verify após recuperação"

head -c 4096 /dev/zero >> "$L"   # final zerado (queda de energia com o arquivo já estendido)
"$ENGINE" verify --data-dir "$D" | grep -q ok_recoverable && state_equals "$D" "$WORK/torn999.jsonl" \
    && ok "final só com zeros é tratado como crash e descartado" || bad "final zerado"

cp "$L" "$WORK/before_garbage.log"
head -c 3000 /dev/urandom >> "$L"   # lixo aleatório no fim: não é rastro de crash
"$ENGINE" verify --data-dir "$D" > "$WORK/v.json"; rc=$?
[ $rc -eq 1 ] && grep -q '"corrupted"' "$WORK/v.json" && ok "verify: lixo aleatório no fim = corrompido (exit 1)" \
    || bad "verify com lixo no fim (rc=$rc)"
"$ENGINE" run --data-dir "$D" --input "$WORK/probe.in" --output /dev/null 2> "$WORK/err"; rc=$?
[ $rc -eq 3 ] && grep -q "refusing to open" "$WORK/err" && ok "run se recusa a abrir store corrompido (exit 3)" \
    || bad "run com lixo no fim (rc=$rc)"
"$ENGINE" verify --data-dir "$D" --repair > /dev/null && cmp -s "$L" "$WORK/before_garbage.log" \
    && state_equals "$D" "$WORK/torn999.jsonl" && ok "verify --repair corta o lixo e o store volta a abrir" \
    || bad "verify --repair"

size=$(stat -c %s "$L")
flip_byte "$L" $((size - 1))   # 1 bit trocado no último registro (completo)
"$ENGINE" verify --data-dir "$D" > "$WORK/v.json"; rc=$?
[ $rc -eq 1 ] && grep -q "value CRC mismatch" "$WORK/v.json" && ok "verify detecta 1 bit trocado no último registro" \
    || bad "bit trocado no último registro (rc=$rc)"

D="$WORK/mid"; W="$WORK/mid.jsonl"
gen --ops 1000 --keys 100000 --dist sequential --mix put=100 --seed 22 --out "$W"
run "$D" "$W" /dev/null
L="$D/store.log"
flip_byte "$L" $(( $(stat -c %s "$L") / 2 ))
"$ENGINE" verify --data-dir "$D" > "$WORK/v.json"; rc=$?
[ $rc -eq 1 ] && grep -q '"corrupted"' "$WORK/v.json" && ok "verify detecta 1 bit trocado no meio (exit 1)" \
    || bad "verify em corrupção no meio (rc=$rc)"
"$ENGINE" run --data-dir "$D" --input "$WORK/probe.in" --output /dev/null 2> "$WORK/err"; rc=$?
[ $rc -eq 3 ] && grep -q "refusing to open" "$WORK/err" && ok "run se recusa a abrir log corrompido no meio (exit 3)" \
    || bad "run com corrupção no meio (rc=$rc)"

check python3 tests/recovery_sweep.py "$ENGINE" && ok "log cortado em cada byte possível e 1 bit trocado em cada byte: $(tail -n 3 "$WORK/check.log" | head -n 2 | tr '\n' ' ')" \
    || bad "varredura exaustiva de corte/corrupção"

echo "== concorrência"
D="$WORK/lock"
"$ENGINE" init --data-dir "$D" 2> /dev/null
(sleep 2 | "$ENGINE" run --data-dir "$D" --input - --output /dev/null 2> /dev/null) &
sleep 0.5
"$ENGINE" run --data-dir "$D" --input "$WORK/probe.in" --output /dev/null 2> "$WORK/err"; rc=$?
wait
[ $rc -eq 3 ] && grep -q "already in use" "$WORK/err" && ok "segundo processo na mesma pasta é recusado" \
    || bad "trava de processo (rc=$rc)"

echo
echo "resultado: $PASS ok, $FAIL falha(s)"
[ "$FAIL" -eq 0 ]
