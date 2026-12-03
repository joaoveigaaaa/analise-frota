import os
import urllib
import smtplib
from email.message import EmailMessage
from datetime import datetime, timedelta
import pyodbc
import pandas as pd
import numpy as np
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from anthropic import Anthropic

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)

server = os.getenv("DB_SERVER")
database = os.getenv("DB_DATABASE")
objeto = os.getenv("DB_OBJETO")
username = os.getenv("DB_USERNAME")
password = os.getenv("DB_PASSWORD")
driver = os.getenv("DB_DRIVER", "{ODBC Driver 18 for SQL Server}")
anthropic_api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()

email_remetente = (os.getenv("EMAIL_REMETENTE") or "").strip()
email_senha = (os.getenv("EMAIL_SENHA") or "").strip()
email_destinatarios = (os.getenv("EMAIL_DESTINATARIOS") or "").strip()
smtp_servidor = os.getenv("SMTP_SERVIDOR", "smtp.gmail.com").strip()
smtp_porta = int(os.getenv("SMTP_PORTA", 587))


def conectar_engine():
    if username and password:
        conn_str = (
            f"DRIVER={driver};SERVER={server};DATABASE={database};"
            f"UID={username};PWD={password};TrustServerCertificate=yes;"
        )
    else:
        conn_str = (
            f"DRIVER={driver};SERVER={server};DATABASE={database};"
            f"Trusted_Connection=yes;TrustServerCertificate=yes;"
        )
    params = urllib.parse.quote_plus(conn_str)
    return create_engine(f"mssql+pyodbc:///?odbc_connect={params}")


def gerar_relatorio_claude(resumo_veiculo: pd.DataFrame, periodo_texto: str) -> str:
    if not anthropic_api_key:
        return "Chave ANTHROPIC_API_KEY não configurada no arquivo .env."

    ranking = resumo_veiculo.sort_values(by="TOTAL_KM_RODADO", ascending=False)
    dados_texto = ranking.to_string(index=False)

    prompt = f"""
    Você é um analista de gestão de frotas. Analise os dados consolidados abaixo referentes ao período de {periodo_texto} (ordenados por quilometragem rodada) e escreva um relatório simples, objetivo e direto ao ponto em português.

    O relatório DEVE responder obrigatoriamente:
    1. Qual é a placa do caminhão que mais anda por km (e o total de KM rodados por ele).
    2. Quantos litros esse caminhão gasta no total (e qual foi a média de km/L realizada frente à meta esperada).
    3. Um breve comentário comparando-o com o restante da frota.

    Dados consolidados por veículo:
    {dados_texto}
    """

    try:
        client = Anthropic(api_key=anthropic_api_key)
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.content[0].text
    except Exception as e:
        return f"Erro ao gerar relatório via Claude: {e}"


def enviar_email_relatorio(periodo_texto: str, relatorio_texto: str, caminho_excel: str):
    """
    Envia o parecer do Claude no corpo do e-mail e anexa a planilha Excel gerada.
    """
    if not (email_remetente and email_senha and email_destinatarios):
        print("[AVISO] Configurações de e-mail incompletas no .env. Envio ignorado.")
        return

    destinatarios = [d.strip() for d in email_destinatarios.split(",") if d.strip()]

    msg = EmailMessage()
    msg["Subject"] = f"Relatório Quinzenal de Frota ({periodo_texto})"
    msg["From"] = email_remetente
    msg["To"] = ", ".join(destinatarios)

    corpo_email = (
        f"Olá,\n\n"
        f"Segue abaixo a análise automatizada dos abastecimentos referente ao período de {periodo_texto}:\n\n"
        f"{'=' * 60}\n"
        f"{relatorio_texto}\n"
        f"{'=' * 60}\n\n"
        f"A planilha detalhada com os abastecimentos, resumo por placa e alertas de desvio segue em anexo.\n"
    )
    msg.set_content(corpo_email)

    with open(caminho_excel, "rb") as f:
        conteudo_excel = f.read()
        nome_arquivo = os.path.basename(caminho_excel)
        msg.add_attachment(
            conteudo_excel,
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=nome_arquivo,
        )

    try:
        with smtplib.SMTP(smtp_servidor, smtp_porta) as servidor:
            servidor.starttls()
            servidor.login(email_remetente, email_senha)
            servidor.send_message(msg)
        print(f"[OK] E-mail enviado com sucesso para: {', '.join(destinatarios)}")
    except Exception as e:
        print(f"[ERRO] Falha ao enviar e-mail: {e}")


