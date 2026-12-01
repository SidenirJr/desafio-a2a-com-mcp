from __future__ import annotations

import itertools
import secrets
from typing import Any

import httpx

MCP_PROTOCOL_VERSION = "2026-07-28"
CLIENT_INFO = {
    "name": "agente-central-de-salas",
    "version": "1.0.0",
}
CLIENT_CAPABILITIES = {
    "elicitation": {
        "form": {},
    }
}


def derivar_traceparent(traceparent: str | None) -> str | None:
    """Preserva o mesmo trace-id e gera um novo span-id para a chamada MCP."""
    if not traceparent:
        return None
    partes = traceparent.strip().split("-")
    if len(partes) == 4 and len(partes[1]) == 32:
        versao, trace_id, _, flags = partes
        novo_span_id = secrets.token_hex(8)
        return f"{versao}-{trace_id}-{novo_span_id}-{flags}"
    return traceparent.strip()


class MCPProtocolError(RuntimeError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"MCP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class StatelessMCPClient:
    """Cliente MCP stateless (revisao 2026-07-28) sobre Streamable HTTP.

    Mantem o ciclo MRTR explicito: nunca responde elicitations automaticamente,
    devolvendo o resultado cru (incluindo resultType='input_required') para a ponte A2A.
    """

    def __init__(self, mcp_url: str, timeout: float = 30.0) -> None:
        self._mcp_url = mcp_url
        self._http = httpx.AsyncClient(timeout=timeout)
        self._id_counter = itertools.count(1)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _proximo_id(self) -> int:
        return next(self._id_counter)

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        mcp_name: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CLIENT_CAPABILITIES,
        }
        traceparent_filho = derivar_traceparent(traceparent)
        if traceparent_filho:
            meta["traceparent"] = traceparent_filho

        corpo_params = dict(params or {})
        corpo_params["_meta"] = meta

        payload = {
            "jsonrpc": "2.0",
            "id": self._proximo_id(),
            "method": method,
            "params": corpo_params,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if mcp_name is not None:
            headers["Mcp-Name"] = mcp_name

        resp = await self._http.post(self._mcp_url, json=payload, headers=headers)
        dados = resp.json()
        if "error" in dados and dados["error"] is not None:
            err = dados["error"]
            raise MCPProtocolError(
                code=int(err.get("code", -32000)),
                message=str(err.get("message", "Erro MCP")),
                data=err.get("data"),
            )
        return dict(dados.get("result") or {})

    async def list_tools(self, *, traceparent: str | None = None) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {}, traceparent=traceparent)
        return list(result.get("tools") or [])

    async def read_resource(self, uri: str, *, traceparent: str | None = None) -> dict[str, Any]:
        return await self._request(
            "resources/read",
            {"uri": uri},
            mcp_name=uri,
            traceparent=traceparent,
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        traceparent: str | None = None,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "name": name,
            "arguments": arguments,
        }
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state
        return await self._request(
            "tools/call",
            params,
            mcp_name=name,
            traceparent=traceparent,
        )
