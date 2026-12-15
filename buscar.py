#!/usr/bin/env python3
"""DigAmazon: vinis da Amazon.com.br abaixo de R$ 150.

Percorre a lista de discos de vinil ordenada por preço (do menor para o
maior) até passar do limite, e grava dados.json com a lista completa e os
discos que entraram na faixa nesta busca (os que nunca tinham aparecido em
vistos.json). Depois percorre do mesmo jeito a categoria Jazz, para a página
Dig! Jazz.

Uso:
    python3 buscar.py
"""

import datetime as dt
import gzip
import html
import json
import os
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

import notas

PASTA = Path(__file__).resolve().parent
DADOS = PASTA / "dados.json"
# ASIN → quando o disco apareceu pela primeira vez abaixo do limite.
VISTOS = PASTA / "vistos.json"
# Progresso de uma busca interrompida, para a próxima tentativa continuar dali.
PARCIAL = PASTA / "logs" / "parcial.json"
RETOMAR_ATE = dt.timedelta(hours=6)
LIMITE = 150.0
MAX_PAGINAS = 150
URL = ("https://www.amazon.com.br/s?i=popular&rh=n%3A19549018011"
       "&s=price-asc-rank&fs=true&page={pagina}")
# Vinis > Jazz (n:19416084011), também do mais barato para o mais caro.
URL_JAZZ = ("https://www.amazon.com.br/s?i=popular&bbn=19549018011"
            "&rh=n%3A7791937011%2Cn%3A19549018011%2Cn%3A19416084011"
            "&s=price-asc-rank&page={pagina}")
CABECALHOS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.5",
    "Accept-Encoding": "gzip",
}
FUSO = dt.timezone(dt.timedelta(hours=-3))


class Bloqueado(Exception):
    pass


def avisar(msg, nivel="warning"):
    # No GitHub Actions, vira uma anotação visível na página da execução.
    print(f"::{nivel}::{msg}" if os.environ.get("GITHUB_ACTIONS") else msg, file=sys.stderr)


def baixar(pagina, url=URL):
    pedido = urllib.request.Request(url.format(pagina=pagina), headers=CABECALHOS)
    with urllib.request.urlopen(pedido, timeout=30) as r:
        corpo = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            corpo = gzip.decompress(corpo)
    texto = corpo.decode("utf-8", "replace")
    if "bm-verify" in texto or "/_sec/verify" in texto:
        guardar_falha(pagina, texto)
        raise Bloqueado(f"a Amazon pediu uma verificação anti-robô na página {pagina}")
    if "validateCaptcha" in texto:
        guardar_falha(pagina, texto)
        raise Bloqueado(f"captcha na página {pagina}")
    if 's-search-result' not in texto:
        guardar_falha(pagina, texto)
        raise Bloqueado(f"página {pagina} veio sem resultados")
    return texto


def guardar_falha(pagina, texto):
    # Guarda o que a Amazon devolveu, para entender depois o que houve.
    pasta = PASTA / "logs"
    pasta.mkdir(exist_ok=True)
    (pasta / f"falha-pagina-{pagina}.html").write_text(texto)


# Quando a Amazon desconfia de robô, devolve uma página de verificação no lugar
# dos resultados. Não tentamos passar por ela: só esperamos cada vez mais
# (até uns 35 minutos no total), o que costuma bastar para ela liberar.
ESPERAS = [60, 180, 300, 600, 900]


def baixar_com_paciencia(pagina, progresso=None, url=URL):
    for n, espera in enumerate(ESPERAS + [None]):
        try:
            return baixar(pagina, url)
        except (Bloqueado, OSError) as e:
            if espera is None:
                raise
            avisar(f"{e}; tentando de novo em {espera}s")
            if progresso and n == 0:
                progresso("esperando", pagina=pagina, mensagem=str(e))
            time.sleep(espera)


def valor(texto):
    return float(texto.replace("R$", "").replace("\xa0", "").strip()
                 .replace(".", "").replace(",", "."))


