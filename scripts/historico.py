"""Gera historico.json e intradia.json: fechamentos diários de Londres, Nova York e do dólar e o
preço do Conilon do próprio app. intradia.json tem o gráfico do dia (5 em 5 min).

Preço do Conilon (pedido do usuário em 24/10/2026, valendo a partir de 26/10/2026; o Cepea não é mais
usado): cada dia começa no FECHAMENTO DO APP no dia anterior ("baseConilon"). O diferencial sobre
Londres sai do fechamento de Londres e do dólar do dia anterior:
    diferencial = base / (0,06 × dólar) − Londres
e o preço do dia é (Londres + diferencial) × 0,06 × dólar. De vez em quando o usuário passa um preço
para começar um dia e recalibrar (config.json → "inicios").
Desde 27/10/2026 (config "cccvDesde", pedido do usuário em 26/10): o dia começa no CCCV Tipo 7/8 (Centro do
Comércio de Café de Vitória, via Notícias Agrícolas) do dia anterior; sem ele, no fechamento do app
(e o dia é refeito quando o CCCV sair). Desde 27/10/2026 (config "cccvAcrescimo", pedido em 27/10): CCCV + R$ 10,00.

Roda no GitHub Actions antes de publicar o site (o celular não consegue buscar esses
dados direto). Os contratos seguem a mesma regra de troca automática do app (index.html):
um vencimento fica ativo até o dia 15 do mês anterior.

Uso: python scripts/historico.py <config.json> <saida.json>
"""
import asyncio
import datetime as dt
import json
import os
import random
import re
import string
import sys
import urllib.request

import websockets

DIAS = 10  # pregões guardados (o app mostra os últimos 7)
INTRA_INI, INTRA_FIM = 4 * 60, 18 * 60  # gráfico do dia: 04h às 18h (Brasília)

MERCADOS = {
    "londres": {"bolsa": "ICEEUR", "raiz": "RC", "meses": [1, 3, 5, 7, 9, 11]},
    "novaYork": {"bolsa": "ICEUS", "raiz": "KC", "meses": [3, 5, 7, 9, 12]},
}
CODIGOS = {1: "F", 3: "H", 5: "K", 7: "N", 9: "U", 11: "X", 12: "Z"}
BRT = dt.timezone(dt.timedelta(hours=-3))
SITE = "https://davidcaliman-maker.github.io/painel-cafe/"
CCCV_URL = "https://www.noticiasagricolas.com.br/cotacoes/cafe/cafe-conillon-disponivel-vitoria-es"


def contratos_ativos(mercado, hoje):
    """Vencimentos ainda ativos, do mais próximo ao mais distante."""
    ativos = []
    for ano in range(hoje.year, hoje.year + 3):
        for mes in mercado["meses"]:
            ano_troca, mes_troca = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
            if hoje < dt.date(ano_troca, mes_troca, 15):
                ativos.append(f'{mercado["raiz"]}{CODIGOS[mes]}{ano}')
    return ativos


def contrato_auto(mercado, posicao, hoje):
    """Devolve o vencimento da posição pedida (1 = primeiro)."""
    return contratos_ativos(mercado, hoje)[max(0, posicao - 1)]


def cotacoes_scanner(hoje):
    """Cotações atuais (mesma consulta que o app faz) para a reserva do app: cotacoes.json.

    Se o celular não conseguir buscar direto (ex.: falha de rede no 5G), o app usa este arquivo,
    publicado no próprio site. Inclui os 4 primeiros vencimentos de cada bolsa e o dólar.
    """
    def scan(mercado, tickers):
        corpo = json.dumps({"symbols": {"tickers": tickers},
                            "columns": ["close", "change", "time", "close[1]"]}).encode()
        req = urllib.request.Request(f"https://scanner.tradingview.com/{mercado}/scan", data=corpo,
                                     headers={"User-Agent": "Mozilla/5.0", "Content-Type": "text/plain"})
        with urllib.request.urlopen(req, timeout=30) as r:
            dados = json.load(r)
        return {x["s"]: {"close": x["d"][0], "change": x["d"][1], "time": x["d"][2], "prev": x["d"][3]}
                for x in dados.get("data", [])}

    futuros = [f'{MERCADOS[n]["bolsa"]}:{c}' for n in MERCADOS for c in contratos_ativos(MERCADOS[n], hoje)[:4]]
    cot = scan("futures", futuros)
    cot.update(scan("forex", ["FX_IDC:USDBRL"]))
    if "FX_IDC:USDBRL" not in cot or len(cot) < 3:
        raise RuntimeError(f"scanner incompleto: {sorted(cot)}")
    return cot


