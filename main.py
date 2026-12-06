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
from concurrent.futures import ThreadPoolExecutor

# --- CONFIGURAÇÕES E CONSTANTES ---
BASE_URL = "https://www.drogasil.com.br"
URL_BUSCA = BASE_URL + "/search?w={termo}&p={pagina}"
PAGINAS_MAXIMAS = 5
ALGOLIA_APP = "A7RGTHYMDQ"
ALGOLIA_KEY = "2136627307d7d5384f92cda9f7e5357c"  # chave pública de busca do site
ALGOLIA_URL = f"https://{ALGOLIA_APP.lower()}-dsn.algolia.net/1/indexes/*/queries"
# Nome do índice de produtos (confirme em Payload > View source; pode ser trocado na tela)
ALGOLIA_INDICES = ["drogasil-rd-product-index", "drogasil-rd-product-index_default"]
HITS_POR_PAGINA = 48
GQL_URL = BASE_URL + "/api/next/busca/graphql"
SKUS_POR_CONSULTA = 24
# Consulta idêntica à que o próprio site envia (copiada do HAR); o servidor rejeita consultas diferentes ("Invalid request")
GQL_QUERY = """query GetProductsBySkuList($skuList: [String!]!, $origin: String!, $hasVariants: Boolean!) {
  productsBySkuList(input: {skuList: $skuList, origin: $origin}) {
    sku
    name
    variant @include(if: $hasVariants) {
      numberOfVariants
      oldestSonSku
      variantTypes {
        label
        value
        __typename
      }
      __typename
    }
    liveComposition {
      livePrice {
        discountPercentage
        valueFrom
        valueTo
        lmpmQty
        lmpmValueTo
        updateAt
        type
        domain
        pixPrice {
          value
          discountPercentage
          msDiscountPercentage
          __typename
        }
        installments {
          installment
          value
          __typename
        }
        __typename
      }
      liveStock {
        qty
        __typename
      }
      __typename
    }
    campaign {
      campaigns {
        type
        results {
          entries {
            key
            value
            __typename
          }
          __typename
        }
        __typename
      }
      installmentFee {
        discountDomain
        installments {
          quantity
          value
          fee
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}"""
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


IMG_BASE = "https://product-data.raiadrogasil.io/images/"


