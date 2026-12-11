import streamlit as st
import streamlit.components.v1 as components
import requests
import unicodedata
import re
import json
from html import escape
from urllib.parse import quote, quote_plus, urljoin
from bs4 import BeautifulSoup
try:
    from curl_cffi import requests as cffi_requests  # imita a conexão (TLS) do Chrome
except Exception:
    cffi_requests = None

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://www.drogariascampea.com.br"
NOME_LOJA = "Drogarias Campeã"
PAGINAS_MAXIMAS = 5
POR_PAGINA = 50
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

# 1) API de catálogo da VTEX (se a loja usar essa plataforma)
URL_CATALOGO = BASE_URL + "/api/catalog_system/pub/products/search"
URL_INTELIGENTE = BASE_URL + "/api/io/_v/api/intelligent-search/product_search"
# 2) Páginas de busca em HTML (testadas em ordem até alguma devolver produtos)
URLS_BUSCA = [
    BASE_URL + "/{slug}/",                               # ex.: /dipirona/ (formato que o site usa)
    BASE_URL + "/{termo}?_q={termo}&map=ft",
    BASE_URL + "/busca?q={termo}",
    BASE_URL + "/search?q={termo}",
    BASE_URL + "/catalogsearch/result/?q={termo}",
    BASE_URL + "/buscar?q={termo}",
]
PARAMS_PAGINA = ["page", "pagina", "p"]

RE_LINK_VTEX = re.compile(r"/p(?:[?#].*)?$")
RE_PRECO = re.compile(r"R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})")
RE_DE_POR = re.compile(
    r"De:?\s*R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}).{0,40}?Por:?\s*R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})",
    re.I | re.S)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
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
            return preco / qtd, f"{moeda(preco / qtd)}/un"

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


# --- ACESSO AO SITE ---
def _get(url, params=None):
    """GET que imita o Chrome (se curl_cffi estiver instalado). Retorna (texto | None, status, erro)."""
    try:
        if cffi_requests is not None:
            r = cffi_requests.get(url, params=params, headers=HEADERS, impersonate="chrome", timeout=20)
        else:
            r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    except Exception as e:
        return None, None, f"conexão: {e.__class__.__name__}"
    # a VTEX responde 206 (conteúdo parcial) quando se usa _from/_to; é normal
    if r.status_code not in (200, 206):
        return None, r.status_code, f"status {r.status_code}"
    return r.text, r.status_code, None


# --- ESTRATÉGIA 1: API VTEX ---
def _url_imagem_vtex(item):
    for img in (item.get("images") or []):
        u = img.get("imageUrl") or img.get("imageTag")
        if isinstance(u, str) and u.startswith(("http://", "https://", "//")):
            u = "https:" + u if u.startswith("//") else u
            return u.replace("http://", "https://", 1)
    return DEFAULT_IMAGE_URL


def _melhor_oferta(item):
    """Menor preço entre os vendedores. 'disponivel' diz se há estoque (pode faltar por região/CEP)."""
    melhor = None
    for s in (item.get("sellers") or []):
        o = s.get("commertialOffer") or {}
        preco = para_float(o.get("Price"))
        if not preco or preco <= 0:
            continue
        disp = bool(o.get("IsAvailable", True)) and (o.get("AvailableQuantity") or 0) > 0
        # prefere oferta disponível; entre iguais, a mais barata
        chave = (not disp, preco)
        if melhor is None or chave < melhor["chave"]:
            lista = para_float(o.get("ListPrice"))
            melhor = {"chave": chave, "preco": preco, "disponivel": disp,
                      "lista": lista if (lista and lista > preco) else None}
    return melhor