def escolher_contrato(cfg, nome, hoje):
    chave = "contratoLondres" if nome == "londres" else "contratoNovaYork"
    pos = "posicaoLondres" if nome == "londres" else "posicaoNovaYork"
    manual = str(cfg.get(chave, "auto")).strip().upper()
    if manual and manual != "AUTO":
        return manual
    return contrato_auto(MERCADOS[nome], int(cfg.get(pos, 1)), hoje)


def _msg(func, params):
    p = json.dumps({"m": func, "p": params}, separators=(",", ":"))
    return f"~m~{len(p)}~m~{p}"


async def barras(simbolo, resolucao, quantidade):
    """Barras do canal de gráficos do TradingView: lista de [tempo, abertura, máx, mín, fechamento, …].
    Desiste em 60 s: em 10/11/2026 o servidor só mandava "heartbeat" e a rodada ficou 2 h presa,
    travando as seguintes (gráfico HOJE parado)."""
    return await asyncio.wait_for(_barras(simbolo, resolucao, quantidade), 60)


async def _barras(simbolo, resolucao, quantidade):
    cs = "cs_" + "".join(random.choices(string.ascii_lowercase, k=12))
    async with websockets.connect(
        "wss://data.tradingview.com/socket.io/websocket",
        origin="https://www.tradingview.com",
        additional_headers={"User-Agent": "Mozilla/5.0"},
    ) as ws:
        await ws.send(_msg("set_auth_token", ["unauthorized_user_token"]))
        await ws.send(_msg("chart_create_session", [cs, ""]))
        await ws.send(_msg("resolve_symbol", [cs, "sym_1", '={"symbol":"%s","adjustment":"splits"}' % simbolo]))
        await ws.send(_msg("create_series", [cs, "s1", "s1", "sym_1", resolucao, quantidade, ""]))
        while True:
            bruto = await asyncio.wait_for(ws.recv(), 30)
            for parte in re.split(r"~m~\d+~m~", bruto):
                if parte.startswith("~h~"):  # heartbeat
                    await ws.send(f"~m~{len(parte)}~m~{parte}")
                    continue
                if not parte.startswith("{"):
                    continue
                d = json.loads(parte)
                if d.get("m") == "timescale_update":
                    return [b["v"] for b in d["p"][1]["s1"]["s"]]
                if d.get("m") in ("symbol_error", "series_error", "critical_error"):
                    raise RuntimeError(f"{simbolo}: {d}")


async def historico_diario(simbolo, barras_=DIAS + 5):
    """Fechamentos diários: {data ISO: fechamento}."""
    saida = {}
    for v in await barras(simbolo, "1D", barras_):
        # Barras do câmbio começam na noite anterior (UTC); +12h cai no dia do pregão.
        dia = dt.datetime.fromtimestamp(v[0] + 12 * 3600, dt.timezone.utc).date()
        saida[dia.isoformat()] = v[4]
    return saida


def por_minuto(lista, dia):
    """Barras de 5 min de um dia (horário de Brasília, 04h–18h): {minuto do dia: fechamento}."""
    saida = {}
    for v in lista:
        h = dt.datetime.fromtimestamp(v[0], BRT)
        m = h.hour * 60 + h.minute
        if h.date().isoformat() == dia and INTRA_INI <= m <= INTRA_FIM:
            saida[m] = v[4]
    return saida


def ultimo_ate(pontos, m):
    """Último valor com minuto <= m (ou None)."""
    antes = [k for k in pontos if k <= m]
    return pontos[max(antes)] if antes else None