def _url_imagem(v):
    """Converte vários formatos (URL, id numérico, 'id.webp', lista, dict) em URL de imagem."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return f"{IMG_BASE}{int(v)}.webp" if v >= 1000 else None
    if isinstance(v, str):
        v = v.strip()
        if v.startswith(("http://", "https://", "//")):
            return "https:" + v if v.startswith("//") else v
        if v.startswith("/"):
            return urljoin(BASE_URL, v)
        if re.fullmatch(r"\d{4,}", v):
            return f"{IMG_BASE}{v}.webp"
        if re.fullmatch(r"[\w\-]+\.(webp|jpg|jpeg|png)", v, re.I):
            return IMG_BASE + v
        return None
    if isinstance(v, list):
        for x in v:
            u = _url_imagem(x)
            if u:
                return u
        return None
    if isinstance(v, dict):
        for k in ["url", "src", "large", "medium", "small", "thumbnail", "id", "name", "file"]:
            if k in v:
                u = _url_imagem(v[k])
                if u:
                    return u
        for x in v.values():
            u = _url_imagem(x)
            if u:
                return u
    return None


def _varrer_imagem(obj):
    """Procura em qualquer lugar do produto um texto que aponte para as imagens da Raia Drogasil."""
    if isinstance(obj, str):
        return obj if "raiadrogasil.io/images" in obj else None
    if isinstance(obj, dict):
        for x in obj.values():
            u = _varrer_imagem(x)
            if u:
                return u
    if isinstance(obj, list):
        for x in obj:
            u = _varrer_imagem(x)
            if u:
                return u
    return None


def _extrair_imagem(d):
    chaves = [k for k in d if re.search(r"(image|img|thumb|foto|photo|picture|media)", str(k), re.I)]
    chaves.sort(key=lambda k: (str(k).lower() not in ("image", "images", "imageurl", "image_url"), str(k)))
    for k in chaves:
        u = _url_imagem(d[k])
        if u:
            return u
    u = _varrer_imagem(d)
    return u or DEFAULT_IMAGE_URL


def _campos_preco(obj, prefixo="", nivel=0, saida=None):
    """Lista campos com cara de preço/desconto (caminho -> valor) para diagnóstico."""
    if saida is None:
        saida = {}
    if nivel > 4:
        return saida
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).startswith("_highlight") or str(k).startswith("_snippet"):
                continue
            caminho = f"{prefixo}.{k}" if prefixo else str(k)
            if isinstance(v, (dict, list)):
                _campos_preco(v, caminho, nivel + 1, saida)
            elif re.search(r"(price|preco|valor|value|discount|desconto|pix|benef|promo|from|to)", str(k), re.I):
                saida[caminho] = v
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:5]):
            _campos_preco(v, f"{prefixo}[{i}]", nivel + 1, saida)
    return saida


def _normalizar_produto(d, exigir_link=True):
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
        if exigir_link:
            return None
        sku = _primeiro(d, ["sku", "id", "objectID"])
        link = f"{BASE_URL}/search?w={sku}" if sku else BASE_URL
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
        "campos_preco": _campos_preco(d),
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


def buscar_algolia(termo, indice):
    """Retorna (produtos, primeiro_hit_bruto, erro)."""
    headers = {
        "x-algolia-api-key": ALGOLIA_KEY,
        "x-algolia-application-id": ALGOLIA_APP,
        "Content-Type": "application/json",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
        "User-Agent": HEADERS["User-Agent"],
    }
    produtos, primeiro_hit, pagina, total_paginas = [], None, 0, 1
    while pagina < min(total_paginas, PAGINAS_MAXIMAS):
        corpo = {"requests": [{
            "indexName": indice,
            "params": f"query={quote_plus(termo)}&hitsPerPage={HITS_POR_PAGINA}&page={pagina}",
        }]}
        try:
            r = requests.post(ALGOLIA_URL, headers=headers, data=json.dumps(corpo), timeout=15)
        except requests.RequestException as e:
            return produtos, primeiro_hit, f"Falha de conexão com o Algolia: {e.__class__.__name__}"
        if r.status_code != 200:
            return produtos, primeiro_hit, f"Algolia respondeu {r.status_code} para o índice '{indice}': {r.text[:200]}"
        res = (r.json().get("results") or [{}])[0]
        if "hits" not in res:
            return produtos, primeiro_hit, f"Índice '{indice}' sem resultados: {res.get('message', str(res)[:200])}"
        total_paginas = res.get("nbPages", 1) or 1
        for h in res["hits"]:
            if primeiro_hit is None:
                primeiro_hit = h
            if h.get("isActive") is False or (h.get("status") and h.get("status") != "AVAILABLE"):
                continue
            p = _normalizar_produto(h, exigir_link=False)
            if p:
                p["raw"] = {k: v for k, v in h.items()
                            if k not in ("description", "productDescription", "_highlightResult")}
                produtos.append(p)
        pagina += 1
    return produtos, primeiro_hit, None


def _nova_sessao(termo):
    """Sessão que imita o Chrome (se curl_cffi estiver instalado) e já visita a busca para pegar cookies."""
    if cffi_requests is not None:
        sessao, transporte = cffi_requests.Session(impersonate="chrome"), "curl_cffi"
    else:
        sessao, transporte = requests.Session(), "requests"
        sessao.headers.update({"User-Agent": HEADERS["User-Agent"]})
    pagina = f"{BASE_URL}/search?w={quote_plus(termo)}&search-type=direct"
    status = None
    try:
        r = sessao.get(pagina, headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": HEADERS["Accept-Language"],
        }, timeout=20)
        status = r.status_code
    except Exception as e:
        status = e.__class__.__name__
    return sessao, transporte, pagina, status


def _consulta_gql(sessao, pagina, skus):
    """Retorna (lista_de_produtos | None, erro)."""
    corpo = {
        "operationName": "GetProductsBySkuList",
        "variables": {"skuList": [str(x) for x in skus], "origin": "search", "hasVariants": False},
        "query": GQL_QUERY,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Origin": BASE_URL,
        "Referer": pagina,
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "x-graphql-operation": "query-GetProductsBySkuList",
    }
    try:
        r = sessao.post(GQL_URL, headers=headers, data=json.dumps(corpo), timeout=20)
    except Exception as e:
        return None, f"conexão: {e.__class__.__name__}"
    if r.status_code != 200:
        return None, f"status {r.status_code}: {r.text[:150]}"
    try:
        j = r.json()
    except ValueError:
        return None, "resposta não é JSON"
    lista = (j.get("data") or {}).get("productsBySkuList")
    if lista is None:
        erros = j.get("errors") or []
        return None, (erros[0].get("message") if erros and isinstance(erros[0], dict) else str(j)[:200])
    return lista, None


def _ler_precos(lista, destino):
    for it in lista:
        if not isinstance(it, dict) or not it.get("sku"):
            continue
        comp = it.get("liveComposition") or {}
        lp = comp.get("livePrice") or {}
        estoque = comp.get("liveStock") or {}
        pix = lp.get("pixPrice")
        destino[str(it["sku"])] = {
            "valor_por": para_float(lp.get("valueTo")),
            "valor_de": para_float(lp.get("valueFrom")),
            "pix": para_float(pix.get("value")) if isinstance(pix, dict) else para_float(pix),
            "qtd": estoque.get("qty"),
        }


def _consulta_bisseccao(sessao, pagina, skus, precos, erros):
    """Consulta o lote; se o servidor recusar, divide ao meio para isolar o SKU que causa o erro."""
    lista, erro = _consulta_gql(sessao, pagina, skus)
    if lista is not None:
        _ler_precos(lista, precos)
        return
    if len(skus) == 1:
        erros.append(f"sku {skus[0]}: {erro}")
        return
    meio = len(skus) // 2
    _consulta_bisseccao(sessao, pagina, skus[:meio], precos, erros)
    _consulta_bisseccao(sessao, pagina, skus[meio:], precos, erros)


def buscar_precos_live(skus, termo="dipirona"):
    """Preço atual (livePrice) de cada SKU. Retorna (dict, info)."""
    precos, erros = {}, []
    skus = list(skus)
    sessao, transporte, pagina, status_pagina = _nova_sessao(termo)
    info = {"variante": f"GetProductsBySkuList via {transporte} (página: {status_pagina})", "erro": None}
    for i in range(0, len(skus), SKUS_POR_CONSULTA):
        _consulta_bisseccao(sessao, pagina, skus[i:i + SKUS_POR_CONSULTA], precos, erros)
    if skus and not precos:
        info["erro"] = f"[{transporte}] " + (erros[0] if erros else "A consulta não devolveu preços.")
    elif erros:
        info["erro"] = f"{len(erros)} sku(s) sem preço ao vivo (ex.: {erros[0][:100]})"
    return precos, info


@st.cache_data(ttl=600, show_spinner=False)
def buscar_drogasil(termo_usuario, indice_algolia=""):
    """Retorna (produtos, erro, diagnostico)."""
    palavras_chave = remover_acentos(termo_usuario).split()
    if not palavras_chave:
        return [], None, {}

    brutos, erros, diag = [], [], {"indice_usado": None, "primeiro_hit": None}
    indices = [indice_algolia] if indice_algolia else ALGOLIA_INDICES
    for ind in indices:
        prods, hit, erro = buscar_algolia(termo_usuario, ind)
        if erro:
            erros.append(erro)
        if prods:
            brutos, diag["indice_usado"], diag["primeiro_hit"] = prods, ind, hit
            break
        if hit and not diag["primeiro_hit"]:
            diag["primeiro_hit"], diag["indice_usado"] = hit, ind

    # Plano B: HTML da página (pode dar 403 fora do Brasil/nuvem)
    if not brutos:
        for t in gerar_formas_variantes(remover_acentos(termo_usuario)):
            for pg in range(1, 3):
                prods, erro = buscar_pagina_drogasil(t, pg)
                brutos.extend(prods)
                if erro:
                    erros.append(erro)
                    break

    vistos, candidatos = set(), []
    for p in brutos:
        if p["id"] in vistos:
            continue
        vistos.add(p["id"])
        texto = remover_acentos(f"{p['nome']} {p['marca']}")
        if all(k in texto for k in palavras_chave):
            candidatos.append(p)

    # Preço real (ao vivo). O preço do Algolia é só uma referência e pode estar errado.
    precos, info_live = buscar_precos_live([p["id"] for p in candidatos], termo_usuario)
    diag["live"] = info_live

    finais = []
    for p in candidatos:
        live = precos.get(p["id"])
        p["fonte"] = "referencia"
        if live and live["valor_por"]:
            if live["qtd"] == 0:
                continue  # sem estoque
            p["preco"] = live["valor_por"]
            p["preco_antigo"] = live["valor_de"] if (live["valor_de"] and live["valor_de"] > live["valor_por"]) else None
            p["pix"] = live["pix"]
            p["fonte"] = "ao vivo"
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
    if p.get("fonte") == "referencia":
        extra += "<div style='color:#c90; font-size:0.7em;'>⚠️ preço de referência</div>"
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
    st.markdown(f"<small>🔎 {len(produtos)} produto(s) encontrado(s).</small>", unsafe_allow_html=True)
    for p in produtos:
        render_item(p)
    st.markdown(f"""
        <div style="height:{FOOTER_HEIGHT}; display:flex; align-items:center; justify-content:center;
                    border-top:1px solid #333; margin-top:6px; color:gray; font-size:0.7rem;">
            💊 Preços Drogasil
        </div>
    """, unsafe_allow_html=True)


def render_cliente(produtos, ordem):
    """Lista de produtos desenhada no navegador, com preço ao vivo buscado pelo próprio celular."""
    dados = []
    for p in produtos:
        v, label = calcular_preco_unitario(p["nome"], 1.0)  # preço 1,00 => 1/quantidade
        q = (1.0 / v) if v else None
        suf = label.split("/")[-1] if label else ""
        marca = p["marca"] if (p["marca"] and remover_acentos(p["marca"]) not in remover_acentos(p["nome"])) else ""
        dados.append({"id": p["id"], "nome": p["nome"], "marca": marca, "preco": p["preco"],
                      "link": p["link"], "img": p["img"], "q": q, "suf": suf,
                      "de": None, "pix": None, "qtd": None, "vivo": False})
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
<div id="s" class="st">⏳ Buscando os preços atuais...</div>
<div id="l"></div>
<script>
const P=__DATA__, ORDEM=__ORDEM__, URL=__URL__, QUERY=__QUERY__;
const fmt=v=>'R$ '+v.toFixed(2).replace('.',',');
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function render(){
  const arr=P.filter(p=>p.qtd!==0);
  arr.forEach(p=>{p.sv=(ORDEM==='total'||!p.q)?p.preco:p.preco/p.q;});
  arr.sort((a,b)=>a.sv-b.sv);
  document.getElementById('l').innerHTML=arr.map(p=>{
    let preco='<div class="pr">'+fmt(p.preco)+'</div>';
    if(p.de&&p.de>p.preco){
      const d=Math.round(100*(p.de-p.preco)/p.de);
      preco='<div class="old">'+fmt(p.de)+'</div><div class="pr">'+fmt(p.preco)+' <span class="off">('+d+'% OFF)</span></div>';
    }
    let extra='';
    if(p.q) extra+='<div class="g">'+fmt(p.preco/p.q)+'/'+esc(p.suf)+'</div>';
    if(p.pix&&p.pix<p.preco) extra+='<div class="g">Pix: '+fmt(p.pix)+'</div>';
    if(!p.vivo) extra+='<div class="w">⚠️ preço de referência</div>';
    const m=p.marca?' <span class="g">('+esc(p.marca)+')</span>':'';
    return '<div class="it"><a href="'+esc(p.link)+'" target="_blank"><img loading="lazy" referrerpolicy="no-referrer" src="'+esc(p.img)+'"></a>'+
      '<div><a class="nm" href="'+esc(p.link)+'" target="_blank">'+esc(p.nome)+'</a>'+m+preco+extra+'</div></div>';
  }).join('');
}
async function live(){
  render();
  const mapa={}; P.forEach(p=>mapa[p.id]=p);
  let ok=0, erro='';
  for(let i=0;i<P.length;i+=12){
    const lote=P.slice(i,i+12).map(p=>p.id);
    try{
      const r=await fetch(URL,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({operationName:'GetProductsBySkuList',
          variables:{skuList:lote,origin:'search',hasVariants:false},query:QUERY})});
      if(!r.ok) throw new Error('status '+r.status);
      const j=await r.json();
      const lista=(j.data||{}).productsBySkuList;
      if(!lista) throw new Error(((j.errors||[])[0]||{}).message||'sem dados');
      lista.forEach(it=>{
        const p=mapa[String(it.sku)]; const c=it.liveComposition||{}; const lp=c.livePrice||{};
        if(p&&lp.valueTo){p.preco=lp.valueTo;p.de=lp.valueFrom;p.vivo=true;ok++;
          p.pix=lp.pixPrice?lp.pixPrice.value:null;p.qtd=(c.liveStock||{}).qty;}
      });
    }catch(e){erro=e.message||String(e);}
  }
  render();
  document.getElementById('s').textContent = ok
    ? '✅ Preços atuais carregados ('+ok+' de '+P.length+').'
    : '⚠️ Não consegui os preços atuais: '+erro;
}
live();
</script>
"""
    html = (modelo.replace("__DATA__", json.dumps(dados, ensure_ascii=False).replace("</", "<\\/"))
            .replace("__ORDEM__", json.dumps("total" if ordem == "Menor preço total" else "unit"))
            .replace("__URL__", json.dumps(GQL_URL))
            .replace("__QUERY__", json.dumps(GQL_QUERY)))
    components.html(html, height=720, scrolling=True)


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