def extrair(texto):
    """Devolve os discos da página: [{asin, titulo, artista, ano, preco, foto}]."""
    discos = []
    # Cada resultado começa num <div> com data-asin e data-component-type="s-search-result".
    for bloco in re.split(r'(?=<div[^>]*data-component-type="s-search-result")', texto)[1:]:
        if "AdHolder" in bloco[:bloco.find(">")]:
            continue  # anúncio patrocinado, fora da ordem de preço
        asin = re.match(r'<div[^>]*data-asin="(\w{10})"', bloco)
        titulo = re.search(r'<h2[^>]*aria-label="([^"]*)"', bloco)
        # O primeiro preço "xl" é o do formato vinil; os seguintes são outros formatos.
        preco = re.search(r'<span class="a-price" data-a-size="xl"[^>]*>'
                          r'<span class="a-offscreen">([^<]*)', bloco)
        if not (asin and titulo and preco):
            continue
        foto = re.search(r'class="s-image" src="([^"]*)"', bloco)
        artista = re.search(r'>por </span>.*?<span class="a-size-base[^"]*"[^>]*>([^<]+)<', bloco, re.S)
        ano = re.search(r'<span class="a-size-base a-color-secondary a-text-normal">((?:19|20)\d\d)<', bloco)
        nome = html.unescape(titulo.group(1)).replace("[Disco de Vinil]", "").strip()
        artista = html.unescape(artista.group(1)).strip() if artista else ""
        # Muitos títulos vêm como "Artista, Disco"; o artista já aparece embaixo.
        if artista and nome.lower().startswith(artista.lower() + ", "):
            nome = nome[len(artista) + 2:]
        discos.append({
            "asin": asin.group(1),
            "titulo": nome,
            "artista": artista,
            "ano": ano.group(1) if ano else "",
            "preco": valor(html.unescape(preco.group(1))),
            "foto": foto.group(1) if foto else "",
        })
    return discos


def coletar(progresso=None):
    """Percorre as páginas; se a última busca parou no meio há pouco tempo, continua de onde parou."""
    achados, acima, inicio = {}, 0, 1
    ultima = 0
    if PARCIAL.exists():
        p = json.loads(PARCIAL.read_text())
        if dt.datetime.now(FUSO) - dt.datetime.fromisoformat(p["quando"]) < RETOMAR_ATE:
            achados, acima, inicio = p["achados"], p["acima"], p["pagina"] + 1
            print(f"continuando da página {inicio}, com {len(achados)} discos já lidos")
    for pagina in range(inicio, MAX_PAGINAS + 1):
        try:
            discos = extrair(baixar_com_paciencia(pagina, progresso))
        except Exception as e:
            raise RuntimeError(f"{e} (depois de {len(achados)} discos)") from e
        if not discos:
            break
        ultima = pagina
        for d in discos:
            if d["preco"] < LIMITE and d["asin"] not in achados:
                achados[d["asin"]] = d
        menor = min(d["preco"] for d in discos)
        print(f"página {pagina}: {len(discos)} discos, menor R$ {menor:.2f}, total {len(achados)}")
        # A ordenação da Amazon não é exata, então só para depois de duas páginas inteiras acima do limite.
        acima = acima + 1 if menor >= LIMITE else 0
        PARCIAL.parent.mkdir(exist_ok=True)
        PARCIAL.write_text(json.dumps({"pagina": pagina, "acima": acima, "achados": achados,
                                       "quando": dt.datetime.now(FUSO).isoformat(timespec="seconds")}))
        if acima >= 2:
            break
        if progresso:
            progresso("buscando", pagina=pagina, discos=len(achados))
        # Uma página a cada 9 a 16 segundos: mais devagar, a Amazon pede menos verificações.
        time.sleep(random.uniform(9, 16))
    coletar.paginas = ultima
    return achados


