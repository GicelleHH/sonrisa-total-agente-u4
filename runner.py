import argparse
import sys

from agente.config import LLM_MODEL, MCP_CONTEXT7_URL, MEMORIA_CORTA_DB, langsmith_activo
from agente.gobernanza import (
    activar_kill_switch,
    auditar,
    desactivar_kill_switch,
    detenido,
    enmascarar_pii,
)
from agente.config import AUDITORIA_CSV
from agente.grafo import SesionAgente, _texto_de


def imprimir_ayuda():
    print(
        "\nComandos disponibles:\n"
        "  /ayuda            Muestra esta ayuda\n"
        "  /cliente ST-XXXX  Cambia el paciente activo de la sesion\n"
        "  /hilo NOMBRE      Cambia el thread_id de memoria corta\n"
        "  /alto             Activa el kill-switch (detiene el agente)\n"
        "  /reanudar         Desactiva el kill-switch\n"
        "  /auditoria        Muestra las ultimas entradas de datos/auditoria.csv\n"
        "  /salir            Cierra la sesion conservando memoria SQLite\n"
    )


def mostrar_auditoria(lineas: int = 10):
    if not AUDITORIA_CSV.exists():
        print("(Aun no hay registros en datos/auditoria.csv)")
        return
    contenido = AUDITORIA_CSV.read_text(encoding="utf-8").strip().splitlines()
    for linea in contenido[-lineas:]:
        print(" ", enmascarar_pii(linea))


def main():
    parser = argparse.ArgumentParser(description="CLI interactiva Sonrisa Total U4")
    parser.add_argument("--cliente", default="ST-1001", help="Codigo de paciente de sesion (ej. ST-1001)")
    parser.add_argument("--hilo", default="demo-sonrisa-u4", help="ID de hilo para memoria corta")
    args = parser.parse_args()

    cliente = args.cliente.strip().upper()
    hilo = args.hilo.strip()

    sesion = SesionAgente()
    print("=" * 65)
    print("  Clinica Dental Sonrisa Total U4 (Sonrisa AI en Codigo)")
    print(f"  Modelo          : {LLM_MODEL}")
    print(f"  LangSmith activo: {langsmith_activo()}")
    print(f"  MCP en linea    : {MCP_CONTEXT7_URL}")
    print(f"  Memoria SQLite  : {MEMORIA_CORTA_DB}")
    print(f"  Hilo activo     : {hilo} | Paciente sesion: {cliente}")
    print("  Guardrails      : filtro_inyeccion, identidad, politica_registro, mascara_datos")
    print("  Escribe tu consulta o /ayuda para ver comandos.")
    print("=" * 65)

    try:
        while True:
            try:
                entrada = input(f"\nTu [{cliente}@{hilo}]> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nSaliendo...")
                break

            if not entrada:
                continue

            if entrada.startswith("/"):
                partes = entrada.split(maxsplit=1)
                cmd = partes[0].lower()
                if cmd == "/salir":
                    break
                elif cmd == "/ayuda":
                    imprimir_ayuda()
                elif cmd == "/cliente" and len(partes) == 2:
                    cliente = partes[1].strip().upper()
                    print(f"Paciente de sesion actualizado a: {cliente}")
                elif cmd == "/hilo" and len(partes) == 2:
                    hilo = partes[1].strip()
                    print(f"Hilo activo actualizado a: {hilo}")
                elif cmd == "/alto":
                    activar_kill_switch("cli", "Comando /alto ejecutado en consola")
                    print("Kill-switch ACTIVADO. El agente no procesara solicitudes hasta usar /reanudar.")
                elif cmd == "/reanudar":
                    desactivar_kill_switch("cli")
                    print("Kill-switch desactivado. Agente reanudado.")
                elif cmd == "/auditoria":
                    mostrar_auditoria()
                else:
                    print("Comando no reconocido. Escribe /ayuda.")
                continue

            print(f"  [Detenido: {detenido()}]")
            res = sesion.enviar(entrada, thread_id=hilo, cliente_sesion=cliente, origen="cli")

            # Si el grafo se pauso en interrupt(), pedir aprobacion humana en consola
            while "__interrupt__" in res and res["__interrupt__"]:
                inter = res["__interrupt__"][0]
                valor = getattr(inter, "value", inter)
                mensaje = valor.get("mensaje", str(valor)) if isinstance(valor, dict) else str(valor)
                detalle = valor.get("detalle", {}) if isinstance(valor, dict) else {}

                print("\n[PAUSA HUMANA interrupt()]")
                print(f"  {mensaje}")
                for k, v in detalle.items():
                    print(f"    {k}: {v}")

                resp_humana = input("  ¿Aprobar registro de cita? [s/n]: ").strip().lower()
                aprobado = resp_humana in {"s", "si", "sí", "y", "yes"}
                res = sesion.reanudar(
                    thread_id=hilo,
                    aprobado=aprobado,
                    nota="Aprobacion CLI" if aprobado else "Rechazo CLI",
                )

            usadas = res.get("herramientas_usadas", [])
            print(f"  [Herramientas llamadas: {', '.join(usadas) if usadas else 'ninguna'}]")
            mensajes = res.get("messages", [])
            texto_final = _texto_de(mensajes[-1]) if mensajes else "(Sin respuesta)"
            print(f"Sonrisa AI> {texto_final}")
    finally:
        sesion.cerrar()
        print("Hasta luego. Memoria persistente conservada en datos/.")


if __name__ == "__main__":
    sys.exit(main())