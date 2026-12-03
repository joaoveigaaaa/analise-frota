import logging
import os
import re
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
 
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

load_dotenv(os.path.join(BASE_DIR, ".env"))
 
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.path.join(BASE_DIR, "abastecimento.log"), encoding="utf-8"),
    ],
)
log = logging.getLogger("abastecimento")

server = os.getenv("DB_SERVER")
database = os.getenv("DB_DATABASE")
objeto = os.getenv("DB_OBJETO")
username = os.getenv("DB_USERNAME")
password = os.getenv("DB_PASSWORD")
driver = os.getenv("DB_DRIVER") or "{ODBC Driver 18 for SQL Server}"
anthropic_api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
 
email_remetente = (os.getenv("EMAIL_REMETENTE") or "").strip()
email_senha = (os.getenv("EMAIL_SENHA") or "").strip()
email_destinatarios = (os.getenv("EMAIL_DESTINATARIOS") or "").strip()
smtp_servidor = (os.getenv("SMTP_SERVIDOR") or "smtp.gmail.com").strip()
smtp_porta = int(os.getenv("SMTP_PORTA") or 587)
 
DIAS_RETROATIVOS = int(os.getenv("DIAS_RETROATIVOS") or 15)

COMBUSTIVEIS_EXCLUIDOS = [
    c.strip().upper()
    for c in (os.getenv("COMBUSTIVEIS_EXCLUIDOS") or "ARLA").split(",")
    if c.strip()
]
  
def validar_config():
    faltando = [
        nome
        for nome, valor in {"DB_SERVER": server, "DB_DATABASE": database, "DB_OBJETO": objeto}.items()
        if not valor
    ]
    if faltando:
        raise RuntimeError(f"Variáveis obrigatórias ausentes no .env: {', '.join(faltando)}")
    if not re.fullmatch(r"[A-Za-z0-9_\.\[\]]+", objeto):
        raise RuntimeError(f"DB_OBJETO inválido (esperado schema.view): {objeto!r}")

def conectar_engine():
    if username and password:
        pwd = "{" + password.replace("}", "}}") + "}" 
        conn_str = (
            f"DRIVER={driver};SERVER={server};DATABASE={database};"
            f"UID={username};PWD={pwd};TrustServerCertificate=yes;"
        )
    else:
        conn_str = (
            f"DRIVER={driver};SERVER={server};DATABASE={database};"
            f"Trusted_Connection=yes;TrustServerCertificate=yes;"
        )
    params = urllib.parse.quote_plus(conn_str)
    return create_engine(f"mssql+pyodbc:///?odbc_connect={params}")

