from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from mcp.server.mcpserver import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
    Elicit,
    MCPServer,
    RequestStateSecurity,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, create_model
from starlette.types import ASGIApp, Message, Receive, Scope, Send

RAIZ = Path(__file__).resolve().parent.parent
DADOS_DIR = RAIZ / "dados"
TZ_SP = timezone(timedelta(hours=-3))
JANELA_INICIO = time(8, 0)
JANELA_FIM = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
REQUEST_STATE_TTL_SECONDS = 600.0

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


def _carregar_dados() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]], str, str]:
    salas: list[dict[str, Any]] = json.loads((DADOS_DIR / "salas.json").read_text(encoding="utf-8"))
    salas_por_id = {s["id"]: s for s in salas}
    reservas: list[dict[str, Any]] = json.loads((DADOS_DIR / "reservas.json").read_text(encoding="utf-8"))
    politica_texto = (DADOS_DIR / "politica-de-uso.md").read_text(encoding="utf-8")
    primeira_linha = politica_texto.splitlines()[0].strip() if politica_texto else ""
    politica_versao = primeira_linha.split(":", 1)[1].strip() if ":" in primeira_linha else primeira_linha
    return salas, salas_por_id, reservas, politica_texto, politica_versao


SALAS, SALAS_POR_ID, RESERVAS, POLITICA_TEXTO, POLITICA_VERSAO = _carregar_dados()


def _proximo_indice_reserva() -> int:
    maior = 0
    for r in RESERVAS:
        rid = str(r.get("id", ""))
        if rid.startswith("res-"):
            try:
                maior = max(maior, int(rid.split("-", 1)[1]))
            except ValueError:
                pass
    return maior + 1


_CONTADOR_RESERVAS = _proximo_indice_reserva()


def _parse_iso(valor: str) -> datetime:
    normalizado = f"{valor[:-1]}+00:00" if valor.endswith("Z") else valor
    try:
        dt = datetime.fromisoformat(normalizado)
    except ValueError as exc:
        raise ToolError(ERRO_INTERVALO) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SP)
    return dt


def _validar_pedido(sala: str, inicio: str, fim: str) -> tuple[dict[str, Any], datetime, datetime]:
    sala_obj = SALAS_POR_ID.get(sala)
    if sala_obj is None:
        raise ToolError(f"Sala inexistente: {sala}")

    dt_inicio = _parse_iso(inicio)
    dt_fim = _parse_iso(fim)

    if dt_fim <= dt_inicio:
        raise ToolError(ERRO_INTERVALO)

    inicio_sp = dt_inicio.astimezone(TZ_SP)
    fim_sp = dt_fim.astimezone(TZ_SP)
    if (
        inicio_sp.date() != fim_sp.date()
        or inicio_sp.time() < JANELA_INICIO
        or fim_sp.time() > JANELA_FIM
    ):
        raise ToolError(ERRO_JANELA)

    if (dt_fim - dt_inicio) > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)

    return sala_obj, dt_inicio, dt_fim


def _conflitos_no_intervalo(sala_id: str, dt_inicio: datetime, dt_fim: datetime) -> list[dict[str, Any]]:
    encontrados: list[dict[str, Any]] = []
    for r in RESERVAS:
        if r["sala"] != sala_id:
            continue
        r_inicio = _parse_iso(r["inicio"])
        r_fim = _parse_iso(r["fim"])
        if r_inicio < dt_fim and dt_inicio < r_fim:
            encontrados.append(r)
    return encontrados


def _calcular_alternativas(sala_pedida: dict[str, Any], dt_inicio: datetime, dt_fim: datetime) -> list[str]:
    capacidade_min = sala_pedida["capacidade"]
    candidatas = [
        s
        for s in SALAS
        if s["id"] != sala_pedida["id"]
        and s["capacidade"] >= capacidade_min
        and not _conflitos_no_intervalo(s["id"], dt_inicio, dt_fim)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:3]]


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[Any] | None:
    sala_obj, dt_inicio, dt_fim = _validar_pedido(sala, inicio, fim)
    if not _conflitos_no_intervalo(sala, dt_inicio, dt_fim):
        return None

    alternativas = _calcular_alternativas(sala_obj, dt_inicio, dt_fim)
    if not alternativas:
        raise ToolError(ERRO_SEM_ALTERNATIVA)

    literal_salas = Literal[tuple(alternativas)]  # type: ignore[valid-type]
    schema_escolha = create_model(
        "EscolhaDeSala",
        sala=(literal_salas, Field(description="Sala alternativa escolhida")),
    )
    return Elicit(
        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        schema=schema_escolha,
    )


