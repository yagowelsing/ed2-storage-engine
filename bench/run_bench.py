#!/usr/bin/env python3
"""Experimentos da Etapa 1. Gera CSVs em bench/results/ e gráficos em docs/figures/.

  python3 bench/run_bench.py            # tudo (alguns minutos)
  python3 bench/run_bench.py --quick    # versão reduzida para conferir que roda (grava em bench/results-quick/)

Cada medição é a mediana de --reps execuções (padrão 5). E1-E3 usam o tempo de parede do
processo `engine run` inteiro (abrir + ler JSON + executar + escrever respostas); E4 e E7 usam
os tempos que o próprio engine imprime (abertura e execução), para isolar o custo medido.
"""
import argparse
import csv
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "build", "engine")
GEN = os.path.join(ROOT, "tools", "gen_workload.py")
RESULTS = os.path.join(ROOT, "bench", "results")
FIGURES = os.path.join(ROOT, "docs", "figures")

WORK = tempfile.mkdtemp(prefix="ed2bench-")
_cache = {}


def workload(**kw):
    """Gera (uma vez) um workload com os parâmetros dados e devolve o caminho."""
    key = tuple(sorted(kw.items()))
    if key not in _cache:
        path = os.path.join(WORK, f"w{len(_cache)}.jsonl")
        cmd = [sys.executable, GEN, "--out", path]
        for k, v in kw.items():
            cmd += [f"--{k.replace('_', '-')}", str(v)]
        subprocess.run(cmd, check=True)
        _cache[key] = path
    return _cache[key]


def run(data_dir, input_path, *extra):
    """Executa `engine run` e devolve tempo de parede, pico de memória e estatísticas."""
    t0 = time.perf_counter()
    p = subprocess.Popen([ENGINE, "run", "--data-dir", data_dir, "--input", input_path,
                          "--output", "/dev/null", *extra], stderr=subprocess.PIPE, text=True)
    _, status, rusage = os.wait4(p.pid, 0)
    wall = time.perf_counter() - t0
    err = p.stderr.read()
    p.stderr.close()
    if status != 0:
        raise RuntimeError(f"engine falhou: {err}")
    m = re.search(r"run: (\d+) ops.*?in ([\d.]+) s.*?open/recovery ([\d.]+) s; live keys (\d+); log (\d+)", err)
    return {"wall_s": wall, "maxrss_mb": rusage.ru_maxrss / 1024, "ops": int(m.group(1)),
            "exec_s": float(m.group(2)), "open_s": float(m.group(3)), "live_keys": int(m.group(4)),
            "log_bytes": int(m.group(5))}


def fresh_dir():
    return tempfile.mkdtemp(dir=WORK)


def median_of(reps, fn):
    samples = [fn() for _ in range(reps)]
    return {k: statistics.median(s[k] for s in samples) for k in samples[0]}


def write_csv(name, rows):
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, name)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"  -> {os.path.relpath(path, ROOT)}")


def load_csv(name):
    def conv(v):
        try:
            return float(v) if "." in v else int(v)
        except ValueError:
            return v
    with open(os.path.join(RESULTS, name + ".csv")) as f:
        return [{k: v if k == "sync" else conv(v) for k, v in row.items()} for row in csv.DictReader(f)]


# ------------------------------------------------------------------ experimentos

def exp_throughput(sizes, reps):
    """E1: vazão de PUT, GET e misto em função do número de operações."""
    rows = []
    for n in sizes:
        load = workload(ops=n, keys=n, dist="uniform", mix="put=100", value_size=100, seed=1)
        gets = workload(ops=n, keys=n, dist="uniform", mix="get=100", seed=2, start_id=n + 1)
        mixed = workload(ops=n, keys=n, dist="zipf", mix="put=50,get=50", value_size=100, seed=3,
                         start_id=2 * n + 1)

        def one():
            d = fresh_dir()
            r_put = run(d, load)
            r_get = run(d, gets)
            r_mix = run(d, mixed)
            shutil.rmtree(d)
            return {"put": n / r_put["wall_s"], "get": n / r_get["wall_s"], "mixed": n / r_mix["wall_s"]}

        m = median_of(reps, one)
        rows.append({"ops": n, "put_ops_s": round(m["put"]), "get_ops_s": round(m["get"]),
                     "mixed_ops_s": round(m["mixed"])})
        print(f"  E1 n={n}: {rows[-1]}")
    write_csv("e1_throughput.csv", rows)
    return rows