def coletar_jazz(progresso=None):
    """Percorre a categoria Jazz até passar do limite; devolve {asin: disco}."""
    if progresso:
        progresso("jazz")
    achados, acima = {}, 0
    for pagina in range(1, MAX_PAGINAS + 1):
        time.sleep(random.uniform(9, 16))
        discos = extrair(baixar_com_paciencia(pagina, url=URL_JAZZ))
        if not discos:
            break
        for d in discos:
            if d["preco"] < LIMITE:
                achados.setdefault(d["asin"], d)
        menor = min(d["preco"] for d in discos)
        print(f"jazz, página {pagina}: {len(discos)} discos, menor R$ {menor:.2f}, total {len(achados)}")
        acima = acima + 1 if menor >= LIMITE else 0
        if acima >= 2:
            break
    return achados


def anotar(discos, achados, vistos):
    """Junta a cada disco quando ele apareceu e, se tiver, a nota do Metacritic e o Bandcamp."""
    for d in discos:
        d["visto"] = vistos[d["asin"]]
        n = achados.get(d["asin"], {})
        if n.get("nota") is not None:
            d["nota"] = n["nota"]
            d["nota_url"] = n["url"]
            d["nota_desde"] = n["quando"]
        if n.get("bandcamp"):
            d["bandcamp"] = n["bandcamp"]


class Falhou(Exception):
    pass


def buscar(progresso=None):
    """Faz a busca e grava os arquivos; devolve (discos, novos) ou levanta Falhou.

    progresso(etapa, **detalhes), se dado, é chamado a cada página e quando a
    Amazon pede verificação, para quem acompanha saber em que pé está."""
    vistos = json.loads(VISTOS.read_text()) if VISTOS.exists() else {}
    primeira = not vistos

    try:
        achados = coletar(progresso)
    except Exception as e:
        raise Falhou(f"busca interrompida: {e}") from e
    if len(achados) < 50:
        raise Falhou(f"só {len(achados)} discos: provavelmente bloqueado, mantendo os dados antigos")

    # Jazz: se a Amazon bloquear aqui, a lista principal vale assim mesmo e o
    # Dig! Jazz fica com a lista da busca anterior.
    try:
        jazz = coletar_jazz(progresso)
    except Exception as e:
        avisar(f"jazz ficou para a próxima busca: {e}")
        anterior = json.loads(DADOS.read_text()) if DADOS.exists() else {}
        jazz = {a: achados[a] for a in anterior.get("jazz", []) if a in achados}
    # Um disco de jazz que a lista geral não trouxe também está abaixo do limite.
    for asin, d in jazz.items():
        achados.setdefault(asin, d)

    agora = dt.datetime.now(FUSO).isoformat(timespec="minutes")
    for asin in achados:
        vistos.setdefault(asin, agora)
    discos = sorted(achados.values(), key=lambda d: d["preco"])
    novos = [] if primeira else [d for d in discos if vistos[d["asin"]] == agora]
    if progresso:
        progresso("notas", discos=len(discos))
    anotar(discos, notas.atualizar(discos, mostrar=lambda m: avisar(m, "notice")), vistos)

    VISTOS.write_text(json.dumps(vistos, indent=0, sort_keys=True) + "\n")
    PARCIAL.unlink(missing_ok=True)
    DADOS.write_text(json.dumps({
        "atualizado": agora,
        "limite": LIMITE,
        "primeira": primeira,
        "paginas": getattr(coletar, "paginas", 0),
        "novos": [d["asin"] for d in novos],
        "jazz": [d["asin"] for d in discos if d["asin"] in jazz],
        "discos": discos,
    }, ensure_ascii=False, indent=0) + "\n")
    return len(discos), len(novos)


def main():
    try:
        total, novos = buscar()
    except Falhou as e:
        avisar(str(e), "error")
        sys.exit(1)
    avisar(f"{total} discos abaixo de R$ {LIMITE:.0f}, {novos} novos", "notice")


if __name__ == "__main__":
    main()
