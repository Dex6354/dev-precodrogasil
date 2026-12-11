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
BASE_URL = "https://www.farmelhor.com.br"
# A Farmelhor roda na plataforma Linx Commerce (não tem API pública de catálogo),
# então lemos o HTML da página de busca. O código tenta estes endereços em ordem.
URLS_BUSCA = [
    BASE_URL + "/busca?q={termo}",
    BASE_URL + "/busca?t={termo}",
    BASE_URL + "/busca/{termo}",
    BASE_URL + "/search?q={termo}",
]
PARAM_PAGINA = "pagina"
PAGINAS_MAXIMAS = 5
DEFAULT_IMAGE_URL = "https://rawcdn.githack.com/gymbr/precosmercados/main/sem-imagem.png"
FOOTER_HEIGHT = "56px"

# links de produto da Linx Commerce terminam assim: /nome-do-produto-p44608-p9349
RE_LINK_PRODUTO = re.compile(r"-p(\d+)-p\d+/?(?:[?#].*)?$")
RE_PRECO = re.compile(r"R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})")
RE_DE_POR = re.compile(
    r"De\s*R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}).{0,40}?Por\s*R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})",
    re.I | re.S)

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


# --- EXTRAÇÃO DE PRODUTOS DA FARMELHOR (HTML da busca) ---
def _get_html(url):
    """GET que imita o Chrome (se curl_cffi estiver instalado). Retorna (html | None, erro)."""
    try:
        if cffi_requests is not None:
            r = cffi_requests.get(url, headers=HEADERS, impersonate="chrome", timeout=20)
        else:
            r = requests.get(url, headers=HEADERS, timeout=20)
    except Exception as e:
        return None, f"Falha de conexão com a Farmelhor: {e.__class__.__name__}"
    if r.status_code != 200:
        return None, f"A Farmelhor respondeu com status {r.status_code}."
    return r.text, None


def _codigo(href):
    m = RE_LINK_PRODUTO.search(href or "")
    return f"p{m.group(1)}" if m else None


def _url_imagem(card):
    for img in card.find_all("img"):
        for attr in ("data-src", "data-original", "data-lazy", "src"):
            u = img.get(attr)
            if not u and attr == "src":
                u = (img.get("srcset") or "").split(" ")[0]
            if not isinstance(u, str) or not u or u.startswith("data:"):
                continue
            if u.lower().endswith(".svg") or "placeholder" in u.lower() or "loading" in u.lower():
                continue
            return urljoin(BASE_URL, u)
    return DEFAULT_IMAGE_URL


def _cartao_do_link(a):
    """Sobe na árvore HTML até o maior bloco que ainda contém só UM produto."""
    node = a
    for _ in range(6):
        pai = node.parent
        if pai is None or pai.name in ("body", "html", "main"):
            break
        codigos = {_codigo(x.get("href")) for x in pai.find_all("a", href=RE_LINK_PRODUTO)}
        codigos.discard(None)
        if len(codigos) > 1 or len(pai.get_text(" ", strip=True)) > 1500:
            break
        node = pai
    return node


def _produtos_do_html(html):
    soup = BeautifulSoup(html, "html.parser")
    achados, vistos = [], set()
    for a in soup.find_all("a", href=RE_LINK_PRODUTO):
        cod = _codigo(a.get("href"))
        if not cod or cod in vistos:
            continue
        card = _cartao_do_link(a)
        texto = card.get_text(" ", strip=True)
        if "R$" not in texto:
            continue  # link sem preço (menu, rodapé, etc.)

        # nome
        nome = (a.get("title") or "").strip()
        if len(nome) < 3:
            for tag in card.find_all(["h1", "h2", "h3", "h4"]):
                nome = tag.get_text(" ", strip=True)
                if len(nome) >= 3:
                    break
        if len(nome) < 3:
            nome = a.get_text(" ", strip=True)
        if len(nome) < 3:
            continue

        # indisponível
        if re.search(r"indispon[ií]vel|esgotad", texto, re.I):
            continue

        # preço (De/Por ou preço único)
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

        vistos.add(cod)
        achados.append({
            "id": cod,
            "nome": nome,
            "marca": "",
            "preco": preco,
            "preco_antigo": antigo,
            "pix": None,
            "link": urljoin(BASE_URL, a.get("href")),
            "img": _url_imagem(card),
            "fonte": "ao vivo",
        })
    return achados


def _buscar_site(termo):
    """Testa os endereços de busca; no que funcionar, percorre as páginas. Retorna (produtos, erro, url_usada)."""
    t = quote_plus(termo)
    ultimo_erro, usada = None, None
    for modelo in URLS_BUSCA:
        url = modelo.format(termo=t)
        html, erro = _get_html(url)
        if html is None:
            ultimo_erro = erro
            continue
        produtos = _produtos_do_html(html)
        if not produtos:
            continue
        usada = modelo
        vistos = {p["id"] for p in produtos}
        for pg in range(2, PAGINAS_MAXIMAS + 1):
            sep = "&" if "?" in url else "?"
            html, erro = _get_html(f"{url}{sep}{PARAM_PAGINA}={pg}")
            if html is None:
                break
            novos = [p for p in _produtos_do_html(html) if p["id"] not in vistos]
            if not novos:
                break
            vistos.update(p["id"] for p in novos)
            produtos.extend(novos)
        return produtos, None, usada
    return [], ultimo_erro, usada


@st.cache_data(ttl=600, show_spinner=False)
def buscar_farmelhor(termo_usuario):
    """Retorna (produtos, erro, diagnostico)."""
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, {}

    brutos, erro, usada = _buscar_site(termo_usuario)
    diag = {"url_busca": usada, "itens_brutos": len(brutos), "erro": erro}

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

    erro_final = erro if (not finais and erro) else None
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
            💊 Preços Farmelhor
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
st.set_page_config(page_title="Preços Farmelhor", page_icon="💊", layout="wide")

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

st.markdown("<h6>💊 Preços Farmelhor</h6>", unsafe_allow_html=True)
termo = st.text_input("🔎 Digite o nome do produto:", "Dipirona").strip()
ordem = "Menor preço unitário"

if termo:
    with st.spinner("🔍 Buscando na Farmelhor..."):
        produtos, erro, diag = buscar_farmelhor(termo)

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