def exp_value_size(sizes, total_bytes, reps):
    """E2: efeito do tamanho do valor (vazão em ops/s e MB/s)."""
    rows = []
    for vs in sizes:
        n = max(200, min(200_000, total_bytes // vs))
        load = workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=vs, seed=4)
        gets = workload(ops=n, keys=n, dist="uniform", mix="get=100", seed=5, start_id=n + 1)

        def one():
            d = fresh_dir()
            rp = run(d, load)
            rg = run(d, gets)
            shutil.rmtree(d)
            return {"put_s": rp["wall_s"], "get_s": rg["wall_s"]}

        m = median_of(reps, one)
        mb = n * vs / 1e6
        rows.append({"value_bytes": vs, "ops": n, "put_ops_s": round(n / m["put_s"]),
                     "put_mb_s": round(mb / m["put_s"], 1), "get_ops_s": round(n / m["get_s"]),
                     "get_mb_s": round(mb / m["get_s"], 1)})
        print(f"  E2 value={vs}: {rows[-1]}")
    write_csv("e2_value_size.csv", rows)
    return rows


def exp_fsync(n, reps):
    """E3: custo da política de durabilidade (--sync)."""
    load = workload(ops=n, keys=n, dist="uniform", mix="put=100", value_size=100, seed=6)
    rows = []
    for mode in ["always", "10", "100", "1000", "everysec", "end"]:
        def one():
            d = fresh_dir()
            r = run(d, load, "--sync", mode)
            shutil.rmtree(d)
            return {"wall_s": r["wall_s"]}

        m = median_of(reps, one)
        rows.append({"sync": mode, "put_ops_s": round(n / m["wall_s"])})
        print(f"  E3 sync={mode}: {rows[-1]}")
    write_csv("e3_fsync.csv", rows)
    return rows


def exp_reopen_memory(sizes, reps):
    """E4: tempo de reabertura (replay do log) e memória em função do nº de chaves."""
    rows = []
    probe = os.path.join(WORK, "probe.jsonl")
    with open(probe, "w") as f:
        f.write('{"id":1,"op":"get","key":0}\n')
    for n in sizes:
        d = fresh_dir()
        run(d, workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=7))
        m = median_of(reps, lambda: run(d, probe))
        log_bytes = os.path.getsize(os.path.join(d, "store.log"))
        shutil.rmtree(d)
        rows.append({"keys": n, "log_mb": round(log_bytes / 1e6, 1), "reopen_s": round(m["open_s"], 3),
                     "maxrss_mb": round(m["maxrss_mb"], 1),
                     "bytes_per_key": round(m["maxrss_mb"] * 1024 * 1024 / n, 1)})
        print(f"  E4 keys={n}: {rows[-1]}")
    write_csv("e4_reopen_memory.csv", rows)
    return rows


def exp_space(keys, rounds, ops_per_round):
    """E5: crescimento do log com sobrescritas (sem compactação) vs dados vivos."""
    rows = []
    d = fresh_dir()
    value_size = 100
    total = 0
    for r in range(rounds):
        w = workload(ops=ops_per_round, keys=keys, dist="uniform", mix="put=100", value_size=value_size,
                     seed=100 + r, start_id=r * ops_per_round + 1)
        res = run(d, w)
        total += ops_per_round
        # o que sobraria após uma compactação: um registro (cabeçalho de 21 bytes + valor) por chave viva
        live_bytes = 16 + res["live_keys"] * (21 + value_size)
        rows.append({"puts": total, "live_keys": res["live_keys"], "log_mb": round(res["log_bytes"] / 1e6, 2),
                     "live_mb": round(live_bytes / 1e6, 2),
                     "amplification": round(res["log_bytes"] / max(live_bytes, 1), 2)})
        print(f"  E5 puts={total}: {rows[-1]}")
    shutil.rmtree(d)
    write_csv("e5_space.csv", rows)
    return rows