def _carregar_segredo_request_state() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode("utf-8")) < 32:
        print(
            "ERRO: defina REQUEST_STATE_SECRET com pelo menos 32 bytes de aleatoriedade.\n"
            'Exemplo: export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")',
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
    return segredo


def criar_servidor_mcp(segredo: str) -> MCPServer:
    security = RequestStateSecurity(keys=[segredo], ttl=REQUEST_STATE_TTL_SECONDS)
    server = MCPServer(
        name="central-de-salas",
        version="1.0.0",
        request_state_security=security,
    )

    @server.tool(description="Lista todas as salas com capacidade e recursos.")
    def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])

    @server.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        _, dt_inicio, dt_fim = _validar_pedido(sala, inicio, fim)
        conflitos = _conflitos_no_intervalo(sala, dt_inicio, dt_fim)
        return Disponibilidade(
            sala=sala,
            livre=len(conflitos) == 0,
            conflitos=[
                ConflitoOut(
                    id=c["id"],
                    inicio=c["inicio"],
                    fim=c["fim"],
                    responsavel=c["responsavel"],
                )
                for c in conflitos
            ],
        )

    @server.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
    def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        escolha: Annotated[
            AcceptedElicitation[Any] | DeclinedElicitation | CancelledElicitation | None,
            Resolve(escolha_de_sala),
        ],
    ) -> ReservaOut:
        global _CONTADOR_RESERVAS

        if isinstance(escolha, (DeclinedElicitation, CancelledElicitation)):
            return ReservaOut(reservado=False, motivo="recusado")

        if isinstance(escolha, AcceptedElicitation) and escolha.data is not None:
            sala_alvo = str(escolha.data.sala)
        else:
            sala_alvo = sala

        _, dt_inicio, dt_fim = _validar_pedido(sala_alvo, inicio, fim)
        if _conflitos_no_intervalo(sala_alvo, dt_inicio, dt_fim):
            raise ToolError(ERRO_SEM_ALTERNATIVA)

        reserva_id = f"res-{_CONTADOR_RESERVAS:04d}"
        _CONTADOR_RESERVAS += 1
        nova_reserva = {
            "id": reserva_id,
            "sala": sala_alvo,
            "inicio": inicio,
            "fim": fim,
            "responsavel": responsavel,
        }
        RESERVAS.append(nova_reserva)

        return ReservaOut(
            reserva=reserva_id,
            reservado=True,
            sala=sala_alvo,
            inicio=inicio,
            fim=fim,
            responsavel=responsavel,
            politica=POLITICA_VERSAO,
            motivo=None,
        )

    @server.resource("politica://uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        return POLITICA_TEXTO

    return server


class StderrRequestLoggerMiddleware:
    """Registra no stderr metodo, id, alvo e traceparent de cada request MCP recebido."""

    def __init__(self, app: ASGIApp, mcp_path: str = "/mcp") -> None:
        self._app = app
        self._mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != self._mcp_path:
            await self._app(scope, receive, send)
            return

        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                if body:
                    chunks.append(body)
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                break

        raw_body = b"".join(chunks)
        self._log_request(raw_body)

        entregue = False

        async def replay_receive() -> Message:
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return await receive()

        await self._app(scope, replay_receive, send)

    def _log_request(self, raw_body: bytes) -> None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            print("[mcp] request invalido (JSON malformado)", file=sys.stderr, flush=True)
            return

        if not isinstance(payload, dict):
            return

        method = payload.get("method", "-")
        req_id = payload.get("id", "-")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        traceparent = meta.get("traceparent", "-")
        alvo = params.get("name") or params.get("uri") or "-"
        tem_state = "sim" if params.get("requestState") else "nao"
        print(
            f"[mcp] method={method} id={req_id} target={alvo} retry={tem_state} traceparent={traceparent}",
            file=sys.stderr,
            flush=True,
        )


def criar_app(segredo: str, host: str = "127.0.0.1") -> ASGIApp:
    server = criar_servidor_mcp(segredo)
    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        host=host,
    )
    return StderrRequestLoggerMiddleware(starlette_app, mcp_path="/mcp")


def main() -> None:
    segredo = _carregar_segredo_request_state()
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "7301"))
    app = criar_app(segredo, host=host)
    print(f"[mcp] servidor iniciando em http://{host}:{port}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
