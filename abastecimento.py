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

DIAS = 7
EXCLUIR = [x.strip().upper() for x in env("COMBUSTIVEIS_EXCLUIDOS", "ARLA").split(",") if x.strip()]
LINHA = "=" * 60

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
    tipo = df["TIPO_COMBUSTIVEL"].fillna("").astype(str).str.upper()
    df = df[~tipo.apply(lambda t: any(x in t for x in EXCLUIR))].copy()
    for c in ("FILIAL", "MOTORISTA", "NOME_FORNECEDOR"):
        df[c] = df[c].fillna("N/D")

    df["ERRO_HODO"] = df["KM_ATUAL"] < df["ULT_KM"]
    km = df["KM_RODADO"].where(df["KM_RODADO"] > 0, df["KM_ATUAL"] - df["ULT_KM"])
    df["KM_RODADO"] = km.where(km > 0)
    ok = df["KM_RODADO"].notna()
    df["LITROS_OK"] = df["LITROS"].where(ok)       # só abastecimentos com km válido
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
    """Uma função para todos os cortes: veículo, filial, motorista, posto."""
    g = df.groupby(chave)
    r = g.agg(ABASTECIMENTOS=("LITROS", "size"), LITROS=("LITROS", "sum"), KM=("KM_RODADO", "sum"),
              VALOR=("VALOR_EMISSAO", "sum"), _L=("LITROS_OK", "sum"), _V=("VALOR_OK", "sum"))
    r["KM_L"] = r["KM"] / r["_L"].where(r["_L"] > 0)
    r["CUSTO_KM"] = r["_V"] / r["KM"].where(r["KM"] > 0)
    r["PRECO_LITRO"] = r["VALOR"] / r["LITROS"].where(r["LITROS"] > 0)

    if chave == "PLACA":
        r["MODELO"], r["FILIAL"] = g["MODELO"].first(), g["FILIAL"].last()
        r["META"] = g["MEDIA_ESPERADA"].mean()
        r["ERROS_HODOMETRO"] = g["ERRO_HODO"].sum().astype(int)
        meta = r["META"].where(r["META"] > 0)
        r["VS_META_%"] = (r["KM_L"] / meta - 1) * 100
        r["DIAGNOSTICO"] = np.select(
            [r["KM_L"].isna(), meta.isna(), r["KM_L"] < meta * 0.85, r["KM_L"] < meta],
            ["SEM DADOS", "SEM META", "CRITICO (>15% ABAIXO)", "ABAIXO DA META"],
            default="DENTRO DA META",
        )
    return r.drop(columns=["_L", "_V"]).round(2).sort_values("KM", ascending=False).reset_index()

def relatorio(df, veic, periodo):
    km = veic["KM"].sum()
    L = [f"RELATÓRIO SEMANAL DE FROTA — COMBUSTÍVEL", f"Período: {periodo}", LINHA, "",
         "1. RESUMO",
         f"- Veículos: {len(veic)} | Abastecimentos: {len(df)}",
         f"- KM rodados: {num(km, 0)} km | Litros: {num(veic['LITROS'].sum(), 0)} L",
         f"- Gasto: {brl(veic['VALOR'].sum())}",
         f"- Média da frota: {num(div(km, df['LITROS_OK'].sum()))} km/L",
         f"- Custo por km rodado: {brl(div(df['VALOR_OK'].sum(), km))}", "", "2. SITUAÇÃO VS META"]
    cont = veic["DIAGNOSTICO"].value_counts()
    for rot in ("DENTRO DA META", "ABAIXO DA META", "CRITICO (>15% ABAIXO)"):
        L.append(f"- {rot.capitalize()}: {int(cont.get(rot, 0))}")
    L.append(f"- Sem meta/dados: {int(cont.get('SEM META', 0) + cont.get('SEM DADOS', 0))}")

    crit = veic[veic["DIAGNOSTICO"].str.startswith("CRITICO")].sort_values("VS_META_%")
    L += ["", "3. VEÍCULOS CRÍTICOS"]
    if crit.empty:
        L.append("- Nenhum nesta semana.")
    for _, r in crit.head(5).iterrows():
        L.append(f"- {r['PLACA']} ({r['MODELO']}): {num(r['KM_L'])} km/L vs meta {num(r['META'])} "
                 f"({num(r['VS_META_%'], 1)}%) | {num(r['KM'], 0)} km | {brl(r['CUSTO_KM'])}/km")
    if len(crit) > 5:
        L.append(f"- ... e mais {len(crit) - 5} (veja a aba por_veiculo)")

    erros = df[df["ERRO_HODO"]]["PLACA"].value_counts()
    sem_km = int((df["KM_RODADO"].isna() & ~df["ERRO_HODO"]).sum())
    L += ["", "4. QUALIDADE DOS DADOS"]
    if erros.empty and not sem_km:
        L.append("- Nenhuma inconsistência.")
    if not erros.empty:
        L.append(f"- {int(erros.sum())} erro(s) de hodômetro: " + ", ".join(f"{p} ({n})" for p, n in erros.head(8).items()))
    if sem_km:
        L.append(f"- {sem_km} abastecimento(s) sem KM válido (fora do km/L e custo/km)")
    return "\n".join(L)