def exp_distributions(ops, keys, reps):
    """E6: vazão de um workload misto (50% PUT, 50% GET) em cada distribuição de chaves."""
    rows = []
    for dist in ["uniform", "sequential", "reverse", "zipf", "hotspot", "clustered"]:
        w = workload(ops=ops, keys=keys, dist=dist, mix="put=50,get=50", value_size=100, seed=11)

        def one():
            d = fresh_dir()
            r = run(d, w)
            shutil.rmtree(d)
            return {"wall_s": r["wall_s"]}

        m = median_of(reps, one)
        rows.append({"dist": dist, "ops_s": round(ops / m["wall_s"])})
        print(f"  E6 dist={dist}: {rows[-1]}")
    write_csv("e6_distributions.csv", rows)
    return rows


def exp_scan(sizes, scans):
    """E7: custo do SCAN na Etapa 1 (hash não guarda ordem) — motivação da Etapa 2.

    denso: chaves 0..n-1, intervalos de ~100 chaves (caminho "testa cada chave do intervalo").
    esparso: chaves espaçadas de 1000, intervalos que também cobrem ~100 chaves, mas a
    largura numérica é 1000x maior (caminho que percorre o índice inteiro ou testa 100 mil chaves).
    """
    rows = []
    stride = 1000
    for n in sizes:
        d = fresh_dir()
        run(d, workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=8))
        q = workload(ops=scans, keys=n, dist="uniform", mix="scan=100", scan_len=100, seed=9, start_id=n + 1)
        g = workload(ops=scans, keys=n, dist="uniform", mix="get=100", seed=10, start_id=n + 1)
        rs, rg = run(d, q), run(d, g)
        shutil.rmtree(d)
        d = fresh_dir()
        run(d, workload(ops=n, keys=n, dist="sequential", mix="put=100", value_size=16, seed=8, key_stride=stride))
        qs = workload(ops=scans, keys=n, dist="uniform", mix="scan=100", scan_len=100 * stride, seed=9,
                      start_id=n + 1, key_stride=stride)
        rss = run(d, qs)
        shutil.rmtree(d)
        rows.append({"keys": n, "scan_dense_ms": round(rs["exec_s"] / scans * 1e3, 4),
                     "scan_sparse_ms": round(rss["exec_s"] / scans * 1e3, 4),
                     "get_ms": round(rg["exec_s"] / scans * 1e3, 4)})
        print(f"  E7 keys={n}: {rows[-1]}")
    write_csv("e7_scan.csv", rows)
    return rows


# ------------------------------------------------------------------ gráficos

def plots(e1, e2, e3, e4, e5, e6, e7):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    os.makedirs(FIGURES, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "figure.figsize": (5.2, 3.2), "axes.grid": True,
                         "grid.alpha": 0.3, "savefig.bbox": "tight"})
    blue, orange, green = "#2a6fbb", "#e07b28", "#3a9a5b"

    def save(name):
        path = os.path.join(FIGURES, name)
        plt.savefig(path)
        plt.close()
        print(f"  -> {os.path.relpath(path, ROOT)}")

    x = [r["ops"] for r in e1]
    plt.plot(x, [r["put_ops_s"] / 1e3 for r in e1], "o-", color=blue, label="PUT")
    plt.plot(x, [r["get_ops_s"] / 1e3 for r in e1], "s-", color=orange, label="GET")
    plt.plot(x, [r["mixed_ops_s"] / 1e3 for r in e1], "^-", color=green, label="misto 50/50 (Zipf)")
    plt.xscale("log")
    plt.ylim(bottom=0)
    plt.xlabel("operações no workload")
    plt.ylabel("mil ops/s")
    plt.legend()
    save("e1_throughput.pdf")

    x = [r["value_bytes"] for r in e2]
    plt.plot(x, [r["put_mb_s"] for r in e2], "o-", color=blue, label="PUT")
    plt.plot(x, [r["get_mb_s"] for r in e2], "s-", color=orange, label="GET")
    plt.xscale("log")
    plt.ylim(bottom=0)
    plt.xlabel("tamanho do valor (bytes)")
    plt.ylabel("MB/s")
    plt.legend()
    save("e2_value_size.pdf")

    plt.bar([r["sync"] for r in e3], [r["put_ops_s"] / 1e3 for r in e3], color=blue)
    plt.xlabel("política --sync")
    plt.ylabel("mil PUTs/s")
    save("e3_fsync.pdf")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.2, 2.9))
    x = [r["keys"] / 1e6 for r in e4]
    ax1.plot(x, [r["reopen_s"] for r in e4], "o-", color=blue)
    ax1.set_xlabel("chaves no store (milhões)")
    ax1.set_ylabel("reabertura (s)")
    ax1.set_ylim(bottom=0)
    ax2.plot(x, [r["maxrss_mb"] for r in e4], "s-", color=orange)
    ax2.set_xlabel("chaves no store (milhões)")
    ax2.set_ylabel("memória, pico (MB)")
    ax2.set_ylim(bottom=0)
    fig.tight_layout()
    save("e4_reopen_memory.pdf")

    x = [r["puts"] / 1e3 for r in e5]
    plt.plot(x, [r["log_mb"] for r in e5], "o-", color=blue, label="tamanho do log")
    plt.plot(x, [r["live_mb"] for r in e5], "s-", color=green, label="dados vivos")
    plt.xlabel("PUTs acumulados (mil)")
    plt.ylabel("MB")
    plt.legend()
    save("e5_space.pdf")

    plt.bar([r["dist"] for r in e6], [r["ops_s"] / 1e3 for r in e6], color=blue)
    plt.xlabel("distribuição das chaves")
    plt.ylabel("mil ops/s")
    save("e6_distributions.pdf")

    x = [r["keys"] for r in e7]
    plt.plot(x, [r["scan_dense_ms"] for r in e7], "o-", color=blue, label="SCAN ~100 chaves (denso)")
    plt.plot(x, [r["scan_sparse_ms"] for r in e7], "^-", color=green, label="SCAN ~100 chaves (esparso)")
    plt.plot(x, [r["get_ms"] for r in e7], "s-", color=orange, label="GET")
    plt.xscale("log")
    plt.yscale("log")
    plt.xlabel("chaves no store")
    plt.ylabel("ms por operação")
    plt.legend(loc="upper center", bbox_to_anchor=(0.5, -0.22), ncol=3, fontsize=8, frameon=False)
    save("e7_scan.pdf")


