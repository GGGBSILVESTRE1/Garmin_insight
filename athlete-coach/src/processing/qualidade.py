"""Checagens de qualidade das tabelas em dados/processed/.

Cada função checa uma tabela e devolve uma lista de problemas.
Lista vazia = tudo certo.
"falha" = dado faltando ou errado. "aviso" = estranho, vale olhar.
"""

from __future__ import annotations

from typing import NamedTuple

import pandas as pd

from processing.datasets import load_activities, load_hr_zones, load_wellness


class Problema(NamedTuple):
    nivel: str  # "falha" ou "aviso"
    tabela: str  # "wellness", "atividades" ou "zonas"
    mensagem: str


# ---------- limites: um lugar só para ajustar ----------
JANELA_DIAS = 7
MINIMO_DIAS_PREENCHIDOS = 5  # de 7
ATRASO_MAXIMO_WELLNESS = 2  # dias
ATRASO_MAXIMO_ATIVIDADE = 7  # dias
JANELA_ZONAS_DIAS = 14
MINIMO_COM_ZONAS = 0.8  # 80%

COLUNAS_ESSENCIAIS = ["sleep_hours", "hrv", "resting_hr"]
FAIXAS_WELLNESS = {"sleep_hours": (2, 14), "resting_hr": (30, 100)}
FAIXA_FC_MEDIA = (60, 220)


def _hoje(hoje) -> pd.Timestamp:
    """Os testes passam uma data fixa; o pipeline usa a data de hoje."""
    if hoje is None:
        return pd.Timestamp.today().normalize()
    return pd.Timestamp(hoje)


def _do_relogio(atividades: pd.DataFrame) -> pd.DataFrame:
    """Só atividades do Garmin ("garmin" ou "strava+garmin"). O Strava é histórico."""
    return atividades[atividades["source"].str.contains("garmin", na=False)]


# ---------- 1. wellness ----------
def checar_wellness(wellness: pd.DataFrame, hoje=None) -> list[Problema]:
    if wellness.empty:
        return [Problema("falha", "wellness", "tabela vazia")]

    problemas = []

    # Passo 1. Frescor: o último dia registrado é recente?
    ultimo_dia = wellness["date"].max()
    atraso = (_hoje(hoje) - ultimo_dia).days
    if atraso > ATRASO_MAXIMO_WELLNESS:
        problemas.append(
            Problema(
                "falha",
                "wellness",
                f"último dia registrado é {ultimo_dia:%d/%m}, {atraso} dias atrás",
            )
        )

    # Passo 2. Recorta os últimos 7 dias, contando a partir do último registro.
    inicio = ultimo_dia - pd.Timedelta(days=JANELA_DIAS - 1)
    semana = wellness[wellness["date"] >= inicio]

    # Passo 3. Completude. O denominador é 7 fixo: dia sem linha também é dia sem dado.
    for coluna in COLUNAS_ESSENCIAIS:
        preenchidos = int(semana[coluna].notna().sum())
        if preenchidos < MINIMO_DIAS_PREENCHIDOS:
            problemas.append(
                Problema(
                    "falha",
                    "wellness",
                    f"{coluna}: {preenchidos}/{JANELA_DIAS} dias preenchidos",
                )
            )

    # Passo 4. Faixa plausível (só na semana, para erro antigo não aparecer sempre).
    for coluna, (minimo, maximo) in FAIXAS_WELLNESS.items():
        valores = semana[coluna].dropna()
        fora = valores[(valores < minimo) | (valores > maximo)]
        if not fora.empty:
            problemas.append(
                Problema(
                    "aviso",
                    "wellness",
                    f"{coluna}: {len(fora)} valor(es) fora de {minimo} a {maximo}",
                )
            )

    return problemas


