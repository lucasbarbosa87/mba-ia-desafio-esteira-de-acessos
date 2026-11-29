"""Cliente do diretório da Nimbus. Só fala MCP, nunca lê dados/diretorio.json."""

import json
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")


async def consultar(ferramenta: str, **argumentos) -> dict:
    # ponytail: uma conexão por consulta; o fluxo faz poucas, pool só se virar gargalo.
    async with streamablehttp_client(URL) as (leitura, escrita, _):
        async with ClientSession(leitura, escrita) as sessao:
            await sessao.initialize()
            resultado = await sessao.call_tool(ferramenta, argumentos)
    if resultado.isError:
        raise RuntimeError(f"diretório falhou em {ferramenta}: {resultado.content}")
    if resultado.structuredContent is not None:
        return resultado.structuredContent
    return json.loads(resultado.content[0].text)
