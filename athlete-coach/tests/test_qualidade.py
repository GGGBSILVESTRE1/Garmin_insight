"""
Testes das checagens de qualidade.

Cada teste monta uma tabela pequena à mão, com um defeito conhecido, e confere
que a checagem acusa esse defeito. O teste "semana boa" confere o contrário:
dado certo não pode gerar alarme.
"""
from __future__ import annotations

import pandas as pd

from processing.qualidade import checar_atividades, checar_wellness, checar_zonas

HOJE = "2026-12-17"


def semana_de_wellness(**colunas) -> pd.DataFrame:
    """Sete dias (11/12 a 17/12) com valores normais; `colunas` sobrescreve."""
    tabela = pd.DataFrame({
        "date": pd.date_range(end=HOJE, periods=7),
        "sleep_hours": [7.5] * 7,
        "hrv": [60.0] * 7,
        "resting_hr": [48] * 7,
    })
    for nome, valores in colunas.items():
        tabela[nome] = valores
    return tabela


def atividades(*linhas) -> pd.DataFrame:
    """Cada linha: (activity_id, data, source, fc_media)."""
    tabela = pd.DataFrame(linhas, columns=["activity_id", "date", "source", "avg_heart_rate"])
    tabela["date"] = pd.to_datetime(tabela["date"])
    return tabela


def zonas_de(*ids) -> pd.DataFrame:
    """Seis linhas por atividade, zone_0 a zone_5, como sai do build_tables."""
    return pd.DataFrame(
        [{"activity_id": i, "zone": f"zone_{z}"} for i in ids for z in range(6)]
    )


def niveis(problemas) -> list[str]:
    return [p.nivel for p in problemas]


# ---------- wellness ----------

def test_semana_boa_nao_gera_problema():
    assert checar_wellness(semana_de_wellness(), hoje=HOJE) == []


def test_wellness_sem_sono_vira_falha():
    # O caso real de nov/2026: sono vazio a semana inteira
    problemas = checar_wellness(semana_de_wellness(sleep_hours=[None] * 7), hoje=HOJE)

    assert len(problemas) == 1
    assert problemas[0].nivel == "falha"
    assert "sleep_hours: 0/7" in problemas[0].mensagem


def test_duas_noites_sem_relogio_ainda_passam():
    sono = [7.5, None, 7.0, None, 8.0, 7.2, 6.9]  # 5 de 7
    assert checar_wellness(semana_de_wellness(sleep_hours=sono), hoje=HOJE) == []


def test_dia_sem_linha_conta_como_dia_sem_dado():
    # Só 4 linhas na semana: os 3 dias que faltam não podem sumir da conta
    tabela = semana_de_wellness().tail(4)
    problemas = checar_wellness(tabela, hoje=HOJE)

    assert niveis(problemas) == ["falha", "falha", "falha"]


def test_wellness_velho_vira_falha():
    problemas = checar_wellness(semana_de_wellness(), hoje="2026-12-25")

    assert niveis(problemas) == ["falha"]
    assert "8 dias atrás" in problemas[0].mensagem


def test_valor_impossivel_vira_aviso():
    fc = [48, 48, 48, 48, 48, 48, 250]
    problemas = checar_wellness(semana_de_wellness(resting_hr=fc), hoje=HOJE)

    assert niveis(problemas) == ["aviso"]


# ---------- atividades ----------

def test_atividade_repetida_vira_falha():
    tabela = atividades(
        ("1", "2026-12-15", "garmin", 150),
        ("1", "2026-12-15", "garmin", 150),
    )
    problemas = checar_atividades(tabela, hoje=HOJE)

    assert niveis(problemas) == ["falha"]


def test_strava_antigo_nao_cobra_frescor():
    tabela = atividades(
        ("1", "2024-01-10", "strava", 150),
        ("2", "2026-12-16", "garmin", 150),
    )
    assert checar_atividades(tabela, hoje=HOJE) == []


# ---------- zonas ----------

def test_atividades_sem_zonas_viram_falha():
    tabela = atividades(
        ("1", "2026-12-10", "garmin", 150),
        ("2", "2026-12-12", "garmin", 150),
        ("3", "2026-12-15", "garmin", 150),
    )
    problemas = checar_zonas(zonas_de("1"), tabela)

    assert niveis(problemas) == ["falha"]
    assert "1/3" in problemas[0].mensagem


def test_sem_arquivo_de_zonas_vira_falha():
    tabela = atividades(("1", "2026-12-15", "garmin", 150))
    assert niveis(checar_zonas(pd.DataFrame(), tabela)) == ["falha"]


def test_atividade_sem_fc_nao_precisa_de_zona():
    tabela = atividades(
        ("1", "2026-12-15", "garmin", 150),
        ("2", "2026-12-16", "garmin", None),  # ex.: natação sem cinta
    )
    assert checar_zonas(zonas_de("1"), tabela) == []


def test_id_numerico_e_texto_casam():
    # O CSV de zonas pode ler o id como número e o de atividades como texto
    tabela = atividades(("123", "2026-12-15", "garmin", 150))
    assert checar_zonas(zonas_de(123), tabela) == []


def test_zona_repetida_vira_falha():
    tabela = atividades(("1", "2026-12-15", "garmin", 150))
    zonas = pd.concat([zonas_de("1"), zonas_de("1").head(1)])

    assert niveis(checar_zonas(zonas, tabela)) == ["falha"]
