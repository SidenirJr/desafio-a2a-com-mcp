from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_client import StatelessMCPClient
from ponte import A2AError, PonteAgente


def _construir_agent_card(public_url: str) -> dict[str, Any]:
    base = public_url.rstrip("/")
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {
            "organization": "Hill Valley Tech",
            "url": "https://hillvalley.example",
        },
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": f"{base}/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _jsonrpc_erro(req_id: Any, code: int, message: str, data: Any = None, status_code: int = 200) -> JSONResponse:
    erro: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        erro["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": erro}, status_code=status_code)


def criar_app(mcp_url: str, public_url: str) -> Starlette:
    mcp_client = StatelessMCPClient(mcp_url)
    ponte = PonteAgente(mcp_client)
    agent_card = _construir_agent_card(public_url)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        try:
            yield
        finally:
            await mcp_client.aclose()

    async def get_agent_card(_request: Request) -> JSONResponse:
        return JSONResponse(agent_card)

    async def post_a2a(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return _jsonrpc_erro(None, -32700, "Parse error", status_code=400)

        if not isinstance(body, dict):
            return _jsonrpc_erro(None, -32600, "Invalid Request", status_code=400)

        req_id = body.get("id")
        method = body.get("method")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        traceparent = request.headers.get("traceparent")

        try:
            if method == "SendMessage":
                message = params.get("message")
                if not isinstance(message, dict):
                    return _jsonrpc_erro(req_id, -32602, "Parametro 'message' obrigatorio")
                task = await ponte.send_message(message, traceparent=traceparent)
                return _jsonrpc_ok(req_id, {"task": task})

            if method == "GetTask":
                task_id = params.get("id")
                if not isinstance(task_id, str) or not task_id:
                    return _jsonrpc_erro(req_id, -32602, "Parametro 'id' obrigatorio")
                task = ponte.get_task(task_id)
                return _jsonrpc_ok(req_id, {"task": task})

            return _jsonrpc_erro(req_id, -32601, f"Metodo nao suportado: {method}")
        except A2AError as exc:
            return _jsonrpc_erro(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            return _jsonrpc_erro(req_id, -32603, f"Internal error: {exc}")

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", get_agent_card, methods=["GET"]),
            Route("/a2a", post_a2a, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENTE_PORT", "7300"))
    mcp_url = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
    public_url = os.environ.get("AGENTE_PUBLIC_URL", f"http://{host}:{port}")

    app = criar_app(mcp_url=mcp_url, public_url=public_url)
    print(f"[agente] iniciando em http://{host}:{port} (MCP: {mcp_url})", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
