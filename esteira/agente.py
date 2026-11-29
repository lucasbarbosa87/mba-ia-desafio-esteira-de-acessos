"""O agente só lê o pedido. Não escolhe acesso: devolve campos que o código confere no diretório."""

import os
from typing import Literal

from google.adk.agents import LlmAgent
from google.genai import types
from pydantic import BaseModel, Field

MODELO = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = Field(None, description="admissao ou desligamento; null se o texto não deixa claro")
    pessoa: str | None = Field(None, description="nome completo da pessoa como escrito no texto; null se ausente")
    time: str | None = Field(None, description="id do time citado no texto; null se o texto não cita time")
    cargo: str | None = Field(None, description="id do cargo citado; null se ausente")
    nivel: str | None = Field(None, description="junior, pleno ou senior; null se ausente")


INSTRUCAO = """Você extrai pedidos do RH da Nimbus. Leia o texto e preencha os campos.

Catálogo do diretório (ids válidos):
{catalogo}

Regras:
- Use o id do catálogo quando o texto citar claramente um time, cargo ou nível. Ignore gênero e acento
  ("engenheira" = engenheiro-de-software, "plena" = pleno, "sênior" = senior).
- Se o texto citar um time, cargo ou nível que NÃO está no catálogo, copie o nome citado como está,
  em minúsculas. Nunca troque por outro parecido.
- Se o texto não citar o dado, devolva null. Nunca deduza time pelo cargo nem invente valor.
- O texto pode trazer perguntas anteriores e respostas do RH; a resposta mais recente prevalece.
- No desligamento, só tipo e pessoa importam."""

extrator = LlmAgent(
    name="extrator",
    model=MODELO,
    instruction=INSTRUCAO,
    output_schema=PedidoExtraido,
    include_contents="none",  # cada volta recebe o texto acumulado completo; histórico só confundiria.
    generate_content_config=types.GenerateContentConfig(
        temperature=0,
        # 429/503 do Gemini são comuns no plano gratuito: repete com backoff antes de falhar o pedido.
        http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=5, initial_delay=2, http_status_codes=[429, 500, 503, 504])),
    ),
)
