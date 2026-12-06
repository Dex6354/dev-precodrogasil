import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote_plus, urljoin

import requests
import streamlit as st
import streamlit.components.v1 as components
from bs4 import BeautifulSoup

BASE_URL = "https://www.drogasil.com.br"
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

DROGASIL_SESSION = requests.Session()
HEADERS_DROGASIL = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": f"{BASE_URL}/",
}


def remover_acentos(texto: str) -> str:
    if not texto:
        return ""
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    ).lower()


def parse_preco_brl(texto: str):
    if not texto:
        return None
    limpo = re.sub(r"[^\d,]", "", texto.strip())
    if not limpo:
        return None
    if "," in limpo:
        limpo = limpo.replace(".", "").replace(",", ".")
    try:
        val = float(limpo)
        return val if val > 0 else None
    except ValueError:
        return None


def extrair_precos_do_bloco(texto_bloco: str):
    """Extrai preço atual, preço antigo (se houver) e desconto (%) a partir de um bloco de texto."""
    matches = re.findall(r"R\$\s*[\d\.]+,\d{2}", texto_bloco)
    valores = [v for m in matches if (v := parse_preco_brl(m)) is not None]

    if not valores:
        return None, None, None

    valores_unicos = sorted(set(valores))
    if len(valores_unicos) >= 2:
        preco_antigo = max(valores_unicos)
        preco_final = min(valores_unicos)
    else:
        preco_antigo = None
        preco_final = valores_unicos[0]

    desconto = None
    m_desc = re.search(r"(\d{1,2})\s*%\s*(?:OFF)?", texto_bloco, flags=re.IGNORECASE)
    if m_desc:
        desconto = int(m_desc.group(1))
    elif preco_antigo and preco_antigo > preco_final:
        desconto = round(100 * (preco_antigo - preco_final) / preco_antigo)

    return preco_final, preco_antigo, desconto


def calcular_preco_unitario_drogasil(nome: str, preco_final: float):
    """Calcula preço unitário (por comprimido/unidade/ml/g) quando aplicável."""
    if not preco_final or preco_final <= 0:
        return ""

    texto_norm = remover_acentos(nome)

    m_qtd = re.search(
        r"(\d+)\s*(comprimidos?|capsulas?|drageas?|adesivos?|flaconetes?|ampolas?|sach[eê]s?|unidades?|un)\b",
        texto_norm,
    )
    if m_qtd:
        qtd = int(m_qtd.group(1))
        if qtd > 1:
            return f"R$ {preco_final / qtd:.2f}/un".replace(".", ",")

    m_vol = re.search(r"(\d+(?:[.,]\d+)?)\s*(ml|g)\b", texto_norm)
    if m_vol:
        vol = float(m_vol.group(1).replace(",", "."))
        unid = m_vol.group(2)
        if vol > 0:
            if unid == "ml":
                return f"R$ {preco_final / vol:.2f}/ml".replace(".", ",")
            if unid == "g":
                return f"R$ {preco_final / vol:.2f}/g".replace(".", ",")

    return ""


