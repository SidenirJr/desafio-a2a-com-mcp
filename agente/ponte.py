from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from typing import Any

from mcp_client import MCPProtocolError, StatelessMCPClient

POLITICA_URI = "politica://uso"

TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"

ESTADOS_TERMINAIS = {
    TASK_STATE_COMPLETED,
    TASK_STATE_CANCELED,
    TASK_STATE_FAILED,
}


class A2AError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class PendingMRTR:
    """Estado interno da ponte associado a uma Task pausada.

    Nunca e serializado para o cliente A2A; o requestState permanece opaco para o agente.
    """

    tool_name: str
    original_args: dict[str, Any]
    input_key: str
    request_state: str
    alternatives: list[str]


@dataclass
class TaskRecord:
    id: str
    context_id: str
    state: str = TASK_STATE_SUBMITTED
    status_message: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    pending_mrtr: PendingMRTR | None = None
    traceparent: str | None = None

    def to_a2a_dict(self) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.state}
        if self.status_message is not None:
            status["message"] = self.status_message
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": list(self.history),
            "artifacts": list(self.artifacts),
        }


def _texto_da_mensagem(message: dict[str, Any]) -> str:
    parts = message.get("parts") or []
    return " ".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()


def _mensagem_agente(task: TaskRecord, texto: str) -> dict[str, Any]:
    return {
        "messageId": f"msg-{secrets.token_hex(6)}",
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task.id,
        "contextId": task.context_id,
    }


def _extrair_texto_resultado_mcp(result: dict[str, Any]) -> str:
    blocos = result.get("content") or []
    partes = [str(b.get("text", "")) for b in blocos if isinstance(b, dict) and b.get("type") == "text"]
    return " ".join(p for p in partes if p).strip()


def _extrair_alternativas_de_elicitation(input_requests: dict[str, Any]) -> tuple[str, list[str]]:
    if len(input_requests) != 1:
        raise RuntimeError(f"Esperava exatamente 1 inputRequest, recebi {len(input_requests)}")
    input_key, req = next(iter(input_requests.items()))
    params = req.get("params") or {}
    schema = params.get("requestedSchema") or {}
    props = schema.get("properties") or {}
    campo_sala = props.get("sala") or {}
    if isinstance(campo_sala.get("enum"), list):
        alternativas = [str(v) for v in campo_sala["enum"]]
    elif "const" in campo_sala:
        alternativas = [str(campo_sala["const"])]
    else:
        alternativas = []
    return input_key, alternativas


def _parse_pedido_reserva(texto: str) -> dict[str, str]:
    limpo = texto.strip()
    if not limpo.startswith("reservar "):
        raise ValueError("Formato esperado: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>")
    tokens = limpo[len("reservar ") :].strip().split()
    campos: dict[str, str] = {}
    ultima_chave: str | None = None
    for token in tokens:
        if "=" in token:
            chave, valor = token.split("=", 1)
            campos[chave] = valor
            ultima_chave = chave
        elif ultima_chave == "responsavel":
            campos[ultima_chave] = f"{campos[ultima_chave]} {token}"
        else:
            raise ValueError(f"Token invalido no pedido: {token}")

    obrigatorios = ("sala", "inicio", "fim", "responsavel")
    faltando = [c for c in obrigatorios if not campos.get(c)]
    if faltando:
        raise ValueError(f"Campos obrigatorios ausentes: {', '.join(faltando)}")
    return {c: campos[c] for c in obrigatorios}


def _parse_escolha(texto: str) -> str:
    limpo = texto.strip()
    if not limpo.startswith("escolha="):
        raise ValueError("Formato esperado: escolha=<id da sala> ou escolha=recusar")
    return limpo.split("=", 1)[1].strip()


