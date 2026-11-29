"""Grafo da esteira.

START → preparar → extrator (LLM) → conferir ─┬─ perguntar → perguntar_rh → extrator   (volta até o pedido fechar)
                                              ├─ admissao → [email, github, chat, nuvem, aprovacao] → juntar_admissao → concluir
                                              └─ desligamento → [email, github, chat, nuvem] → juntar_desligamento → concluir
"""

import asyncio
from typing import Any

from google.adk import Context, Event, Workflow
from google.adk.events.request_input import RequestInput
from google.adk.workflow import START, JoinNode, RetryConfig, node

from esteira import auditoria, sistemas
from esteira.agente import extrator
from esteira.diretorio import consultar
from esteira.politica import acessos_previstos, email_corporativo, normalizar, tudo_que_a_politica_concede

# Nós de sistema são idempotentes (conferem antes de escrever), então repetir o nó inteiro é seguro.
REPETIR = RetryConfig(max_attempts=3, initial_delay=1, jitter=0)


async def preparar(ctx: Context, node_input: Any) -> str:
    texto = "".join(p.text or "" for p in node_input.parts) if hasattr(node_input, "parts") else str(node_input)
    times = (await consultar("listar_times"))["times"]
    cargos = await consultar("listar_cargos")
    ctx.state["texto"] = texto
    ctx.state["perguntas"] = 0
    ctx.state["catalogo"] = (
        "times: " + ", ".join(f"{t['id']} ({t['nome']})" for t in times)
        + "\ncargos: " + ", ".join(f"{c['id']} ({c['nome']})" for c in cargos["cargos"])
        + "\nniveis: " + ", ".join(cargos["niveis"])
    )
    return texto


async def conferir(ctx: Context, node_input: Any):
    """Confere no diretório (via MCP) cada campo que o modelo extraiu. Faltou ou não existe: pergunta."""
    pid = ctx.session.id
    extraido = dict(node_input or {})
    auditoria.registrar(pid, "pedido_extraido", extraido)
    texto = ctx.state["texto"]
    faltas: list[str] = []

    tipo, pessoa = extraido.get("tipo"), (extraido.get("pessoa") or "").strip()
    if not tipo:
        faltas.append("O pedido é de admissão ou de desligamento?")
    if not pessoa:
        faltas.append("Qual é o nome completo da pessoa?")

    pedido: dict[str, Any] = {"tipo": tipo, "pessoa": pessoa or None}
    if tipo == "desligamento" and pessoa:
        colaborador = await consultar("consultar_colaborador", nome_ou_email=pessoa)
        if not colaborador["encontrado"] or colaborador.get("situacao") != "ativo":
            faltas.append(f"Não encontrei {pessoa} entre os colaboradores ativos. Qual é o nome completo ou o e-mail?")
        else:
            pedido.update(pessoa=colaborador["nome"], email=colaborador["email"])

    if tipo == "admissao":
        time, cargo, nivel = extraido.get("time"), extraido.get("cargo"), extraido.get("nivel")
        quem = pessoa or "a pessoa"
        info_time = await consultar("consultar_time", nome_ou_id=time) if time else {"encontrado": False}
        # Trava contra chute: o time precisa estar citado no texto, não só ser válido.
        citado = info_time["encontrado"] and any(normalizar(v) in normalizar(texto) for v in (info_time["id"], info_time["nome"]))
        if not citado:
            nomes = ", ".join(t["nome"] for t in (await consultar("listar_times"))["times"])
            prefixo = f"Não existe o time '{time}' no diretório. " if time and not info_time["encontrado"] else ""
            faltas.append(f"{prefixo}Qual é o time de {quem}? Times: {nomes}.")
        catalogo = await consultar("listar_cargos")
        cargo_ok = next((c for c in catalogo["cargos"] if cargo and normalizar(cargo) in (c["id"], normalizar(c["nome"]))), None)
        if not cargo_ok:
            faltas.append(f"Qual é o cargo de {quem}? Cargos: {', '.join(c['nome'] for c in catalogo['cargos'])}.")
        nivel_ok = normalizar(nivel) if nivel and normalizar(nivel) in catalogo["niveis"] else None
        if not nivel_ok:
            faltas.append(f"Qual é o nível de {quem}? Níveis: {', '.join(catalogo['niveis'])}.")
        if citado and cargo_ok and nivel_ok and pessoa:
            pedido.update(time=info_time["id"], cargo=cargo_ok["id"], nivel=nivel_ok, email=email_corporativo(pessoa), gestor=info_time["gestor"])
            pedido["acessos"] = acessos_previstos(info_time["id"], nivel_ok)  # a política decide, não o modelo

    if faltas:
        ctx.state["pergunta"] = " ".join(faltas)
        yield Event(route="perguntar")
        return

    publico = {k: pedido.get(k) for k in ("tipo", "pessoa", "time", "cargo", "nivel")}
    auditoria.salvar_pedido(pid, pedido=publico)
    auditoria.registrar(pid, "pedido_estruturado", pedido)
    yield Event(route=tipo, output=pedido)