def buscar_pagina_drogasil(termo: str, pagina: int = 1):
    q = quote_plus(termo)
    urls = [
        f"{BASE_URL}/search?w={q}&p={pagina}",
        f"{BASE_URL}/search?w={q}" if pagina == 1 else "",
    ]

    for url in urls:
        if not url:
            continue
        try:
            resp = DROGASIL_SESSION.get(url, headers=HEADERS_DROGASIL, timeout=12)
            if resp.status_code != 200:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            produtos = []
            vistos_local = set()

            # Candidatos de cards/containers de produto na página de busca da Drogasil
            seletores = [
                "[data-testid*='product']",
                "[class*='ProductCard']",
                "[class*='product-card']",
                "article",
                "li",
            ]

            candidatos = []
            for sel in seletores:
                candidatos.extend(soup.select(sel))

            for card in candidatos:
                texto_card = card.get_text(" ", strip=True)
                if "R$" not in texto_card:
                    continue

                link_tag = card.find("a", href=True)
                href = link_tag["href"].strip() if link_tag else ""
                if not href or href.startswith("#") or href.startswith("javascript:"):
                    continue

                url_produto = urljoin(BASE_URL, href)
                if "/search" in url_produto:
                    continue

                # Nome do produto
                nome = ""
                for tag_nome in card.find_all(["h1", "h2", "h3", "h4", "a", "span", "p"]):
                    txt = tag_nome.get_text(" ", strip=True)
                    if len(txt) >= 5 and "R$" not in txt and not re.fullmatch(r"\d+\s*%", txt):
                        if tag_nome.name in ("h1", "h2", "h3", "h4") or len(txt) >= 12:
                            nome = txt
                            break

                if not nome and link_tag:
                    nome = (link_tag.get("title") or link_tag.get("aria-label") or "").strip()

                if not nome:
                    continue

                preco_final, preco_antigo, desconto = extrair_precos_do_bloco(texto_card)
                if preco_final is None:
                    continue

                chave = f"{remover_acentos(nome)}|{preco_final:.2f}"
                if chave in vistos_local:
                    continue
                vistos_local.add(chave)

                img_tag = card.find("img")
                img_url = DEFAULT_IMAGE_URL
                if img_tag:
                    src = (
                        img_tag.get("src")
                        or img_tag.get("data-src")
                        or img_tag.get("data-lazy-src")
                        or ""
                    ).strip()
                    if src and not src.startswith("data:image"):
                        img_url = urljoin(BASE_URL, src)

                produtos.append({
                    "id": chave,
                    "nome": nome,
                    "preco_final": preco_final,
                    "preco_antigo": preco_antigo,
                    "desconto": desconto,
                    "calc_label": calcular_preco_unitario_drogasil(nome, preco_final),
                    "img_url": img_url,
                    "link": url_produto,
                })

            if produtos:
                return produtos

        except requests.RequestException:
            continue

    return []


def buscar_drogasil(termo: str):
    palavras_chave = [p for p in remover_acentos(termo).split() if p]
    if not palavras_chave:
        return []

    raw_produtos = []
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(buscar_pagina_drogasil, termo, p) for p in range(1, 4)]
        for fut in as_completed(futures):
            raw_produtos.extend(fut.result())

    vistos = set()
    filtrados = []

    for p in raw_produtos:
        nome_norm = remover_acentos(p["nome"])
        if all(k in nome_norm for k in palavras_chave):
            if p["id"] not in vistos:
                vistos.add(p["id"])
                filtrados.append(p)

    return sorted(filtrados, key=lambda x: x["preco_final"])


def render_drogasil_item(p: dict):
    preco_atual_str = f"R$ {p['preco_final']:.2f}".replace(".", ",")
    if p.get("preco_antigo") and p["preco_antigo"] > p["preco_final"]:
        preco_antigo_str = f"R$ {p['preco_antigo']:.2f}".replace(".", ",")
        desc_html = (
            f" <span style='color:#ff4d4d; font-weight:bold;'>({p['desconto']}% OFF)</span>"
            if p.get("desconto")
            else ""
        )
        preco_html = (
            f"<span style='font-weight:bold; font-size:1rem;'>{preco_atual_str}</span>{desc_html}<br>"
            f"<span style='text-decoration:line-through; color:gray;'>{preco_antigo_str}</span>"
        )
    else:
        preco_html = f"<span style='font-weight:bold; font-size:1rem;'>{preco_atual_str}</span>"

    extra_html = (
        f"<div style='margin-top:4px; font-size:0.85em; color:gray;'>{p['calc_label']}</div>"
        if p.get("calc_label")
        else ""
    )

    st.markdown(
        f"""
        <div class='product-container'>
            <a href='{p['link']}' target='_blank' class='product-image' style='text-decoration:none;'>
                <img src='{p['img_url']}' width='80'
                     style='background-color:white; border-radius:6px; display:block; padding:2px;'
                     onerror="this.onerror=null;this.src='{DEFAULT_IMAGE_URL}';"/>
            </a>
            <div class='product-info'>
                <div style='margin-bottom:4px;'>
                    <a href='{p['link']}' target='_blank' style='text-decoration:none; color:inherit;'>
                        <b>{p['nome']}</b>
                    </a>
                </div>
                <div>{preco_html}</div>
                {extra_html}
            </div>
        </div>
        <hr class='product-separator' />
        """,
        unsafe_allow_html=True,
    )


