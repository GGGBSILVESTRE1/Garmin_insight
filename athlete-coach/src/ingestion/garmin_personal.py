"""
Cliente da Garmin Connect Personal API (a oficial, liberada em out/2026).

## Como uma chamada funciona

Toda chamada é um GET em `BASE_URL + endereço`, com o token no cabeçalho:

    GET https://personal.connectapi.garmin.com/sleep-service/sleep/dailySleep?date=2026-12-16
    Authorization: Bearer <token>

Os endereços estão em `ENDERECOS`, um por dado, tirados da documentação
oficial: https://developer.garmin.com/gc-developer-program/personal/swagger-docs/
Lá, cada endereço tem parâmetros de dois tipos:

- **(path)**: aparece entre chaves no caminho e é trocado pelo valor.
  `/hrv-service/hrv/{data}` vira `/hrv-service/hrv/2026-12-16`
- **(query)**: vai depois do `?`. O sono pede `date`, então
  `/sleep-service/sleep/dailySleep` vira `.../dailySleep?date=2026-12-16`

O resto deste arquivo é o que fica em volta do GET:

- **token**: a chave do `.env` é trocada por um token que vale ~24 h. Ele fica
  salvo em disco e é renovado sozinho antes de expirar.
- **401** (token recusado): renova o token e tenta de novo, uma vez.
- **429** (muitas chamadas): espera 30 s e tenta de novo, uma vez.
- **404**: a API não tem esse dado → `IndisponivelError`.

## Por que os métodos têm nomes do garminconnect

`GarminApiIngestion` (em `garmin_api.py`) chama `cliente.get_sleep_data(dia)`,
`cliente.get_stats(dia)` etc. Este cliente usa os mesmos nomes, então o sync, o
cache cru e os parsers não mudam quando a fonte muda.

## O que a API oficial NÃO tem

Tempo em zona de FC e de potência por atividade e as séries de musculação não
aparecem na documentação. Esses métodos não estão em `ENDERECOS` e o
`ClienteHibrido` busca no `garminconnect`. O FIT traz a FC segundo a segundo e
as séries, então o caminho definitivo é calcular a partir dele.

Uso:
    from ingestion.garmin_personal import ClientePersonal, ClienteHibrido
    cliente = ClienteHibrido(ClientePersonal.do_ambiente())
    GarminApiIngestion(GARMIN_API_DIR, cliente=cliente).sync()
"""
from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx

BASE_URL = "https://personal.connectapi.garmin.com"
ROTA_TOKEN = "/personalapitoken-service/personal-api/personal-api-key/token"

# Um endereço por dado (documentação oficial, conferida em 17/12/2026).
# Chave = nome do método (igual ao garminconnect). {data} e {activity_id} são
# parâmetros (path), trocados pelo valor na hora da chamada.
ENDERECOS: dict[str, str] = {
    # Atividades
    "get_activities_by_date": "/activitylist-service/activities/search/activities",
    "download_activity_fit": "/download-service/files/activity/{activity_id}",
    # Saúde, um dia por chamada
    "get_sleep_data": "/sleep-service/sleep/dailySleep",  # ?date=
    "get_stats": "/usersummary-service/usersummary/daily",  # ?calendarDate=
    "get_hrv_data": "/hrv-service/hrv/{data}",
    "get_max_metrics": "/metrics-service/metrics/maxmet/daily/{data}/{data}",  # VO2max
    "get_daily_heart_rate": "/wellness-service/wellness/dailyHeartRate",  # ?date=
    # Limites das suas zonas de FC, como estão no relógio (não é tempo em zona)
    "get_heart_rate_zones": "/biometric-service/heartRateZones/v2",
}

# Renova o token quando faltar menos que isso para expirar (o token dura 24 h)
MARGEM_RENOVACAO = timedelta(hours=1)

# Duração assumida quando a resposta do token não diz quando expira
VALIDADE_PADRAO = timedelta(hours=23)

# Pausa entre chamadas e quanto esperar num 429. A API não publica limite de
# chamadas, então devagar é o seguro.
PAUSA_ENTRE_CHAMADAS = 1.0
ESPERA_429 = 30.0

# Atividades por página na busca
TAMANHO_PAGINA = 20


class IndisponivelError(RuntimeError):
    """O dado não existe nesta fonte (não é falha de rede nem de um dia específico)."""


