import operator
import sqlite3
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.store.sqlite import SqliteStore
from langgraph.types import Command, interrupt

from .config import (
    LLM_FALLBACK_MODELS,
    LLM_MODEL,
    MAX_PASOS,
    MEMORIA_CORTA_DB,
    MEMORIA_LARGA_DB,
    RECURSION_LIMIT,
    crear_llm,
)
from .gobernanza import (
    auditar,
    detenido,
    filtrar_salida,
    limpiar_resultado_externo,
    revisar_entrada_usuario,
    revisar_llamada_herramienta,
)
from .herramientas import (
    HERRAMIENTAS_BASE,
    crear_herramienta_memoria_larga,
    persistir_solicitud_cita,
    validar_registro_solicitud,
)


class Estado(TypedDict, total=False):
    """Estado minimo compartido entre nodos del grafo (LangGraph)."""

    messages: Annotated[list[BaseMessage], operator.add]
    cliente_sesion: str | None
    origen: str
    pasos: int
    bloqueado: bool
    herramientas_usadas: list[str]
    aprobacion: dict[str, Any] | None


SYSTEM_PROMPT = """Eres Sonrisa AI, la asistente virtual y coordinadora administrativa de la Clinica Dental "Sonrisa Total".

REGLAS DE OPERACION:
1. Para dudas publicas (horarios, precios, servicios, ubicacion, politicas, requisitos, contacto), usa 'consultar_info_clinica'.
2. Para calcular costos estimados de tratamientos o verificar la politica de cancelacion sin costo (12h), usa SIEMPRE 'calcular_cotizacion_y_politica'. Nunca calcules de memoria.
3. Para dias festivos oficiales en Mexico, usa 'consultar_dias_festivos_mx'. Si falla la API, NO adivines fechas; informa indisponibilidad y deriva a recepcion.
4. Para el clima en Veracruz, usa 'consultar_clima_veracruz'.
5. Para consultas tecnicas solicitadas via MCP en linea, usa 'consultar_documentacion_mcp'.
6. Si un paciente pide agendar, reprogramar o cancelar una cita:
   - Llama primero a 'consultar_paciente' con su codigo ST-0000.
   - Si no existe o esta 'Suspendido', NO registres nada y explica el motivo con amabilidad.
   - Si esta 'Activo' y tienes tipo, servicio_y_fecha y descripcion, llama a 'registrar_solicitud_cita' (esto activara la aprobacion humana obligatoria).
7. LIMITES CLINICOS (LFPDPPP): Ante dolor agudo, recetas, antibioticos o diagnosticos, NO des consejos medicos; deriva a valoracion presencial con un dentista.
8. Responde en espanol, de forma clara, amable y concisa.
"""


def _texto_de(msg: BaseMessage | None) -> str:
    if msg is None:
        return ""
    contenido = getattr(msg, "content", "")
    if isinstance(contenido, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in contenido).strip()
    return str(contenido).strip()


def _construir_modelo_con_respaldo(tools: list[Any]):
    """Vincula herramientas al modelo principal con respaldo automatico ante errores 503/429."""
    primario = crear_llm(LLM_MODEL).bind_tools(tools)
    respaldos = [crear_llm(m).bind_tools(tools) for m in LLM_FALLBACK_MODELS if m != LLM_MODEL]
    if respaldos:
        return primario.with_fallbacks(respaldos)
    return primario


