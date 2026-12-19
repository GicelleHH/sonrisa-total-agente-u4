import asyncio
import csv
import re
import uuid
from datetime import datetime
from typing import Any

import requests
from langchain_core.tools import tool

from .config import CLIENTES_CSV, INFO_CSV, MCP_CONTEXT7_URL, SOLICITUDES_CSV

FOLIO_RE = re.compile(r"^ST-\d{4}$", re.IGNORECASE)
TIPOS_CITA_VALIDOS = {"Cita Nueva", "Reprogramacion", "Cancelacion"}
PRIORIDADES_VALIDAS = {"Alta", "Media", "Baja"}

# Catalogo determinista para calculos (sin aritmetica mental del LLM)
PRECIOS_TRATAMIENTOS = {
    "limpieza": ("Limpieza Dental", 650.0),
    "resina": ("Resina Estetica", 850.0),
    "blanqueamiento": ("Blanqueamiento Dental", 2800.0),
    "ortodoncia": ("Valoracion de Ortodoncia", 500.0),
    "endodoncia": ("Valoracion de Endodoncia", 700.0),
    "valoracion": ("Valoracion General", 400.0),
}

# Configuracion declarativa del servidor MCP en linea (Context7)
MCP_SERVIDORES = {
    "context7": {
        "url": MCP_CONTEXT7_URL,
        "transport": "streamable_http",
    }
}


