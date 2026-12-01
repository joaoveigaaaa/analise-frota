import os
import urllib
import pyodbc
import pandas as pd
import numpy as np
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from anthropic import Anthropic

load_dotenv()

server = os.getenv("DB_SERVER")
database = os.getenv("DB_DATABASE")
objeto = os.getenv("DB_OBJETO")
username = os.getenv("DB_USERNAME")
password = os.getenv("DB_PASSWORD")
driver = os.getenv("DB_DRIVER", "{ODBC Driver 18 for SQL Server}")
anthropic_api_key = os.getenv("ANTHROPIC_API_KEY")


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


def gerar_relatorio_claude(resumo_veiculo: pd.DataFrame) -> str:
    """
    Envia o resumo consolidado por placa para o Claude gerar um relatório direto
    sobre o caminhão que mais rodou e seu consumo de litros.
    """
    if not anthropic_api_key:
        return "Chave ANTHROPIC_API_KEY não configurada no arquivo .env."

    ranking = resumo_veiculo.sort_values(by="TOTAL_KM_RODADO", ascending=False)
    dados_texto = ranking.to_string(index=False)

    prompt = f"""
    Você é um analista de gestão de frotas. Analise os dados consolidados abaixo (ordenados por quilometragem rodada) e escreva um relatório simples, objetivo e direto ao ponto em português.

    O relatório DEVE responder obrigatoriamente:
    1. Qual é a placa do caminhão que mais anda por km (e o total de KM rodados por ele).
    2. Quantos litros esse caminhão gasta no total (e qual foi a média de km/L realizada frente à meta esperada).
    3. Um breve comentário comparando-o com o restante da frota.

    Dados consolidados por veículo:
    {dados_texto}
    """

    client = Anthropic(api_key=anthropic_api_key)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1024,
        messages=[
            {"role": "user", "content": prompt}
        ]
    )
    return response.content[0].text


def analisar_abastecimentos(data_inicio: str = None, data_fim: str = None):

    engine = conectar_engine()

    query = f"""
        SELECT 
            DATA_TRANSACAO, PLACA, MARCA, MODELO, DESCRICAO, MOTORISTA,
            FILIAL, TIPO_COMBUSTIVEL, LITROS, ULT_KM, KM_ATUAL,
            VALOR_EMISSAO, KM_RODADO, MEDIA_REALIZADA, MEDIA_ESPERADA,
            COD_FORCENEDOR, NOME_FORNECEDOR, SERIE_NF, NF
        FROM {objeto}
        WHERE 1 = 1
    """

    parametros = {}
    if data_inicio:
        query += " AND DATA_TRANSACAO >= :data_inicio"
        parametros["data_inicio"] = data_inicio
    if data_fim:
        query += " AND DATA_TRANSACAO <= :data_fim"
        parametros["data_fim"] = data_fim

    query += " ORDER BY PLACA, DATA_TRANSACAO ASC, KM_ATUAL ASC"

    df = pd.read_sql(text(query), engine, params=parametros)

    if df.empty:
        print("Nenhum registro encontrado para o período informado.")
        return

    km_rodado_calc = df["KM_ATUAL"] - df["ULT_KM"]
    df["KM_RODADO"] = np.where(
        df["KM_RODADO"].isna() | (df["KM_RODADO"] <= 0),
        km_rodado_calc,
        df["KM_RODADO"]
    )

    media_calc = np.where(df["LITROS"] > 0, (df["KM_RODADO"] / df["LITROS"]).round(2), 0)
    df["MEDIA_REALIZADA"] = np.where(
        df["MEDIA_REALIZADA"].isna() | (df["MEDIA_REALIZADA"] <= 0),
        media_calc,
        df["MEDIA_REALIZADA"]
    )

    df["CUSTO_POR_KM"] = np.where(
        df["KM_RODADO"] > 0,
        (df["VALOR_EMISSAO"] / df["KM_RODADO"]).round(2),
        0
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

    resumo_veiculo = df.groupby(["PLACA", "MARCA", "MODELO", "FILIAL"], dropna=False).agg(
        QTD_ABASTECIMENTOS=("NF", "count"),
        TOTAL_LITROS=("LITROS", "sum"),
        TOTAL_KM_RODADO=("KM_RODADO", "sum"),
        VALOR_TOTAL=("VALOR_EMISSAO", "sum"),
        MEDIA_GERAL=("MEDIA_REALIZADA", "mean"),
        META_MEDIA=("MEDIA_ESPERADA", "mean")
    ).round(2).reset_index()

    print("Gerando relatório com Claude...")
    relatorio_texto = gerar_relatorio_claude(resumo_veiculo)

    print("\n" + "=" * 60)
    print("RELATÓRIO DO CLAUDE")
    print("=" * 60)
    print(relatorio_texto)
    print("=" * 60 + "\n")

    arquivo_saida = "abastecimento.xlsx"
    with pd.ExcelWriter(arquivo_saida, engine="xlsxwriter") as writer:
        df.to_excel(writer, sheet_name="abastecimento", index=False)
        resumo_veiculo.to_excel(writer, sheet_name="resumo_veiculo", index=False)

        inconsistencias = df[df["DIAGNOSTICO"] != "NORMAL"]
        inconsistencias.to_excel(writer, sheet_name="Alertas_e_Desvios", index=False)

        df_ia = pd.DataFrame({"RELATORIO_CLAUDE": [relatorio_texto]})
        df_ia.to_excel(writer, sheet_name="Relatorio_Claude", index=False)

    print(f"[OK] Análise concluída! Arquivo '{arquivo_saida}' gerado com {len(df)} registros.")


if __name__ == "__main__":
    analisar_abastecimentos(data_inicio="2026-01-01", data_fim="2027-12-31")