def main():
    global RESULTS, FIGURES
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--plots-only", action="store_true", help="só refaz os gráficos a partir dos CSVs")
    a = ap.parse_args()
    if a.plots_only:
        plots(*(load_csv(n) for n in ("e1_throughput", "e2_value_size", "e3_fsync", "e4_reopen_memory",
                                      "e5_space", "e6_distributions", "e7_scan")))
        return
    if not os.path.exists(ENGINE):
        raise SystemExit("compile antes: cmake -B build && cmake --build build")

    q = a.quick
    if q:  # a versão rápida não sobrescreve os resultados usados no relatório
        RESULTS = os.path.join(ROOT, "bench", "results-quick")
        FIGURES = os.path.join(RESULTS, "figures")
    reps = 1 if q else a.reps
    meta = {"date": time.strftime("%Y-%m-%d %H:%M"), "cpu": open("/proc/cpuinfo").read().split("model name")[1]
            .split("\n")[0].strip(": \t"), "cores": os.cpu_count(), "reps": reps}
    print("ambiente:", meta)
    try:
        print("E1 vazão");            e1 = exp_throughput([10_000, 50_000] if q else [100_000, 300_000, 1_000_000], reps)
        print("E2 tamanho do valor"); e2 = exp_value_size([64, 1024, 16384, 262144], 8_000_000 if q else 128_000_000, reps)
        print("E3 fsync");            e3 = exp_fsync(2_000 if q else 50_000, reps)
        print("E4 reabertura e memória")
        e4 = exp_reopen_memory([10_000, 100_000] if q else [100_000, 300_000, 1_000_000, 3_000_000], reps)
        print("E5 espaço");           e5 = exp_space(1_000 if q else 10_000, 4 if q else 8, 5_000 if q else 50_000)
        print("E6 distribuições");     e6 = exp_distributions(20_000 if q else 300_000, 5_000 if q else 100_000, reps)
        print("E7 scan");             e7 = exp_scan([1_000, 10_000] if q else [10_000, 100_000, 1_000_000], 200 if q else 2_000)
        os.makedirs(RESULTS, exist_ok=True)
        with open(os.path.join(RESULTS, "environment.json"), "w") as f:
            json.dump(meta, f, indent=2)
        print("gráficos")
        plots(e1, e2, e3, e4, e5, e6, e7)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    main()