# ---------- 2. atividades ----------
def checar_atividades(atividades: pd.DataFrame, hoje=None) -> list[Problema]:
    if atividades.empty:
        return [Problema("falha", "atividades", "tabela vazia")]

    problemas = []

    # Passo 1. Unicidade: treino repetido dobra o volume da semana.
    repetidas = atividades.duplicated(subset=["source", "activity_id"], keep=False)
    if repetidas.any():
        n = atividades.loc[repetidas, "activity_id"].nunique()
        problemas.append(
            Problema("falha", "atividades", f"{n} atividade(s) com activity_id repetido")
        )

    # Passo 2. Frescor: só do relógio.
    relogio = _do_relogio(atividades)
    if relogio.empty:
        problemas.append(Problema("aviso", "atividades", "nenhuma atividade do Garmin"))
    else:
        ultima = relogio["date"].max()
        atraso = (_hoje(hoje) - ultima).days
        if atraso > ATRASO_MAXIMO_ATIVIDADE:
            problemas.append(
                Problema(
                    "aviso",
                    "atividades",
                    f"última atividade do Garmin é de {ultima:%d/%m}, {atraso} dias atrás",
                )
            )

    # Passo 3. Faixa plausível da FC média.
    minimo, maximo = FAIXA_FC_MEDIA
    fc = atividades["avg_heart_rate"].dropna()
    fora = fc[(fc < minimo) | (fc > maximo)]
    if not fora.empty:
        problemas.append(
            Problema(
                "aviso",
                "atividades",
                f"avg_heart_rate: {len(fora)} atividade(s) fora de {minimo} a {maximo}",
            )
        )

    return problemas


# ---------- 3. zonas de FC ----------
def checar_zonas(zonas: pd.DataFrame, atividades: pd.DataFrame) -> list[Problema]:
    problemas = []

    # Passo 1. Quem DEVERIA ter zona: do relógio, com FC, nos últimos 14 dias.
    com_fc = _do_relogio(atividades)
    com_fc = com_fc[com_fc["avg_heart_rate"].notna()]
    if com_fc.empty:
        return problemas

    inicio = com_fc["date"].max() - pd.Timedelta(days=JANELA_ZONAS_DIAS - 1)
    recentes = com_fc[com_fc["date"] >= inicio]

    # Passo 2. Quem TEM zona. astype(str) porque o id pode vir como número numa
    # tabela e como texto na outra.
    if zonas.empty:
        ids_com_zona = set()
    else:
        ids_com_zona = set(zonas["activity_id"].astype(str))
    tem_zona = recentes["activity_id"].astype(str).isin(ids_com_zona)

    # Passo 3. Completude: pelo menos 80% com zonas.
    if tem_zona.mean() < MINIMO_COM_ZONAS:
        problemas.append(
            Problema(
                "falha",
                "zonas",
                f"só {int(tem_zona.sum())}/{len(recentes)} atividades dos últimos "
                f"{JANELA_ZONAS_DIAS} dias têm zonas de FC",
            )
        )

    # Passo 4. Grão: cada (atividade, zona) aparece uma vez só.
    if not zonas.empty:
        repetidas = zonas.duplicated(subset=["activity_id", "zone"], keep=False)
        if repetidas.any():
            n = zonas.loc[repetidas, "activity_id"].nunique()
            problemas.append(
                Problema("falha", "zonas", f"{n} atividade(s) com a mesma zona repetida")
            )

    return problemas


# ---------- junta tudo ----------
def _ler_ou_vazio(carregar) -> pd.DataFrame:
    """Sem nenhuma zona, o CSV nem é criado. Isso tem que virar falha, não erro."""
    try:
        return carregar()
    except FileNotFoundError:
        return pd.DataFrame()


def checar_tudo(hoje=None) -> list[Problema]:
    wellness = _ler_ou_vazio(load_wellness)
    atividades = _ler_ou_vazio(load_activities)
    zonas = _ler_ou_vazio(load_hr_zones)

    problemas = checar_wellness(wellness, hoje) + checar_atividades(atividades, hoje)
    if not atividades.empty:
        problemas += checar_zonas(zonas, atividades)
    return problemas
