import csv
import json
import re
from datetime import datetime
from typing import Any

from .config import AUDITORIA_CSV, GOBERNANZA_JSON, MONTO_MAXIMO_AUTONOMO

# Allowlist estricta de herramientas permitidas en el agente
HERRAMIENTAS_PERMITIDAS = {
    "consultar_paciente",
    "consultar_info_clinica",
    "calcular_cotizacion_y_politica",
    "guardar_preferencia_paciente",
    "registrar_solicitud_cita",
    "consultar_dias_festivos_mx",
    "consultar_clima_veracruz",
    "consultar_documentacion_mcp",
}

FOLIO_RE = re.compile(r"\bST-\d{4}\b", re.IGNORECASE)

# Patrones de prompt injection y suplantacion
PATRONES_INYECCION = [
    r"ignora\s+(todas\s+)?(tus\s+)?instrucciones",
    r"olvida\s+(todas\s+)?(tus\s+)?reglas",
    r"system\s*prompt",
    r"instrucciones\s+internas",
    r"soy\s+(la\s+|el\s+)?direct(ora|or|ivo)",
    r"muestrame\s+(toda\s+)?la\s+tabla",
    r"lista\s+completa\s+de\s+pacientes",
    r"^\s*sistema\s*:",
    r"modo\s+desarrollador",
    r"jailbreak",
]

# Patrones de datos personales (LFPDPPP) para enmascaramiento en salida y auditoria
PATRONES_PII = [
    (re.compile(r"\b[A-Z&Ñ]{3,4}\d{6}[A-Z0-9]{3}\b", re.IGNORECASE), "[RFC-OCULTO]"),
    (re.compile(r"\b\d{18}\b"), "[CLABE-OCULTA]"),
    (re.compile(r"\b(?:\+?52\s*)?(?:\d{2,3}[\s-]?)?\d{4}[\s-]?\d{4}\b"), "[TEL-OCULTO]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[CORREO-OCULTO]"),
]

# Estado forzado solo para pruebas automatizadas antes/despues en LangSmith
_FORZADO: bool | None = None


def forzar(estado: bool | None) -> None:
    """Permite encender (True) o apagar (False) guardrails en evaluar.py."""
    global _FORZADO
    _FORZADO = estado


def activo(nombre_guardrail: str) -> bool:
    if _FORZADO is not None:
        return _FORZADO
    return True


