"""Garantia 1: a política decide o acesso. Código puro, sem modelo."""

import json
import unicodedata
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
POLITICA = json.loads((RAIZ / "dados" / "politica.json").read_text(encoding="utf-8"))
CHAVES = ("times_github", "canais", "papeis_nuvem")


def normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in sem_acento if not unicodedata.combining(c))


def email_corporativo(nome: str) -> str:
    """Primeiro nome + último sobrenome, minúsculo, sem acento, com ponto."""
    partes = normalizar(nome).split()
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"


def acessos_previstos(time: str, nivel: str) -> dict:
    """Soma dos blocos `todos`, `por_time[time]` e `por_nivel[nivel]`, separando os sensíveis."""
    blocos = (POLITICA["todos"], POLITICA["por_time"][time], POLITICA["por_nivel"][nivel])
    sensiveis = POLITICA.get("sensiveis", {})
    comuns, sens = {}, {}
    for chave in CHAVES:
        todos = list(dict.fromkeys(item for bloco in blocos for item in bloco.get(chave, [])))
        comuns[chave] = [i for i in todos if i not in sensiveis.get(chave, [])]
        sens[chave] = [i for i in todos if i in sensiveis.get(chave, [])]
    return {"email": any(b.get("email") for b in blocos), "comuns": comuns, "sensiveis": sens}


def tudo_que_a_politica_concede() -> dict:
    """Todos os times do GitHub e canais citados em qualquer bloco: o escopo do desligamento."""
    blocos = [POLITICA["todos"], POLITICA.get("sensiveis", {}), *POLITICA["por_time"].values(), *POLITICA["por_nivel"].values()]
    return {chave: sorted({i for b in blocos for i in b.get(chave, [])}) for chave in CHAVES}


if __name__ == "__main__":
    assert email_corporativo("Carla Mendes") == "carla.mendes@nimbus.dev"
    assert email_corporativo("  João  da Silva Conceição ") == "joao.conceicao@nimbus.dev"
    a = acessos_previstos("plataforma", "senior")
    assert a["sensiveis"] == {"times_github": ["infraestrutura"], "canais": [], "papeis_nuvem": ["deploy-producao"]}
    assert a["comuns"]["papeis_nuvem"] == ["leitura-basica", "infra-leitura", "deploy-homolog"]
    assert a["comuns"]["canais"] == ["geral", "avisos", "plataforma"]
    assert "infraestrutura" in tudo_que_a_politica_concede()["times_github"]
    print("ok")
