import logging
import os
import smtplib
import ssl
import sys
import urllib.parse
from datetime import datetime, timedelta
from email.message import EmailMessage
import numpy as np
import pandas as pd
from anthropic import Anthropic
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

BASE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE, ".env"))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(BASE, "abastecimento.log"), encoding="utf-8")],
)
log = logging.getLogger("abastecimento")


def env(chave, padrao=""):
    return (os.getenv(chave) or padrao).strip()


EXCLUIR = [x.strip().upper() for x in env("COMBUSTIVEIS_EXCLUIDOS", "ARLA").split(",") if x.strip()]
LINHA = "=" * 60
MIN_KM = float(env("MIN_KM_COMPARACAO", "100"))
VARIACAO = float(env("VARIACAO_MIN_PERCENTUAL", "5"))


def num(v, c=2):
    return "n/d" if pd.isna(v) else f"{v:,.{c}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def brl(v):
    return "n/d" if pd.isna(v) else f"R$ {num(v)}"


def div(a, b):
    return a / b if pd.notna(b) and b > 0 else np.nan


def engine():
    if env("DB_USERNAME") and env("DB_PASSWORD"):
        pwd = "{" + env("DB_PASSWORD").replace("}", "}}") + "}"
        auth = f"UID={env('DB_USERNAME')};PWD={pwd};"
    else:
        auth = "Trusted_Connection=yes;"
    cs = (f"DRIVER={env('DB_DRIVER', '{ODBC Driver 18 for SQL Server}')};SERVER={env('DB_SERVER')};"
          f"DATABASE={env('DB_DATABASE')};{auth}TrustServerCertificate=yes;")
    return create_engine("mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(cs))


def tratar(df):
    cols_num = ["LITROS", "ULT_KM", "KM_ATUAL", "VALOR_EMISSAO", "KM_RODADO", "MEDIA_REALIZADA", "MEDIA_ESPERADA"]
    for c in cols_num:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    tipo = df["TIPO_COMBUSTIVEL"].fillna("").astype(str).str.upper()
    df = df[~tipo.apply(lambda t: any(x in t for x in EXCLUIR))].copy()
    for c in ("FILIAL", "MOTORISTA", "NOME_FORNECEDOR"):
        df[c] = df[c].fillna("N/D")

    df["ERRO_HODO"] = (df["KM_ATUAL"] <= df["ULT_KM"]) | df["KM_ATUAL"].isna() | df["ULT_KM"].isna()
    km = df["KM_RODADO"].where(df["KM_RODADO"] > 0, df["KM_ATUAL"] - df["ULT_KM"])
    df["KM_RODADO"] = km.where((km > 0) & (~df["ERRO_HODO"]))
    ok = df["KM_RODADO"].notna()
    df["LITROS_OK"] = df["LITROS"].where(ok)
    df["VALOR_OK"] = df["VALOR_EMISSAO"].where(ok)

    media = df["KM_RODADO"] / df["LITROS"].where(df["LITROS"] > 0)
    df["MEDIA_REALIZADA"] = df["MEDIA_REALIZADA"].where(df["MEDIA_REALIZADA"] > 0, media).round(2)
    df["CUSTO_POR_KM"] = (df["VALOR_EMISSAO"] / df["KM_RODADO"]).round(2)

    meta = df["MEDIA_ESPERADA"].where(df["MEDIA_ESPERADA"] > 0)
    df["DIAGNOSTICO"] = np.select(
        [df["ERRO_HODO"], meta.isna(), df["MEDIA_REALIZADA"].isna(),
         df["MEDIA_REALIZADA"] < meta * 0.85, df["MEDIA_REALIZADA"] < meta],
        ["ERRO HODOMETRO", "SEM META", "SEM KM/LITROS VALIDOS", "CRITICO (>15% ABAIXO)", "ABAIXO DA META"],
        default="NORMAL",
    )
    return df


def resumir(df, chave):
    g = df.groupby(chave)
    r = g.agg(ABASTECIMENTOS=("LITROS", "size"), LITROS=("LITROS", "sum"), KM=("KM_RODADO", "sum"),
              VALOR=("VALOR_EMISSAO", "sum"), _L=("LITROS_OK", "sum"), _V=("VALOR_OK", "sum"))
    r["KM_L"] = r["KM"] / r["_L"].where(r["_L"] > 0)
    r["CUSTO_KM"] = r["_V"] / r["KM"].where(r["KM"] > 0)
    r["PRECO_LITRO"] = r["VALOR"] / r["LITROS"].where(r["LITROS"] > 0)

    if chave == "PLACA":
        r["MODELO"], r["FILIAL"] = g["MODELO"].first(), g["FILIAL"].last()
        r["META"] = df["MEDIA_ESPERADA"].where(df["MEDIA_ESPERADA"] > 0).groupby(df[chave]).mean()
        r["ERROS_HODOMETRO"] = g["ERRO_HODO"].sum().astype(int)
        meta = r["META"].where(r["META"] > 0)
        r["VS_META_%"] = (r["KM_L"] / meta - 1) * 100
        r["DIAGNOSTICO"] = np.select(
            [r["KM_L"].isna(), meta.isna(), r["KM_L"] < meta * 0.85, r["KM_L"] < meta],
            ["SEM DADOS", "SEM META", "CRITICO (>15% ABAIXO)", "ABAIXO DA META"],
            default="DENTRO DA META",
        )
    return r.drop(columns=["_L", "_V"]).round(2).sort_values("KM", ascending=False).reset_index()


def kpis(df):
    km = df["KM_RODADO"].sum()
    return div(km, df["LITROS_OK"].sum()), div(df["VALOR_OK"].sum(), km)


def comparar(atual, ant):
    cols = ["PLACA", "KM", "KM_L", "CUSTO_KM", "DIAGNOSTICO"]
    c = atual[["PLACA", "MODELO"] + cols[1:]].merge(ant[cols], on="PLACA", how="left", suffixes=("", "_ANT"))
    c["VAR_KM_L_%"] = (c["KM_L"] / c["KM_L_ANT"].where(c["KM_L_ANT"] > 0) - 1) * 100
    c["VAR_CUSTO_KM_%"] = (c["CUSTO_KM"] / c["CUSTO_KM_ANT"].where(c["CUSTO_KM_ANT"] > 0) - 1) * 100
    return c.round(2)


def observacoes(atual_df, ant_df, veic, comp):
    def lista(d, fmt):
        return [fmt(r) for _, r in d.iterrows()] or ["- Nenhum."]

    def comp_fmt(r):
        return (f"- {r['PLACA']} ({r['MODELO']}): {num(r['KM_L_ANT'])} → {num(r['KM_L'])} km/L "
                f"({num(r['VAR_KM_L_%'], 1)}%) | custo/km {brl(r['CUSTO_KM_ANT'])} → {brl(r['CUSTO_KM'])}")

    def meta_fmt(r):
        return (f"- {r['PLACA']} ({r['MODELO']}): {num(r['KM_L'])} km/L vs meta {num(r['META'])} "
                f"({num(r['VS_META_%'], 1)}%) | {num(r['KM'], 0)} km")

    L = ["4. OBSERVAÇÕES (comparado com o mês anterior)"]
    kl, ck = kpis(atual_df)
    if ant_df.empty:
        L += ["- Sem dados do mês anterior para comparar."]
        ant_ok = False
    else:
        kl0, ck0 = kpis(ant_df)
        var_kl = (kl / kl0 - 1) * 100 if pd.notna(kl0) and kl0 > 0 else np.nan
        var_ck = (ck / ck0 - 1) * 100 if pd.notna(ck0) and ck0 > 0 else np.nan
        L += [f"- Frota: {num(kl0)} → {num(kl)} km/L ({num(var_kl, 1)}%) | "
              f"custo/km {brl(ck0)} → {brl(ck)} ({num(var_ck, 1)}%)"]
        ant_ok = True

    L += ["", "FICAR DE OLHO"]
    crit = veic[veic["DIAGNOSTICO"].str.startswith("CRITICO")].sort_values("VS_META_%")
    L.append("Críticos (mais de 15% abaixo da meta):")
    L += lista(crit, meta_fmt)
    abaixo = veic[veic["DIAGNOSTICO"] == "ABAIXO DA META"].sort_values("VS_META_%")
    L.append("Abaixo da meta:")
    L += lista(abaixo, meta_fmt)
    _, ck_frota = kpis(atual_df)
    caros = veic[(veic["KM"] >= MIN_KM) & (veic["CUSTO_KM"] > ck_frota * 1.15)].sort_values("CUSTO_KM", ascending=False)
    L.append(f"Custo por km mais de 15% acima da média da frota ({brl(ck_frota)}):")
    L += lista(caros, lambda r: f"- {r['PLACA']} ({r['MODELO']}): {brl(r['CUSTO_KM'])}/km | {num(r['KM_L'])} km/L")

    if ant_ok:
        ruim = lambda d: d.fillna("").str.startswith(("CRITICO", "ABAIXO"))
        persist = comp[ruim(comp["DIAGNOSTICO"]) & ruim(comp["DIAGNOSTICO_ANT"])]
        L.append("Abaixo da meta ou críticos nos dois meses seguidos:")
        L += lista(persist, lambda r: f"- {r['PLACA']} ({r['MODELO']}): {r['DIAGNOSTICO_ANT']} → {r['DIAGNOSTICO']}")

        elig = comp[(comp["KM"] >= MIN_KM) & (comp["KM_ANT"] >= MIN_KM) & comp["VAR_KM_L_%"].notna()]
        pior = elig[elig["VAR_KM_L_%"] <= -VARIACAO].sort_values("VAR_KM_L_%")
        melhor = elig[elig["VAR_KM_L_%"] >= VARIACAO].sort_values("VAR_KM_L_%", ascending=False)
        L += ["", f"PIOROU (km/L caiu {num(VARIACAO, 0)}% ou mais)"] + lista(pior, comp_fmt)
        L += ["", f"MELHOROU (km/L subiu {num(VARIACAO, 0)}% ou mais)"] + lista(melhor, comp_fmt)
        L += ["", f"(comparação só entre veículos com pelo menos {num(MIN_KM, 0)} km nos dois meses)"]
    return "\n".join(L)


def relatorio(df, veic, periodo, obs=""):
    km = veic["KM"].sum()
    L = ["RELATÓRIO MENSAL DE FROTA — COMBUSTÍVEL", f"Período: {periodo}", LINHA, "",
         "1. RESUMO",
         f"- Veículos: {len(veic)} | Abastecimentos: {len(df)}",
         f"- KM rodados: {num(km, 0)} km | Litros: {num(veic['LITROS'].sum(), 0)} L",
         f"- Gasto: {brl(veic['VALOR'].sum())}",
         f"- Média da frota: {num(div(km, df['LITROS_OK'].sum()))} km/L",
         f"- Custo por km rodado: {brl(div(df['VALOR_OK'].sum(), km))}", "", "2. SITUAÇÃO VS META"]
    cont = veic["DIAGNOSTICO"].value_counts()
    for rot in ("DENTRO DA META", "ABAIXO DA META", "CRITICO (>15% ABAIXO)"):
        L.append(f"- {rot.capitalize().replace('Critico', 'Crítico')}: {int(cont.get(rot, 0))}")
    L.append(f"- Sem meta cadastrada: {int(cont.get('SEM META', 0))}")
    L.append(f"- Sem dados suficientes de km/litros: {int(cont.get('SEM DADOS', 0))}")

    crit = veic[veic["DIAGNOSTICO"].str.startswith("CRITICO")].sort_values("VS_META_%")
    L += ["", "3. VEÍCULOS CRÍTICOS"]
    if crit.empty:
        L.append("- Nenhum neste mês.")
    for _, r in crit.iterrows():
        L.append(f"- {r['PLACA']} ({r['MODELO']}): {num(r['KM_L'])} km/L vs meta {num(r['META'])} "
                 f"({num(r['VS_META_%'], 1)}%) | {num(r['KM'], 0)} km | {brl(r['CUSTO_KM'])}/km")

    erros = df[df["ERRO_HODO"]]["PLACA"].value_counts()
    sem_km = int((df["KM_RODADO"].isna() & ~df["ERRO_HODO"]).sum())
    if obs:
        L += ["", obs]
    L += ["", "5. QUALIDADE DOS DADOS"]
    if erros.empty and not sem_km:
        L.append("- Nenhuma inconsistência.")
    if not erros.empty:
        L.append(f"- {int(erros.sum())} erro(s) de hodômetro: " + ", ".join(f"{p} ({n})" for p, n in erros.items()))
    if sem_km:
        L.append(f"- {sem_km} abastecimento(s) sem KM válido (fora do km/L e custo/km)")
    return "\n".join(L)


def analise_ia(base, periodo):
    chave = env("ANTHROPIC_API_KEY")
    if not chave:
        return None
    prompt = (
        f"Você é um analista sênior de frotas. Abaixo está o relatório mensal ({periodo}); os números estão corretos, "
        f"não recalcule nem invente dados.\n\n{base}\n\n"
        "Escreva só a seção '6. ANÁLISE E RECOMENDAÇÕES': um parágrafo de até 4 linhas com a leitura geral e "
        "3 a 5 recomendações práticas e priorizadas, cada uma começando com '- ' e citando a placa ou dado que a justifica. "
        "Texto simples, sem markdown. Causas prováveis devem ser indicadas como hipótese a verificar."
    )
    try:
        r = Anthropic(api_key=chave, timeout=60).messages.create(
            model="claude-sonnet-4-6", max_tokens=900, messages=[{"role": "user", "content": prompt}])
        return r.content[0].text.strip().replace("**", "")
    except Exception:
        log.exception("Falha na análise via Claude")
        return None


def salvar_excel(caminho, texto, abas):
    with pd.ExcelWriter(
        caminho,
        engine="xlsxwriter",
        datetime_format="dd/mm/yyyy",
        date_format="dd/mm/yyyy",
    ) as w:
        wb = w.book
        fmt_data = wb.add_format({"num_format": "dd/mm/yyyy"})
        fmt_input = wb.add_format({"num_format": "dd/mm/yyyy", "bg_color": "#FFF2CC", "border": 1})
        fmt_titulo = wb.add_format({"bold": True, "font_size": 12, "bg_color": "#D9E1F2", "border": 1})
        fmt_header = wb.add_format({"bold": True, "bg_color": "#D9E1F2", "border": 1})
        fmt_sec = wb.add_format({"bold": True, "bg_color": "#EDEDED"})
        fmt_label = wb.add_format({"bold": True})
        fmt_num = wb.add_format({"num_format": "#,##0.00"})
        fmt_int = wb.add_format({"num_format": "#,##0"})
        fmt_brl = wb.add_format({"num_format": "R$ #,##0.00"})

        df_base = abas["base_ano"]
        col_letra = lambda c: chr(65 + df_base.columns.get_loc(c))
        n = max(len(df_base) + 1, 2)

        # Referências fixas da aba 'base_ano'
        c_data = f"'base_ano'!${col_letra('DATA')}$2:${col_letra('DATA')}${n}"
        c_mes = f"'base_ano'!${col_letra('MES')}$2:${col_letra('MES')}${n}"
        c_placa = f"'base_ano'!${col_letra('PLACA')}$2:${col_letra('PLACA')}${n}"
        c_modelo = f"'base_ano'!${col_letra('MODELO')}$2:${col_letra('MODELO')}${n}"
        c_filial = f"'base_ano'!${col_letra('FILIAL')}$2:${col_letra('FILIAL')}${n}"
        c_mot = f"'base_ano'!${col_letra('MOTORISTA')}$2:${col_letra('MOTORISTA')}${n}"
        c_posto = f"'base_ano'!${col_letra('NOME_FORNECEDOR')}$2:${col_letra('NOME_FORNECEDOR')}${n}"
        c_litros = f"'base_ano'!${col_letra('LITROS')}$2:${col_letra('LITROS')}${n}"
        c_km = f"'base_ano'!${col_letra('KM_RODADO')}$2:${col_letra('KM_RODADO')}${n}"
        c_valor = f"'base_ano'!${col_letra('VALOR_EMISSAO')}$2:${col_letra('VALOR_EMISSAO')}${n}"
        c_media = f"'base_ano'!${col_letra('MEDIA_REALIZADA')}$2:${col_letra('MEDIA_REALIZADA')}${n}"
        c_meta = f"'base_ano'!${col_letra('MEDIA_ESPERADA')}$2:${col_letra('MEDIA_ESPERADA')}${n}"
        c_diag = f"'base_ano'!${col_letra('DIAGNOSTICO')}$2:${col_letra('DIAGNOSTICO')}${n}"

        # Critério global ligado às células B2 e B3 da aba 'Relatorio'
        b2 = "Relatorio!$B$2"
        b3 = "Relatorio!$B$3"
        crit_global = f'{c_data},">="&{b2},{c_data},"<="&{b3}'
        tem_datas = f'IF(OR({b2}="",{b3}=""),"",'

        # =====================================================================
        # 1) ABA 'base_ano' (fonte bruta do ano inteiro)
        # =====================================================================
        df_base.to_excel(w, sheet_name="base_ano", index=False)
        ws_base = w.sheets["base_ano"]
        ws_base.freeze_panes(1, 0)
        ws_base.autofilter(0, 0, max(len(df_base), 1), max(len(df_base.columns) - 1, 0))
        ws_base.set_column(0, max(len(df_base.columns) - 1, 0), 16)
        for i, col in enumerate(df_base.columns):
            if col in ("DATA", "DATA_TRANSACAO"):
                ws_base.set_column(i, i, 14, fmt_data)

        # Função auxiliar para criar abas de resumo 100% dinâmicas
        def criar_aba_resumo(nome_aba, titulo_chave, valores_chave, ref_coluna, is_data=False):
            ws = wb.add_worksheet(nome_aba)
            ws.freeze_panes(1, 0)
            headers = [titulo_chave, "ABASTECIMENTOS", "LITROS", "KM", "VALOR", "KM_L", "CUSTO_KM", "PRECO_LITRO"]
            for c_idx, h in enumerate(headers):
                ws.write(0, c_idx, h, fmt_header)

            for r_idx, val in enumerate(valores_chave, start=1):
                excel_row = r_idx + 1
                if is_data:
                    ws.write_datetime(r_idx, 0, pd.to_datetime(val), fmt_data)
                else:
                    ws.write(r_idx, 0, val)

                crit = f'{crit_global},{ref_coluna},A{excel_row}'
                ws.write_formula(r_idx, 1, f"={tem_datas}COUNTIFS({crit}))", fmt_int)
                ws.write_formula(r_idx, 2, f"={tem_datas}SUMIFS({c_litros},{crit}))", fmt_num)
                ws.write_formula(r_idx, 3, f"={tem_datas}SUMIFS({c_km},{crit}))", fmt_num)
                ws.write_formula(r_idx, 4, f"={tem_datas}SUMIFS({c_valor},{crit}))", fmt_brl)
                ws.write_formula(r_idx, 5, f"={tem_datas}IFERROR(D{excel_row}/C{excel_row},0))", fmt_num)
                ws.write_formula(r_idx, 6, f"={tem_datas}IFERROR(E{excel_row}/D{excel_row},0))", fmt_brl)
                ws.write_formula(r_idx, 7, f"={tem_datas}IFERROR(E{excel_row}/C{excel_row},0))", fmt_brl)

            ws.autofilter(0, 0, max(len(valores_chave), 1), len(headers) - 1)
            ws.set_column(0, 0, 24 if not is_data else 14)
            ws.set_column(1, len(headers) - 1, 16)

        # =====================================================================
        # 2) ABAS DE RESUMO DINÂMICAS (todas filtram por Relatorio!B2 e B3)
        # =====================================================================
        criar_aba_resumo("por_mes", "MES", sorted(df_base["MES"].dropna().unique()), c_mes)
        criar_aba_resumo("por_dia", "DATA", sorted(df_base["DATA"].dropna().unique()), c_data, is_data=True)
        criar_aba_resumo("por_veiculo", "PLACA", sorted(df_base["PLACA"].dropna().unique()), c_placa)
        criar_aba_resumo("por_filial", "FILIAL", sorted(df_base["FILIAL"].dropna().unique()), c_filial)
        criar_aba_resumo("por_motorista", "MOTORISTA", sorted(df_base["MOTORISTA"].dropna().unique()), c_mot)
        criar_aba_resumo("por_posto", "NOME_FORNECEDOR", sorted(df_base["NOME_FORNECEDOR"].dropna().unique()), c_posto)

        # =====================================================================
        # 3) ABA 'alertas' DINÂMICA (FILTER no Excel 365)
        # =====================================================================
        ws_alert = wb.add_worksheet("alertas")
        ws_alert.freeze_panes(1, 0)
        headers_al = ["DATA", "PLACA", "MODELO", "FILIAL", "KM_RODADO", "MEDIA_REALIZADA", "MEDIA_ESPERADA", "DIAGNOSTICO"]
        for c_idx, h in enumerate(headers_al):
            ws_alert.write(0, c_idx, h, fmt_header)

        cond_al = (
            f'({c_data}>={b2})*({c_data}<={b3})*'
            f'({c_diag}<>"NORMAL")*({c_diag}<>"SEM META")'
        )
        ws_alert.write_formula(
            "A2",
            f'=IF(OR({b2}="",{b3}=""),"",'
            f'IFERROR(FILTER(CHOOSE({{1,2,3,4,5,6,7,8}},{c_data},{c_placa},{c_modelo},{c_filial},{c_km},{c_media},{c_meta},{c_diag}),'
            f'{cond_al},"Sem alertas no período."),"Use Excel 365 para filtro automático."))',
        )
        ws_alert.set_column(0, 0, 14, fmt_data)
        ws_alert.set_column(1, 7, 18)

        # =====================================================================
        # 4) ABA 'Relatorio' (1ª aba, com o filtro global B2 e B3)
        # =====================================================================
        ws_rel = wb.add_worksheet("Relatorio")
        wb.worksheets_objs.insert(0, wb.worksheets_objs.pop())
        ws_rel.set_column(0, 0, 34)
        ws_rel.set_column(1, 1, 22)
        ws_rel.set_column(2, 2, 70)

        ws_rel.merge_range("A1:B1", "FILTRO GLOBAL (VALE PARA TODAS AS ABAS)", fmt_titulo)
        ws_rel.write("A2", "Data Inicial:", fmt_label)
        ws_rel.write("A3", "Data Final:", fmt_label)
        ws_rel.write_blank("B2", None, fmt_input)
        ws_rel.write_blank("B3", None, fmt_input)

        ws_rel.merge_range("A5:B5", "RELATÓRIO COMPLETO DO PERÍODO", fmt_titulo)
        ws_rel.write_formula(
            "A6",
            '=IF(OR($B$2="",$B$3=""),"Digite a Data Inicial (B2) e Data Final (B3) acima.","Período: "&TEXT($B$2,"dd/mm/yyyy")&" a "&TEXT($B$3,"dd/mm/yyyy"))',
            fmt_label,
        )

        # 1. RESUMO
        ws_rel.merge_range("A8:B8", "1. RESUMO", fmt_sec)
        ws_rel.write("A9", "Abastecimentos no período:", fmt_label)
        ws_rel.write_formula("B9", f"={tem_datas}COUNTIFS({crit_global}))", fmt_int)
        ws_rel.write("A10", "KM rodados:", fmt_label)
        ws_rel.write_formula("B10", f"={tem_datas}SUMIFS({c_km},{crit_global}))", fmt_num)
        ws_rel.write("A11", "Litros abastecidos:", fmt_label)
        ws_rel.write_formula("B11", f"={tem_datas}SUMIFS({c_litros},{crit_global}))", fmt_num)
        ws_rel.write("A12", "Gasto total:", fmt_label)
        ws_rel.write_formula("B12", f"={tem_datas}SUMIFS({c_valor},{crit_global}))", fmt_brl)
        ws_rel.write("A13", "Média da frota (km/L):", fmt_label)
        ws_rel.write_formula("B13", f"={tem_datas}IFERROR(B10/B11,0))", fmt_num)
        ws_rel.write("A14", "Custo por km rodado:", fmt_label)
        ws_rel.write_formula("B14", f"={tem_datas}IFERROR(B12/B10,0))", fmt_brl)

        # 2. SITUAÇÃO VS META
        ws_rel.merge_range("A16:B16", "2. SITUAÇÃO VS META (por abastecimento)", fmt_sec)
        ws_rel.write("A17", "Normal (dentro da meta):")
        ws_rel.write_formula("B17", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"NORMAL"))', fmt_int)
        ws_rel.write("A18", "Abaixo da meta:")
        ws_rel.write_formula("B18", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"ABAIXO DA META"))', fmt_int)
        ws_rel.write("A19", "Crítico (>15% abaixo):")
        ws_rel.write_formula("B19", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"CRITICO (>15% ABAIXO)"))', fmt_int)
        ws_rel.write("A20", "Sem meta cadastrada:")
        ws_rel.write_formula("B20", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"SEM META"))', fmt_int)
        ws_rel.write("A21", "Sem KM/litros válidos:")
        ws_rel.write_formula("B21", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"SEM KM/LITROS VALIDOS"))', fmt_int)

        # 3. QUALIDADE DOS DADOS
        ws_rel.merge_range("A23:B23", "3. QUALIDADE DOS DADOS", fmt_sec)
        ws_rel.write("A24", "Erros de hodômetro:")
        ws_rel.write_formula("B24", f'={tem_datas}COUNTIFS({crit_global},{c_diag},"ERRO HODOMETRO"))', fmt_int)

        # 4. CRÍTICOS E ERROS NO PERÍODO
        ws_rel.merge_range("A26:B26", "4. DETALHE DE CRÍTICOS E ERROS (FILTRADO POR DATA)", fmt_sec)
        cond_crit = (
            f'({c_data}>=$B$2)*({c_data}<=$B$3)*'
            f'(({c_diag}="CRITICO (>15% ABAIXO)")+({c_diag}="ERRO HODOMETRO"))'
        )
        ws_rel.write_formula(
            "A28",
            f'=IF(OR($B$2="",$B$3=""),"",'
            f'IFERROR(FILTER(CHOOSE({{1,2,3,4,5}},{c_placa},{c_modelo},{c_media},{c_meta},{c_diag}),'
            f'{cond_crit},"Nenhum crítico ou erro no período."),"Use a aba alertas."))',
        )
        
