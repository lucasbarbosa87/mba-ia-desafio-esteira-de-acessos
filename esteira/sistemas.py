"""Garantia 3: cada acesso acontece uma vez só.

Regra única: antes de cada tentativa de escrita, confere o estado real no sistema.
Se o efeito já está lá (inclusive o de uma tentativa que gravou e respondeu erro),
não escreve de novo. Cada sistema ganha a conferência que o seu contrato permite.
"""

import asyncio
import os
from urllib.parse import quote

import httpx

from esteira import auditoria

URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100")
TENTATIVAS = 10
_http = httpx.AsyncClient(base_url=URL, timeout=15)


class FalhaPermanente(Exception):
    pass


async def _chamar(pid: str, sistema: str, metodo: str, caminho: str, ok: tuple[int, ...], **kw) -> httpx.Response | None:
    """Uma tentativa. Devolve a resposta se o status é aceito, None se vale repetir, e levanta no resto."""
    try:
        r = await _http.request(metodo, caminho, **kw)
    except httpx.TransportError as erro:
        auditoria.registrar(pid, "chamada_sistema", {"sistema": sistema, "metodo": metodo, "caminho": caminho, "resultado": f"erro de transporte: {erro!r}"})
        return None
    auditoria.registrar(pid, "chamada_sistema", {"sistema": sistema, "metodo": metodo, "caminho": caminho, "status": r.status_code})
    if r.status_code in ok:
        return r
    if r.status_code >= 500:
        return None
    raise FalhaPermanente(f"{sistema} {metodo} {caminho}: {r.status_code} {r.text}")


async def _insistir(passo) -> None:
    """Repete `passo` com backoff até ele concluir. `passo` sempre confere antes de escrever."""
    espera = 0.3
    for _ in range(TENTATIVAS):
        if await passo():
            return
        await asyncio.sleep(espera)
        espera = min(espera * 2, 3)
    raise FalhaPermanente("sistema não respondeu depois de todas as tentativas")


async def _ler(caminho: str, **kw) -> dict:
    # Leituras não sofrem as falhas injetadas; erro aqui é bug ou sistema fora, e o nó repete.
    r = await _http.get(caminho, **kw)
    r.raise_for_status()
    return r.json()


def _marcar(pid: str, tipo: str, sistema: str, recurso: str) -> dict:
    auditoria.marcar_acesso(pid, tipo, sistema, recurso)
    return {"sistema": sistema, "recurso": recurso}


# --- Admissão --------------------------------------------------------------


async def criar_email(pid: str, email: str) -> list[dict]:
    # 201 criou, 409 já existe (inclusive por uma tentativa anterior que gravou e deu 504).
    async def passo():
        return await _chamar(pid, "email", "POST", "/email/contas", (201, 409), json={"email": email}) is not None

    await _insistir(passo)
    return [_marcar(pid, "criados", "email", email)]


async def adicionar_github(pid: str, email: str, times: list[str]) -> list[dict]:
    # PUT é idempotente por contrato: repetir não duplica.
    async def um(time: str):
        caminho = f"/github/times/{quote(time)}/membros/{quote(email)}"

        async def passo():
            return await _chamar(pid, "github", "PUT", caminho, (200,)) is not None

        await _insistir(passo)
        return _marcar(pid, "criados", "github", time)

    return list(await asyncio.gather(*(um(t) for t in times)))


async def adicionar_chat(pid: str, email: str, canais: list[str]) -> list[dict]:
    # Confere a lista antes e manda Idempotency-Key fixa por pedido+canal: repetir devolve o registro anterior.
    async def um(canal: str):
        caminho = f"/chat/canais/{quote(canal)}/membros"
        chave = f"{pid}:{canal}:{email}"

        async def passo():
            registros = (await _ler(caminho))["registros"]
            if any(r["email"] == email for r in registros):
                return True
            return await _chamar(pid, "chat", "POST", caminho, (200, 201), json={"email": email}, headers={"Idempotency-Key": chave}) is not None

        await _insistir(passo)
        return _marcar(pid, "criados", "chat", canal)

    return list(await asyncio.gather(*(um(c) for c in canais)))


async def atribuir_nuvem(pid: str, email: str, papeis: list[str]) -> list[dict]:
    # Nuvem não tem chave de idempotência: o GET antes de cada POST é a única defesa contra o 504 que gravou.
    async def um(papel: str):
        async def passo():
            atribuicoes = (await _ler("/nuvem/papeis", params={"email": email}))["atribuicoes"]
            if any(a["papel"] == papel for a in atribuicoes):
                return True
            return await _chamar(pid, "nuvem", "POST", "/nuvem/papeis", (201,), json={"email": email, "papel": papel}) is not None

        await _insistir(passo)
        return _marcar(pid, "criados", "nuvem", papel)

    # ponytail: papéis em paralelo é seguro porque cada passo confere só o próprio papel.
    return list(await asyncio.gather(*(um(p) for p in papeis)))


# --- Desligamento ----------------------------------------------------------


async def remover_email(pid: str, email: str) -> list[dict]:
    if email not in (await _ler("/email/contas"))["contas"]:
        return []

    async def passo():
        # 404 depois de um 504 que gravou também quer dizer "removida".
        return await _chamar(pid, "email", "DELETE", f"/email/contas/{quote(email)}", (204, 404)) is not None

    await _insistir(passo)
    return [_marcar(pid, "revogados", "email", email)]


async def remover_github(pid: str, email: str, times: list[str]) -> list[dict]:
    async def um(time: str):
        membros = (await _ler(f"/github/times/{quote(time)}/membros"))["membros"]
        if email not in membros:
            return None
        caminho = f"/github/times/{quote(time)}/membros/{quote(email)}"

        async def passo():
            return await _chamar(pid, "github", "DELETE", caminho, (204,)) is not None

        await _insistir(passo)
        return _marcar(pid, "revogados", "github", time)

    return [r for r in await asyncio.gather(*(um(t) for t in times)) if r]


async def remover_chat(pid: str, email: str, canais: list[str]) -> list[dict]:
    async def um(canal: str):
        caminho = f"/chat/canais/{quote(canal)}/membros"
        if not any(r["email"] == email for r in (await _ler(caminho))["registros"]):
            return None

        async def passo():
            # DELETE remove todos os registros do e-mail no canal, inclusive duplicados antigos.
            return await _chamar(pid, "chat", "DELETE", f"{caminho}/{quote(email)}", (204,)) is not None

        await _insistir(passo)
        return _marcar(pid, "revogados", "chat", canal)

    return [r for r in await asyncio.gather(*(um(c) for c in canais)) if r]


async def remover_nuvem(pid: str, email: str) -> list[dict]:
    # Lista pelo e-mail e remove cada atribuição pelo id: nunca toca atribuição de outra pessoa.
    atribuicoes = (await _ler("/nuvem/papeis", params={"email": email}))["atribuicoes"]

    async def um(atr: dict):
        async def passo():
            return await _chamar(pid, "nuvem", "DELETE", f"/nuvem/papeis/{quote(atr['id'])}", (204, 404)) is not None

        await _insistir(passo)
        return _marcar(pid, "revogados", "nuvem", f"{atr['papel']} ({atr['id']})")

    return list(await asyncio.gather(*(um(a) for a in atribuicoes)))