def _normalizar_vtex(prod):
    saida = []
    itens = prod.get("items") or []
    nome_base = (prod.get("productName") or "").strip()
    marca = prod.get("brand") or ""
    link = prod.get("link")
    if not link and prod.get("linkText"):
        link = f"/{prod['linkText']}/p"
    link = urljoin(BASE_URL, link) if isinstance(link, str) and link else BASE_URL
    for it in itens:
        oferta = _melhor_oferta(it)
        if not oferta:
            continue
        nome = nome_base
        if len(itens) > 1:
            nome = (it.get("nameComplete") or it.get("name") or nome_base).strip()
        if len(nome) < 3:
            continue
        saida.append({
            "id": str(it.get("itemId") or link), "nome": nome,
            "marca": marca if isinstance(marca, str) else "",
            "preco": oferta["preco"], "preco_antigo": oferta["lista"], "pix": None,
            "link": link, "img": _url_imagem_vtex(it), "sem_estoque": not oferta["disponivel"],
        })
    return saida


def _tentar_catalogo(nome, url, params_base, diag, por_pagina=POR_PAGINA):
    """Percorre as páginas de um endpoint de catálogo VTEX. Registra o resultado no diagnóstico."""
    produtos, ultimo = [], None
    for pg in range(PAGINAS_MAXIMAS):
        params = dict(params_base, _from=pg * por_pagina, _to=pg * por_pagina + por_pagina - 1)
        texto, status, erro = _get(url, params)
        if texto is None:
            ultimo = {"tentativa": nome, "status": status, "itens": len(produtos), "erro": erro}
            break
        try:
            dados = json.loads(texto)
        except ValueError:
            ultimo = {"tentativa": nome, "status": status, "itens": 0,
                      "erro": "não é JSON", "amostra": texto[:120]}
            break
        if not isinstance(dados, list):
            ultimo = {"tentativa": nome, "status": status, "itens": 0, "erro": str(dados)[:150]}
            break
        for prod in dados:
            produtos.extend(_normalizar_vtex(prod))
        if len(dados) < por_pagina:
            break
    diag.append(ultimo or {"tentativa": nome, "status": 200, "itens": len(produtos), "erro": None})
    return produtos


def _tentar_inteligente(termo, diag):
    produtos, ultimo = [], None
    for pg in range(1, PAGINAS_MAXIMAS + 1):
        params = {"query": termo, "page": pg, "count": 48, "locale": "pt-BR", "hideUnavailableItems": "false"}
        texto, status, erro = _get(URL_INTELIGENTE, params)
        if texto is None:
            ultimo = {"tentativa": "VTEX busca inteligente", "status": status, "itens": len(produtos), "erro": erro}
            break
        try:
            dados = json.loads(texto)
        except ValueError:
            ultimo = {"tentativa": "VTEX busca inteligente", "status": status, "itens": 0,
                      "erro": "não é JSON", "amostra": texto[:120]}
            break
        lista = dados.get("products") if isinstance(dados, dict) else None
        if not lista:
            break
        for prod in lista:
            produtos.extend(_normalizar_vtex(prod))
        if len(lista) < 48:
            break
    diag.append(ultimo or {"tentativa": "VTEX busca inteligente", "status": 200,
                           "itens": len(produtos), "erro": None})
    return produtos


def _estrategia_vtex(termo, diag):
    slug = quote(termo)
    tentativas = [
        ("VTEX catálogo (ft)", lambda: _tentar_catalogo("VTEX catálogo (ft)", URL_CATALOGO, {"ft": termo}, diag)),
        ("VTEX catálogo (ft, sc=1)", lambda: _tentar_catalogo("VTEX catálogo (ft, sc=1)", URL_CATALOGO, {"ft": termo, "sc": 1}, diag)),
        ("VTEX catálogo (caminho)", lambda: _tentar_catalogo("VTEX catálogo (caminho)", f"{URL_CATALOGO}/{slug}", {"map": "ft"}, diag)),
        ("VTEX busca inteligente", lambda: _tentar_inteligente(termo, diag)),
    ]
    for _, executar in tentativas:
        produtos = executar()
        if produtos:
            return produtos
    return []