class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, corpo: str = ""):
        super().__init__(f"HTTP {status} em {url}: {corpo[:120]}")
        self.status = status


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------

def _exp_do_jwt(token: str) -> datetime | None:
    """Lê o `exp` do payload do JWT, sem validar assinatura (só para saber a validade)."""
    partes = token.split(".")
    if len(partes) != 3:
        return None
    try:
        meio = partes[1] + "=" * (-len(partes[1]) % 4)
        dados = json.loads(base64.urlsafe_b64decode(meio))
        return datetime.fromtimestamp(int(dados["exp"]))
    except (ValueError, KeyError, TypeError):
        return None


def escopos_do_jwt(token: str) -> list[str]:
    """Escopos declarados no token — o teste exploratório imprime isso."""
    partes = token.split(".")
    if len(partes) != 3:
        return []
    try:
        meio = partes[1] + "=" * (-len(partes[1]) % 4)
        dados = json.loads(base64.urlsafe_b64decode(meio))
    except ValueError:
        return []
    escopo = dados.get("scope") or dados.get("scopes") or []
    return escopo.split() if isinstance(escopo, str) else list(escopo)


def _ler_token(resposta: dict) -> tuple[str, datetime]:
    """
    Extrai token e validade da resposta da troca de chave.

    O formato exato não está documentado no FAQ, então aceita os nomes mais
    prováveis. Validade: `expires_in` → `exp` do JWT → 23 h assumidas.
    """
    token = (
        resposta.get("access_token")
        or resposta.get("accessToken")
        or resposta.get("token")
    )
    if not token:
        raise RuntimeError(f"resposta do token sem access_token: chaves {sorted(resposta)}")

    expira_em = resposta.get("expires_in") or resposta.get("expiresIn")
    if expira_em:
        validade = datetime.now() + timedelta(seconds=float(expira_em))
    else:
        validade = _exp_do_jwt(token) or datetime.now() + VALIDADE_PADRAO
    return token, validade


# Cabeçalhos onde o token pode vir quando o corpo está vazio
_CABECALHOS_TOKEN = ("authorization", "x-access-token", "access-token", "x-auth-token")


def _parece_token(texto: str) -> bool:
    """Uma linha só, sem espaço, comprida: é token (JWT ou opaco), não HTML nem mensagem."""
    return len(texto) >= 20 and not any(c.isspace() for c in texto) and "<" not in texto


def _interpretar_resposta_token(resposta: httpx.Response) -> tuple[str, datetime]:
    """
    Lê o token da resposta da troca de chave, seja qual for o formato.

    O FAQ não documenta o corpo, e na primeira execução real (27/11/2026) ele
    não veio como JSON. Então aceita, em ordem:

    1. JSON objeto ({"access_token": ...}) → `_ler_token`
    2. JSON string ("eyJ...") ou texto puro com cara de token
    3. corpo vazio com o token num cabeçalho

    Se nada servir, o erro diz status, tipo de conteúdo e o começo do corpo —
    o suficiente para ajustar sem expor o token.
    """
    texto = resposta.text.strip()

    try:
        dados = resposta.json() if texto else None
    except ValueError:
        dados = None

    if isinstance(dados, dict):
        return _ler_token(dados)
    if isinstance(dados, str) and _parece_token(dados.strip()):
        token = dados.strip()
        return token, _exp_do_jwt(token) or datetime.now() + VALIDADE_PADRAO
    if dados is None and _parece_token(texto.strip('"')):
        token = texto.strip('"')
        return token, _exp_do_jwt(token) or datetime.now() + VALIDADE_PADRAO

    for nome in _CABECALHOS_TOKEN:
        valor = resposta.headers.get(nome, "").strip()
        if valor.lower().startswith("bearer "):
            valor = valor[7:].strip()
        if _parece_token(valor):
            return valor, _exp_do_jwt(valor) or datetime.now() + VALIDADE_PADRAO

    raise RuntimeError(
        "Não reconheci a resposta da troca de chave por token: "
        f"HTTP {resposta.status_code}, content-type "
        f"'{resposta.headers.get('content-type', '?')}', {len(resposta.content)} bytes, "
        f"cabeçalhos {sorted(resposta.headers.keys())}, "
        f"início do corpo: {texto[:200]!r}"
        + (f", redireciona para {resposta.headers.get('location')}"
           if 300 <= resposta.status_code < 400 else "")
    )