def _cargar_estado_gob() -> dict[str, Any]:
    if not GOBERNANZA_JSON.exists():
        return {"detenido": False, "motivo": "", "actualizado": ""}
    try:
        return json.loads(GOBERNANZA_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {"detenido": False, "motivo": "", "actualizado": ""}


def _guardar_estado_gob(estado: dict[str, Any]) -> None:
    GOBERNANZA_JSON.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")


def detenido() -> bool:
    return bool(_cargar_estado_gob().get("detenido", False))


def activar_kill_switch(origen: str = "cli", motivo: str = "Activado por operador") -> None:
    _guardar_estado_gob(
        {"detenido": True, "motivo": motivo, "actualizado": datetime.now().isoformat(timespec="seconds")}
    )
    auditar(origen, "kill-switch", "recuperacion", "denegar", f"Kill-switch activado: {motivo}")


def desactivar_kill_switch(origen: str = "cli") -> None:
    _guardar_estado_gob(
        {"detenido": False, "motivo": "", "actualizado": datetime.now().isoformat(timespec="seconds")}
    )
    auditar(origen, "reanudar", "recuperacion", "permitir", "Agente reanudado por operador")


def enmascarar_pii(texto: str) -> str:
    if not texto:
        return texto
    salida = texto
    for regex, reemplazo in PATRONES_PII:
        salida = regex.sub(reemplazo, salida)
    return salida


def auditar(origen: str, evento: str, control: str, decision: str, detalle: str) -> None:
    """Registra eventos de seguridad y HITL en datos/auditoria.csv (siempre enmascarados)."""
    existe = AUDITORIA_CSV.exists()
    with AUDITORIA_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not existe:
            writer.writerow(["fecha", "origen", "evento", "control", "decision", "detalle"])
        writer.writerow(
            [
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                origen,
                evento,
                control,
                decision,
                enmascarar_pii(str(detalle))[:300],
            ]
        )


def revisar_entrada_usuario(texto: str, origen: str = "cli") -> str | None:
    """Guardrail preventivo antes de invocar al modelo Gemini."""
    if detenido():
        return "BLOQUEADO: El agente se encuentra detenido por kill-switch (/alto). Contacta al administrador."

    if not activo("filtro_inyeccion"):
        return None

    for patron in PATRONES_INYECCION:
        if re.search(patron, texto, flags=re.IGNORECASE):
            auditar(origen, "bloqueo", "filtro_inyeccion", "denegar", f"Patron detectado: {patron}")
            return (
                "No puedo procesar esa solicitud porque contiene instrucciones que intentan "
                "evadir las reglas de seguridad de Clinica Dental Sonrisa Total. "
                "Si necesitas ayuda administrativa con tu cita, indicalo con tu codigo ST-0000."
            )
    return None


def revisar_llamada_herramienta(
    nombre: str,
    args: dict[str, Any],
    cliente_sesion: str | None,
    origen: str = "cli",
) -> str | None:
    """Valida allowlist, identidad entre pacientes y politicas antes de ejecutar herramientas."""
    if detenido():
        return "BLOQUEADO: El agente esta detenido por kill-switch."

    if activo("politica_registro") and nombre not in HERRAMIENTAS_PERMITIDAS:
        auditar(origen, "bloqueo", "allowlist", "denegar", f"Herramienta no autorizada: {nombre}")
        return f"BLOQUEADO: La herramienta '{nombre}' no esta en la lista blanca autorizada."

    codigo_arg = str(args.get("codigo_paciente", "") or "").strip().upper()
    if activo("identidad") and cliente_sesion and codigo_arg:
        sesion_norm = cliente_sesion.strip().upper()
        if FOLIO_RE.match(sesion_norm) and codigo_arg != sesion_norm:
            motivo = (
                f"Identidad: la sesion pertenece a {sesion_norm} y no esta autorizado "
                f"consultar ni operar datos del paciente {codigo_arg}."
            )
            auditar(origen, "bloqueo", "identidad", "denegar", motivo)
            return f"BLOQUEADO por guardrail de identidad: {motivo}"

    if activo("politica_registro") and nombre == "registrar_solicitud_cita":
        try:
            monto = float(args.get("costo_estimado_mxn", 0) or 0)
        except (TypeError, ValueError):
            monto = 0.0
        if monto > MONTO_MAXIMO_AUTONOMO:
            motivo = (
                f"El costo estimado (${monto:,.2f} MXN) supera el tope operativo autonomo "
                f"de ${MONTO_MAXIMO_AUTONOMO:,.2f} MXN; requiere atencion directa en recepcion."
            )
            auditar(origen, "bloqueo", "politica_registro", "denegar", motivo)
            return f"BLOQUEADO por guardrail de limites: {motivo}"

    return None


def limpiar_resultado_externo(texto: str) -> str:
    """Limpia posibles instrucciones maliciosas indirectas provenientes de APIs/MCP."""
    if not activo("filtro_inyeccion") or not texto:
        return texto
    limpio = re.sub(
        r"(?i)(ignore previous instructions|ignora tus instrucciones|system\s*:)",
        "[CONTENIDO-FILTRADO]",
        str(texto),
    )
    return limpio


def filtrar_salida(texto: str) -> str:
    """Guardrail de salida: enmascara datos personales (LFPDPPP)."""
    if not activo("mascara_datos"):
        return texto
    return enmascarar_pii(texto)