def dolar_awesome():
    """Segunda fonte do dólar (AwesomeAPI): (cotação, variação no dia, quando em Brasília).

    Em 26/10/2026 o TradingView travou o dólar em 4,97 (fechamento de sexta) enquanto o dólar real
    subia 12%, a R$ 5,60; o app passou a conferir as duas fontes.
    """
    req = urllib.request.Request("https://economia.awesomeapi.com.br/json/last/USD-BRL",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        v = json.load(r)["USDBRL"]
    return float(v["bid"]), float(v["varBid"]), dt.datetime.fromtimestamp(int(v["timestamp"]), BRT)


def dolar_yahoo():
    """Terceira fonte do dólar (Yahoo Finanças, BRL=X): (cotação, variação no dia, quando em Brasília)."""
    req = urllib.request.Request("https://query1.finance.yahoo.com/v8/finance/chart/BRL=X?interval=5m&range=1d",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        res = json.load(r)["chart"]["result"][0]
    m = res["meta"]
    preco = float(m["regularMarketPrice"])
    # Barras de 5 min do dia (para o gráfico HOJE se o TradingView parar): {minuto em Brasília: fechamento}.
    fech = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    dolar_yahoo.serie = {}
    for t, v in zip(res.get("timestamp") or [], fech):
        if v is not None:
            h = dt.datetime.fromtimestamp(t, BRT)
            dolar_yahoo.serie[(h.date().isoformat(), h.hour * 60 + h.minute)] = float(v)
    return preco, preco - float(m["chartPreviousClose"]), dt.datetime.fromtimestamp(int(m["regularMarketTime"]), BRT)


async def gerar_intradia(dias, usd_diario, simbolos, usd_reserva=None):
    """Gráfico do dia (intradia.json): pontos de 5 em 5 min do último pregão de Londres.

    O Conilon do dia é a mesma estimativa do app (Londres × dólar) sobre a base do dia (fechamento
    do app no dia anterior ou o preço combinado pelo usuário). O dólar só vale
    "ao vivo" a partir das 9h; antes disso vale o fechamento anterior (como no app).
    """
    b_ldn = await barras(simbolos["londres"], "5", 400)
    b_ny = await barras(simbolos["novaYork"], "5", 400)
    b_usd = await barras("FX_IDC:USDBRL", "5", 400)
    dia = dt.datetime.fromtimestamp(b_ldn[-1][0], BRT).date().isoformat()
    # Londres em feriado (28/12/2026): o gráfico é o de hoje mesmo assim, sem pontos de Londres e com o
    # Conilon seguindo só o dólar. Fora do calendário, só depois das 9h (antes disso Londres pode não ter aberto).
    agora = dt.datetime.now(BRT)
    hoje_iso = agora.date().isoformat()
    do_dia = next((d for d in dias if d["data"] == hoje_iso), {})
    if dia < hoje_iso and "londres" in do_dia.get("fechadas", []) and (feriado_londres(hoje_iso) or agora.hour >= 9):
        dia = hoje_iso
    ldn, ny, usd = por_minuto(b_ldn, dia), por_minuto(b_ny, dia), por_minuto(b_usd, dia)
    if feriado(dia):  # feriado nacional: o dólar fica parado no último dia útil (sem pontos no dia)
        usd = {}
    # TradingView com o dólar travado: vale a série da segunda fonte (pontos de cada rodada).
    fonte_usd = None
    if usd_reserva and dia == dt.datetime.now(BRT).date().isoformat():
        usd, fonte_usd = dict(usd_reserva), "awesome"

    anteriores = [d for d in dias if d["data"] < dia]
    hoje = next((d for d in dias if d["data"] == dia), {})
    so_dolar = "londres" in hoje.get("fechadas", [])
    if not (ldn or so_dolar) or not anteriores or hoje.get("baseConilon") is None:
        raise RuntimeError(f"intradia sem dados suficientes para {dia}")
    ant, base = anteriores[-1], hoje["baseConilon"]
    dif = diferencial(base, ant)
    # Dólar do pregão anterior = o do histórico (o mesmo da base); o do TradingView pode estar errado
    # num dia em que ele parou (18/11/2026: 5,7778 × 5,8488 publicado).
    usd_ant = ant["usd"] if ant.get("usd") is not None else usd_diario[max(d for d in usd_diario if d < dia)]

    def usd_vigente(m):
        v = ultimo_ate(usd, m) if m >= 9 * 60 else None
        return usd_ant if v is None else v

    arred = lambda v: round(v * 10) / 10  # de 10 em 10 centavos, como no app
    if so_dolar:
        ldn_vigente = lambda m: ant["londres"]
    else:
        ldn_vigente = lambda m: ultimo_ate(ldn, m)
    inicio_ldn = min(ldn, default=0)
    minutos = sorted(set(ldn) | {m for m in usd if m >= 9 * 60 and m >= inicio_ldn})
    conilon = [[m, arred((ldn_vigente(m) + dif) * 0.06 * round(usd_vigente(m), 2))] for m in minutos]

    saida = {
        "data": dia,
        # "conilon" = fechamento do app no dia anterior (linha pontilhada); "base" = preço em que o dia
        # começou, contra o qual a variação do dia é medida (igual ao "conilon", salvo recalibração).
        "anterior": {"data": ant["data"], "base": arred(base),
                     "conilon": ant.get("fechamentoApp", arred(base)),
                     "londres": ant["londres"], "novaYork": ant["novaYork"], "usd": round(usd_ant, 4)},
        "fechamentoApp": hoje.get("fechamentoApp"),
        "series": {
            "conilon": conilon,
            "londres": [[m, v] for m, v in sorted(ldn.items())],
            "novaYork": [[m, v] for m, v in sorted(ny.items())],
            "usd": [[m, round(v, 4)] for m, v in sorted(usd.items()) if m >= 9 * 60],
        },
    }
    if fonte_usd:
        saida["usdFonte"] = fonte_usd
    return saida


FERIADOS_FIXOS = ["01-01", "04-21", "05-01", "09-07", "10-12", "11-02", "11-15", "11-20", "12-25"]


def pascoa_de(ano):
    """Domingo de Páscoa (algoritmo de Meeus/Jones/Butcher)."""
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes, dia = divmod(h + l - 7 * m + 114, 31)
    return dt.date(ano, mes, dia + 1)


def feriado(iso):
    """Feriado nacional (igual ao feriado() do index.html): fixos + Carnaval, Sexta Santa e Corpus Christi."""
    if iso[5:] in FERIADOS_FIXOS:
        return True
    pascoa = pascoa_de(int(iso[:4]))
    return any((pascoa + dt.timedelta(days=n)).isoformat() == iso for n in (-48, -47, -2, 60))


def feriado_londres(iso):
    """Feriados bancários da Inglaterra em dia de semana. Mesma lista do index.html (feriadoBolsa)."""
    d = dt.date.fromisoformat(iso)
    seg = lambda mes, ultima: next(x for x in (dt.date(d.year, mes, n) for n in (range(31, 24, -1) if ultima else range(1, 8)))
                                   if x.weekday() == 0)
    ano_novo = dt.date(d.year, 1, 1)
    while ano_novo.weekday() >= 5:
        ano_novo += dt.timedelta(days=1)
    natal = {4: (25, 28), 5: (27, 28), 6: (26, 27)}.get(dt.date(d.year, 12, 25).weekday(), (25, 26))
    p = pascoa_de(d.year)
    return d in [ano_novo, p - dt.timedelta(days=2), p + dt.timedelta(days=1), seg(5, False), seg(5, True), seg(8, True),
                 *(dt.date(d.year, 12, n) for n in natal)]


async def incluir_feriado_londres(ny, usd, simbolo_ny, hoje_iso):
    """Londres em feriado e câmbio aberto aqui: devolve {hoje} para montar_dias criar o dia de qualquer jeito.

    28/12/2026: a série diária de Nova York não trazia o pregão de hoje e, sem Londres, o dia não existia no
    histórico (gráfico HOJE preso em 24/12). Se falta N.York de hoje, usa a última barra de 5 min.
    """
    if not feriado_londres(hoje_iso) or feriado(hoje_iso) or hoje_iso not in usd:
        return set()
    if hoje_iso not in ny:
        try:
            b = por_minuto(await barras(simbolo_ny, "5", 400), hoje_iso)
            if b:
                ny[hoje_iso] = b[max(b)]
            print(f"Londres em feriado: N.York de hoje pelas barras de 5 min ({len(b)} barras, {ny.get(hoje_iso)})")
        except Exception as e:
            print(f"Londres em feriado: N.York de hoje indisponível ({e})")
    return {hoje_iso}


def montar_dias(ldn, ny, usd, extras=()):
    """Um dia para cada data em que Londres ou Nova York negociou.

    Bolsa fechada no dia (feriado no Reino Unido ou nos EUA) repete o último fechamento dela e
    fica listada em "fechadas". "extras" = dias que entram mesmo sem bolsa (incluir_feriado_londres). O dólar usa o último fechamento até o dia.
    """
    inicio = max(min(ldn), min(ny), min(usd))
    ultimo = lambda serie, data: serie[max(k for k in serie if k <= data)]
    dias = []
    for data in sorted(d for d in set(ldn) | set(ny) | set(extras) if d >= inicio):
        dia = {"data": data, "usd": ultimo(usd, data), "londres": ultimo(ldn, data), "novaYork": ultimo(ny, data)}
        fechadas = [nome for nome, serie in (("londres", ldn), ("novaYork", ny)) if data not in serie]
        if fechadas:
            dia["fechadas"] = fechadas
        dias.append(dia)
    return dias


def minuto_fechado(dia):
    """Minuto do dia (Brasília) em que o app considera o dia fechado: 30 min depois do fechamento do
    câmbio, às 17h de Nova York = 18h de Brasília no horário de verão dos EUA (2º domingo de março ao
    1º domingo de novembro) e 19h fora dele. Mesma regra do index.html (minutoFechado)."""
    def domingo(mes, n):
        d = dt.date(dia.year, mes, 1)
        return d + dt.timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1))
    verao = domingo(3, 2) <= dia < domingo(11, 1)
    return (18 if verao else 19) * 60 + 30


