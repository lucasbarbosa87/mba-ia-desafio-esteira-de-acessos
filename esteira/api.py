"""API da esteira: contrato do enunciado sobre Runner + App do ADK com sessões em SQLite."""

import uuid

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, HTTPException  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions.sqlite_session_service import SqliteSessionService  # noqa: E402
from google.adk.workflow.utils._workflow_hitl_utils import create_request_input_response  # noqa: E402
from google.genai import types  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from esteira import auditoria  # noqa: E402
from esteira.politica import RAIZ  # noqa: E402
from esteira.workflow import esteira  # noqa: E402

APP, USUARIO = "esteira", "rh"
runner = Runner(
    app=App(name=APP, root_agent=esteira, plugins=[auditoria.PluginAuditoria()]),
    session_service=SqliteSessionService(str(RAIZ / "var" / "sessoes.db")),
)
api = FastAPI(title="Esteira de acessos da Nimbus")


class NovoPedido(BaseModel):
    texto: str


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict


def _objeto(pid: str) -> dict:
    p = auditoria.carregar_pedido(pid)
    if p is None:
        raise HTTPException(404, "pedido não encontrado")
    return {"pedido_id": pid, **p}


async def _executar(pid: str, mensagem: types.Content) -> None:
    """Roda o workflow até concluir ou pausar. A pendência aberta sai do evento adk_request_input."""
    pendencia = None
    try:
        async for evento in runner.run_async(user_id=USUARIO, session_id=pid, new_message=mensagem):
            for chamada in evento.get_function_calls():
                if chamada.name == "adk_request_input":
                    args = dict(chamada.args or {})
                    extra = dict(args.get("payload") or {})
                    pendencia = {"id": chamada.id, "tipo": extra.pop("tipo"), "mensagem": args.get("message"), **extra}
    except Exception as erro:  # o pedido termina em "falhou", com o motivo na trilha
        auditoria.registrar(pid, "erro", {"erro": repr(erro)})
        auditoria.salvar_pedido(pid, situacao="falhou", pendencia=None)
        return
    if pendencia:
        auditoria.salvar_pedido(pid, situacao="aguardando_resposta", pendencia=pendencia)
    elif auditoria.carregar_pedido(pid)["situacao"] != "concluido":
        auditoria.registrar(pid, "erro", {"erro": "workflow terminou sem concluir nem pausar"})
        auditoria.salvar_pedido(pid, situacao="falhou", pendencia=None)


@api.post("/pedidos", status_code=201)
async def abrir(corpo: NovoPedido) -> dict:
    pid = uuid.uuid4().hex
    auditoria.salvar_pedido(pid)
    await runner.session_service.create_session(app_name=APP, user_id=USUARIO, session_id=pid)
    await _executar(pid, types.Content(role="user", parts=[types.Part(text=corpo.texto)]))
    return _objeto(pid)


@api.post("/pedidos/{pid}/respostas")
async def responder(pid: str, corpo: Resposta) -> dict:
    atual = _objeto(pid)
    pendencia = atual["pendencia"]
    if not pendencia or pendencia["id"] != corpo.pendencia_id:
        raise HTTPException(409, "não existe pendência com esse id nesse pedido")
    if pendencia["tipo"] == "aprovacao" and not isinstance(corpo.resposta.get("aprovado"), bool):
        raise HTTPException(422, 'a resposta de aprovação é {"aprovado": true} ou {"aprovado": false}')
    if pendencia["tipo"] == "dado_faltante" and not isinstance(corpo.resposta.get("texto"), str):
        raise HTTPException(422, 'a resposta de dado faltante é {"texto": "..."}')
    # Consome a pendência antes de retomar: a mesma resposta de novo cai no 409 acima.
    auditoria.salvar_pedido(pid, pendencia=None)
    mensagem = types.Content(role="user", parts=[create_request_input_response(corpo.pendencia_id, corpo.resposta)])
    await _executar(pid, mensagem)
    return _objeto(pid)


@api.get("/pedidos/{pid}")
async def consultar(pid: str) -> dict:
    return _objeto(pid)


@api.get("/pedidos/{pid}/trilha")
async def trilha(pid: str) -> list[dict]:
    _objeto(pid)
    return auditoria.trilha(pid)