# ---------------------------------------------------------------------------
# Cliente
# ---------------------------------------------------------------------------

class ClientePersonal:
    """
    Fala com a Personal API. Cada método público é um GET em `ENDERECOS`.

    `transporte` existe para teste: um `httpx.MockTransport` roda tudo sem rede.
    """

    def __init__(self, chave: str, cache_token: str | Path | None = None,
                 transporte=None, pausa: float = PAUSA_ENTRE_CHAMADAS):
        if not chave:
            raise RuntimeError("GARMIN_PERSONAL_API_KEY vazia (veja .env.example)")
        self._chave = chave
        self._cache_token = Path(cache_token) if cache_token else None
        self._pausa = pausa
        self._http = httpx.Client(base_url=BASE_URL, timeout=30.0, transport=transporte)
        self._token: str | None = None
        self._validade: datetime | None = None
        # (método, endereço, status) de cada chamada — o teste exploratório lê isso
        self.log: list[tuple[str, str, int]] = []

    @classmethod
    def do_ambiente(cls, **kwargs) -> ClientePersonal:
        """Monta a partir do .env (GARMIN_PERSONAL_API_KEY)."""
        from config import GARMIN_PERSONAL_TOKEN

        return cls(
            chave=os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip(),
            cache_token=kwargs.pop("cache_token", GARMIN_PERSONAL_TOKEN),
            **kwargs,
        )

    def suporta(self, metodo: str) -> bool:
        """A API oficial tem esse dado?"""
        return metodo in ENDERECOS

    # ------------------------------------------------------------------
    # Token: cache em disco, renovado antes de expirar
    # ------------------------------------------------------------------

    def token(self) -> str:
        if self._token and self._validade and datetime.now() < self._validade - MARGEM_RENOVACAO:
            return self._token

        if self._token is None and self._cache_token and self._cache_token.exists():
            try:
                salvo = json.loads(self._cache_token.read_text(encoding="utf-8"))
                validade = datetime.fromisoformat(salvo["validade"])
                if datetime.now() < validade - MARGEM_RENOVACAO:
                    self._token, self._validade = salvo["token"], validade
                    return self._token
            except (ValueError, KeyError, OSError):
                pass  # cache corrompido: pede token novo

        return self._renovar_token()

    def _renovar_token(self) -> str:
        resposta = self._http.post(ROTA_TOKEN, headers={"Authorization": f"ApiKey {self._chave}"})
        if resposta.status_code in (401, 403):
            raise RuntimeError(
                "A Personal API recusou a chave (HTTP "
                f"{resposta.status_code}). Ela pode ter expirado: gere outra em "
                "Garmin Connect web → Configurações → Personal API Key."
            )
        if resposta.status_code >= 400:
            raise ApiError(resposta.status_code, ROTA_TOKEN, resposta.text)

        self._token, self._validade = _interpretar_resposta_token(resposta)

        if self._cache_token:
            # Token no disco evita trocar a chave a cada execução. Fica em
            # dados/, que nunca vai para o git.
            self._cache_token.parent.mkdir(parents=True, exist_ok=True)
            self._cache_token.write_text(
                json.dumps({"token": self._token, "validade": self._validade.isoformat()}),
                encoding="utf-8",
            )
        return self._token

    # ------------------------------------------------------------------
    # O GET
    # ------------------------------------------------------------------

    def _get(self, metodo: str, params: dict | None = None, binario: bool = False,
             **valores):
        """
        GET no endereço do método. `valores` preenche os parâmetros (path), por
        exemplo `data="2026-12-16"`; `params` vira a parte depois do `?`.
        """
        if metodo not in ENDERECOS:
            raise IndisponivelError(f"{metodo} não existe na Personal API")
        endereco = ENDERECOS[metodo].format(**valores)

        for tentativa in range(2):
            resposta = self._http.get(
                endereco, params=params, headers={"Authorization": f"Bearer {self.token()}"}
            )
            self.log.append((metodo, endereco, resposta.status_code))
            if resposta.status_code == 401 and tentativa == 0:
                self._token = None  # token recusado: renova e tenta de novo
                self._renovar_token()
                continue
            if resposta.status_code == 429 and tentativa == 0:
                time.sleep(ESPERA_429)  # chamadas demais: espera e tenta de novo
                continue
            break

        if resposta.status_code in (400, 404):
            raise IndisponivelError(
                f"{metodo}: HTTP {resposta.status_code} em {endereco}: {resposta.text[:120]}"
            )
        if resposta.status_code >= 300:
            raise ApiError(resposta.status_code, endereco, resposta.text)

        if self._pausa:
            time.sleep(self._pausa)
        if binario:
            return resposta.content
        return resposta.json() if resposta.content else None

    # ------------------------------------------------------------------
    # Métodos (mesmos nomes do garminconnect)
    # ------------------------------------------------------------------

    def get_activities_by_date(self, inicio: str, fim: str) -> list[dict]:
        """Todas as atividades entre as datas, página por página."""
        todas: list[dict] = []
        start = 0
        while True:
            pagina = self._get(
                "get_activities_by_date",
                params={"startDate": inicio, "endDate": fim,
                        "start": str(start), "limit": str(TAMANHO_PAGINA)},
            ) or []
            todas.extend(pagina)
            if len(pagina) < TAMANHO_PAGINA:
                return todas
            start += TAMANHO_PAGINA

    def download_activity_fit(self, activity_id) -> bytes:
        """O arquivo original (zip com o .fit dentro), em bytes."""
        return self._get("download_activity_fit", binario=True, activity_id=activity_id)

    def get_sleep_data(self, data: str) -> dict:
        return self._get("get_sleep_data", params={"date": data})

    def get_stats(self, data: str) -> dict:
        return self._get("get_stats", params={"calendarDate": data})

    def get_hrv_data(self, data: str) -> dict:
        return self._get("get_hrv_data", data=data)

    def get_max_metrics(self, data: str):
        return self._get("get_max_metrics", data=data)

    def get_daily_heart_rate(self, data: str) -> dict:
        return self._get("get_daily_heart_rate", params={"date": data})

    def get_heart_rate_zones(self) -> list:
        return self._get("get_heart_rate_zones")