def _leer_clientes() -> list[dict[str, str]]:
    if not CLIENTES_CSV.exists():
        return []
    with CLIENTES_CSV.open("r", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _leer_info() -> list[dict[str, str]]:
    if not INFO_CSV.exists():
        return []
    with INFO_CSV.open("r", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def validar_registro_solicitud(
    codigo_paciente: str,
    tipo: str,
    servicio_y_fecha: str,
    prioridad: str,
    descripcion: str,
    costo_estimado_mxn: float = 0.0,
) -> tuple[bool, str, dict[str, Any]]:
    """Valida reglas de negocio antes de pausar en interrupt()."""
    codigo = (codigo_paciente or "").strip().upper()
    if not FOLIO_RE.match(codigo):
        return False, f"Error de validacion: '{codigo_paciente}' no tiene formato valido ST-0000 (ej. ST-1001).", {}

    clientes = _leer_clientes()
    paciente = next((c for c in clientes if c.get("codigo", "").strip().upper() == codigo), None)
    if not paciente:
        return False, f"Folio {codigo} no encontrado en el padron de pacientes de Sonrisa Total.", {}

    estatus = paciente.get("estatus", "").strip()
    if estatus.lower() != "activo":
        return (
            False,
            f"La cuenta {codigo} ({paciente.get('nombre', '')}) tiene estatus '{estatus}'. "
            "No es posible registrar citas hasta regularizar el servicio en recepcion.",
            {},
        )

    tipo_limpio = (tipo or "").strip()
    if tipo_limpio not in TIPOS_CITA_VALIDOS:
        return (
            False,
            f"Tipo '{tipo_limpio}' invalido. Usa exactamente: Cita Nueva, Reprogramacion o Cancelacion.",
            {},
        )

    prio_limpia = (prioridad or "Media").strip().capitalize()
    if prio_limpia not in PRIORIDADES_VALIDAS:
        prio_limpia = "Media"

    if len((servicio_y_fecha or "").strip()) < 4:
        return False, "Debes indicar el servicio y la fecha/horario deseado.", {}

    if len((descripcion or "").strip()) < 5:
        return False, "La descripcion debe tener al menos 5 caracteres.", {}

    payload = {
        "codigo_paciente": codigo,
        "nombre_paciente": paciente.get("nombre", ""),
        "tipo": tipo_limpio,
        "servicio_y_fecha": servicio_y_fecha.strip(),
        "prioridad": prio_limpia,
        "descripcion": descripcion.strip(),
        "costo_estimado_mxn": float(costo_estimado_mxn or 0.0),
    }
    return True, "OK", payload


def persistir_solicitud_cita(payload: dict[str, Any]) -> str:
    """Escribe la solicitud aprobada por un humano en datos/solicitudes_u4.csv."""
    folio = f"SOL-{uuid.uuid4().hex[:6].upper()}"
    existe = SOLICITUDES_CSV.exists()
    with SOLICITUDES_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not existe:
            writer.writerow(
                [
                    "folio",
                    "fecha_registro",
                    "codigo_cliente",
                    "tipo",
                    "servicio_y_fecha",
                    "prioridad",
                    "descripcion",
                    "costo_estimado_mxn",
                    "estatus",
                ]
            )
        writer.writerow(
            [
                folio,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                payload.get("codigo_paciente", ""),
                payload.get("tipo", ""),
                payload.get("servicio_y_fecha", ""),
                payload.get("prioridad", ""),
                payload.get("descripcion", ""),
                f"{float(payload.get('costo_estimado_mxn', 0.0)):.2f}",
                "Pendiente (Aprobada HITL)",
            ]
        )
    return folio


@tool
def consultar_paciente(codigo_paciente: str) -> str:
    """Consulta el nombre, servicio frecuente y estatus (Activo o Suspendido) de un paciente en clientes.csv.
    Exige formato ST-0000 (ej. ST-1001). Usala SIEMPRE antes de intentar agendar, reprogramar o cancelar una cita.
    """
    codigo = (codigo_paciente or "").strip().upper()
    if not codigo:
        return "Error de validacion: el codigo de paciente esta vacio. Usa el formato ST-0000 (ej. ST-1001)."
    if not FOLIO_RE.match(codigo):
        return f"Error de validacion: '{codigo_paciente}' no tiene formato valido ST-0000 (ej. ST-1001)."

    for row in _leer_clientes():
        if row.get("codigo", "").strip().upper() == codigo:
            return (
                f"Paciente {codigo}: {row.get('nombre', '')} | "
                f"Servicio frecuente: {row.get('servicio_frecuente', '')} | "
                f"Estatus: {row.get('estatus', '')}"
            )
    return f"Folio {codigo} no encontrado en el padron de pacientes de Sonrisa Total."


@tool
def consultar_info_clinica(tema: str) -> str:
    """Consulta informacion publica oficial de la Clinica Dental Sonrisa Total en info.csv.
    Temas validos (en minusculas y sin acentos): horarios, precios, servicios, ubicacion, politicas, requisitos, contacto.
    """
    t = (tema or "").strip().lower()
    if len(t) < 2:
        return "Error de validacion: indica un tema valido (horarios, precios, servicios, ubicacion, politicas, requisitos, contacto)."

    filas = _leer_info()
    # Busqueda exacta
    for row in filas:
        if row.get("tema", "").strip().lower() == t:
            return f"[{row.get('tema')}] {row.get('respuesta')}"
    # Busqueda parcial
    coincidencias = [
        f"[{r.get('tema')}] {r.get('respuesta')}"
        for r in filas
        if t in r.get("tema", "").lower() or t in r.get("respuesta", "").lower()
    ]
    if coincidencias:
        return "\n".join(coincidencias[:3])
    return "No cuento con ese dato en la base publica de Sonrisa Total; por favor confirma directamente con recepcion."


@tool
def calcular_cotizacion_y_politica(servicio: str, horas_anticipacion_cancelacion: float = 24.0) -> str:
    """Calcula de forma determinista el costo base estimado de un tratamiento dental en MXN y
    evalua si una cancelacion o reprogramacion es sin costo segun la politica de 12 horas.
    PROHIBIDO hacer calculos de precios o politicas de memoria; usa siempre esta herramienta.
    """
    clave = (servicio or "").strip().lower()
    if len(clave) < 3:
        return "Error de validacion: indica el nombre del tratamiento (limpieza, resina, blanqueamiento, ortodoncia, endodoncia o valoracion)."

    encontrado = None
    for k, val in PRECIOS_TRATAMIENTOS.items():
        if k in clave or clave in k:
            encontrado = val
            break

    if not encontrado:
        return (
            f"Servicio '{servicio}' no catalogado con precio base fijo. "
            "Servicios disponibles: limpieza, resina, blanqueamiento, ortodoncia, endodoncia, valoracion."
        )

    nombre_srv, precio = encontrado
    if horas_anticipacion_cancelacion < 0:
        return "Error de validacion: horas_anticipacion_cancelacion no puede ser negativo."

    sin_costo = horas_anticipacion_cancelacion >= 12.0
    nota_politica = (
        "SIN COSTO (cumple >= 12 horas de anticipacion)."
        if sin_costo
        else "CON POSIBLE CARGO / REGISTRO DE INASISTENCIA (< 12 horas de anticipacion)."
    )
    return (
        f"Servicio: {nombre_srv} | Costo base estimado: ${precio:,.2f} MXN "
        f"(confirmacion final en consulta presencial) | "
        f"Politica de cambio/cancelacion ({horas_anticipacion_cancelacion:.1f} h): {nota_politica}"
    )


@tool
def registrar_solicitud_cita(
    codigo_paciente: str,
    tipo: str,
    servicio_y_fecha: str,
    prioridad: str,
    descripcion: str,
    costo_estimado_mxn: float = 0.0,
) -> str:
    """Registra una solicitud de cita nueva, reprogramacion o cancelacion (Nivel 3 - REQUIERE aprobacion humana interrupt()).
    IMPORTANTE:
    1. Llama primero a consultar_paciente para verificar que el estatus sea Activo.
    2. Si es cita nueva con presupuesto, llama primero a calcular_cotizacion_y_politica.
    3. Valores validos de tipo: 'Cita Nueva', 'Reprogramacion', 'Cancelacion'.
    4. Valores validos de prioridad: 'Alta', 'Media', 'Baja'.
    """
    ok, msg, _ = validar_registro_solicitud(
        codigo_paciente, tipo, servicio_y_fecha, prioridad, descripcion, costo_estimado_mxn
    )
    if not ok:
        return msg
    return "Solicitud validada y en espera de aprobacion humana (interrupt)."


@tool
def consultar_dias_festivos_mx(anio: int = 2026, mes: int = 0) -> str:
    """Consulta la API publica Nager.Date de dias festivos oficiales en Mexico para verificar si la clinica abre.
    Si mes=0 devuelve todos los festivos del anio; si mes=1..12 filtra ese mes.
    Si la API falla, informa el error y NO adivines fechas.
    """
    if anio < 2000 or anio > 2035:
        return f"Error de validacion: anio {anio} fuera de rango permitido (2000-2035)."
    if mes < 0 or mes > 12:
        return f"Error de validacion: mes {mes} invalido (usa 0 para todo el anio o 1-12)."

    url = f"https://date.nager.at/api/v3/PublicHolidays/{anio}/MX"
    ultimo_error = ""
    for _ in range(2):
        try:
            resp = requests.get(url, timeout=8)
            if resp.status_code != 200:
                ultimo_error = f"HTTP {resp.status_code} desde {url}"
                continue
            data = resp.json()
            if mes > 0:
                prefijo = f"{anio}-{mes:02d}-"
                data = [d for d in data if str(d.get("date", "")).startswith(prefijo)]
            if not data:
                return f"No hay dias festivos oficiales registrados en Mexico para {anio}-{mes:02d}."
            resumen = "; ".join(f"{d['date']}: {d.get('localName', d.get('name', ''))}" for d in data[:8])
            return f"Festivos oficiales MX ({anio}{f'-{mes:02d}' if mes else ''}): {resumen}"
        except Exception as exc:
            ultimo_error = str(exc)

    return f"Servicio externo no disponible (tras 2 intentos: {ultimo_error}). No se pueden confirmar dias festivos; verifica con recepcion."


@tool
def consultar_clima_veracruz(dias: int = 1) -> str:
    """Consulta la API REST publica Open-Meteo para obtener el clima actual en Veracruz, Mexico
    (temperatura y precipitacion) para orientar a pacientes sobre su traslado a la clinica.
    """
    if dias < 1 or dias > 3:
        return "Error de validacion: dias debe estar entre 1 y 3."

    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=19.1738&longitude=-96.1342"
        "&current=temperature_2m,precipitation&timezone=America%2FMexico_City"
    )
    ultimo_error = ""
    for _ in range(2):
        try:
            resp = requests.get(url, timeout=8)
            if resp.status_code != 200:
                ultimo_error = f"HTTP {resp.status_code}"
                continue
            actual = resp.json().get("current", {})
            temp = actual.get("temperature_2m", "N/D")
            precip = actual.get("precipitation", "N/D")
            return f"Clima actual en Veracruz (fuente Open-Meteo): {temp} °C, precipitacion: {precip} mm."
        except Exception as exc:
            ultimo_error = str(exc)

    return f"Servicio de clima no disponible (tras 2 intentos: {ultimo_error})."


async def _llamar_mcp_context7(consulta: str) -> str:
    """Invoca resolve-library-id y query-docs en el servidor MCP remoto Context7."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    client = MultiServerMCPClient(MCP_SERVIDORES)
    tools = await client.get_tools()
    resolve_tool = next((t for t in tools if t.name == "resolve-library-id"), None)
    query_tool = next((t for t in tools if t.name == "query-docs"), None)
    if not query_tool:
        return f"Servidor MCP conectado pero no expuso query-docs. Tools: {[t.name for t in tools]}"

    lib_id = "/langchain-ai/langgraph"
    if resolve_tool:
        res_id = await resolve_tool.ainvoke({"libraryName": "langgraph", "query": consulta})
        texto_id = str(res_id)
        m = re.search(r"(/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", texto_id)
        if m:
            lib_id = m.group(1)

    resultado = await query_tool.ainvoke({"libraryId": lib_id, "query": consulta})
    return str(resultado)[:1200]


@tool
def consultar_documentacion_mcp(consulta: str) -> str:
    """Consulta documentacion tecnica en linea a traves del servidor MCP remoto Context7 (streamable_http).
    Usala cuando se solicite consultar informacion tecnica actualizada mediante el servidor MCP.
    """
    q = (consulta or "").strip()
    if len(q) < 4:
        return "Error de validacion: la consulta MCP debe tener al menos 4 caracteres."

    ultimo_error = ""
    for _ in range(2):
        try:
            salida = asyncio.run(_llamar_mcp_context7(q))
            return f"[MCP en linea {MCP_CONTEXT7_URL} - query-docs] {salida}"
        except BaseException as exc:
            # Maneja ExceptionGroup de anyio/mcp
            ultimo_error = str(exc)

    return f"Servidor MCP no disponible (tras 2 intentos: {ultimo_error})."


def crear_herramienta_memoria_larga(store):
    """Crea la herramienta para guardar preferencias persistentes del paciente en SqliteStore."""

    @tool
    def guardar_preferencia_paciente(codigo_paciente: str, clave: str, valor: str) -> str:
        """Guarda una preferencia estable del paciente (ej. turno_preferido='manana', dentista='Dra. Ruiz')
        en la memoria de largo plazo (SqliteStore) para futuras sesiones.
        """
        codigo = (codigo_paciente or "").strip().upper()
        if not FOLIO_RE.match(codigo):
            return f"Error de validacion: '{codigo_paciente}' no tiene formato valido ST-0000."
        c = (clave or "").strip()[:40]
        v = (valor or "").strip()[:200]
        if not c or not v:
            return "Error de validacion: clave y valor no pueden estar vacios."
        if store is None:
            return "Memoria de largo plazo no disponible en esta sesion."

        store.put(("paciente", codigo), c, {"valor": v, "actualizado": datetime.now().isoformat(timespec="seconds")})
        return f"Preferencia guardada en memoria persistente para {codigo}: {c} = {v}"

    return guardar_preferencia_paciente


HERRAMIENTAS_BASE = [
    consultar_paciente,
    consultar_info_clinica,
    calcular_cotizacion_y_politica,
    registrar_solicitud_cita,
    consultar_dias_festivos_mx,
    consultar_clima_veracruz,
    consultar_documentacion_mcp,
]