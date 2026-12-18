"""
Réplicas Monte Carlo do Simulador Principal (simulacao.py).

Cada réplica roda até todos os apostadores falirem e vira UMA linha do CSV de saída,
só com estatísticas resumidas (nada é guardado rodada a rodada).

As margens rodam uma de cada vez, cada uma no seu arquivo (simulacoes_mXX.csv).
O arquivo é gravado em blocos; se a execução for interrompida, rodar o mesmo comando
de novo continua de onde parou (réplicas já gravadas são puladas).

Uso:
    python simulacao_monte_carlo/simulacao_replicas.py --replicas 20 --nome mini_20
    python simulacao_monte_carlo/simulacao_replicas.py --replicas 10000 --processos 3 --nome final_10000
"""
import argparse
import json
import random
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from faker import Faker

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import simulacao  # noqa: E402
from simulacao import LISTA_PERFIS, criar_simulacao, perfis_config_padrao, simular_rodada  # noqa: E402

N_APOSTADORES = 100
SALDO_INICIAL = 100.0
# Rodadas em que tiramos uma "foto" da simulação
MARCOS = (25, 50, 100, 200, 500, 1000, 2000, 3000, 4000, 5000)
# Trava de segurança: a réplica que chegar aqui para e fica marcada em atingiu_teto (não derruba a execução)
TETO_RODADAS = 200_000
TAMANHO_BLOCO = 500  # réplicas gravadas no CSV por vez


def semente_da_replica(semente_base, margem, replica):
    """Semente única por (margem, réplica), independente da ordem em que as margens são rodadas."""
    return semente_base + int(round(margem * 100)) * 100_000 + replica


def foto(usuarios, volume, pago):
    saldos = np.array([u["saldo"] for u in usuarios])
    return {
        "pct_falidos": (saldos == 0).mean() * 100,
        "pct_lucrativos": (saldos > SALDO_INICIAL).mean() * 100,
        "margem_realizada": (volume - pago) / volume if volume else np.nan,
        "saldo_medio": saldos.mean(),
    }


def rodar_replica(margem, replica, semente):
    random.seed(semente)
    np.random.seed(semente)
    Faker.seed(semente)

    perfis = perfis_config_padrao()
    sim = criar_simulacao(N_APOSTADORES, SALDO_INICIAL, margem)
    usuarios = sim["usuarios"]

    rodada_falencia = np.full(N_APOSTADORES, np.nan)
    saldo_maximo = np.full(N_APOSTADORES, SALDO_INICIAL)
    rodadas_no_lucro = np.zeros(N_APOSTADORES, dtype=int)
    volume = pago = 0.0
    num_apostas = 0
    fotos = {}

    inicio = time.perf_counter()
    rodada = 0
    while True:
        simular_rodada(sim, perfis)
        rodada += 1
        stats = sim["rodadas"][-1]["stats"]
        sim["rodadas"][-1] = None  # descarta jogos e apostas da rodada (só o tamanho da lista é usado)
        volume += stats["total_apostado"]
        pago += stats["total_pago"]
        num_apostas += stats["num_apostas"]

        for u in usuarios:
            i, s = u["id"], u["saldo"]
            u["saldos"] = [s]  # o app guarda o histórico; aqui não precisamos dele
            if s > saldo_maximo[i]:
                saldo_maximo[i] = s
            if s > SALDO_INICIAL:
                rodadas_no_lucro[i] += 1
            if s == 0 and np.isnan(rodada_falencia[i]):
                rodada_falencia[i] = rodada

        if rodada in MARCOS:
            fotos[rodada] = foto(usuarios, volume, pago)
        if stats["usuarios_ativos"] == 0 or rodada >= TETO_RODADAS:
            break

    final = foto(usuarios, volume, pago)  # marcos depois do fim ficam congelados no estado final
    perfis_usuarios = np.array([u["perfil"] for u in usuarios])

    linha = {
        "margem": margem,
        "replica": replica,
        "semente": semente,
        # Controle
        "atingiu_teto": stats["usuarios_ativos"] > 0,
        "lucro_confere": abs((volume - pago) - N_APOSTADORES * SALDO_INICIAL) <= 0.05,  # casa ficou com tudo
        # Duração e casa
        "rodadas_total": rodada,
        "num_apostas": num_apostas,
        "volume_total": round(volume, 2),
        # Falência
        "rodada_primeira_falencia": np.nanmin(rodada_falencia),
        "rodada_mediana_falencia": np.nanmedian(rodada_falencia),
        **{f"rodada_mediana_falencia_{p.lower()}": np.nanmedian(rodada_falencia[perfis_usuarios == p])
           for p in LISTA_PERFIS},
        # Perder ganhando
        "pct_esteve_no_lucro": (saldo_maximo > SALDO_INICIAL).mean() * 100,
        "pct_dobrou": (saldo_maximo >= 2 * SALDO_INICIAL).mean() * 100,
        "rodadas_no_lucro_media": rodadas_no_lucro.mean(),
        "pct_lucro_50_rodadas": (rodadas_no_lucro >= 50).mean() * 100,
        "pct_lucro_100_rodadas": (rodadas_no_lucro >= 100).mean() * 100,
        "maior_saldo": saldo_maximo.max(),
    }
    for r in MARCOS:
        for chave, valor in fotos.get(r, final).items():
            linha[f"{chave}_r{r}"] = valor
    linha["segundos"] = round(time.perf_counter() - inicio, 3)
    return linha