# ---------------------------------------------------------------------------
# Híbrido: API oficial primeiro, garminconnect só para o que ela não tem
# ---------------------------------------------------------------------------

class ClienteHibrido:
    """
    Regra única: se a API oficial tem o dado, usa ela. Se não tem (método fora
    de `ENDERECOS`, ou 404), usa o `garminconnect`.

    O `garminconnect` só faz login quando alguém precisa dele. Isso importa
    porque o login dele pode pedir MFA: se falhar, só os dados que dependem
    dele ficam de fora, e o resto do sync segue.

    `fabrica_fallback` devolve o cliente `garminconnect` (ou levanta RuntimeError).
    """

    def __init__(self, personal: ClientePersonal,
                 fabrica_fallback: Callable[[], object] | None = None):
        self.personal = personal
        self._fabrica = fabrica_fallback
        self._fallback = None
        self._fallback_falhou: str | None = None
        self.origem: dict[str, str] = {}  # método → "personal" | "garminconnect"

    def suporta(self, metodo: str) -> bool:
        return self.personal.suporta(metodo) or self._fabrica is not None

    def _obter_fallback(self):
        if self._fallback is not None:
            return self._fallback
        if self._fallback_falhou:
            raise IndisponivelError(self._fallback_falhou)
        if self._fabrica is None:
            raise IndisponivelError("sem fallback configurado")
        try:
            self._fallback = self._fabrica()
        except RuntimeError as erro:
            # Sessão do garminconnect expirada (MFA) não pode derrubar o resto
            self._fallback_falhou = f"garminconnect indisponível: {erro}"
            raise IndisponivelError(self._fallback_falhou) from erro
        return self._fallback

    def __getattr__(self, metodo: str):
        if metodo.startswith("_"):
            raise AttributeError(metodo)

        def chamar(*args, **kwargs):
            if self.personal.suporta(metodo):
                try:
                    resultado = getattr(self.personal, metodo)(*args, **kwargs)
                    self.origem[metodo] = "personal"
                    return resultado
                except IndisponivelError:
                    if self._fabrica is None:
                        raise
            self.origem[metodo] = "garminconnect"
            return getattr(self._obter_fallback(), metodo)(*args, **kwargs)

        return chamar
