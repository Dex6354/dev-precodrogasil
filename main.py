import streamlit as st
import requests
import unicodedata
import re
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
from html import escape

# ============================================================
# PREÇOS DROGASIL — busca exclusiva no site www.drogasil.com.br
# ============================================================

BASE_URL = "https://www.drogasil.com.br"
API_URL = f"{BASE_URL}/api/catalog_system/pub/products/search"
ITENS_POR_PAGINA = 50
MAX_PAGINAS = 4
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": BASE_URL + "/",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def remover_acentos(texto):
    if not texto:
        return ""
    return "".join(
        c for c in unicodedata.normalize("NFD", str(texto))
        if unicodedata.category(c) != "Mn"
    ).lower()


def gerar_formas_variantes(termo):
    termo = remover_acentos(termo).strip()
    variantes = [termo]
    if termo.endswith("s") and len(termo) > 3:
        variantes.append(termo[:-1])
    elif termo:
        variantes.append(termo + "s")
    return list(dict.fromkeys(variantes))


def extrair_preco(produto):
    """Obtém o preço anunciado pelo próprio catálogo público da Drogasil."""
    melhor_preco = None
    preco_lista = None
    imagem = DEFAULT_IMAGE_URL
    sku_id = None

    for sku in produto.get("items", []) or []:
        if not sku_id:
            sku_id = sku.get("itemId")

        imagens = sku.get("images", []) or []
        if imagens and imagem == DEFAULT_IMAGE_URL:
            imagem = imagens[0].get("imageUrl") or imagem

        for seller in sku.get("sellers", []) or []:
            oferta = seller.get("commertialOffer", {}) or {}
            disponivel = oferta.get("AvailableQuantity", 0)
            preco = oferta.get("Price")
            lista = oferta.get("ListPrice")

            try:
                preco = float(preco) if preco is not None else None
                lista = float(lista) if lista is not None else preco
            except (TypeError, ValueError):
                continue

            if disponivel and preco and preco > 0:
                if melhor_preco is None or preco < melhor_preco:
                    melhor_preco = preco
                    preco_lista = lista

    return melhor_preco, preco_lista, imagem, sku_id


def calcular_preco_unitario(nome, preco):
    texto = remover_acentos(nome)

    # Peso
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|quilo|g|gramas?)\b", texto)
    if m:
        quantidade = float(m.group(1).replace(",", "."))
        unidade = m.group(2)
        if unidade in ("g", "grama", "gramas"):
            quantidade /= 1000
        if quantidade > 0:
            return f"R$ {preco / quantidade:.2f}".replace(".", ",") + "/kg"

    # Volume
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(l|litros?|ml|mililitros?)\b", texto)
    if m:
        quantidade = float(m.group(1).replace(",", "."))
        if m.group(2) in ("ml", "mililitro", "mililitros"):
            quantidade /= 1000
        if quantidade > 0:
            return f"R$ {preco / quantidade:.2f}".replace(".", ",") + "/L"

    # Quantidade de unidades
    m = re.search(r"(\d+)\s*(unidades?|capsulas?|cápsulas?|comprimidos?|drageas?|drágeas?)\b", texto)
    if m:
        quantidade = int(m.group(1))
        if quantidade > 1:
            return f"R$ {preco / quantidade:.2f}".replace(".", ",") + "/un"

    return ""


def buscar_pagina_drogasil(termo, pagina):
    inicio = pagina * ITENS_POR_PAGINA
    fim = inicio + ITENS_POR_PAGINA - 1
    url = f"{API_URL}/{quote(termo)}"
    try:
        resposta = SESSION.get(
            url,
            params={"_from": inicio, "_to": fim},
            timeout=18,
        )
        if resposta.status_code == 200:
            dados = resposta.json()
            return dados if isinstance(dados, list) else []
    except (requests.RequestException, ValueError):
        pass
    return []


def buscar_drogasil(termo_usuario):
    palavras = remover_acentos(termo_usuario).split()
    if not palavras:
        return []

    termos = gerar_formas_variantes(termo_usuario)
    resultados_brutos = []

    # Consulta somente o catálogo da Drogasil.
    tarefas = []
    with ThreadPoolExecutor(max_workers=6) as executor:
        for termo in termos:
            for pagina in range(MAX_PAGINAS):
                tarefas.append(executor.submit(buscar_pagina_drogasil, termo, pagina))

        for tarefa in as_completed(tarefas):
            try:
                resultados_brutos.extend(tarefa.result())
            except Exception:
                pass

    produtos = []
    vistos = set()

    for produto in resultados_brutos:
        product_id = str(produto.get("productId") or produto.get("productName") or "")
        if not product_id or product_id in vistos:
            continue
        vistos.add(product_id)

        nome = produto.get("productName", "")
        if not nome or not all(p in remover_acentos(nome) for p in palavras):
            continue

        preco, preco_lista, imagem, sku_id = extrair_preco(produto)
        if preco is None:
            continue

        link = produto.get("link", "")
        if link and not link.startswith("http"):
            link = BASE_URL + (link if link.startswith("/") else "/" + link)
        if not link:
            link = BASE_URL

        desconto = (
            preco_lista > preco
            if preco_lista is not None
            else False
        )

        produtos.append({
            "nome": nome,
            "preco": preco,
            "preco_lista": preco_lista or preco,
            "desconto": desconto,
            "imagem": imagem or DEFAULT_IMAGE_URL,
            "link": link,
            "unitario": calcular_preco_unitario(nome, preco),
        })

    return sorted(produtos, key=lambda item: item["preco"])


