import streamlit as st
import requests
import unicodedata
import re
import json
from html import escape
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://www.drogasil.com.br"
URL_BUSCA = BASE_URL + "/search?w={termo}&p={pagina}"
PAGINAS_MAXIMAS = 5
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Referer": BASE_URL + "/",
}

# --- FUNÇÕES UTILITÁRIAS ---
def remover_acentos(texto):
    if not texto:
        return ""
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn').lower()


def gerar_formas_variantes(termo):
    variantes = {termo}
    if termo.endswith("s"):
        variantes.add(termo[:-1])
    else:
        variantes.add(termo + "s")
    return list(variantes)


def para_float(valor):
    """Converte número ou texto ('R$ 12,90') em float. Retorna None se não der."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    if isinstance(valor, str):
        t = re.sub(r'[^\d,.\-]', '', valor)
        if not t:
            return None
        if ',' in t:
            t = t.replace('.', '').replace(',', '.')
        try:
            return float(t)
        except ValueError:
            return None
    return None


def moeda(v):
    return f"R$ {v:.2f}".replace('.', ',')


# --- CÁLCULO DE PREÇO UNITÁRIO (adaptado para farmácia) ---
def calcular_preco_unitario(nome, preco):
    """Retorna (valor_para_ordenar, texto) ou (None, None)."""
    t = remover_acentos(nome)

    # Contáveis: comprimidos, cápsulas, unidades, etc.
    m = re.search(
        r'(\d+)\s*(comprimidos?|comps?\b|capsulas?|caps\b|drageas?|saches?|unidades?|und?\b|tabletes?|'
        r'ampolas?|pastilhas?|adesivos?|absorventes?|fraldas?|tiras?|lencos?|doses?|gomas?|sabonetes?)',
        t)
    if not m:
        m = re.search(r'(?:c/|com)\s*(\d+)\b', t)
    if m:
        qtd = int(m.group(1))
        if qtd > 1:
            return preco / qtd, f"{moeda(preco / qtd)}/un".replace('R$ ', 'R$ ')

    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(kg|quilos?)\b', t)
    if m:
        v = float(m.group(1).replace(',', '.'))
        if v > 0:
            return preco / v, f"{moeda(preco / v)}/kg"
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(g|gramas?)\b', t)
    if m:
        v = float(m.group(1).replace(',', '.')) / 1000
        if v > 0:
            return preco / v, f"{moeda(preco / v)}/kg"
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(l|litros?)\b', t)
    if m:
        v = float(m.group(1).replace(',', '.'))
        if v > 0:
            return preco / v, f"{moeda(preco / v)}/L"
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(ml|mililitros?)\b', t)
    if m:
        v = float(m.group(1).replace(',', '.')) / 1000
        if v > 0:
            return preco / v, f"{moeda(preco / v)}/L"
    return None, None


# --- EXTRAÇÃO DE PRODUTOS DA DROGASIL ---
def _primeiro(d, chaves):
    for k in chaves:
        if k in d and d[k] not in (None, "", [], {}):
            return d[k]
    return None


def _extrair_imagem(d):
    img = _primeiro(d, ["image", "imageUrl", "images", "thumbnail", "thumb", "img"])
    if isinstance(img, list) and img:
        img = img[0]
    if isinstance(img, dict):
        img = _primeiro(img, ["url", "src", "large", "medium", "small", "thumbnail"])
    if isinstance(img, str) and img:
        return urljoin(BASE_URL, img)
    return DEFAULT_IMAGE_URL


def _normalizar_produto(d):
    """Tenta transformar um dict qualquer do JSON da página em produto. Retorna None se não parecer um produto."""
    nome = _primeiro(d, ["name", "productName", "title"])
    if not isinstance(nome, str) or len(nome) < 3:
        return None

    # preço atual
    preco = None
    for k in ["valueTo", "lowestPrice", "finalPrice", "salePrice", "specialPrice", "price"]:
        v = d.get(k)
        if isinstance(v, dict):
            v = _primeiro(v, ["value", "final", "sale", "price"])
        preco = para_float(v)
        if preco and preco > 0:
            break
        preco = None
    if preco is None:
        # formato schema.org (ld+json)
        ofertas = d.get("offers")
        if isinstance(ofertas, list) and ofertas:
            ofertas = ofertas[0]
        if isinstance(ofertas, dict):
            preco = para_float(_primeiro(ofertas, ["price", "lowPrice"]))
    if not preco or preco <= 0:
        return None

    # preço antigo (promoção)
    preco_antigo = None
    for k in ["valueFrom", "oldPrice", "priceFrom", "listPrice", "regularPrice", "originalPrice"]:
        v = d.get(k)
        if isinstance(v, dict):
            v = _primeiro(v, ["value", "original", "price"])
        pv = para_float(v)
        if pv and pv > preco:
            preco_antigo = pv
            break

    # link
    link = _primeiro(d, ["url", "link", "productUrl"])
    url_key = d.get("urlKey") or d.get("url_key") or d.get("slug")
    if not link and url_key:
        link = f"/{url_key}" + ("" if str(url_key).endswith(".html") else ".html")
    if not link:
        return None
    if isinstance(link, str):
        link = urljoin(BASE_URL, link)
    else:
        return None

    estoque = _primeiro(d, ["stock", "available", "inStock", "isAvailable", "in_stock"])
    if estoque is False or estoque == 0:
        return None

    marca = _primeiro(d, ["brand", "brandName", "manufacturer"])
    if isinstance(marca, dict):
        marca = _primeiro(marca, ["name", "label"])

    return {
        "id": str(_primeiro(d, ["sku", "id", "productId"]) or link),
        "nome": nome.strip(),
        "marca": marca if isinstance(marca, str) else "",
        "preco": preco,
        "preco_antigo": preco_antigo,
        "link": link,
        "img": _extrair_imagem(d),
    }


def _varrer_json(obj, achados):
    if isinstance(obj, dict):
        p = _normalizar_produto(obj)
        if p:
            achados.append(p)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _varrer_json(v, achados)
    elif isinstance(obj, list):
        for v in obj:
            _varrer_json(v, achados)


def _produtos_do_html(html):
    soup = BeautifulSoup(html, "html.parser")
    achados = []
    for tag in soup.find_all("script"):
        tipo = (tag.get("type") or "").lower()
        if tag.get("id") == "__NEXT_DATA__" or "json" in tipo:
            conteudo = tag.string or tag.get_text()
            if not conteudo:
                continue
            try:
                _varrer_json(json.loads(conteudo), achados)
            except (ValueError, TypeError):
                continue
    return achados


def buscar_pagina_drogasil(termo, pagina):
    """Retorna (lista_de_produtos, mensagem_de_erro_ou_None)."""
    url = URL_BUSCA.format(termo=quote_plus(termo), pagina=pagina)
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
    except requests.RequestException as e:
        return [], f"Falha de conexão com a Drogasil: {e.__class__.__name__}"
    if r.status_code != 200:
        return [], f"A Drogasil respondeu com status {r.status_code}."
    return _produtos_do_html(r.text), None


@st.cache_data(ttl=600, show_spinner=False)
def buscar_drogasil(termo_usuario):
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None

    termos = gerar_formas_variantes(remover_acentos(termo_usuario))
    tarefas = [(t, p) for t in termos for p in range(1, PAGINAS_MAXIMAS + 1)]

    brutos, erros = [], []
    with ThreadPoolExecutor(max_workers=8) as exe:
        for prods, erro in exe.map(lambda a: buscar_pagina_drogasil(*a), tarefas):
            brutos.extend(prods)
            if erro:
                erros.append(erro)

    vistos, finais = set(), []
    for p in brutos:
        if p["id"] in vistos:
            continue
        vistos.add(p["id"])
        texto = remover_acentos(f"{p['nome']} {p['marca']}")
        if not all(k in texto for k in palavras_chave):
            continue
        val, label = calcular_preco_unitario(p["nome"], p["preco"])
        p["calc_label"] = label or ""
        p["sort_val"] = val if val is not None else p["preco"]
        finais.append(p)

    erro_final = None
    if not finais and erros:
        erro_final = erros[0]
    return finais, erro_final


# --- RENDERIZAÇÃO ---
def render_item(p):
    nome = escape(p["nome"])
    if p["marca"] and remover_acentos(p["marca"]) not in remover_acentos(p["nome"]):
        nome += f" <span class='info-cinza'>({escape(p['marca'])})</span>"

    if p["preco_antigo"]:
        desc = round(100 * (p["preco_antigo"] - p["preco"]) / p["preco_antigo"])
        preco_html = (
            f"<div><b>{moeda(p['preco'])}</b><br>"
            f"<span style='color:red;font-weight:bold;'>({desc}% OFF)</span></div>"
            f"<div><span style='color:gray; text-decoration: line-through;'>{moeda(p['preco_antigo'])}</span></div>"
        )
    else:
        preco_html = f"<div><b>{moeda(p['preco'])}</b></div>"

    extra = f"<div style='color:gray; font-size:0.75em;'>{p['calc_label']}</div>" if p["calc_label"] else ""
    link = escape(p["link"], quote=True)
    img = escape(p["img"], quote=True)

    st.markdown(f"""
        <div class='product-container'>
            <a href='{link}' target='_blank' class='product-image' style='text-decoration:none;'>
                <img src='{img}' width='80' style='background-color: white; border-radius: 6px; display: block;'/>
            </a>
            <div class='product-info'>
                <div style='margin-bottom: 4px;'><a href='{link}' target='_blank' style='text-decoration:none; color:inherit;'><b>{nome}</b></a></div>
                <div style='font-size:0.85em;'>{preco_html}</div>
                <div style='font-size:0.85em;'>{extra}</div>
            </div>
        </div>
        <hr class='product-separator' />
    """, unsafe_allow_html=True)


def render_lista(produtos):
    st.markdown(f"<small>🔎 {len(produtos)} produto(s) encontrado(s).</small>", unsafe_allow_html=True)
    for p in produtos:
        render_item(p)
    st.markdown(f"""
        <div style="height:{FOOTER_HEIGHT}; display:flex; align-items:center; justify-content:center;
                    border-top:1px solid #333; margin-top:6px; color:gray; font-size:0.7rem;">
            💊 Preços Drogasil
        </div>
    """, unsafe_allow_html=True)


# --- INTERFACE STREAMLIT ---
st.set_page_config(page_title="Preços Drogasil", page_icon="💊", layout="wide")

st.markdown("""
    <style>
        .block-container {
            padding-top: 0.3rem !important;
            padding-bottom: 0 !important;
            padding-left: 0.75rem !important;
            padding-right: 0.75rem !important;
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
        .info-cinza { color: gray; font-size: 0.8rem; }

        /* Barra de pesquisa fixa no topo */
        [data-testid="stTextInputRootElement"] {
            position: sticky;
            top: 0;
            z-index: 200;
            background: var(--background-color, #0e1117);
            padding-bottom: 4px;
        }
    </style>
""", unsafe_allow_html=True)

st.markdown("<h6>💊 Preços Drogasil</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()
ordem = st.radio(
    "Ordenar por:",
    ["Menor preço unitário", "Menor preço total"],
    horizontal=True,
    label_visibility="collapsed",
)

if termo:
    with st.spinner("🔍 Buscando na Drogasil..."):
        produtos, erro = buscar_drogasil(termo)

    if ordem == "Menor preço total":
        produtos = sorted(produtos, key=lambda x: x["preco"])
    else:
        produtos = sorted(produtos, key=lambda x: x["sort_val"])

    if erro:
        st.error(erro)
    elif not produtos:
        st.warning("Nenhum produto encontrado.")
    else:
        render_lista(produtos)