# --- ESTRATÉGIA 2: HTML DA PÁGINA DE BUSCA ---
def _produtos_jsonld(soup):
    """Produtos declarados em <script type='application/ld+json'> (schema.org)."""
    achados = []

    def visitar(o):
        if isinstance(o, list):
            for x in o:
                visitar(x)
        elif isinstance(o, dict):
            tipo = o.get("@type")
            tipos = tipo if isinstance(tipo, list) else [tipo]
            if "Product" in tipos:
                ofertas = o.get("offers")
                if isinstance(ofertas, list) and ofertas:
                    ofertas = ofertas[0]
                preco = None
                if isinstance(ofertas, dict):
                    preco = para_float(ofertas.get("price") or ofertas.get("lowPrice"))
                    if "OutOfStock" in str(ofertas.get("availability", "")):
                        preco = None
                nome = o.get("name")
                url = o.get("url") or (ofertas.get("url") if isinstance(ofertas, dict) else None)
                img = o.get("image")
                if isinstance(img, list) and img:
                    img = img[0]
                if isinstance(img, dict):
                    img = img.get("url")
                if preco and preco > 0 and isinstance(nome, str) and len(nome) >= 3 and url:
                    achados.append({
                        "id": str(url), "nome": nome.strip(), "marca": "", "preco": preco,
                        "preco_antigo": None, "pix": None, "link": urljoin(BASE_URL, url),
                        "img": urljoin(BASE_URL, img) if isinstance(img, str) and img else DEFAULT_IMAGE_URL,
                        "sem_estoque": False,
                    })
            for v in o.values():
                if isinstance(v, (dict, list)):
                    visitar(v)

    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            visitar(json.loads(tag.string or tag.get_text() or ""))
        except (ValueError, TypeError):
            continue
    return achados


def _imagem_do_cartao(card):
    for img in card.find_all("img"):
        for attr in ("data-src", "data-original", "data-lazy", "data-lazy-src", "src"):
            u = img.get(attr)
            if not u and attr == "src":
                u = (img.get("srcset") or "").split(" ")[0]
            if not isinstance(u, str) or not u or u.startswith("data:"):
                continue
            baixo = u.lower()
            if baixo.endswith(".svg") or "placeholder" in baixo or "loading" in baixo or "lazy.gif" in baixo:
                continue
            return urljoin(BASE_URL, u)
    return DEFAULT_IMAGE_URL


def _cartoes_genericos(soup):
    """Acha os blocos mais internos que têm link + imagem + preço (R$): cada um é um produto."""
    candidatos = []
    for el in soup.find_all(["li", "div", "article"]):
        if not el.find("a", href=True) or not el.find("img"):
            continue
        txt = el.get_text(" ", strip=True)
        if "R$" not in txt or len(txt) > 700:
            continue
        candidatos.append(el)
    ids = {id(c) for c in candidatos}
    return [c for c in candidatos
            if not any(id(d) in ids for d in c.find_all(["li", "div", "article"]))]


def _produtos_do_html(html):
    soup = BeautifulSoup(html, "html.parser")
    achados = _produtos_jsonld(soup)
    vistos = {p["link"] for p in achados}
    for card in _cartoes_genericos(soup):
        texto = card.get_text(" ", strip=True)
        if re.search(r"indispon[ií]vel|esgotad|avise-me", texto, re.I):
            continue
        # link (prefere o de produto VTEX, que termina em /p)
        link, outros = None, []
        for a in card.find_all("a", href=True):
            h = a["href"].strip()
            if not h or h.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            if RE_LINK_VTEX.search(h):
                link = urljoin(BASE_URL, h)
                break
            outros.append(h)
        if not link and outros:
            link = urljoin(BASE_URL, outros[0])
        if not link or link in vistos:
            continue
        # nome
        nome = ""
        for tag in card.find_all(["h1", "h2", "h3", "h4", "h5"]):
            nome = tag.get_text(" ", strip=True)
            if len(nome) >= 4:
                break
        if len(nome) < 4:
            for a in card.find_all("a", href=True):
                nome = (a.get("title") or "").strip()
                if len(nome) >= 4:
                    break
        if len(nome) < 4:
            img = card.find("img")
            nome = ((img.get("alt") or img.get("title") or "") if img else "").strip()
        if len(nome) < 4:
            for a in card.find_all("a", href=True):
                nome = a.get_text(" ", strip=True)
                if len(nome) >= 4:
                    break
        if len(nome) < 4 or re.fullmatch(r"(comprar|adicionar|ver mais|detalhes)", nome, re.I):
            continue
        # preço (De/Por ou único)
        antigo = None
        m = RE_DE_POR.search(texto)
        if m:
            antigo, preco = para_float(m.group(1)), para_float(m.group(2))
        else:
            m = RE_PRECO.search(texto)
            preco = para_float(m.group(1)) if m else None
        if not preco or preco <= 0:
            continue
        if antigo is not None and antigo <= preco:
            antigo = None
        vistos.add(link)
        achados.append({
            "id": link, "nome": nome, "marca": "", "preco": preco, "preco_antigo": antigo,
            "pix": None, "link": link, "img": _imagem_do_cartao(card), "sem_estoque": False,
        })
    return achados


