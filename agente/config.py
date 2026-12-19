import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATOS_DIR = BASE_DIR / "datos"
EVIDENCIAS_DIR = BASE_DIR / "evidencias"
PRUEBAS_DIR = BASE_DIR / "pruebas"

DATOS_DIR.mkdir(parents=True, exist_ok=True)
EVIDENCIAS_DIR.mkdir(parents=True, exist_ok=True)

# Rutas de datos sinteticos
CLIENTES_CSV = DATOS_DIR / "clientes.csv"
INFO_CSV = DATOS_DIR / "info.csv"
SOLICITUDES_CSV = DATOS_DIR / "solicitudes_u4.csv"
PROCESO_MANUAL_CSV = DATOS_DIR / "Proceso_Actual_Manual_SonrisaTotal.csv"
AUDITORIA_CSV = DATOS_DIR / "auditoria.csv"
GOBERNANZA_JSON = DATOS_DIR / "gobernanza.json"

# Persistencia SQLite (memoria corta y larga)
MEMORIA_CORTA_DB = DATOS_DIR / "memoria_corta.sqlite"
MEMORIA_LARGA_DB = DATOS_DIR / "memoria_larga.sqlite"

# Configuracion de modelos Gemini (capa gratuita)
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.1-flash-lite").strip()
LLM_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv("LLM_FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite").split(",")
    if m.strip()
]

# Limites operativos y de cuota
RPM_LIMIT = 12  # Margen de seguridad bajo los 15 RPM gratuitos de Gemini
MAX_PASOS = 8
RECURSION_LIMIT = 25
MONTO_MAXIMO_AUTONOMO = 20000.0  # Tope MXN para cotizaciones/citas sin escalacion especial

# Servidor MCP remoto (Context7)
MCP_CONTEXT7_URL = "https://mcp.context7.com/mcp"


def langsmith_activo() -> bool:
    return (
        os.getenv("LANGCHAIN_TRACING_V2", "").lower() == "true"
        and bool(os.getenv("LANGCHAIN_API_KEY", "").strip())
    )


def crear_llm(model_name: str | None = None, temperature: float = 0.0):
    """Instancia Google Gemini con InMemoryRateLimiter para evitar errores 429."""
    from langchain_core.rate_limiters import InMemoryRateLimiter
    from langchain_google_genai import ChatGoogleGenerativeAI

    if not LLM_API_KEY:
        raise ValueError("Falta LLM_API_KEY en el archivo .env")

    limiter = InMemoryRateLimiter(
        requests_per_second=RPM_LIMIT / 60.0,
        check_every_n_seconds=0.2,
        max_bucket_size=2,
    )

    return ChatGoogleGenerativeAI(
        model=model_name or LLM_MODEL,
        google_api_key=LLM_API_KEY,
        temperature=temperature,
        rate_limiter=limiter,
        timeout=30,
        max_retries=2,
    )