@node(rerun_on_resume=True)
async def perguntar_rh(ctx: Context, node_input: Any):
    """Pausa o fluxo e pergunta ao RH. Nada é criado antes da resposta: os nós de sistema ficam depois."""
    n = ctx.state["perguntas"]
    pid_pergunta = f"dado-{n + 1}"
    resposta = (ctx.resume_inputs or {}).get(pid_pergunta)
    if resposta is None:
        yield RequestInput(interrupt_id=pid_pergunta, message=ctx.state["pergunta"], payload={"tipo": "dado_faltante"})
        return
    texto = f"{ctx.state['texto']}\nPergunta: {ctx.state['pergunta']}\nResposta do RH: {resposta.get('texto', '')}"
    ctx.state["texto"] = texto
    ctx.state["perguntas"] = n + 1
    yield Event(output=texto)


# --- Admissão: quatro ramos de sistema + o ramo da aprovação, em paralelo ----------


@node(retry_config=REPETIR)
async def criar_email(ctx: Context, node_input: dict) -> list:
    return await sistemas.criar_email(ctx.session.id, node_input["email"])


@node(retry_config=REPETIR)
async def criar_github(ctx: Context, node_input: dict) -> list:
    return await sistemas.adicionar_github(ctx.session.id, node_input["email"], node_input["acessos"]["comuns"]["times_github"])


@node(retry_config=REPETIR)
async def criar_chat(ctx: Context, node_input: dict) -> list:
    return await sistemas.adicionar_chat(ctx.session.id, node_input["email"], node_input["acessos"]["comuns"]["canais"])


@node(retry_config=REPETIR)
async def criar_nuvem(ctx: Context, node_input: dict) -> list:
    return await sistemas.atribuir_nuvem(ctx.session.id, node_input["email"], node_input["acessos"]["comuns"]["papeis_nuvem"])


@node(rerun_on_resume=True, retry_config=REPETIR)
async def aprovacao(ctx: Context, node_input: dict):
    """Garantia 2: sensíveis só depois do gestor. A pausa trava só este ramo; os irmãos seguem."""
    pid, sens = ctx.session.id, node_input["acessos"]["sensiveis"]
    lista = [{"sistema": "github", "recurso": t} for t in sens["times_github"]]
    lista += [{"sistema": "chat", "recurso": c} for c in sens["canais"]]
    lista += [{"sistema": "nuvem", "recurso": p} for p in sens["papeis_nuvem"]]
    if not lista:
        yield Event(output=[])
        return
    resposta = (ctx.resume_inputs or {}).get("aprovacao")
    if resposta is None:
        gestor = node_input["gestor"]
        yield RequestInput(
            interrupt_id="aprovacao",
            message=f"{gestor['nome']}, aprova os acessos sensíveis de {node_input['pessoa']}?",
            payload={"tipo": "aprovacao", "gestor": gestor, "acessos_sensiveis": lista},
        )
        return
    aprovado = resposta.get("aprovado") is True
    auditoria.registrar(pid, "decisao_gestor", {"gestor": node_input["gestor"], "aprovado": aprovado, "acessos_sensiveis": lista})
    if not aprovado:
        yield Event(output=[])
        return
    email = node_input["email"]
    partes = await asyncio.gather(
        sistemas.adicionar_github(pid, email, sens["times_github"]),
        sistemas.adicionar_chat(pid, email, sens["canais"]),
        sistemas.atribuir_nuvem(pid, email, sens["papeis_nuvem"]),
    )
    yield Event(output=[a for parte in partes for a in parte])


# --- Desligamento: escopo é tudo que a política pode ter concedido -------------------

ESCOPO = tudo_que_a_politica_concede()


@node(retry_config=REPETIR)
async def revogar_email(ctx: Context, node_input: dict) -> list:
    return await sistemas.remover_email(ctx.session.id, node_input["email"])


@node(retry_config=REPETIR)
async def revogar_github(ctx: Context, node_input: dict) -> list:
    return await sistemas.remover_github(ctx.session.id, node_input["email"], ESCOPO["times_github"])


@node(retry_config=REPETIR)
async def revogar_chat(ctx: Context, node_input: dict) -> list:
    return await sistemas.remover_chat(ctx.session.id, node_input["email"], ESCOPO["canais"])


@node(retry_config=REPETIR)
async def revogar_nuvem(ctx: Context, node_input: dict) -> list:
    return await sistemas.remover_nuvem(ctx.session.id, node_input["email"])


def concluir(ctx: Context, node_input: dict) -> dict:
    auditoria.salvar_pedido(ctx.session.id, situacao="concluido", pendencia=None)
    auditoria.registrar(ctx.session.id, "concluido", node_input)
    return node_input


ramos_admissao = (criar_email, criar_github, criar_chat, criar_nuvem, aprovacao)
ramos_desligamento = (revogar_email, revogar_github, revogar_chat, revogar_nuvem)

esteira = Workflow(
    name="esteira",
    edges=[
        (START, preparar, extrator, conferir, {"perguntar": perguntar_rh, "admissao": ramos_admissao, "desligamento": ramos_desligamento}),
        (perguntar_rh, extrator),
        (ramos_admissao, JoinNode(name="juntar_admissao"), concluir),
        (ramos_desligamento, JoinNode(name="juntar_desligamento"), concluir),
    ],
)