class PonteAgente:
    """Coordena Tasks A2A v1.0 com o servidor MCP stateless (MRTR)."""

    def __init__(self, mcp_client: StatelessMCPClient) -> None:
        self._mcp = mcp_client
        self._tasks: dict[str, TaskRecord] = {}
        self._discovery_lock = asyncio.Lock()
        self._tool_reserva: str | None = None
        self._politica_versao: str | None = None

    async def _garantir_descoberta(self, traceparent: str | None) -> None:
        if self._tool_reserva is not None and self._politica_versao is not None:
            return
        async with self._discovery_lock:
            if self._tool_reserva is not None and self._politica_versao is not None:
                return

            tools = await self._mcp.list_tools(traceparent=traceparent)
            tool_encontrada: str | None = None
            campos_esperados = {"sala", "inicio", "fim", "responsavel"}
            for tool in tools:
                schema = tool.get("inputSchema") or {}
                props = schema.get("properties") or {}
                if campos_esperados.issubset(props.keys()):
                    tool_encontrada = str(tool["name"])
                    break
            if tool_encontrada is None:
                raise RuntimeError("Nenhuma tool de reserva encontrada via tools/list")

            recurso = await self._mcp.read_resource(POLITICA_URI, traceparent=traceparent)
            contents = recurso.get("contents") or []
            texto_politica = str(contents[0].get("text", "")) if contents else ""
            primeira_linha = texto_politica.splitlines()[0].strip() if texto_politica else ""
            versao = primeira_linha.split(":", 1)[1].strip() if ":" in primeira_linha else primeira_linha
            if not versao:
                raise RuntimeError("Nao foi possivel extrair a versao da politica do resource politica://uso")

            self._tool_reserva = tool_encontrada
            self._politica_versao = versao

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise A2AError(-32001, f"Task nao encontrada: {task_id}")
        return task.to_a2a_dict()

    async def send_message(self, message: dict[str, Any], *, traceparent: str | None = None) -> dict[str, Any]:
        task_id = message.get("taskId")
        if task_id:
            return await self._continuar_task(str(task_id), message, traceparent=traceparent)
        return await self._iniciar_task(message, traceparent=traceparent)

    async def _iniciar_task(self, message: dict[str, Any], *, traceparent: str | None) -> dict[str, Any]:
        task = TaskRecord(
            id=f"task-{secrets.token_hex(6)}",
            context_id=f"ctx-{secrets.token_hex(6)}",
            state=TASK_STATE_SUBMITTED,
            traceparent=traceparent,
        )
        task.history.append(message)
        self._tasks[task.id] = task

        task.state = TASK_STATE_WORKING

        try:
            args = _parse_pedido_reserva(_texto_da_mensagem(message))
        except ValueError as exc:
            self._falhar_task(task, str(exc))
            return task.to_a2a_dict()

        try:
            await self._garantir_descoberta(traceparent)
            assert self._tool_reserva is not None
            resultado = await self._mcp.call_tool(
                self._tool_reserva,
                args,
                traceparent=traceparent,
            )
        except MCPProtocolError as exc:
            self._falhar_task(task, exc.message)
            return task.to_a2a_dict()
        except Exception as exc:
            self._falhar_task(task, str(exc))
            return task.to_a2a_dict()

        self._aplicar_resultado_mcp(task, self._tool_reserva, args, resultado)
        return task.to_a2a_dict()

    async def _continuar_task(
        self,
        task_id: str,
        message: dict[str, Any],
        *,
        traceparent: str | None,
    ) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise A2AError(-32001, f"Task nao encontrada: {task_id}")
        if task.state in ESTADOS_TERMINAIS:
            raise A2AError(-32002, f"Task {task_id} ja esta em estado terminal ({task.state})")
        if task.state != TASK_STATE_INPUT_REQUIRED or task.pending_mrtr is None:
            raise A2AError(-32002, f"Task {task_id} nao esta aguardando entrada")

        task.history.append(message)
        pending = task.pending_mrtr
        trace_ativo = traceparent or task.traceparent

        try:
            escolha = _parse_escolha(_texto_da_mensagem(message))
        except ValueError:
            self._manter_pausada(task, pending.alternatives)
            return task.to_a2a_dict()

        if escolha != "recusar" and escolha not in pending.alternatives:
            self._manter_pausada(task, pending.alternatives)
            return task.to_a2a_dict()

        task.state = TASK_STATE_WORKING

        if escolha == "recusar":
            input_responses = {pending.input_key: {"action": "decline"}}
        else:
            input_responses = {
                pending.input_key: {
                    "action": "accept",
                    "content": {"sala": escolha},
                }
            }

        try:
            resultado = await self._mcp.call_tool(
                pending.tool_name,
                pending.original_args,
                traceparent=trace_ativo,
                input_responses=input_responses,
                request_state=pending.request_state,
            )
        except MCPProtocolError as exc:
            task.pending_mrtr = None
            self._falhar_task(task, exc.message)
            return task.to_a2a_dict()
        except Exception as exc:
            task.pending_mrtr = None
            self._falhar_task(task, str(exc))
            return task.to_a2a_dict()

        self._aplicar_resultado_mcp(task, pending.tool_name, pending.original_args, resultado)
        return task.to_a2a_dict()

    def _aplicar_resultado_mcp(
        self,
        task: TaskRecord,
        tool_name: str,
        original_args: dict[str, Any],
        resultado: dict[str, Any],
    ) -> None:
        if resultado.get("resultType") == "input_required":
            input_requests = resultado.get("inputRequests") or {}
            request_state = resultado.get("requestState")
            if not isinstance(request_state, str) or not request_state:
                self._falhar_task(task, "Servidor MCP respondeu input_required sem requestState")
                return
            input_key, alternativas = _extrair_alternativas_de_elicitation(input_requests)
            task.pending_mrtr = PendingMRTR(
                tool_name=tool_name,
                original_args=original_args,
                input_key=input_key,
                request_state=request_state,
                alternatives=alternativas,
            )
            self._manter_pausada(task, alternativas)
            return

        task.pending_mrtr = None

        if resultado.get("isError"):
            mensagem_erro = _extrair_texto_resultado_mcp(resultado) or "Erro na execucao da tool"
            self._falhar_task(task, mensagem_erro)
            return

        dados = resultado.get("structuredContent") or {}
        if dados.get("reservado") is False:
            msg = _mensagem_agente(task, "Reserva cancelada pelo solicitante.")
            task.state = TASK_STATE_CANCELED
            task.status_message = msg
            task.history.append(msg)
            return

        artifact_payload = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": self._politica_versao,
        }
        artifact = {
            "artifactId": f"art-{secrets.token_hex(6)}",
            "name": "reserva",
            "parts": [{"text": json.dumps(artifact_payload)}],
        }
        task.artifacts.append(artifact)
        msg = _mensagem_agente(
            task,
            f"Reserva {artifact_payload['reserva']} confirmada na {artifact_payload['sala']}.",
        )
        task.state = TASK_STATE_COMPLETED
        task.status_message = msg
        task.history.append(msg)

    def _manter_pausada(self, task: TaskRecord, alternativas: list[str]) -> None:
        linha = f"alternativas: {', '.join(alternativas)}"
        msg = _mensagem_agente(task, linha)
        task.state = TASK_STATE_INPUT_REQUIRED
        task.status_message = msg
        task.history.append(msg)

    def _falhar_task(self, task: TaskRecord, motivo: str) -> None:
        msg = _mensagem_agente(task, motivo)
        task.state = TASK_STATE_FAILED
        task.status_message = msg
        task.history.append(msg)