def render_lista(produtos: list):
    if not produtos:
        st.warning(
            "Nenhum produto encontrado na Drogasil para esta busca "
            "(ou o site bloqueou a requisição direta no servidor)."
        )
        return

    st.markdown(f"<small>🔎 {len(produtos)} produto(s) encontrado(s) na Drogasil.</small>", unsafe_allow_html=True)
    for p in produtos:
        render_drogasil_item(p)

    st.markdown(
        f"""
        <div style="height:{FOOTER_HEIGHT}; display:flex; align-items:center; justify-content:center;
                    border-top:1px solid #333; margin-top:6px; color:gray; font-size:0.7rem;">
            💊 Preços Drogasil &nbsp;·&nbsp; drogasil.com.br
        </div>
        """,
        unsafe_allow_html=True,
    )


st.set_page_config(page_title="Preços Drogasil", page_icon="💊", layout="wide")

st.markdown(
    """
    <style>
        .block-container {
            padding-top: 0.3rem !important;
            padding-bottom: 0 !important;
            padding-left: 0.75rem !important;
            padding-right: 0.75rem !important;
            overflow: hidden;
        }
        footer { visibility: hidden; }
        #MainMenu { visibility: hidden; }
        header[data-testid="stHeader"] { display: none; }
        div, span, strong, small { font-size: 0.75rem !important; }
        img { max-width: 100px; height: auto; }
        input[type="text"] { font-size: 0.8rem !important; }

        .product-container { display: flex; align-items: center; gap: 10px; }
        .product-image { min-width: 80px; max-width: 80px; flex-shrink: 0; }
        .product-info { flex: 1 1 auto; min-width: 0; word-break: break-word; overflow-wrap: break-word; }
        hr.product-separator { border: none; border-top: 1px solid #eee; margin: 10px 0; }

        section[data-testid="stMain"] {
            overflow: hidden !important;
            height: 100vh !important;
        }
        [data-testid="stTextInputRootElement"] {
            position: sticky;
            top: 0;
            z-index: 200;
            background: var(--background-color, #0e1117);
            padding-bottom: 4px;
        }
        .results-scroll {
            overflow-y: auto !important;
            -webkit-overflow-scrolling: touch;
            max-height: calc(100vh - 95px) !important;
            padding: 6px 4px 12px 4px;
            scrollbar-width: thin;
            scrollbar-color: gray transparent;
        }
        .results-scroll::-webkit-scrollbar { width: 6px; background: transparent; }
        .results-scroll::-webkit-scrollbar-track { background: transparent; }
        .results-scroll::-webkit-scrollbar-thumb { background-color: gray; border-radius: 3px; }
        .results-scroll::-webkit-scrollbar-thumb:hover { background-color: #aaa; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown("<h6>💊 Preços Drogasil</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()

if termo:
    with st.spinner("🔍 Buscando preços na Drogasil..."):
        produtos_drogasil = buscar_drogasil(termo)

    st.markdown("<div class='results-scroll' id='drogasil-results'>", unsafe_allow_html=True)
    render_lista(produtos_drogasil)
    st.markdown("</div>", unsafe_allow_html=True)

    components.html(
        f"""
        <script>
            /* {termo} | {time.time()} */
            function scrollToTop() {{
                const box = window.parent.document.getElementById('drogasil-results');
                if (box) box.scrollTop = 0;
            }}
            scrollToTop();
            setTimeout(scrollToTop, 150);
            setTimeout(scrollToTop, 400);
        </script>
        """,
        height=0,
        width=0,
    )
