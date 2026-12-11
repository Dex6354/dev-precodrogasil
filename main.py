import streamlit as st
import streamlit.components.v1 as components
import requests
import unicodedata
import re
import json
from html import escape
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
try:
    from curl_cffi import requests as cffi_requests  # imita a conexão (TLS) do Chrome
except Exception:
    cffi_requests = None

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://drogariayamafarma.com.br"
NOME_LOJA = "Drogaria YamaFarma"
# O site é WordPress + WooCommerce. A API pública "Store API" devolve JSON dos produtos.
URL_STORE_API = BASE_URL + "/wp-json/wc/store/v1/products"
# Plano B: página de busca do WooCommerce (HTML)
URL_BUSCA_HTML = BASE_URL + "/?s={termo}&post_type=product"
POR_PAGINA = 100
PAGINAS_MAXIMAS = 5
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Referer": BASE_URL + "/",
}


# --- FUNÇÕES UTILITÁRIAS ---
def remover_acentos(texto):
    if not texto:
        return ""
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn').lower()


def para_float(valor):
    """Converte número ou texto ('R$ 12,90', 'R$26.00', 'R$1.234,56') em float."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    if isinstance(valor, str):
        t = re.sub(r'[^\d,.]', '', valor)
        if not t:
            return None
        if ',' in t and '.' in t:
            # o último separador é o decimal
            if t.rfind(',') > t.rfind('.'):
                t = t.replace('.', '').replace(',', '.')
            else:
                t = t.replace(',', '')
        elif ',' in t:
            t = t.replace('.', '').replace(',', '.')
        elif '.' in t:
            # "26.00" = decimal; "1.234" = milhar
            if not re.search(r'\.\d{1,2}$', t):
                t = t.replace('.', '')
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
    if r.status_code != 200:
        return None, r.status_code, f"status {r.status_code}"
    return r.text, r.status_code, None


# --- ESTRATÉGIA 1: WooCommerce Store API (JSON) ---
def _valor_menor_unidade(v, casas):
    """A Store API devolve preços como texto em centavos ('2600' = 26,00)."""
    try:
        return int(str(v)) / (10 ** casas)
    except (ValueError, TypeError):
        return None


def _normalizar_store_api(p):
    if not isinstance(p, dict):
        return None
    if p.get("is_in_stock") is False or p.get("is_purchasable") is False:
        return None
    nome = BeautifulSoup(p.get("name") or "", "html.parser").get_text(" ", strip=True)
    if len(nome) < 3:
        return None
    pr = p.get("prices") or {}
    casas = pr.get("currency_minor_unit", 2)
    preco = _valor_menor_unidade(pr.get("price"), casas)
    if not preco or preco <= 0:
        return None
    regular = _valor_menor_unidade(pr.get("regular_price"), casas)
    antigo = regular if (regular and regular > preco) else None
    link = p.get("permalink") or BASE_URL
    img = DEFAULT_IMAGE_URL
    for im in (p.get("images") or []):
        u = im.get("thumbnail") or im.get("src")
        if u:
            img = urljoin(BASE_URL, u)
            break
    return {"id": str(p.get("id") or link), "nome": nome, "marca": "", "preco": preco,
            "preco_antigo": antigo, "pix": None, "link": link, "img": img}


def _estrategia_store_api(termo, diag):
    produtos = []
    for pg in range(1, PAGINAS_MAXIMAS + 1):
        params = {"search": termo, "per_page": POR_PAGINA, "page": pg}
        texto, status, erro = _get(URL_STORE_API, params)
        if texto is None:
            if pg == 1:
                diag.append({"tentativa": "WooCommerce Store API", "status": status, "itens": 0, "erro": erro})
            break
        try:
            dados = json.loads(texto)
        except ValueError:
            diag.append({"tentativa": "WooCommerce Store API", "status": status, "itens": 0, "erro": "não é JSON"})
            break
        if not isinstance(dados, list):
            diag.append({"tentativa": "WooCommerce Store API", "status": status, "itens": 0,
                         "erro": str(dados)[:150]})
            break
        for p in dados:
            n = _normalizar_store_api(p)
            if n:
                produtos.append(n)
        if len(dados) < POR_PAGINA:
            break
    if produtos:
        diag.append({"tentativa": "WooCommerce Store API", "status": 200, "itens": len(produtos), "erro": None})
    return produtos


# --- ESTRATÉGIA 2: HTML da busca do WooCommerce ---
def _preco_do_elemento(el):
    """Lê preço atual e antigo de um bloco .price do WooCommerce."""
    if el is None:
        return None, None
    ins = el.find("ins")
    dele = el.find("del")
    if ins is not None:
        atual = para_float((ins.find(class_="woocommerce-Price-amount") or ins).get_text(" ", strip=True))
        antigo = para_float((dele.find(class_="woocommerce-Price-amount") or dele).get_text(" ", strip=True)) if dele else None
    else:
        am = el.find(class_="woocommerce-Price-amount")
        atual = para_float((am or el).get_text(" ", strip=True))
        antigo = None
    if antigo is not None and (atual is None or antigo <= atual):
        antigo = None
    return atual, antigo


def _produtos_do_html(html):
    soup = BeautifulSoup(html, "html.parser")
    achados, vistos = [], set()
    blocos = soup.select("li.product, div.product.type-product, article.product")
    if not blocos:
        blocos = [a.find_parent(["li", "div", "article"]) for a in soup.select('a[href*="/product/"]')]
    for bloco in blocos:
        if bloco is None:
            continue
        a = bloco.select_one('a[href*="/product/"]')
        if not a:
            continue
        link = urljoin(BASE_URL, a["href"])
        if link in vistos:
            continue
        titulo = bloco.select_one(".woocommerce-loop-product__title, h2, h3, h4")
        nome = titulo.get_text(" ", strip=True) if titulo else (a.get("title") or "").strip()
        if len(nome) < 3:
            img = bloco.find("img")
            nome = (img.get("alt") or "").strip() if img else ""
        if len(nome) < 3:
            continue
        if re.search(r"esgotado|indispon[ií]vel|sem estoque", bloco.get_text(" ", strip=True), re.I):
            continue
        preco, antigo = _preco_do_elemento(bloco.select_one(".price"))
        if not preco or preco <= 0:
            continue
        img_tag = bloco.find("img")
        img = DEFAULT_IMAGE_URL
        if img_tag:
            u = img_tag.get("data-src") or img_tag.get("src") or ""
            if u and not u.startswith("data:"):
                img = urljoin(BASE_URL, u)
        vistos.add(link)
        achados.append({"id": link, "nome": nome, "marca": "", "preco": preco, "preco_antigo": antigo,
                        "pix": None, "link": link, "img": img})
    return achados


def _estrategia_html(termo, diag):
    url = URL_BUSCA_HTML.format(termo=quote_plus(termo))
    produtos, vistos = [], set()
    for pg in range(1, PAGINAS_MAXIMAS + 1):
        u = url if pg == 1 else f"{BASE_URL}/page/{pg}/?s={quote_plus(termo)}&post_type=product"
        html, status, erro = _get(u)
        if html is None:
            if pg == 1:
                diag.append({"tentativa": u, "status": status, "itens": 0, "erro": erro})
            break
        novos = [p for p in _produtos_do_html(html) if p["id"] not in vistos]
        if pg == 1:
            diag.append({"tentativa": u, "status": status, "itens": len(novos), "erro": None})
        if not novos:
            break
        vistos.update(p["id"] for p in novos)
        produtos.extend(novos)
    return produtos


@st.cache_data(ttl=600, show_spinner=False)
def buscar_loja(termo_usuario):
    """Retorna (produtos, erro, diagnostico)."""
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, []

    diag = []
    brutos = _estrategia_store_api(termo_usuario, diag)
    if not brutos:
        brutos = _estrategia_html(termo_usuario, diag)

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
                      "de": p.get("preco_antigo"), "pix": p.get("pix")})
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