def analise_ia(base, periodo):
    chave = env("ANTHROPIC_API_KEY")
    if not chave:
        return None
    prompt = (
        f"Você é um analista sênior de frotas. Abaixo está o relatório semanal ({periodo}); os números estão corretos, "
        f"não recalcule nem invente dados.\n\n{base}\n\n"
        "Escreva só a seção '5. ANÁLISE E RECOMENDAÇÕES': um parágrafo de até 4 linhas com a leitura geral e "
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
    with pd.ExcelWriter(caminho, engine="xlsxwriter", datetime_format="dd/mm/yyyy") as w:
        pd.DataFrame({"RELATORIO": texto.splitlines()}).to_excel(w, sheet_name="Relatorio", index=False)
        w.sheets["Relatorio"].set_column(0, 0, 110)
        for nome, d in abas.items():
            d.to_excel(w, sheet_name=nome, index=False)
            ws = w.sheets[nome]
            ws.freeze_panes(1, 0)
            ws.autofilter(0, 0, max(len(d), 1), max(len(d.columns) - 1, 0))
            ws.set_column(0, max(len(d.columns) - 1, 0), 16)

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
        with smtplib.SMTP(env("SMTP_SERVIDOR", "smtp.gmail.com"), int(env("SMTP_PORTA", "587")), timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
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
    ini = hoje - timedelta(days=DIAS)
    periodo = f"{ini:%d/%m/%Y} a {hoje - timedelta(days=1):%d/%m/%Y}"
    assunto = f"Relatório Semanal de Frota ({periodo})"
    log.info("Iniciando análise (%d dias): %s", DIAS, periodo)

    df = pd.read_sql(text(f"""
        SELECT DATA_TRANSACAO, PLACA, MARCA, MODELO, DESCRICAO, MOTORISTA, FILIAL, TIPO_COMBUSTIVEL,
               LITROS, ULT_KM, KM_ATUAL, VALOR_EMISSAO, KM_RODADO, MEDIA_REALIZADA, MEDIA_ESPERADA,
               COD_FORCENEDOR, NOME_FORNECEDOR, SERIE_NF, NF
        FROM {obj}
        WHERE DATA_TRANSACAO >= :ini AND DATA_TRANSACAO < :fim
        ORDER BY PLACA, DATA_TRANSACAO, KM_ATUAL"""), engine(), params={"ini": ini, "fim": hoje})

    if not df.empty:
        df = tratar(df)
    if df.empty:
        log.warning("Sem abastecimentos no período.")
        enviar_email(assunto, f"Sem abastecimentos válidos no período de {periodo}.")
        return 0

    veic = resumir(df, "PLACA")
    base = relatorio(df, veic, periodo)
    analise = analise_ia(base, periodo)
    texto = base + "\n\n5. ANÁLISE E RECOMENDAÇÕES\n" + (
        analise or "- Análise automática indisponível nesta execução; os números acima estão completos.") + "\n\n" + LINHA

    df["DATA"] = pd.to_datetime(df["DATA_TRANSACAO"]).dt.date
    por_dia = df.groupby("DATA").agg(LITROS=("LITROS", "sum"), VALOR=("VALOR_EMISSAO", "sum"),
                                     ABASTECIMENTOS=("LITROS", "size")).round(2).reset_index()
    detalhe = df.drop(columns=["ERRO_HODO", "LITROS_OK", "VALOR_OK", "DATA"])
    abas = {
        "por_veiculo": veic,
        "por_filial": resumir(df, "FILIAL"),
        "por_motorista": resumir(df, "MOTORISTA"),
        "por_posto": resumir(df, "NOME_FORNECEDOR"),
        "por_dia": por_dia,
        "alertas": detalhe[detalhe["DIAGNOSTICO"] != "NORMAL"],
        "abastecimento": detalhe,
    }

    pasta = os.path.join(BASE, "relatorios")
    os.makedirs(pasta, exist_ok=True)
    xlsx = os.path.join(pasta, f"abastecimento_{hoje:%Y-%m-%d}.xlsx")
    salvar_excel(xlsx, texto, abas)
    with open(os.path.join(pasta, f"relatorio_frota_{hoje:%Y-%m-%d}.txt"), "w", encoding="utf-8") as f:
        f.write(texto)
    log.info("Relatórios salvos em %s", pasta)

    enviar_email(assunto, "Olá,\n\nSegue o relatório semanal da frota. A planilha em anexo tem o detalhamento "
                          "por veículo, filial, motorista, posto e dia.\n\n" + texto, xlsx)
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Falha na execução")
        sys.exit(1)