def analisar_abastecimentos(dias_retroativos: int = 15):
    hoje = datetime.now()
    data_inicio = (hoje - timedelta(days=dias_retroativos)).strftime("%Y-%m-%d")
    data_fim = hoje.strftime("%Y-%m-%d")
    periodo_texto = f"{data_inicio} a {data_fim}"

    print(f"Iniciando análise quinzenal: {periodo_texto}")
    engine = conectar_engine()

    query = f"""
        SELECT 
            DATA_TRANSACAO, PLACA, MARCA, MODELO, DESCRICAO, MOTORISTA,
            FILIAL, TIPO_COMBUSTIVEL, LITROS, ULT_KM, KM_ATUAL,
            VALOR_EMISSAO, KM_RODADO, MEDIA_REALIZADA, MEDIA_ESPERADA,
            COD_FORCENEDOR, NOME_FORNECEDOR, SERIE_NF, NF
        FROM {objeto}
        WHERE DATA_TRANSACAO >= :data_inicio
          AND DATA_TRANSACAO <= :data_fim
        ORDER BY PLACA, DATA_TRANSACAO ASC, KM_ATUAL ASC
    """

    df = pd.read_sql(
        text(query),
        engine,
        params={"data_inicio": data_inicio, "data_fim": data_fim},
    )

    if df.empty:
        print(f"Nenhum registro encontrado entre {periodo_texto}.")
        return

    km_rodado_calc = df["KM_ATUAL"] - df["ULT_KM"]
    df["KM_RODADO"] = np.where(
        df["KM_RODADO"].isna() | (df["KM_RODADO"] <= 0),
        km_rodado_calc,
        df["KM_RODADO"],
    )

    media_calc = np.where(df["LITROS"] > 0, (df["KM_RODADO"] / df["LITROS"]).round(2), 0)
    df["MEDIA_REALIZADA"] = np.where(
        df["MEDIA_REALIZADA"].isna() | (df["MEDIA_REALIZADA"] <= 0),
        media_calc,
        df["MEDIA_REALIZADA"],
    )

    df["CUSTO_POR_KM"] = np.where(
        df["KM_RODADO"] > 0,
        (df["VALOR_EMISSAO"] / df["KM_RODADO"]).round(2),
        0,
    )
    df["DIFERENCA_MEDIA"] = (df["MEDIA_REALIZADA"] - df["MEDIA_ESPERADA"]).round(2)

    condicoes = [
        (df["KM_ATUAL"] < df["ULT_KM"]),
        (df["MEDIA_REALIZADA"] > 0) & (df["MEDIA_REALIZADA"] < df["MEDIA_ESPERADA"] * 0.85),
        (df["MEDIA_REALIZADA"] > 0) & (df["MEDIA_REALIZADA"] < df["MEDIA_ESPERADA"]),
    ]
    alertas = [
        "ERRO HODOMETRO (KM ATUAL < ULT KM)",
        "ALERTA CRITICO (>15% ABAIXO DA META)",
        "ABAIXO DA META",
    ]
    df["DIAGNOSTICO"] = np.select(condicoes, alertas, default="NORMAL")

    resumo_veiculo = (
        df.groupby(["PLACA", "MARCA", "MODELO", "FILIAL"], dropna=False)
        .agg(
            QTD_ABASTECIMENTOS=("NF", "count"),
            TOTAL_LITROS=("LITROS", "sum"),
            TOTAL_KM_RODADO=("KM_RODADO", "sum"),
            VALOR_TOTAL=("VALOR_EMISSAO", "sum"),
            MEDIA_GERAL=("MEDIA_REALIZADA", "mean"),
            META_MEDIA=("MEDIA_ESPERADA", "mean"),
        )
        .round(2)
        .reset_index()
    )

    print("Gerando relatório com Claude...")
    relatorio_texto = gerar_relatorio_claude(resumo_veiculo, periodo_texto)

    pasta_saida = os.path.join(BASE_DIR, "relatorios")
    os.makedirs(pasta_saida, exist_ok=True)
    carimbo_data = hoje.strftime("%Y-%m-%d")

    arquivo_excel = os.path.join(pasta_saida, f"abastecimento_{carimbo_data}.xlsx")
    arquivo_txt = os.path.join(pasta_saida, f"resumo_claude_{carimbo_data}.txt")

    with pd.ExcelWriter(arquivo_excel, engine="xlsxwriter") as writer:
        df.to_excel(writer, sheet_name="abastecimento", index=False)
        resumo_veiculo.to_excel(writer, sheet_name="resumo_veiculo", index=False)

        inconsistencias = df[df["DIAGNOSTICO"] != "NORMAL"]
        inconsistencias.to_excel(writer, sheet_name="Alertas_e_Desvios", index=False)

        df_ia = pd.DataFrame({"RELATORIO_CLAUDE": [relatorio_texto]})
        df_ia.to_excel(writer, sheet_name="Relatorio_Claude", index=False)

    with open(arquivo_txt, "w", encoding="utf-8") as f:
        f.write(f"RELATÓRIO QUINZENAL DE FROTA ({periodo_texto})\n")
        f.write("=" * 60 + "\n\n")
        f.write(relatorio_texto)

    print(f"[OK] Relatórios salvos em:\n - {arquivo_excel}\n - {arquivo_txt}")

    enviar_email_relatorio(periodo_texto, relatorio_texto, arquivo_excel)


if __name__ == "__main__":
    analisar_abastecimentos(dias_retroativos=15)