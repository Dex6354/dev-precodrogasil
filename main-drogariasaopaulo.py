import streamlit as st
import streamlit.components.v1 as components
import requests
import unicodedata
import re
import json
from html import escape
from urllib.parse import quote_plus, urljoin
try:
    from curl_cffi import requests as cffi_requests  # imita a conexão (TLS) do Chrome
except Exception:
    cffi_requests = None

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://www.drogariasaopaulo.com.br"
# API pública do catálogo VTEX (preço e estoque já vêm atualizados)
URL_CATALOGO = BASE_URL + "/api/catalog_system/pub/products/search"
# Plano B: busca inteligente da VTEX
URL_INTELIGENTE = BASE_URL + "/api/io/_v/api/intelligent-search/product_search"
POR_PAGINA = 50          # máximo permitido pela VTEX por chamada
PAGINAS_MAXIMAS = 5
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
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


# --- EXTRAÇÃO DE PRODUTOS DA DROGARIA SÃO PAULO (VTEX) ---
def _get_json(url, params):
    """GET que imita o Chrome (se curl_cffi estiver instalado). Retorna (json | None, erro)."""
    try:
        if cffi_requests is not None:
            r = cffi_requests.get(url, params=params, headers=HEADERS, impersonate="chrome", timeout=20)
        else:
            r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    except Exception as e:
        return None, f"Falha de conexão com a Drogaria São Paulo: {e.__class__.__name__}"
    # a VTEX responde 206 (conteúdo parcial) quando se usa _from/_to; é normal
    if r.status_code not in (200, 206):
        return None, f"A Drogaria São Paulo respondeu com status {r.status_code}."
    try:
        return r.json(), None
    except ValueError:
        return None, "A resposta da Drogaria São Paulo não é JSON."


def _url_imagem(item):
    for img in (item.get("images") or []):
        u = img.get("imageUrl") or img.get("imageTag")
        if isinstance(u, str) and u.startswith(("http://", "https://", "//")):
            u = "https:" + u if u.startswith("//") else u
            u = u.replace("http://", "https://", 1)
            # pede uma versão menor da imagem (formato VTEX: /ids/123-500-auto/)
            return re.sub(r'(/ids/\d+)(-\d+-\d+|-\d+-auto)?/', r'\1-200-auto/', u, count=1)
    return DEFAULT_IMAGE_URL


def _melhor_oferta(item):
    """Escolhe a oferta disponível de menor preço entre os vendedores do item."""
    melhor = None
    for s in (item.get("sellers") or []):
        o = s.get("commertialOffer") or {}
        preco = para_float(o.get("Price"))
        if not preco or preco <= 0:
            continue
        if not o.get("IsAvailable", True) or (o.get("AvailableQuantity") or 0) <= 0:
            continue
        if melhor is None or preco < melhor["preco"]:
            lista = para_float(o.get("ListPrice"))
            melhor = {"preco": preco, "lista": lista if (lista and lista > preco) else None}
    return melhor


def _normalizar_produto_vtex(prod):
    """Transforma um produto VTEX em uma lista de produtos (um por SKU/variação disponível)."""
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
            continue  # sem estoque ou sem preço
        nome = nome_base
        if len(itens) > 1:
            nome = (it.get("nameComplete") or it.get("name") or nome_base).strip()
        if len(nome) < 3:
            continue
        saida.append({
            "id": str(it.get("itemId") or prod.get("productId") or link),
            "nome": nome,
            "marca": marca if isinstance(marca, str) else "",
            "preco": oferta["preco"],
            "preco_antigo": oferta["lista"],
            "pix": None,
            "link": link,
            "img": _url_imagem(it),
            "fonte": "ao vivo",
        })
    return saida


def _buscar_catalogo(termo):
    """Busca pela API de catálogo da VTEX. Retorna (produtos, erro)."""
    produtos, erro = [], None
    for pg in range(PAGINAS_MAXIMAS):
        params = {"ft": termo, "_from": pg * POR_PAGINA, "_to": pg * POR_PAGINA + POR_PAGINA - 1}
        dados, erro = _get_json(URL_CATALOGO, params)
        if dados is None:
            break
        if not isinstance(dados, list):
            erro = "Resposta inesperada do catálogo."
            break
        for prod in dados:
            produtos.extend(_normalizar_produto_vtex(prod))
        if len(dados) < POR_PAGINA:
            break
    return produtos, erro


def _buscar_inteligente(termo):
    """Plano B: busca inteligente da VTEX. Retorna (produtos, erro)."""
    produtos, erro = [], None
    for pg in range(1, PAGINAS_MAXIMAS + 1):
        params = {"query": termo, "page": pg, "count": 48, "locale": "pt-BR"}
        dados, erro = _get_json(URL_INTELIGENTE, params)
        if dados is None:
            break
        lista = dados.get("products") if isinstance(dados, dict) else None
        if not lista:
            break
        for prod in lista:
            produtos.extend(_normalizar_produto_vtex(prod))
        if len(lista) < 48:
            break
    return produtos, erro


@st.cache_data(ttl=600, show_spinner=False)
def buscar_drogaria(termo_usuario):
    """Retorna (produtos, erro, diagnostico)."""
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, {}

    erros, diag = [], {}
    brutos, erro = _buscar_catalogo(termo_usuario)
    diag["catalogo"] = {"itens": len(brutos), "erro": erro}
    if erro:
        erros.append(erro)
    if not brutos:
        brutos, erro = _buscar_inteligente(termo_usuario)
        diag["inteligente"] = {"itens": len(brutos), "erro": erro}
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

    erro_final = " | ".join(dict.fromkeys(erros)) if (not finais and erros) else None
    return finais, erro_final, diag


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
            💊 Preços Drogaria São Paulo
        </div>
    """, unsafe_allow_html=True)


def render_cliente(produtos, ordem):
    """Lista de produtos desenhada no navegador (os preços já vêm atualizados do servidor)."""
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
st.set_page_config(page_title="Preços Drogaria São Paulo", page_icon="💊", layout="wide")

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

st.markdown("<h6>💊 Preços Drogaria São Paulo</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()
ordem = "Menor preço unitário"

if termo:
    with st.spinner("🔍 Buscando na Drogaria São Paulo..."):
        produtos, erro, diag = buscar_drogaria(termo)

    if ordem == "Menor preço total":
        produtos = sorted(produtos, key=lambda x: x["preco"])
    else:
        produtos = sorted(produtos, key=lambda x: x["sort_val"])

    if erro:
        st.error(erro)
    elif not produtos:
        st.warning("Nenhum produto encontrado.")
    else:
        render_cliente(produtos, ordem)
