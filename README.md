<<<<<<< HEAD
# Automação de Análise de Abastecimento e Relatórios de Frota com IA

Pipeline em Python que extrai dados de abastecimento diretamente do **SQL Server**, valida métricas de eficiência e inconsistências de hodômetro com **Pandas**, gera planilhas executivas multi-abas em **Excel** e utiliza a **API do Claude (Anthropic)** para redigir relatórios quinzenais automatizados sobre o desempenho da frota.

---

## Funcionalidades

- **Extração Automatizada (SQL Server):** Consulta transações de abastecimento em janelas móveis (padrão de 15 dias) via `SQLAlchemy` e `pyodbc`.
- **Auditoria e Cálculo de Indicadores:**
  - Recalcula quilometragem rodada (`KM_ATUAL - ULT_KM`) e média realizada (`km/L`) quando ausentes ou zeradas na origem.
  - Calcula o custo por quilômetro rodado (`R$/km`) e o desvio em relação à meta esperada.
  - Classifica automaticamente cada abastecimento em diagnósticos (`NORMAL`, `ABAIXO DA META`, `ALERTA CRITICO (>15% ABAIXO DA META)` e `ERRO HODOMETRO`).
- **Relatório Inteligente com Claude:** Consolida os indicadores por placa e envia o ranking para o modelo `claude-sonnet-4-6`, gerando um parecer objetivo respondendo:
  1. Qual veículo mais rodou no período e sua quilometragem total;
  2. Total de litros consumidos e comparativo entre média realizada e meta esperada;
  3. Análise comparativa do veículo líder frente ao restante da frota.
- **Saída Estruturada e Histórico:** Salva arquivos datados na pasta `relatorios/` em dois formatos:
  - `abastecimento_AAAA-MM-DD.xlsx` (com abas: `abastecimento`, `resumo_veiculo`, `Alertas_e_Desvios` e `Relatorio_Claude`).
  - `resumo_claude_AAAA-MM-DD.txt` (resumo textual rápido).

---

## Tecnologias Utilizadas

- **Python 3.10+**
- **Pandas & NumPy:** Tratamento, validação e agregação dos dados.
- **SQLAlchemy & PyODBC:** Conexão com Microsoft SQL Server (ODBC Driver 18).
- **XlsxWriter:** Geração das planilhas Excel multi-abas.
- **Anthropic SDK (`anthropic`):** Integração com a API do Claude.
- **Python-Dotenv:** Gerenciamento seguro de variáveis de ambiente.
=======
# Automação de Análise de Abastecimento e Relatórios de Frota com IA

Pipeline em Python que extrai dados de abastecimento diretamente do **SQL Server**, valida métricas de eficiência e inconsistências de hodômetro com **Pandas**, gera planilhas executivas multi-abas em **Excel** e utiliza a **API do Claude (Anthropic)** para redigir relatórios quinzenais automatizados sobre o desempenho da frota.

---

## Funcionalidades

- **Extração Automatizada (SQL Server):** Consulta transações de abastecimento em janelas móveis (padrão de 15 dias) via `SQLAlchemy` e `pyodbc`.
- **Auditoria e Cálculo de Indicadores:**
  - Recalcula quilometragem rodada (`KM_ATUAL - ULT_KM`) e média realizada (`km/L`) quando ausentes ou zeradas na origem.
  - Calcula o custo por quilômetro rodado (`R$/km`) e o desvio em relação à meta esperada.
  - Classifica automaticamente cada abastecimento em diagnósticos (`NORMAL`, `ABAIXO DA META`, `ALERTA CRITICO (>15% ABAIXO DA META)` e `ERRO HODOMETRO`).
- **Relatório Inteligente com Claude:** Consolida os indicadores por placa e envia o ranking para o modelo `claude-sonnet-4-6`, gerando um parecer objetivo respondendo:
  1. Qual veículo mais rodou no período e sua quilometragem total;
  2. Total de litros consumidos e comparativo entre média realizada e meta esperada;
  3. Análise comparativa do veículo líder frente ao restante da frota.
- **Saída Estruturada e Histórico:** Salva arquivos datados na pasta `relatorios/` em dois formatos:
  - `abastecimento_AAAA-MM-DD.xlsx` (com abas: `abastecimento`, `resumo_veiculo`, `Alertas_e_Desvios` e `Relatorio_Claude`).
  - `resumo_claude_AAAA-MM-DD.txt` (resumo textual rápido).

---

## Tecnologias Utilizadas

- **Python 3.10+**
- **Pandas & NumPy:** Tratamento, validação e agregação dos dados.
- **SQLAlchemy & PyODBC:** Conexão com Microsoft SQL Server (ODBC Driver 18).
- **XlsxWriter:** Geração das planilhas Excel multi-abas.
- **Anthropic SDK (`anthropic`):** Integração com a API do Claude.
- **Python-Dotenv:** Gerenciamento seguro de variáveis de ambiente.
>>>>>>> 9dae69b (update analisar frota)