def renderizar_produtos(produtos):
    if not produtos:
        st.warning(
            "Nenhum produto disponível encontrado na Drogasil. "
            "Tente outro termo ou confira se o catálogo está acessível."
        )
        return

    st.markdown(
        f"<small>🔎 {len(produtos)} produto(s) encontrado(s) na Drogasil.</small>",
        unsafe_allow_html=True,
    )

    for produto in produtos:
        nome = escape(produto["nome"])
        imagem = escape(produto["imagem"], quote=True)
        link = escape(produto["link"], quote=True)
        preco = f"R$ {produto['preco']:.2f}".replace(".", ",")
        preco_lista = f"R$ {produto['preco_lista']:.2f}".replace(".", ",")
        unitario = escape(produto["unitario"])

        if produto["desconto"]:
            desconto = round(
                (produto["preco_lista"] - produto["preco"])
                / produto["preco_lista"] * 100
            ) if produto["preco_lista"] else 0
            preco_html = (
                f"<strong>{preco}</strong> "
                f"<span style='color:#e05252;font-weight:bold'>({desconto}% OFF)</span>"
                f"<br><span style='color:gray;text-decoration:line-through'>{preco_lista}</span>"
            )
        else:
            preco_html = f"<strong>{preco}</strong>"

        st.markdown(f"""
            <div class="product-container">
                <a href="{link}" target="_blank" class="product-image">
                    <img src="{imagem}" alt="{nome}">
                    <span class="store-logo">Drogasil</span>
                </a>
                <div class="product-info">
                    <a href="{link}" target="_blank" class="product-name">{nome}</a>
                    <div class="product-price">{preco_html}</div>
                    <div class="unit-price">{unitario}</div>
                </div>
            </div>
            <hr class="product-separator">
        """, unsafe_allow_html=True)


# ========================= INTERFACE =========================

st.set_page_config(
    page_title="Preços Drogasil",
    page_icon="💊",
    layout="wide",
)

st.markdown("""
<style>
    .block-container {
        padding-top: .35rem !important;
        padding-bottom: 0 !important;
        padding-left: .75rem !important;
        padding-right: .75rem !important;
        max-width: 900px;
    }
    footer, #MainMenu, header[data-testid="stHeader"] { visibility: hidden; }
    div, span, strong, small { font-size: .78rem; }
    input[type="text"] { font-size: .9rem !important; }
    .product-container {
        display: flex;
        align-items: center;
        gap: 12px;
        width: 100%;
    }
    .product-image {
        width: 86px;
        min-width: 86px;
        display: flex;
        flex-direction: column;
        align-items: center;
        text-decoration: none !important;
    }
    .product-image img {
        width: 82px;
        height: 82px;
        object-fit: contain;
        background: white;
        border-radius: 6px 6px 0 0;
        display: block;
    }
    .store-logo {
        display: block;
        width: 82px;
        text-align: center;
        background: #e30613;
        color: white !important;
        font-weight: 800;
        font-size: .72rem;
        padding: 4px 0;
        border-radius: 0 0 5px 5px;
    }
    .product-info {
        flex: 1;
        min-width: 0;
        overflow-wrap: anywhere;
    }
    .product-name {
        color: inherit !important;
        text-decoration: none !important;
        font-weight: 700;
        line-height: 1.35;
    }
    .product-price { margin-top: 5px; }
    .product-price strong { font-size: 1rem; }
    .unit-price { color: gray; font-size: .78rem; margin-top: 3px; }
    hr.product-separator {
        border: none;
        border-top: 1px solid #7773;
        margin: 11px 0;
    }
    [data-testid="stTextInputRootElement"] {
        position: sticky;
        top: 0;
        z-index: 20;
        background: var(--background-color, #0e1117);
        padding-bottom: 4px;
    }
    @media (max-width: 480px) {
        .product-container { gap: 9px; }
        .product-image { width: 76px; min-width: 76px; }
        .product-image img, .store-logo { width: 74px; }
        .product-image img { height: 74px; }
    }
</style>
""", unsafe_allow_html=True)

st.markdown("<h3 style='margin:0 0 8px 0'>💊 Preços Drogasil</h3>", unsafe_allow_html=True)
termo = st.text_input("🔎 Buscar produto na Drogasil:", "Dipirona").strip()

if termo:
    with st.spinner("🔍 Buscando preços exclusivamente na Drogasil..."):
        produtos = buscar_drogasil(termo)

    renderizar_produtos(produtos)

st.markdown("""
<div style="height:48px;display:flex;align-items:center;justify-content:center;
            border-top:1px solid #7773;margin-top:8px;color:gray;font-size:.72rem">
    💊 Preços consultados no catálogo online da Drogasil
</div>
""", unsafe_allow_html=True)