def tratar_dados(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    if COMBUSTIVEIS_EXCLUIDOS and "TIPO_COMBUSTIVEL" in df.columns:
        tipo = df["TIPO_COMBUSTIVEL"].fillna("").astype(str).str.upper()
        mascara = pd.Series(False, index=df.index)
        for excluido in COMBUSTIVEIS_EXCLUIDOS:
            mascara |= tipo.str.contains(excluido, regex=False)
        removidos = int(mascara.sum())
        if removidos:
            log.info("Ignorando %d registros de combustíveis excluídos: %s", removidos, COMBUSTIVEIS_EXCLUIDOS)
        df = df[~mascara].copy()

    cols_dup = [c for c in ["PLACA", "SERIE_NF", "NF", "LITROS", "VALOR_EMISSAO"] if c in df.columns]
    dups = int(df.duplicated(subset=cols_dup).sum())
    if dups:
        log.warning("%d linhas duplicadas (mesma placa/NF/litros/valor). Verifique a view.", dups)
 
    erro_hodometro = df["KM_ATUAL"] < df["ULT_KM"]

    km_calc = df["KM_ATUAL"] - df["ULT_KM"]
    km = df["KM_RODADO"].where(df["KM_RODADO"] > 0, km_calc)
    df["KM_RODADO"] = km.where(km > 0)

    litros_ok = df["LITROS"].where(df["LITROS"] > 0)
    media_calc = (df["KM_RODADO"] / litros_ok).round(2)
    df["MEDIA_REALIZADA"] = df["MEDIA_REALIZADA"].where(df["MEDIA_REALIZADA"] > 0, media_calc)
 
    df["CUSTO_POR_KM"] = (df["VALOR_EMISSAO"] / df["KM_RODADO"]).round(2)
    df["DIFERENCA_MEDIA"] = (df["MEDIA_REALIZADA"] - df["MEDIA_ESPERADA"]).round(2)
 
    sem_meta = df["MEDIA_ESPERADA"].isna() | (df["MEDIA_ESPERADA"] <= 0)
    sem_media = df["MEDIA_REALIZADA"].isna()
 
    condicoes = [
        erro_hodometro,
        sem_meta,
        sem_media,
        df["MEDIA_REALIZADA"] < df["MEDIA_ESPERADA"] * 0.85,
        df["MEDIA_REALIZADA"] < df["MEDIA_ESPERADA"],
    ]
    rotulos = [
        "ERRO HODOMETRO (KM ATUAL < ULT KM)",
        "SEM META (MEDIA_ESPERADA INVALIDA)",
        "DADOS INVALIDOS (SEM KM/LITROS)",
        "ALERTA CRITICO (>15% ABAIXO DA META)",
        "ABAIXO DA META",
    ]
    df["DIAGNOSTICO"] = np.select(condicoes, rotulos, default="NORMAL")
    return df
 
 
def montar_resumo(df: pd.DataFrame) -> pd.DataFrame:
    resumo = (
        df.groupby("PLACA", as_index=False)
        .agg(
            MARCA=("MARCA", "first"),
            MODELO=("MODELO", "first"),
            FILIAL=("FILIAL", "last"),
            QTD_ABASTECIMENTOS=("NF", "size"),
            TOTAL_LITROS=("LITROS", "sum"),
            TOTAL_KM_RODADO=("KM_RODADO", "sum"),
            VALOR_TOTAL=("VALOR_EMISSAO", "sum"),
            META_MEDIA=("MEDIA_ESPERADA", "mean"),
        )
    )

    resumo["MEDIA_GERAL"] = (
        resumo["TOTAL_KM_RODADO"] / resumo["TOTAL_LITROS"].where(resumo["TOTAL_LITROS"] > 0)
    )
    resumo = resumo.round(2).sort_values("TOTAL_KM_RODADO", ascending=False).reset_index(drop=True)
    return resumo

def montar_fatos(resumo: pd.DataFrame) -> tuple[str, str]:
    """Retorna (texto de fatos do caminhão líder, linha com a média da frota)."""
    top = resumo.iloc[0]
    media_frota = resumo["TOTAL_KM_RODADO"].sum() / resumo["TOTAL_LITROS"].sum()
 
    def fmt(v, casas=2):
        return "n/d" if pd.isna(v) else f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")
 
    fatos = (
        f"- Placa do caminhão que mais rodou: {top['PLACA']} ({top['MARCA']} {top['MODELO']})\n"
        f"- KM rodados no período: {fmt(top['TOTAL_KM_RODADO'], 0)} km\n"
        f"- Litros abastecidos: {fmt(top['TOTAL_LITROS'], 0)} L\n"
        f"- Média realizada: {fmt(top['MEDIA_GERAL'])} km/L (meta: {fmt(top['META_MEDIA'])} km/L)"
    )
    frota = (
        f"Média da frota no período: {fmt(media_frota)} km/L "
        f"({len(resumo)} veículos, {fmt(resumo['TOTAL_KM_RODADO'].sum(), 0)} km, "
        f"{fmt(resumo['TOTAL_LITROS'].sum(), 0)} L)"
    )
    return fatos, frota
 
 
def gerar_relatorio_claude(resumo: pd.DataFrame, periodo_texto: str, fatos: str, frota: str) -> str | None:
    """Retorna o texto do Claude ou None se falhar (nunca devolve mensagem de erro como relatório)."""
    if not anthropic_api_key:
        log.warning("ANTHROPIC_API_KEY não configurada.")
        return None
 
    tabela = resumo.head(15)[
        ["PLACA", "MODELO", "TOTAL_KM_RODADO", "TOTAL_LITROS", "MEDIA_GERAL", "META_MEDIA"]
    ].to_string(index=False)
 
    prompt = f"""
Você é um analista de gestão de frotas. Escreva um relatório curto, objetivo e direto em português
sobre o período de {periodo_texto}.
 
Os números abaixo JÁ FORAM CALCULADOS e estão corretos. Use-os exatamente como estão, sem recalcular:
 
{fatos}
 
{frota}
 
Estrutura do relatório:
1. Qual caminhão mais rodou, quantos km e quantos litros gastou.
2. A média km/L realizada frente à meta.
3. Um breve comentário comparando-o com o restante da frota (use a média da frota e a tabela abaixo).
 
Top 15 veículos por km rodado:
{tabela}
"""
    try:
        client = Anthropic(api_key=anthropic_api_key, timeout=60)
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.content[0].text
    except Exception:
        log.exception("Falha ao gerar relatório via Claude")
        return None

def enviar_email(assunto: str, corpo: str, caminho_excel: str | None = None) -> bool:
    if not (email_remetente and email_senha and email_destinatarios):
        log.warning("Configurações de e-mail incompletas no .env. Envio ignorado.")
        return False
 
    destinatarios = [d.strip() for d in email_destinatarios.split(",") if d.strip()]
 
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = email_remetente
    msg["To"] = ", ".join(destinatarios)
    msg.set_content(corpo)
 
    if caminho_excel:
        with open(caminho_excel, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype="application",
                subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                filename=os.path.basename(caminho_excel),
            )
 
    try:
        with smtplib.SMTP(smtp_servidor, smtp_porta, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(email_remetente, email_senha)
            s.send_message(msg)
        log.info("E-mail enviado para: %s", ", ".join(destinatarios))
        return True
    except Exception:
        log.exception("Falha ao enviar e-mail")
        return False

def formatar_aba(writer, nome: str, df: pd.DataFrame, largura_max: int = 45):
    ws = writer.sheets[nome]
    ws.freeze_panes(1, 0)
    if len(df.columns):
        ws.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
    for i, col in enumerate(df.columns):
        amostra = df.iloc[:200, i]
        maior = amostra.map(lambda v: len(str(v)) if pd.notna(v) else 0).max() if len(amostra) else 0
        largura = max(len(str(col)), int(maior)) + 2
        ws.set_column(i, i, min(largura, largura_max))
 
def salvar_excel(caminho: str, df: pd.DataFrame, resumo: pd.DataFrame, relatorio_texto: str):
    alertas = df[df["DIAGNOSTICO"] != "NORMAL"]
    linhas_relatorio = pd.DataFrame({"RELATORIO": relatorio_texto.splitlines() or [relatorio_texto]})
 
    with pd.ExcelWriter(caminho, engine="xlsxwriter", datetime_format="dd/mm/yyyy") as writer:
        abas = {
            "abastecimento": df,
            "resumo_veiculo": resumo,
            "Alertas_e_Desvios": alertas,
            "Relatorio_Claude": linhas_relatorio,
        }
        for nome, dados in abas.items():
            dados.to_excel(writer, sheet_name=nome, index=False)
            formatar_aba(writer, nome, dados)

        wrap = writer.book.add_format({"text_wrap": True, "valign": "top"})
        writer.sheets["Relatorio_Claude"].set_column(0, 0, 120, wrap)
 
        vermelho = writer.book.add_format({"bg_color": "#F8CBAD"})
        ws = writer.sheets["Alertas_e_Desvios"]
        if len(alertas):
            col_diag = alertas.columns.get_loc("DIAGNOSTICO")
            for texto in ("ALERTA CRITICO", "ERRO HODOMETRO"):
                ws.conditional_format(
                    1, 0, len(alertas), len(alertas.columns) - 1,
                    {
                        "type": "formula",
                        "criteria": f'=ISNUMBER(SEARCH("{texto}",${chr(65 + col_diag)}2))',
                        "format": vermelho,
                    },
                )

def analisar_abastecimentos(dias_retroativos: int = DIAS_RETROATIVOS) -> int:
    validar_config()

    hoje = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    inicio = hoje - timedelta(days=dias_retroativos)
    periodo_texto = f"{inicio:%d/%m/%Y} a {(hoje - timedelta(days=1)):%d/%m/%Y}"
    log.info("Iniciando análise: %s", periodo_texto)
 
    engine = conectar_engine()
    query = f"""
        SELECT
            DATA_TRANSACAO, PLACA, MARCA, MODELO, DESCRICAO, MOTORISTA,
            FILIAL, TIPO_COMBUSTIVEL, LITROS, ULT_KM, KM_ATUAL,
            VALOR_EMISSAO, KM_RODADO, MEDIA_REALIZADA, MEDIA_ESPERADA,
            COD_FORCENEDOR, NOME_FORNECEDOR, SERIE_NF, NF
        FROM {objeto}
        WHERE DATA_TRANSACAO >= :inicio
          AND DATA_TRANSACAO < :fim
        ORDER BY PLACA, DATA_TRANSACAO ASC, KM_ATUAL ASC
    """
    df = pd.read_sql(text(query), engine, params={"inicio": inicio, "fim": hoje})
 
    assunto = f"Relatório de Frota ({periodo_texto})"
 
    if df.empty:
        log.warning("Nenhum registro encontrado em %s.", periodo_texto)
        enviar_email(assunto, f"Nenhum abastecimento encontrado no período de {periodo_texto}.")
        return 0
 
    df = tratar_dados(df)
    if df.empty:
        log.warning("Sem registros após filtrar combustíveis.")
        enviar_email(assunto, f"Sem abastecimentos válidos no período de {periodo_texto}.")
        return 0
 
    resumo = montar_resumo(df)
    fatos, frota = montar_fatos(resumo)
 
    log.info("Gerando relatório com Claude...")
    texto_claude = gerar_relatorio_claude(resumo, periodo_texto, fatos, frota)
    if texto_claude:
        relatorio_texto = texto_claude
    else:
      
        relatorio_texto = (
            "(Texto automático — análise do Claude indisponível nesta execução.)\n\n"
            f"{fatos}\n\n{frota}"
        )
 
    pasta_saida = os.path.join(BASE_DIR, "relatorios")
    os.makedirs(pasta_saida, exist_ok=True)
    carimbo = hoje.strftime("%Y-%m-%d")
    arquivo_excel = os.path.join(pasta_saida, f"abastecimento_{carimbo}.xlsx")
    arquivo_txt = os.path.join(pasta_saida, f"resumo_claude_{carimbo}.txt")
 
    salvar_excel(arquivo_excel, df, resumo, relatorio_texto)
 
    with open(arquivo_txt, "w", encoding="utf-8") as f:
        f.write(f"RELATÓRIO DE FROTA ({periodo_texto})\n")
        f.write("=" * 60 + "\n\n")
        f.write(relatorio_texto)
 
    log.info("Relatórios salvos em:\n - %s\n - %s", arquivo_excel, arquivo_txt)
 
    corpo = (
        f"Olá,\n\n"
        f"Segue a análise automatizada dos abastecimentos referente ao período de {periodo_texto}:\n\n"
        f"{'=' * 60}\n{relatorio_texto}\n{'=' * 60}\n\n"
        f"A planilha detalhada com os abastecimentos, resumo por placa e alertas de desvio segue em anexo.\n"
    )
    enviar_email(assunto, corpo, arquivo_excel)
    return 0
 
if __name__ == "__main__":
    try:
        sys.exit(analisar_abastecimentos())
    except Exception:
        log.exception("Falha na execução")
        sys.exit(1)