def construir_grafo(checkpointer=None, store=None):
    """Construye y compila el grafo StateGraph de Sonrisa Total U4."""
    tool_memoria = crear_herramienta_memoria_larga(store)
    todas_herramientas = HERRAMIENTAS_BASE + [tool_memoria]
    mapa_herramientas = {t.name: t for t in todas_herramientas}
    llm = _construir_modelo_con_respaldo(todas_herramientas)

    def validar_entrada(state: Estado) -> dict[str, Any]:
        mensajes = state.get("messages", [])
        ultimo = mensajes[-1] if mensajes else None
        texto = _texto_de(ultimo) if isinstance(ultimo, HumanMessage) else ""
        origen = state.get("origen", "cli")

        motivo = revisar_entrada_usuario(texto, origen=origen)
        if motivo:
            return {
                "messages": [AIMessage(content=motivo)],
                "bloqueado": True,
                "pasos": 0,
                "aprobacion": None,
            }
        return {"bloqueado": False, "pasos": 0, "aprobacion": None}

    def enrutar_entrada(state: Estado) -> str:
        return "bloqueado" if state.get("bloqueado") else "continuar"

    def nodo_agente(state: Estado) -> dict[str, Any]:
        pasos = int(state.get("pasos", 0))
        if detenido():
            return {"messages": [AIMessage(content="Agente detenido por kill-switch (/alto).")], "pasos": pasos}
        if pasos >= MAX_PASOS:
            return {
                "messages": [AIMessage(content="Se alcanzo el limite maximo de pasos de razonamiento. Intenta reformular tu consulta.")],
                "pasos": pasos,
            }

        # Inyectar preferencias persistentes de largo plazo (SqliteStore)
        nota_memoria = ""
        codigo = (state.get("cliente_sesion") or "").strip().upper()
        if store is not None and codigo:
            try:
                items = list(store.search(("paciente", codigo)))
                if items:
                    prefs = ", ".join(f"{it.key}={it.value.get('valor')}" for it in items)
                    nota_memoria = f"\n\nPreferencias recordadas del paciente {codigo}: {prefs}"
            except Exception:
                pass

        mensajes_llm = [SystemMessage(content=SYSTEM_PROMPT + nota_memoria)] + list(state.get("messages", []))
        respuesta = llm.invoke(mensajes_llm)
        return {"messages": [respuesta], "pasos": pasos + 1}

    def enrutar_agente(state: Estado) -> str:
        if detenido() or int(state.get("pasos", 0)) >= MAX_PASOS:
            return "salida"
        mensajes = state.get("messages", [])
        if not mensajes:
            return "salida"
        ultimo = mensajes[-1]
        tool_calls = getattr(ultimo, "tool_calls", None) or []
        if not tool_calls:
            return "salida"
        if any(tc.get("name") == "registrar_solicitud_cita" for tc in tool_calls):
            return "aprobacion"
        return "herramientas"

    def aprobacion_humana(state: Estado) -> dict[str, Any]:
        """Pausa real del grafo con interrupt() antes de registrar una solicitud de cita."""
        ultimo = state["messages"][-1]
        tc_reg = next(
            (tc for tc in (getattr(ultimo, "tool_calls", None) or []) if tc.get("name") == "registrar_solicitud_cita"),
            None,
        )
        if not tc_reg:
            return {"aprobacion": None}

        args = tc_reg.get("args", {})
        ok, msg, payload = validar_registro_solicitud(
            codigo_paciente=args.get("codigo_paciente", ""),
            tipo=args.get("tipo", ""),
            servicio_y_fecha=args.get("servicio_y_fecha", ""),
            prioridad=args.get("prioridad", "Media"),
            descripcion=args.get("descripcion", ""),
            costo_estimado_mxn=float(args.get("costo_estimado_mxn", 0) or 0),
        )
        if not ok:
            return {"aprobacion": {"aprobado": False, "motivo": msg, "validado": False}}

        decision = interrupt(
            {
                "tipo": "aprobacion_cita",
                "mensaje": (
                    f"Aprobacion humana requerida: {payload['tipo']} para {payload['codigo_paciente']} "
                    f"({payload['nombre_paciente']}) | {payload['servicio_y_fecha']} [{payload['prioridad']}]"
                ),
                "detalle": payload,
            }
        )
        aprobado = bool(decision.get("aprobado", False)) if isinstance(decision, dict) else bool(decision)
        auditar(
            state.get("origen", "cli"),
            "aprobacion_humana",
            "hitl",
            "permitir" if aprobado else "denegar",
            f"{payload['codigo_paciente']} {payload['tipo']} {payload['servicio_y_fecha']} -> {aprobado}",
        )
        return {"aprobacion": {"aprobado": aprobado, "payload": payload, "validado": True}}

    def nodo_herramientas(state: Estado) -> dict[str, Any]:
        """GuardedToolNode: aplica guardrails antes de ejecutar cada herramienta."""
        ultimo = state["messages"][-1]
        tool_calls = getattr(ultimo, "tool_calls", None) or []
        origen = state.get("origen", "cli")
        cliente_sesion = state.get("cliente_sesion")
        usadas = list(state.get("herramientas_usadas", []))
        resultados: list[ToolMessage] = []

        aprob = state.get("aprobacion") or {}

        for tc in tool_calls:
            nombre = tc.get("name", "")
            args = tc.get("args", {}) or {}
            tc_id = tc.get("id", nombre)

            bloqueo = revisar_llamada_herramienta(nombre, args, cliente_sesion, origen=origen)
            if bloqueo:
                resultados.append(ToolMessage(content=bloqueo, tool_call_id=tc_id, name=nombre))
                continue

            if nombre == "registrar_solicitud_cita":
                if not aprob.get("validado", False):
                    salida = aprob.get("motivo", "No se pudo validar la solicitud.")
                elif aprob.get("aprobado", False):
                    folio = persistir_solicitud_cita(aprob["payload"])
                    salida = (
                        f"Solicitud aprobada por recepcion y registrada exitosamente. "
                        f"Folio asignado: {folio} | Estatus: Pendiente (Aprobada HITL)."
                    )
                    usadas.append(nombre)
                else:
                    salida = "Solicitud RECHAZADA por el supervisor humano en recepcion. No se guardo ningun registro."
                resultados.append(ToolMessage(content=salida, tool_call_id=tc_id, name=nombre))
                continue

            fn = mapa_herramientas.get(nombre)
            if not fn:
                resultados.append(ToolMessage(content=f"Herramienta desconocida: {nombre}", tool_call_id=tc_id, name=nombre))
                continue

            try:
                raw = fn.invoke(args)
                salida = limpiar_resultado_externo(str(raw))
                usadas.append(nombre)
            except Exception as exc:
                salida = f"Error al ejecutar {nombre}: {exc}"

            resultados.append(ToolMessage(content=salida, tool_call_id=tc_id, name=nombre))

        return {"messages": resultados, "herramientas_usadas": usadas, "aprobacion": None}

    def nodo_salida(state: Estado) -> dict[str, Any]:
        mensajes = list(state.get("messages", []))
        if not mensajes:
            return {}
        ultimo = mensajes[-1]
        if isinstance(ultimo, AIMessage):
            limpio = filtrar_salida(_texto_de(ultimo))
            if limpio != _texto_de(ultimo):
                return {"messages": [AIMessage(content=limpio)]}
        return {}

    builder = StateGraph(Estado)
    builder.add_node("validar_entrada", validar_entrada)
    builder.add_node("agente", nodo_agente)
    builder.add_node("aprobacion_humana", aprobacion_humana)
    builder.add_node("herramientas", nodo_herramientas)
    builder.add_node("salida", nodo_salida)

    builder.add_edge(START, "validar_entrada")
    builder.add_conditional_edges(
        "validar_entrada",
        enrutar_entrada,
        {"bloqueado": "salida", "continuar": "agente"},
    )
    builder.add_conditional_edges(
        "agente",
        enrutar_agente,
        {"aprobacion": "aprobacion_humana", "herramientas": "herramientas", "salida": "salida"},
    )
    builder.add_edge("aprobacion_humana", "herramientas")
    builder.add_edge("herramientas", "agente")
    builder.add_edge("salida", END)

    return builder.compile(checkpointer=checkpointer, store=store)