def enviar_email(assunto, corpo, anexo=None):
    rem, senha, dest = env("EMAIL_REMETENTE"), env("EMAIL_SENHA"), env("EMAIL_DESTINATARIOS")
    if not (rem and senha and dest):
        log.warning("E-mail não configurado; envio ignorado.")
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"] = assunto, rem
    msg["To"] = ", ".join(d.strip() for d in dest.split(",") if d.strip())
    msg.set_content(corpo)
    if anexo:
        with open(anexo, "rb") as f:
            msg.add_attachment(f.read(), maintype="application",
                               subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               filename=os.path.basename(anexo))
    try:
        host, porta = env("SMTP_SERVIDOR", "smtp.gmail.com"), int(env("SMTP_PORTA", "587"))
        ctx = ssl.create_default_context()
        conexao = smtplib.SMTP_SSL(host, porta, timeout=30, context=ctx) if porta == 465 else smtplib.SMTP(host, porta, timeout=30)
        with conexao as s:
            if porta != 465:
                s.starttls(context=ctx)
            s.login(rem, senha)
            s.send_message(msg)
        log.info("E-mail enviado.")
    except Exception:
        log.exception("Falha ao enviar e-mail")


def main():
    obj = env("DB_OBJETO")
    if not (env("DB_SERVER") and env("DB_DATABASE") and obj.replace(".", "").replace("_", "").isalnum()):
        raise RuntimeError("Verifique DB_SERVER, DB_DATABASE e DB_OBJETO no .env")

    hoje = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    fim = hoje.replace(day=1)                              
    ini = (fim - timedelta(days=1)).replace(day=1)         
    ini_ant = (ini - timedelta(days=1)).replace(day=1)     
    ultimo_dia = fim - timedelta(days=1)
    ini_ano = datetime(ini.year, 1, 1)                     

    periodo = f"{ini:%d/%m/%Y} a {ultimo_dia:%d/%m/%Y}"
    assunto = f"Relatório Mensal de Frota ({periodo})"
    log.info("Carregando base anual de %s até %s", f"{ini_ano:%d/%m/%Y}", f"{hoje:%d/%m/%Y}")

    df = pd.read_sql(text(f"""
        SELECT DATA_TRANSACAO, PLACA, MARCA, MODELO, DESCRICAO, MOTORISTA, FILIAL, TIPO_COMBUSTIVEL,
               LITROS, ULT_KM, KM_ATUAL, VALOR_EMISSAO, KM_RODADO, MEDIA_REALIZADA, MEDIA_ESPERADA,
               COD_FORCENEDOR, NOME_FORNECEDOR, SERIE_NF, NF
        FROM {obj}
        WHERE DATA_TRANSACAO >= :ini AND DATA_TRANSACAO < :fim
        ORDER BY PLACA, DATA_TRANSACAO, KM_ATUAL"""), engine(),
        params={"ini": ini_ano, "fim": hoje + timedelta(days=1)})

    if df.empty:
        log.warning("Sem abastecimentos no ano.")
        return 0

    df["DATA_TRANSACAO"] = pd.to_datetime(df["DATA_TRANSACAO"]).dt.tz_localize(None)
    df = tratar(df)
    df["DATA"] = df["DATA_TRANSACAO"].dt.date
    df["MES"] = df["DATA_TRANSACAO"].dt.strftime("%Y-%m")

    ano_df = df.copy()
    atual_df = df[(df["DATA_TRANSACAO"] >= ini) & (df["DATA_TRANSACAO"] < fim)].copy()
    ant_df = df[(df["DATA_TRANSACAO"] >= ini_ant) & (df["DATA_TRANSACAO"] < ini)].copy()
    if atual_df.empty:
        log.warning("Sem abastecimentos no mês fechado (%s); usando base anual.", periodo)
        atual_df = ano_df.copy()

    df_rel = atual_df
    veic = resumir(df_rel, "PLACA")
    comp = pd.DataFrame() if ant_df.empty else comparar(veic, resumir(ant_df, "PLACA"))
    base = relatorio(df_rel, veic, periodo, observacoes(df_rel, ant_df, veic, comp))
    analise = analise_ia(base, periodo)
    texto = base + "\n\n6. ANÁLISE E RECOMENDAÇÕES\n" + (
        analise or "- Análise automática indisponível nesta execução; os números acima estão completos.") + "\n\n" + LINHA

    detalhe = df_rel.drop(columns=["ERRO_HODO", "LITROS_OK", "VALOR_OK"])
    cols = ["DATA", "MES"] + [c for c in detalhe.columns if c not in ("DATA", "MES")]
    detalhe = detalhe[cols]

    detalhe_ano = ano_df.drop(columns=["ERRO_HODO", "LITROS_OK", "VALOR_OK"])
    detalhe_ano = detalhe_ano[cols]

    por_mes = (
        ano_df.groupby("MES")
        .agg(
            ABASTECIMENTOS=("LITROS", "size"),
            LITROS=("LITROS", "sum"),
            KM=("KM_RODADO", "sum"),
            VALOR=("VALOR_EMISSAO", "sum"),
        )
        .round(2)
        .reset_index()
    )
    por_dia = (
        df_rel.groupby("DATA")
        .agg(
            LITROS=("LITROS", "sum"),
            VALOR=("VALOR_EMISSAO", "sum"),
            ABASTECIMENTOS=("LITROS", "size"),
        )
        .round(2)
        .reset_index()
    )

    abas = {
        "base_ano": detalhe_ano,
        "por_mes": por_mes,
        "por_dia": por_dia,
        "por_veiculo": veic,
        "por_filial": resumir(df_rel, "FILIAL"),
        "por_motorista": resumir(df_rel, "MOTORISTA"),
        "por_posto": resumir(df_rel, "NOME_FORNECEDOR"),
        **({"comparativo_mes": comp} if not comp.empty else {}),
        "alertas": detalhe[~detalhe["DIAGNOSTICO"].isin(["NORMAL", "SEM META"])],
        "abastecimento": detalhe,
    }

    pasta = os.path.join(BASE, "relatorios")
    os.makedirs(pasta, exist_ok=True)
    xlsx = os.path.join(pasta, f"abastecimento_{hoje:%Y-%m-%d}.xlsx")
    salvar_excel(xlsx, texto, abas)
    with open(os.path.join(pasta, f"relatorio_frota_{ini:%Y-%m}.txt"), "w", encoding="utf-8") as f:
        f.write(texto)
    log.info("Relatórios salvos em %s", pasta)

    enviar_email(
        assunto,
        "Olá,\n\nSegue o relatório mensal da frota. Na aba 'Relatorio' você pode preencher a "
        "Data Inicial (B2) e a Data Final (B3) para consultar qualquer período do ano.\n\n" + texto,
        xlsx,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Falha na execução")
        sys.exit(1)