with st.expander("⚙️ Avançado"):
    indice_manual = st.text_input("Nome do índice Algolia (opcional)", "").strip()

if termo:
    with st.spinner("🔍 Buscando na Drogasil..."):
        produtos, erro, diag = buscar_drogasil(termo, indice_manual)

    with st.expander("🔧 Detalhes da busca"):
        st.caption(f"Índice usado: {diag.get('indice_usado')}")
        live = diag.get("live", {})
        st.caption(f"Preço ao vivo: formato '{live.get('variante')}' | erro: {live.get('erro')}")
        sku_insp = st.text_input("SKU para inspecionar", "110532").strip()
        for p in produtos:
            if p["id"] == sku_insp:
                st.caption(f"{p['nome']} — preço usado: {moeda(p['preco'])}")
                texto_json = json.dumps(p.get("raw", {}), ensure_ascii=False, indent=2)
                js_texto = json.dumps(texto_json).replace("</", "<\\/")
                components.html(f"""
                    <button id="b" style="width:100%;padding:12px;font-size:16px;border:0;border-radius:8px;
                        background:#b71c2c;color:#fff;font-weight:bold;">📋 Copiar todo o JSON</button>
                    <div id="m" style="font-family:sans-serif;font-size:14px;color:#888;margin-top:6px;"></div>
                    <script>
                        const txt = {js_texto};
                        const b = document.getElementById('b'), m = document.getElementById('m');
                        b.onclick = async () => {{
                            try {{
                                await navigator.clipboard.writeText(txt);
                            }} catch (e) {{
                                const ta = document.createElement('textarea');
                                ta.value = txt; document.body.appendChild(ta);
                                ta.select(); document.execCommand('copy'); ta.remove();
                            }}
                            m.textContent = '✅ Copiado! Agora cole no chat.';
                        }};
                    </script>
                """, height=80)
                st.download_button("⬇️ Baixar como arquivo .json", texto_json,
                                   file_name=f"drogasil_{sku_insp}.json", mime="application/json")
                st.json(p.get("raw", {}), expanded=False)
                break
        else:
            st.caption("SKU não está nos resultados desta busca.")

    if ordem == "Menor preço total":
        produtos = sorted(produtos, key=lambda x: x["preco"])
    else:
        produtos = sorted(produtos, key=lambda x: x["sort_val"])

    erro_live = diag.get("live", {}).get("erro") if not any(p.get("fonte") == "ao vivo" for p in produtos) else None
    if erro:
        st.error(erro)
    elif not produtos:
        st.warning("Nenhum produto encontrado.")
    elif erro_live:
        st.caption(f"🔎 {len(produtos)} produto(s). O servidor não conseguiu os preços ({erro_live[:120]}); buscando pelo seu navegador...")
        render_cliente(produtos, ordem)
    else:
        render_lista(produtos)