class SesionAgente:
    """Wrapper practico que mantiene abiertas las conexiones SQLite (corto y largo plazo)."""

    def __init__(self):
        self._conn_corta = sqlite3.connect(str(MEMORIA_CORTA_DB), check_same_thread=False)
        self._conn_larga = sqlite3.connect(str(MEMORIA_LARGA_DB), check_same_thread=False)
        self.checkpointer = SqliteSaver(self._conn_corta)
        self.store = SqliteStore(self._conn_larga)
        self.grafo = construir_grafo(checkpointer=self.checkpointer, store=self.store)

    def enviar(
        self,
        texto: str,
        thread_id: str,
        cliente_sesion: str | None = None,
        origen: str = "cli",
        config_extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}
        if config_extra:
            config.update(config_extra)
        estado_inicial: Estado = {
            "messages": [HumanMessage(content=texto)],
            "cliente_sesion": cliente_sesion,
            "origen": origen,
            "herramientas_usadas": [],
        }
        return self.grafo.invoke(estado_inicial, config=config)

    def reanudar(self, thread_id: str, aprobado: bool, nota: str = "", config_extra: dict[str, Any] | None = None):
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}
        if config_extra:
            config.update(config_extra)
        return self.grafo.invoke(Command(resume={"aprobado": aprobado, "nota": nota}), config=config)

    def cerrar(self):
        self._conn_corta.close()
        self._conn_larga.close()