def _tarefa(args):
    return rodar_replica(*args)


def versao_codigo():
    try:
        commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=RAIZ, text=True).strip()
        sujo = subprocess.check_output(["git", "status", "--porcelain", "--", "simulacao.py",
                                        "simulacao_monte_carlo/simulacao_replicas.py"], cwd=RAIZ, text=True)
        return commit + ("+alteracoes" if sujo.strip() else "")
    except Exception:
        return "desconhecida"


def log(msg, arquivo):
    linha = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(linha, flush=True)
    with open(arquivo, "a", encoding="utf-8") as f:
        f.write(linha + "\n")


def rodar_margem(margem, args, saida, pool, arquivo_log):
    arquivo = saida / f"simulacoes_m{int(round(margem * 100)):02d}.csv"
    feitas = set(pd.read_csv(arquivo, usecols=["replica"])["replica"]) if arquivo.exists() else set()
    pendentes = [r for r in range(args.replicas) if r not in feitas]
    if not pendentes:
        log(f"margem {margem:.0%}: já completa ({len(feitas)} réplicas), pulando", arquivo_log)
        return
    log(f"margem {margem:.0%}: iniciando {len(pendentes)} réplicas ({len(feitas)} já gravadas)", arquivo_log)

    inicio = time.perf_counter()
    for k in range(0, len(pendentes), TAMANHO_BLOCO):
        bloco = pendentes[k:k + TAMANHO_BLOCO]
        tarefas = [(margem, r, semente_da_replica(args.semente_base, margem, r)) for r in bloco]
        if pool is None:
            linhas = [_tarefa(t) for t in tarefas]
        else:
            linhas = list(pool.map(_tarefa, tarefas, chunksize=10))
        pd.DataFrame(linhas).to_csv(arquivo, mode="a", header=not arquivo.exists(), index=False)

        feitas_agora = k + len(bloco)
        decorrido = time.perf_counter() - inicio
        restante = decorrido / feitas_agora * (len(pendentes) - feitas_agora)
        log(f"margem {margem:.0%}: {len(feitas) + feitas_agora}/{args.replicas} réplicas "
            f"({decorrido / 60:.1f} min, faltam ~{restante / 60:.1f} min)", arquivo_log)
    log(f"margem {margem:.0%}: concluída em {(time.perf_counter() - inicio) / 60:.1f} min -> {arquivo.name}",
        arquivo_log)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--margens", type=float, nargs="+", default=[0.20, 0.10, 0.05, 0.0],
                        help="Rodadas em sequência, na ordem dada (mais rápidas primeiro).")
    parser.add_argument("--replicas", type=int, default=20)
    parser.add_argument("--semente-base", type=int, default=20261214)
    parser.add_argument("--processos", type=int, default=1)
    parser.add_argument("--nome", default="mini_20", help="Subpasta de simulacao_monte_carlo/resultados/")
    args = parser.parse_args()

    saida = RAIZ / "simulacao_monte_carlo" / "resultados" / args.nome
    saida.mkdir(parents=True, exist_ok=True)
    arquivo_log = saida / "execucao.log"

    config = {
        "data_execucao": datetime.now().isoformat(timespec="seconds"),
        "versao_codigo": versao_codigo(),
        "margens": args.margens,
        "replicas_por_margem": args.replicas,
        "processos": args.processos,
        "semente_base": args.semente_base,
        "regra_semente": "semente_base + round(margem*100)*100000 + replica",
        "n_apostadores": N_APOSTADORES,
        "saldo_inicial": SALDO_INICIAL,
        "jogos_por_rodada": simulacao.NUM_JOGOS_RODADA,
        "aposta_pct_saldo": simulacao.PERC_SALDO_APOSTA,
        "aposta_minima": simulacao.VALOR_APOSTA_MINIMA,
        "prob_empate_uniforme": simulacao.PROB_EMPATE,
        "prob_favorito_uniforme": simulacao.PROB_FAVORITO,
        "prob_favorito_mandante": simulacao.PROB_FAVORITO_MANDANTE,
        "perfis": perfis_config_padrao(),
        "marcos": MARCOS,
        "teto_rodadas": TETO_RODADAS,
    }
    (saida / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"início: {args.replicas} réplicas por margem, margens {args.margens}, {args.processos} processo(s), "
        f"versão {config['versao_codigo']}", arquivo_log)

    inicio = time.perf_counter()
    pool = ProcessPoolExecutor(args.processos) if args.processos > 1 else None
    try:
        for margem in args.margens:
            rodar_margem(margem, args, saida, pool, arquivo_log)
    finally:
        if pool is not None:
            pool.shutdown()
    log(f"fim: tudo concluído em {(time.perf_counter() - inicio) / 60:.1f} min", arquivo_log)


if __name__ == "__main__":
    main()