def _estrategia_html(termo, diag):
    t = quote_plus(termo)
    slug = re.sub(r"[^a-z0-9]+", "-", remover_acentos(termo)).strip("-")
    for modelo in URLS_BUSCA:
        url = modelo.format(termo=t, slug=slug)
        html, status, erro = _get(url)
        if html is None:
            diag.append({"tentativa": url, "status": status, "itens": 0, "erro": erro})
            continue
        produtos = _produtos_do_html(html)
        d = {"tentativa": url, "status": status, "itens": len(produtos), "erro": None}
        if not produtos:
            d["amostra"] = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" ", strip=True))[:120]
        diag.append(d)
        if not produtos:
            continue
        vistos = {p["id"] for p in produtos}
        param_ok = None
        for pg in range(2, PAGINAS_MAXIMAS + 1):
            sep = "&" if "?" in url else "?"
            novos = []
            for param in ([param_ok] if param_ok else PARAMS_PAGINA):
                h2, _, _ = _get(f"{url}{sep}{param}={pg}")
                if h2 is None:
                    continue
                novos = [p for p in _produtos_do_html(h2) if p["id"] not in vistos]
                if novos:
                    param_ok = param
                    break
            if not novos:
                break
            vistos.update(p["id"] for p in novos)
            produtos.extend(novos)
        return produtos
    return []


@st.cache_data(ttl=600, show_spinner=False)
def buscar_loja(termo_usuario):
    """Retorna (produtos, erro, diagnostico)."""
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, []

    diag = []
    brutos = _estrategia_vtex(termo_usuario, diag)
    if not brutos:
        brutos = _estrategia_html(termo_usuario, diag)

    # Se algum item tem estoque, mostra só os com estoque. Se nenhum tem (comum quando a loja
    # depende de CEP/região), mostra todos com um aviso, em vez de uma lista vazia.
    if any(not p.get("sem_estoque") for p in brutos):
        brutos = [p for p in brutos if not p.get("sem_estoque")]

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

    erro = None
    if not finais:
        status = [d.get("status") for d in diag if d.get("status")]
        if status and all(s in (403, 429) for s in status):
            erro = (f"A {NOME_LOJA} bloqueou o acesso automático (status {status[0]}). "
                    "Tente instalar o curl_cffi ou rodar de uma rede no Brasil.")
    return finais, erro, diag


