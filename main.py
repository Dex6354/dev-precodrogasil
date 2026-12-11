import streamlit as st
import requests
import unicodedata
import re
import os
import time
from html import escape
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from bs4 import BeautifulSoup
try:
    from curl_cffi import requests as cffi_requests  # imita a conexão (TLS) do Chrome
except Exception:
    cffi_requests = None

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://www.drogariascampea.com.br"
URL_BUSCA = BASE_URL + "/busca/?q={termo}"  # o site redireciona para /<termo>/
PAGINAS_MAXIMAS = 5
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": BASE_URL + "/",
}

# --- FUNÇÕES UTILITÁRIAS ---
def remover_acentos(texto):
    if not texto:
        return ""
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn').lower()


def para_float(valor):
    """Converte número ou texto ('R$ 12,90') em float. Retorna None se não der."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    t = re.sub(r'[^\d,.\-]', '', str(valor))
    if not t:
        return None
    if ',' in t:
        t = t.replace('.', '').replace(',', '.')
    try:
        return float(t)
    except ValueError:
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


# --- ACESSO AO SITE (Cloudflare bloqueia IP de datacenter; por isso há várias rotas) ---
HEADERS_NAV = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Referer": BASE_URL + "/",
}
PERFIS = ["chrome", "chrome_android", "edge", "safari", "safari_ios"]
_ultimo = {"rota": None}
_corpo = {"txt": ""}


def _secret(nome):
    """Lê de st.secrets ou variável de ambiente (opcional)."""
    try:
        v = st.secrets.get(nome)
    except Exception:
        v = None
    return v or os.environ.get(nome)


def _html_valido(txt):
    # só aceita páginas que realmente trazem a listagem de produtos (descarta páginas de bloqueio/desafio)
    return bool(txt) and ("item-product" in txt or "list-products" in txt)


def _rota_direta(url):
    """Acesso direto imitando navegador (TLS + cabeçalhos). Retorna (html, status)."""
    proxy = _secret("CAMPEA_HTTP_PROXY")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    status = None
    if cffi_requests is not None:
        for perfil in PERFIS:
            try:
                r = cffi_requests.get(url, headers=HEADERS_NAV, timeout=20, impersonate=perfil,
                                      allow_redirects=True, proxies=proxies)
            except Exception as e:
                status = e.__class__.__name__
                continue
            _corpo["txt"] = r.text
            if r.status_code == 200 and _html_valido(r.text):
                return r.text, 200
            status = "200 sem lista de produtos" if r.status_code == 200 else r.status_code
        return None, status
    try:
        r = requests.get(url, headers={**HEADERS_NAV, "User-Agent": HEADERS["User-Agent"]},
                         timeout=20, allow_redirects=True, proxies=proxies)
    except Exception as e:
        return None, e.__class__.__name__
    _corpo["txt"] = r.text
    if r.status_code == 200 and _html_valido(r.text):
        return r.text, 200
    return None, ("200 sem lista de produtos" if r.status_code == 200 else r.status_code)


def _rota_jina(url):
    """Leitor público r.jina.ai (busca por IPs diferentes), pedindo o HTML bruto."""
    try:
        r = requests.get("https://r.jina.ai/" + url, timeout=40,
                         headers={"X-Return-Format": "html", "Accept": "text/html"})
    except Exception as e:
        return None, e.__class__.__name__
    _corpo["txt"] = r.text
    if r.status_code == 200 and _html_valido(r.text):
        return r.text, 200
    return None, ("200 sem lista de produtos" if r.status_code == 200 else r.status_code)


def _rota_allorigins(url):
    """Relay público api.allorigins.win."""
    try:
        r = requests.get("https://api.allorigins.win/raw", params={"url": url}, timeout=30)
    except Exception as e:
        return None, e.__class__.__name__
    _corpo["txt"] = r.text
    if r.status_code == 200 and _html_valido(r.text):
        return r.text, 200
    return None, ("200 sem lista de produtos" if r.status_code == 200 else r.status_code)


def _rota_relay(modelo):
    """Cria uma rota via relay público; modelo recebe a URL já codificada."""
    def rota(url):
        try:
            r = requests.get(modelo.format(url=quote_plus(url)), timeout=30, headers={"User-Agent": HEADERS["User-Agent"]})
        except Exception as e:
            return None, e.__class__.__name__
        _corpo["txt"] = r.text
        if r.status_code == 200 and _html_valido(r.text):
            return r.text, 200
        return None, r.status_code
    return rota


ROTAS = {
    "direta": _rota_direta,
    "jina": _rota_jina,
    "allorigins": _rota_allorigins,
    "corsproxy": _rota_relay("https://corsproxy.io/?url={url}"),
    "codetabs": _rota_relay("https://api.codetabs.com/v1/proxy/?quest={url}"),
}


def _trecho(txt, n=400):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", txt or "", flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:n]


def _get(url, log=None):
    """Tenta as rotas (a última que funcionou primeiro). Retorna (html, erro)."""
    ordem = list(ROTAS)
    if _ultimo["rota"] in ordem:
        ordem.remove(_ultimo["rota"])
        ordem.insert(0, _ultimo["rota"])
    status = {}
    for nome in ordem:
        _corpo["txt"] = ""
        t0 = time.time()
        html, st_ = ROTAS[nome](url)
        if log is not None:
            corpo = html or _corpo["txt"]
            log.append({
                "url": url, "rota": nome, "status": st_, "ok": bool(html),
                "segundos": round(time.time() - t0, 1), "bytes": len(corpo),
                "item-product": corpo.count("item-product"),
                "list-products": "list-products" in corpo,
                "texto_inicial": _trecho(corpo),
            })
        if html:
            _ultimo["rota"] = nome
            return html, None
        status[nome] = st_
    detalhe = ", ".join(f"{k}: {v}" for k, v in status.items())
    dica = ""
    if 403 in status.values():
        dica = " O site (Cloudflare) está bloqueando o IP do servidor do app."
    return None, f"Não consegui acessar a Drogaria Campea ({detalhe}).{dica}"


def _slug(termo):
    t = remover_acentos(termo)
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t


def _url_pagina(url_base, pagina):
    partes = urlsplit(url_base)
    q = [(k, v) for k, v in parse_qsl(partes.query) if k != "p"] + [("p", str(pagina))]
    return urlunsplit((partes.scheme, partes.netloc, partes.path, urlencode(q), ""))


def _produtos_do_html(html):
    soup = BeautifulSoup(html, "html.parser")
    achados = []
    for it in soup.select("div.item-product"):
        a = it.select_one("h2.title a") or it.select_one("a.product-detail-link")
        nome = a.get_text(" ", strip=True) if a else ""
        link = (a.get("href") if a else None) or (it.select_one("a.product-detail-link") or {}).get("href")
        form_preco = it.select_one("input[name=price]")
        preco = para_float(form_preco.get("value")) if form_preco else None
        if preco is None:
            el = it.select_one(".sale-price.money, .product_price")
            preco = para_float(el.get_text()) if el else None
        if not nome or not link or not preco or preco <= 0:
            continue
        if it.select_one(".unavailable, .out-of-stock, .esgotado"):
            continue

        marca_el = it.select_one("p.brand")
        marca = marca_el.get_text(strip=True) if marca_el else ""

        img_el = it.select_one(".item-image img")
        img = None
        if img_el:
            img = img_el.get("data-src") or img_el.get("src")
            if img and "blank.png" in img:
                img = img_el.get("data-src")
        img = ("https:" + img if img.startswith("//") else urljoin(BASE_URL, img)) if img else DEFAULT_IMAGE_URL

        pix_el = it.select_one(".seal-pix")
        pix = para_float(pix_el.get_text()) if pix_el else None

        achados.append({
            "id": str(it.get("data-sku") or link),
            "nome": nome,
            "marca": marca,
            "preco": preco,
            "preco_antigo": None,
            "pix": pix if (pix and pix < preco) else None,
            "link": urljoin(BASE_URL, link),
            "img": img,
        })
    return achados, soup


def _total_paginas(soup):
    m = re.search(r"P[áa]gina\s+\d+\s+de\s+(\d+)", soup.get_text(" ", strip=True))
    return int(m.group(1)) if m else 1


@st.cache_data(ttl=600, show_spinner=False)
def buscar_drogaria(termo_usuario, debug=False):
    """Retorna (produtos, erro, log). 'debug' entra na chave do cache."""
    log = []
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, log

    slug = _slug(termo_usuario)
    candidatas = ([f"{BASE_URL}/{slug}/"] if slug else []) + [URL_BUSCA.format(termo=quote_plus(termo_usuario))]

    html, erro, url_base = None, None, None
    for u in candidatas:
        html, erro = _get(u, log)
        if html:
            url_base = u
            break
    if not html:
        return [], erro, log

    brutos, soup = _produtos_do_html(html)
    total = min(_total_paginas(soup), PAGINAS_MAXIMAS)
    for pg in range(2, total + 1):
        html, erro = _get(_url_pagina(url_base, pg), log)
        if erro:
            break
        prods, _ = _produtos_do_html(html)
        brutos.extend(prods)

    log.append({"etapa": "parse", "url_base": url_base, "produtos_brutos": len(brutos), "paginas": total})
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
    log.append({"etapa": "filtro", "palavras": palavras_chave, "unicos": len(vistos), "apos_filtro": len(finais),
                "nomes_brutos": [p["nome"] for p in brutos[:8]]})
    return finais, None, log


# --- RENDERIZAÇÃO ---
def render_item(p):
    nome = escape(p["nome"])
    if p["marca"] and remover_acentos(p["marca"]) not in remover_acentos(p["nome"]):
        nome += f" <span class='info-cinza'>({escape(p['marca'])})</span>"

    if p["preco_antigo"]:
        desc = round(100 * (p["preco_antigo"] - p["preco"]) / p["preco_antigo"])
        preco_html = (
            f"<div><span style='color:gray; text-decoration: line-through;'>{moeda(p['preco_antigo'])}</span></div>"
            f"<div><b>{moeda(p['preco'])}</b> "
            f"<span style='color:red;font-weight:bold;'>({desc}% OFF)</span></div>"
        )
    else:
        preco_html = f"<div><b>{moeda(p['preco'])}</b></div>"

    extra = f"<div style='color:gray; font-size:0.75em;'>{p['calc_label']}</div>" if p["calc_label"] else ""
    if p.get("pix") and p["pix"] < p["preco"]:
        extra += f"<div style='color:gray; font-size:0.75em;'>Pix: {moeda(p['pix'])}</div>"
    link = escape(p["link"], quote=True)
    img = escape(p["img"], quote=True)

    st.markdown(f"""
        <div class='product-container'>
            <a href='{link}' target='_blank' class='product-image' style='text-decoration:none;'>
                <img src='{img}' width='80' loading='lazy' referrerpolicy='no-referrer' style='background-color: white; border-radius: 6px; display: block;'/>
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
    st.markdown(f"<small>{len(produtos)} itens</small>", unsafe_allow_html=True)
    for p in produtos:
        render_item(p)
    st.markdown(f"""
        <div style="height:{FOOTER_HEIGHT}; display:flex; align-items:center; justify-content:center;
                    border-top:1px solid #333; margin-top:6px; color:gray; font-size:0.7rem;">
            💊 Preços Drogaria Campea
        </div>
    """, unsafe_allow_html=True)


# --- INTERFACE STREAMLIT ---
st.set_page_config(page_title="Preços Drogaria Campea", page_icon="💊", layout="wide")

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

st.markdown("<h6>💊 Preços Drogaria Campea</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()
ordem = "Menor preço unitário"
debug = st.checkbox("🐞 Debug", value=False)

if termo:
    with st.spinner("🔍 Buscando na Drogaria Campea..."):
        produtos, erro, log = buscar_drogaria(termo, debug)

    if ordem == "Menor preço total":
        produtos = sorted(produtos, key=lambda x: x["preco"])
    else:
        produtos = sorted(produtos, key=lambda x: x["sort_val"])

    if debug:
        with st.expander("🐞 Debug da busca", expanded=True):
            st.write({"rota_que_funcionou": _ultimo["rota"], "curl_cffi": cffi_requests is not None,
                      "erro": erro, "qtd_final": len(produtos)})
            for item in log:
                st.json(item, expanded=False)
            if st.button("Limpar cache"):
                st.cache_data.clear()
                st.rerun()

    if erro:
        st.error(erro)
    elif not produtos:
        st.warning("Nenhum produto encontrado.")
    else:
        render_lista(produtos)
