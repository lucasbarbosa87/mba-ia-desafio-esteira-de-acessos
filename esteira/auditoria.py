"""Trilha de auditoria e estado dos pedidos, em SQLite (sobrevive a reinício)."""

import json
import sqlite3
from datetime import datetime, timezone

from google.adk.plugins.base_plugin import BasePlugin

from esteira.politica import RAIZ

CAMINHO = RAIZ / "var" / "esteira.db"
CAMINHO.parent.mkdir(exist_ok=True)

_db = sqlite3.connect(CAMINHO, check_same_thread=False, isolation_level=None)
_db.executescript(
    """
    CREATE TABLE IF NOT EXISTS pedidos (id TEXT PRIMARY KEY, situacao TEXT, pendencia TEXT, pedido TEXT);
    CREATE TABLE IF NOT EXISTS trilha (seq INTEGER PRIMARY KEY AUTOINCREMENT, pedido_id TEXT, horario TEXT, etapa TEXT, detalhe TEXT);
    CREATE TABLE IF NOT EXISTS acessos (pedido_id TEXT, tipo TEXT, sistema TEXT, recurso TEXT,
                                        PRIMARY KEY (pedido_id, tipo, sistema, recurso));
    """
)


def registrar(pedido_id: str, etapa: str, detalhe) -> None:
    horario = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    _db.execute(
        "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
        (pedido_id, horario, etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
    )


def trilha(pedido_id: str) -> list[dict]:
    linhas = _db.execute("SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,))
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


def marcar_acesso(pedido_id: str, tipo: str, sistema: str, recurso: str) -> None:
    _db.execute("INSERT OR IGNORE INTO acessos VALUES (?, ?, ?, ?)", (pedido_id, tipo, sistema, recurso))


def salvar_pedido(pedido_id: str, **campos) -> None:
    atual = carregar_pedido(pedido_id) or {"situacao": "aguardando_resposta", "pendencia": None, "pedido": None}
    atual.update(campos)
    _db.execute(
        "INSERT OR REPLACE INTO pedidos VALUES (?, ?, ?, ?)",
        (pedido_id, atual["situacao"], json.dumps(atual["pendencia"], ensure_ascii=False), json.dumps(atual["pedido"], ensure_ascii=False)),
    )


def carregar_pedido(pedido_id: str) -> dict | None:
    linha = _db.execute("SELECT situacao, pendencia, pedido FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    situacao, pendencia, pedido = linha
    acessos = {"criados": [], "revogados": []}
    for tipo, sistema, recurso in _db.execute("SELECT tipo, sistema, recurso FROM acessos WHERE pedido_id = ? ORDER BY rowid", (pedido_id,)):
        acessos[tipo].append({"sistema": sistema, "recurso": recurso})
    return {"situacao": situacao, "pendencia": json.loads(pendencia), "pedido": json.loads(pedido), "acessos": acessos}


class PluginAuditoria(BasePlugin):
    """Registra na trilha o que passa pelo Runner: mensagens do usuário, perguntas, saídas de nós."""

    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_user_message_callback(self, *, invocation_context, user_message):
        for parte in user_message.parts or []:
            if parte.text:
                registrar(invocation_context.session.id, "texto_rh", {"texto": parte.text})
            if parte.function_response:
                registrar(invocation_context.session.id, "resposta_humana",
                          {"pendencia_id": parte.function_response.id, "resposta": parte.function_response.response})

    async def on_event_callback(self, *, invocation_context, event):
        sid = invocation_context.session.id
        for chamada in event.get_function_calls():
            if chamada.name == "adk_request_input":
                registrar(sid, "pendencia_aberta", {"pendencia_id": chamada.id, **(chamada.args or {})})
        if event.output is not None and event.author != "user":
            registrar(sid, "saida_no", {"no": event.node_info.path or event.author, "saida": event.output})