# --- RENDERIZAÇÃO ---
def render_cliente(produtos, ordem):
    """Lista de produtos desenhada no navegador."""
    dados = []
    for p in produtos:
        v, label = calcular_preco_unitario(p["nome"], 1.0)  # preço 1,00 => 1/quantidade
        q = (1.0 / v) if v else None
        suf = label.split("/")[-1] if label else ""
        marca = p["marca"] if (p["marca"] and remover_acentos(p["marca"]) not in remover_acentos(p["nome"])) else ""
        dados.append({"id": p["id"], "nome": p["nome"], "marca": marca, "preco": p["preco"],
                      "link": p["link"], "img": p["img"], "q": q, "suf": suf,
                      "de": p.get("preco_antigo"), "pix": p.get("pix"),
                      "sem": bool(p.get("sem_estoque"))})
    modelo = r"""
<style>
 body{margin:0;font-family:sans-serif;font-size:13px;color:#fafafa;background:transparent}
 .st{padding:6px 2px;color:#aaa;font-size:12px}
 .it{display:flex;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid #333}
 .it img{width:80px;height:80px;object-fit:contain;background:#fff;border-radius:6px;flex:none}
 .nm{font-weight:bold;color:inherit;text-decoration:none}
 .pr{font-weight:bold;font-size:15px;margin-top:4px}
 .old{color:gray;text-decoration:line-through}
 .off{color:#ff4b4b;font-weight:bold}
 .g{color:gray;font-size:11px;margin-top:2px}
 .w{color:#c90;font-size:11px;margin-top:2px}
</style>
<div id="s" class="st"></div>
<div id="l"></div>
<script>
const P=__DATA__, ORDEM=__ORDEM__;
const fmt=v=>'R$ '+v.toFixed(2).replace('.',',');
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function render(){
  const arr=P.slice();
  arr.forEach(p=>{p.sv=(ORDEM==='total'||!p.q)?p.preco:p.preco/p.q;});
  arr.sort((a,b)=>a.sv-b.sv);
  document.getElementById('s').textContent=arr.length+' itens';
  document.getElementById('l').innerHTML=arr.map(p=>{
    let preco='<div class="pr">'+fmt(p.preco)+'</div>';
    if(p.de&&p.de>p.preco){
      const d=Math.round(100*(p.de-p.preco)/p.de);
      preco='<div class="old">'+fmt(p.de)+'</div><div class="pr">'+fmt(p.preco)+' <span class="off">('+d+'% OFF)</span></div>';
    }
    let extra='';
    if(p.q) extra+='<div class="g">'+fmt(p.preco/p.q)+'/'+esc(p.suf)+'</div>';
    if(p.pix&&p.pix<p.preco) extra+='<div class="g">Pix: '+fmt(p.pix)+'</div>';
    if(p.sem) extra+='<div class="w">⚠️ sem estoque confirmado</div>';
    const m=p.marca?' <span class="g">('+esc(p.marca)+')</span>':'';
    return '<div class="it"><a href="'+esc(p.link)+'" target="_blank"><img loading="lazy" referrerpolicy="no-referrer" src="'+esc(p.img)+'"></a>'+
      '<div><a class="nm" href="'+esc(p.link)+'" target="_blank">'+esc(p.nome)+'</a>'+m+preco+extra+'</div></div>';
  }).join('');
}
render();
</script>
"""
    html = (modelo.replace("__DATA__", json.dumps(dados, ensure_ascii=False).replace("</", "<\\/"))
            .replace("__ORDEM__", json.dumps("total" if ordem == "Menor preço total" else "unit")))
    components.html(html, height=720, scrolling=True)


# --- INTERFACE STREAMLIT ---
st.set_page_config(page_title=f"Preços {NOME_LOJA}", page_icon="💊", layout="wide")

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

st.markdown(f"<h6>💊 Preços {escape(NOME_LOJA)}</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()
ordem = "Menor preço unitário"

if termo:
    with st.spinner(f"🔍 Buscando na {NOME_LOJA}..."):
        produtos, erro, diag = buscar_loja(termo)

    produtos = sorted(produtos, key=lambda x: x["preco"] if ordem == "Menor preço total" else x["sort_val"])

    if erro:
        st.error(erro)
    elif not produtos:
        st.warning("Nenhum produto encontrado.")
    else:
        render_cliente(produtos, ordem)

    # Diagnóstico: mostra o que foi tentado (útil se a busca não funcionar)
    with st.expander("🛠️ Diagnóstico"):
        st.json(diag)
