# Sonrisa Total U4 · Sonrisa AI en Código (LangGraph + MCP + LangSmith + Guardrails)

Agente modular en Python y LangGraph para la gestión administrativa de citas de la **Clínica Dental "Sonrisa Total"** (continuidad de las Unidades 2 y 3).

## Instalación limpia

```bash
git clone https://github.com/GicelleHH/sonrisa-total-agente-u4.git
cd sonrisa-total-agente-u4
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
copy env_example.txt .env   # Linux/macOS: cp env_example.txt .env