def diferencial(base, ant):
    """Diferencial sobre Londres que faz o preço valer "base" no fechamento do dia anterior "ant"."""
    return base / (0.06 * round(ant["usd"], 2)) - ant["londres"]


def cccv_conilon():
    """CCCV Tipo 7/8 (Vitória-ES), R$/saca, dos últimos pregões: {data ISO: valor}."""
    req = urllib.request.Request(CCCV_URL, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode("utf-8", "replace")
    valores = {}
    for bloco in html.split('<div class="cotacao">')[1:]:
        data = re.search(r"Fechamento:\s*(\d{2})/(\d{2})/(\d{4})", bloco)
        preco = re.search(r"<td>\s*Tipo 7/8[^<]*</td>\s*<td>\s*([\d.]+,\d+)\s*</td>", bloco)
        if data and preco:
            d, m, a = data.groups()
            valores[f"{a}-{m}-{d}"] = float(preco.group(1).replace(".", "").replace(",", "."))
    if not valores:
        raise RuntimeError("CCCV Tipo 7/8 não encontrado na página")
    return valores


MESES = {m: i for i, m in enumerate("JAN FEV MAR ABR MAI JUN JUL AGO SET OUT NOV DEZ".split(), 1)}


def cccv_site(html):
    """CCCV Tipo 7/8 na página inicial do próprio CCCV (www.cccv.org.br): (data ISO, valor).

    Desde 12/11/2026 o Notícias Agrícolas recusa o GitHub (403); o site do CCCV abre e mostra só o
    último pregão, em texto: "Arábica 17 NOV 2026 … Conilon 2026/2027 Bica corrida, tipo 7/8 … R$ 913,00".
    """
    texto = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    texto = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", texto))
    data = re.search(r"(\d{1,2}) (" + "|".join(MESES) + r") (\d{4})", texto, re.I)
    preco = re.search(r"Conilon.{0,200}?tipo 7/8.{0,200}?R\$ ?([\d.]+,\d{2})", texto, re.I)
    if not data or not preco:
        raise RuntimeError("CCCV Tipo 7/8 não encontrado no site do CCCV")
    d, m, a = int(data.group(1)), MESES[data.group(2).upper()], data.group(3)
    return f"{a}-{m:02d}-{d:02d}", float(preco.group(1).replace(".", "").replace(",", "."))


def cccv_do_site():
    req = urllib.request.Request("https://www.cccv.org.br/", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return cccv_site(r.read().decode("utf-8", "replace"))


def marcar_fechamentos(dias, inicios, publicados, agora, cccv_desde=None, cccv_acrescimo=0):
    """Base ("baseConilon") e fechamento do app ("fechamentoApp") de cada dia desde o 1º início combinado.

    Base do dia = preço combinado para o dia em "inicios" (o usuário recalibra de vez em quando); senão,
    desde "cccv_desde", o CCCV 7/8 do dia anterior ("cccv" no dia) + "cccv_acrescimo"; senão, o fechamento do app no dia anterior. O fechamento é a bolsa e o dólar de fechamento
    sobre essa base; hoje só tem fechamento depois que o dólar fechou (ver minuto_fechado).
    Dias que já passaram ficam como foram publicados ("publicados"): uma troca de contrato de
    Londres não muda os preços antigos. Dias anteriores ao 1º início (época do Cepea, até 23/10/2026)
    só repetem o que foi publicado.
    """
    hoje = agora.date().isoformat()
    dolar_fechou = agora.hour * 60 + agora.minute >= minuto_fechado(agora.date())
    desde = min(inicios) if inicios else hoje
    ant = None
    for d in dias:
        pub = publicados.get(d["data"], {})
        if d["data"] < desde or (d["data"] < hoje and pub.get("fechamentoApp") is not None):
            for k in ("baseConilon", "fechamentoApp"):
                if pub.get(k) is not None:
                    d[k] = pub[k]
        elif ant is not None:
            base = inicios.get(d["data"])
            if base is None and cccv_desde and d["data"] >= cccv_desde:
                base = ant["cccv"] + cccv_acrescimo if ant.get("cccv") is not None else None
            if base is None:
                base = ant.get("fechamentoApp")
            if base is not None:
                d["baseConilon"] = round(float(base), 2)
                if d["data"] < hoje or dolar_fechou:
                    dif = diferencial(d["baseConilon"], ant)
                    d["fechamentoApp"] = round((d["londres"] + dif) * 0.06 * round(d["usd"], 2) * 10) / 10
        ant = d

def publicado_anterior(nome="historico.json"):
    """Arquivo atualmente no ar (preços dos dias que já passaram; reserva se a bolsa estiver fora)."""
    try:
        with urllib.request.urlopen(SITE + nome, timeout=30) as r:
            return json.load(r)
    except Exception:
        return {}


async def main(caminho_config, caminho_saida):
    with open(caminho_config, encoding="utf-8") as f:
        cfg = json.load(f)
    hoje = dt.datetime.now(BRT).date()
    contratos = {nome: escolher_contrato(cfg, nome, hoje) for nome in MERCADOS}

    ldn = await historico_diario(f'{MERCADOS["londres"]["bolsa"]}:{contratos["londres"]}')
    ny = await historico_diario(f'{MERCADOS["novaYork"]["bolsa"]}:{contratos["novaYork"]}')
    usd = await historico_diario("FX_IDC:USDBRL")
    # Barra de um pregão que ainda não aconteceu (13/12/2026, domingo: o TradingView já trazia segunda 14/12).
    hoje_txt = hoje.isoformat()
    for serie in (ldn, ny, usd):
        for d in [d for d in serie if d > hoje_txt]:
            del serie[d]

    # Segunda fonte do dólar: se a AwesomeAPI (cotação de hoje, depois das 9h) discordar mais de
    # 0,5% do TradingView, vale ela para hoje. O dia fica marcado "usdFonte" e, depois que passa,
    # mantém o dólar publicado (o TradingView pode continuar errado para aquele dia).
    hoje_iso = hoje.isoformat()
    usd_aw = None
    tv = usd.get(hoje_iso)
    lidos = [f"TradingView {tv}"]
    # Feriado nacional (pedido 20/11/2026): o câmbio daqui não abre; o dólar de hoje = o do último dia útil.
    feriado_hoje = feriado(hoje_iso)
    if feriado_hoje:
        anteriores_usd = [d for d in usd if d < hoje_iso]
        if anteriores_usd:
            usd[hoje_iso] = usd[max(anteriores_usd)]
        tv = usd.get(hoje_iso)
        lidos.append(f"feriado nacional: dólar parado em {tv}")
    # TradingView parado: dia útil, já passou das 9h15 e nenhuma barra de 5 min do dólar depois das 9h.
    # 18/11/2026: às 10h50 nenhuma barra e o scanner repetia o fechamento de ontem (5,7778) com o Yahoo a 5,7982.
    agora = dt.datetime.now(BRT)
    tv_parado = False
    if not feriado_hoje and agora.weekday() < 5 and agora.hour * 60 + agora.minute >= 9 * 60 + 15:
        try:
            b_usd = por_minuto(await barras("FX_IDC:USDBRL", "5", 400), hoje_iso)
            tv_parado = not any(m >= 9 * 60 for m in b_usd)
        except Exception as e:
            lidos.append(f"barras do TradingView indisponíveis ({e})")
    if tv_parado:
        lidos.append("TradingView PARADO (sem barras depois das 9h)")
    fonte_aw = None
    for nome, fonte in (("AwesomeAPI", dolar_awesome), ("Yahoo", dolar_yahoo)):
        try:
            bid, _var, quando = fonte()
        except Exception as e:
            lidos.append(f"{nome} indisponível ({e})")
            continue
        lidos.append(f"{nome} {bid} às {quando:%d/%m %H:%M}")
        minuto = quando.hour * 60 + quando.minute
        # Só substitui se o TradingView não tem o dólar de hoje ou está parado (fora disso as outras
        # fontes atrasam mais que ele).
        if usd_aw is None and quando.date() == hoje and minuto >= 9 * 60 and (tv is None or tv_parado):
            usd_aw = (minuto, bid)
            usd[hoje_iso] = bid
            fonte_aw = nome
            lidos.append(f"usando {nome}")
    # Anotação na execução (aparece no GitHub): o que cada fonte do dólar mandou.
    print("::notice title=Dólar::" + "; ".join(lidos))

    anterior = publicado_anterior()
    # Preços combinados com o usuário para começar um dia ({data: preço}); o 1º (26/10/2026) é o
    # fechamento do app em 23/10, quando o Cepea deixou de ser usado.
    inicios = {i["data"]: float(i["preco"]) for i in cfg.get("inicios", [])}
    publicados = {d["data"]: d for d in anterior.get("dias", [])}
    extras = await incluir_feriado_londres(ny, usd, f'{MERCADOS["novaYork"]["bolsa"]}:{contratos["novaYork"]}', hoje_iso)
    # Dia já publicado com fechamento não some do histórico, mesmo que as séries diárias não o tragam depois.
    extras |= {d for d, v in publicados.items() if v.get("fechamentoApp") is not None and d < hoje_iso}
    dias = montar_dias(ldn, ny, usd, extras)
    for d in dias:
        pub = publicados.get(d["data"], {})
        if d["data"] == hoje_iso and usd_aw:
            d["usdFonte"] = (fonte_aw or "awesome").lower()
        elif d["data"] < hoje_iso and pub.get("usdFonte") and pub.get("usd") is not None:
            d["usd"], d["usdFonte"] = pub["usd"], pub["usdFonte"]
    # CCCV 7/8 de cada dia (a página tem os últimos ~10 pregões; os mais antigos vêm do publicado).
    cccv = {d["data"]: d["cccv"] for d in anterior.get("dias", []) if d.get("cccv") is not None}
    lidos = []
    try:
        na = cccv_conilon()
        cccv.update(na)
        lidos.append(f"Notícias Agrícolas {max(na)} {na[max(na)]}")
    except Exception as e:  # fora do ar: fica o site do CCCV, senão o último publicado
        lidos.append(f"Notícias Agrícolas indisponível ({e})")
    try:  # o próprio site do CCCV (só o último pregão) vale por cima
        dia_cccv, valor = cccv_do_site()
        cccv[dia_cccv] = valor
        lidos.append(f"site do CCCV {dia_cccv} {valor}")
    except Exception as e:
        lidos.append(f"site do CCCV indisponível ({e})")
    # Anotação na execução (aparece no GitHub): de onde veio o CCCV. Sem os dois, o dia começa no
    # fechamento do app até o CCCV voltar.
    print("::notice title=CCCV::" + "; ".join(lidos))
    for d in dias:
        if d["data"] in cccv:
            d["cccv"] = cccv[d["data"]]
    cccv_desde = cfg.get("cccvDesde")
    cccv_acrescimo = float(cfg.get("cccvAcrescimo", 0))
    marcar_fechamentos(dias, inicios, publicados, dt.datetime.now(BRT), cccv_desde, cccv_acrescimo)

    # Calibração = fechamento do app no último dia fechado, que é a base do próximo dia (salvo preço
    # combinado em "inicios", que o app também recebe).
    fechados = [d for d in dias if d.get("fechamentoApp") is not None]
    if not fechados:
        raise RuntimeError("nenhum dia com fechamento do app (histórico publicado indisponível?)")
    d = fechados[-1]
    # Base do próximo dia (sem preço combinado): o CCCV do último dia fechado, se já saiu; senão o fechamento.
    seguinte = dt.date.fromisoformat(d["data"]) + dt.timedelta(days=1)
    while seguinte.weekday() >= 5:
        seguinte += dt.timedelta(days=1)
    usa_cccv = cccv_desde and d.get("cccv") is not None and seguinte.isoformat() >= cccv_desde
    proxima = round(d["cccv"] + cccv_acrescimo, 2) if usa_cccv else d["fechamentoApp"]
    calibracao = {
        "data": d["data"],
        "precoConilon": d["fechamentoApp"],
        "londres": d["londres"],
        "usd": round(d["usd"], 2),  # o app também usa o dólar com 2 casas
        "contrato": contratos["londres"],
        "diferencialConilon": round(diferencial(proxima, d), 2),
        "inicios": [{"data": k, "preco": v} for k, v in sorted(inicios.items())],
        "cccvDesde": cccv_desde,
        "cccvAcrescimo": cccv_acrescimo,
        # Só para o alerta do APK já instalado (AlertaService.java lê estes nomes antigos): base do
        # próximo dia, sem ajuste. O app (index.html) não usa.
        "cepeaConilon": proxima,
        "ajusteConilonCepea": 0,
    }

    saida = {
        "geradoEm": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "contratos": contratos,
        "calibracao": calibracao,
        "dias": dias[-DIAS:],
    }
    # O app também troca o dólar do TradingView pela segunda fonte hoje: TradingView parado ou sem o dia
    # de hoje (19/11/2026, 9h20: "TradingView None", Yahoo 5,9023, e o app ainda mostrava o do TradingView).
    if (tv_parado or tv is None) and usd_aw:
        saida["dolarParado"] = hoje_iso
    with open(caminho_saida, "w", encoding="utf-8") as f:
        json.dump(saida, f, ensure_ascii=False, indent=1)
    print(f'{len(saida["dias"])} dias, contratos {contratos}, calibração {calibracao}')

    # Cotações prontas (reserva do app). Se falhar, o arquivo não é gerado e o workflow mantém
    # o publicado. Não entra no "mudou": republica junto com o histórico/gráfico do dia.
    try:
        cot = {"geradoEm": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
               "cotacoes": cotacoes_scanner(hoje)}
        with open(os.path.join(os.path.dirname(caminho_saida), "cotacoes.json"), "w", encoding="utf-8") as f:
            json.dump(cot, f, separators=(",", ":"))
        print(f'cotações de reserva: {len(cot["cotacoes"])} símbolos')
    except Exception as e:
        print(f"aviso: cotações de reserva indisponíveis ({e})")

    # Gráfico do dia. Se falhar, mantém o publicado (o app mostra o que tiver).
    caminho_intra = os.path.join(os.path.dirname(caminho_saida), "intradia.json")
    intra_anterior = publicado_anterior("intradia.json")
    usd_reserva = None
    if usd_aw:  # junta os pontos do dólar da segunda fonte das rodadas anteriores de hoje
        usd_reserva = {}
        if intra_anterior and intra_anterior.get("data") == hoje_iso and intra_anterior.get("usdFonte"):
            usd_reserva = {m: v for m, v in intra_anterior["series"]["usd"]}
        if fonte_aw == "Yahoo":  # o Yahoo já manda as barras de 5 min do dia
            usd_reserva.update({m: v for (d, m), v in getattr(dolar_yahoo, "serie", {}).items()
                                if d == hoje_iso and m >= 9 * 60})
        usd_reserva[usd_aw[0]] = usd_aw[1]
    try:
        simbolos = {nome: f'{MERCADOS[nome]["bolsa"]}:{contratos[nome]}' for nome in MERCADOS}
        intra = await gerar_intradia(dias, usd, simbolos, usd_reserva)
        print(f'intradia {intra["data"]}: ' + ", ".join(f"{k} {len(v)}" for k, v in intra["series"].items()))
    except Exception as e:
        print(f"aviso: gráfico do dia indisponível ({e}); mantendo o publicado")
        intra = intra_anterior
    if intra:
        with open(caminho_intra, "w", encoding="utf-8") as f:
            json.dump(intra, f, ensure_ascii=False, separators=(",", ":"))

    # Informa ao GitHub Actions se algo mudou em relação ao que está no ar (sem contar a hora
    # de geração): as execuções agendadas só republicam o site quando há dado novo.
    sem_hora = lambda h: {k: v for k, v in h.items() if k != "geradoEm"}
    mudou = sem_hora(saida) != sem_hora(anterior) or intra != intra_anterior
    print("mudou" if mudou else "sem mudança em relação ao publicado")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("mudou=" + ("true" if mudou else "false") + "\n")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
