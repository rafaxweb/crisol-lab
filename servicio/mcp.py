"""Servidor MCP (stdio) del laboratorio temporal del Aprendedor.

Expone una interfaz acotada y versionada para que el agente (cliente) solicite
crear, ejecutar, transferir archivos, consultar y cerrar anticipadamente sus
laboratorios. El dueño del host sigue administrando el servicio: aquí no hay
ninguna operación de administración del host (ni política, ni imágenes, ni
redes, ni Docker directo).

Reglas de autorización aplicadas en **cada** operación:

- el propietario del laboratorio se fija al arrancar el servidor para un
  cliente (variable de entorno ``APRENDEDOR_CLIENTE``); no viaja como
  argumento de herramienta, así que un cliente no puede suplantar a otro;
- un laboratorio de otro cliente, desconocido o caducado se deniega con el
  mismo mensaje genérico, sin revelar datos ni tocar el laboratorio ajeno;
- la vigencia se comprueba con el reloj del host en cada operación, aunque el
  host todavía no haya pasado su barrido de limpieza.

Transporte: JSON-RPC 2.0 por líneas (una por mensaje, sin saltos embebidos),
según el transporte stdio de MCP. Se implementa el protocolo con
``initialize`` / ``notifications/initialized`` / ``tools/list`` / ``tools/call``
de las revisiones legacy (hasta ``2025-11-25``). Solo biblioteca estándar.

Versión de esta interfaz: ``VERSION_INTERFAZ`` (declarada también en
``pyproject.toml`` bajo ``[tool.aprendedor-laboratorio]``).
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Callable, Sequence, TextIO

from .ciclo import DuracionInvalida, Registro, ServicioCiclo
from .entorno import (
    USUARIO_POR_DEFECTO,
    PoliticaEntorno,
    ServicioEntorno,
    TIPO_CONTENEDOR,
    validar_identificador,
)

VERSION_INTERFAZ = "1.0.0"
NOMBRE_SERVIDOR = "aprendedor-laboratorio"

# Revisiones del protocolo MCP con handshake ``initialize`` (legacy) que
# entiende este servidor; se prefiere la más reciente.
VERSIONES_PROTOCOLO = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

MAX_BYTES_TRANSFERENCIA = 1024 * 1024
MAX_ARGS_COMANDO = 64
MAX_LONGITUD_COMANDO = 4096
RAIZ_TRABAJO = "/tmp/laboratorio"

_RE_PROPIETARIO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_RE_RUTA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

NO_DISPONIBLE = "laboratorio no disponible"


class ErrorInterfaz(Exception):
    """Fallo de una operación solicitada por el cliente."""


class LaboratorioNoDisponible(ErrorInterfaz):
    """Laboratorio ajeno, desconocido, cerrado o caducado."""


class SolicitudInvalida(ErrorInterfaz):
    """Argumentos rechazados por la interfaz."""


class OperacionFallida(ErrorInterfaz):
    """La operación se intentó y no se pudo completar."""


def ejecutar_en_contenedor(identificador: str, comando: Sequence[str]) -> dict:
    """Ejecuta un comando dentro del laboratorio, como usuario no root.

    Es la implementación real del ejecutor; en pruebas se inyecta un doble.
    """
    validar_identificador(identificador)
    resultado = subprocess.run(
        [
            "docker",
            "exec",
            "--user",
            USUARIO_POR_DEFECTO,
            "--workdir",
            "/tmp",
            identificador,
            *comando,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "codigo": resultado.returncode,
        "salida": resultado.stdout or "",
        "error": resultado.stderr or "",
    }


def transferir_a_contenedor(identificador: str, ruta: str, datos: bytes) -> None:
    """Escribe un archivo dentro del laboratorio (sin tocar el host).

    El destino ya llega validado y confinado a ``RAIZ_TRABAJO``. Se pasa como
    argumento posicional al shell del contenedor, nunca interpolado.
    """
    validar_identificador(identificador)
    guion = 'mkdir -p "$(dirname "$1")" && cat > "$1"'
    resultado = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "--user",
            USUARIO_POR_DEFECTO,
            "--workdir",
            "/tmp",
            identificador,
            "sh",
            "-c",
            guion,
            "sh",
            ruta,
        ],
        input=datos,
        capture_output=True,
        check=False,
    )
    if resultado.returncode != 0:
        detalle = (resultado.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"no se pudo transferir el archivo: {detalle}")


def _validar_propietario(propietario: str) -> str:
    if not isinstance(propietario, str) or not _RE_PROPIETARIO.match(propietario):
        raise ValueError(f"propietario no válido: {propietario!r}")
    return propietario


def _validar_ruta(ruta: str) -> str:
    if not isinstance(ruta, str) or not _RE_RUTA.match(ruta):
        raise SolicitudInvalida("ruta de destino no válida")
    if any(parte in ("", ".", "..") for parte in ruta.split("/")):
        raise SolicitudInvalida("ruta de destino no válida")
    return ruta


class InterfazLaboratorio:
    """Operaciones acotadas de un cliente sobre sus laboratorios temporales.

    - ``propietario``: identidad del cliente, fijada al arrancar el servidor.
    - ``ciclo``: servicio del host que registra y limita la vigencia.
    - ``ruta_registro``: registro de laboratorios que escribe ``ciclo``.
    - ``ruta_propietarios``: registro auxiliar (mismo formato) donde se anota
      el propietario y la elección de Internet de cada laboratorio.
    - ``ejecutor`` y ``transferidor``: dobles inyectables en pruebas.
    - ``reloj``: segundos epoch; por defecto ``time.time``.
    """

    def __init__(
        self,
        propietario: str,
        ciclo: ServicioCiclo,
        ruta_registro: str | Path,
        ruta_propietarios: str | Path,
        *,
        entorno: ServicioEntorno,
        ejecutor: Callable[[str, Sequence[str]], dict] | None = None,
        transferidor: Callable[[str, str, bytes], None] | None = None,
        reloj: Callable[[], float] = time.time,
    ) -> None:
        self._propietario = _validar_propietario(propietario)
        self._ciclo = ciclo
        self._entorno = entorno
        self._registro_labs = Registro(ruta_registro)
        self._registro_propietarios = Registro(ruta_propietarios)
        self._ejecutor = ejecutor if ejecutor is not None else ejecutar_en_contenedor
        self._transferidor = (
            transferidor if transferidor is not None else transferir_a_contenedor
        )
        self._reloj = reloj

    @property
    def propietario(self) -> str:
        return self._propietario

    # --- Registros auxiliares -------------------------------------------

    def _anotar_propietario(self, identificador: str, internet: bool) -> None:
        self._registro_propietarios.cargar()
        self._registro_propietarios.poner(
            {
                "id": identificador,
                "propietario": self._propietario,
                "internet": bool(internet),
            }
        )

    def _propietario_de(self, identificador: str) -> dict | None:
        try:
            self._registro_propietarios.cargar()
            return self._registro_propietarios.obtener(identificador)
        except Exception as exc:  # registro ilegible: se deniega sin filtrar
            raise LaboratorioNoDisponible(NO_DISPONIBLE) from exc

    def _laboratorio(self, identificador: str) -> dict | None:
        try:
            self._registro_labs.cargar()
            return self._registro_labs.obtener(identificador)
        except Exception as exc:
            raise OperacionFallida("registro de laboratorios no disponible") from exc

    # --- Autorización ---------------------------------------------------

    def _autorizar(self, identificador: object) -> tuple[dict, dict]:
        """Devuelve (laboratorio, anotación) o deniega con mensaje genérico."""
        if not isinstance(identificador, str):
            raise LaboratorioNoDisponible(NO_DISPONIBLE)
        try:
            validar_identificador(identificador)
        except ValueError:
            raise LaboratorioNoDisponible(NO_DISPONIBLE) from None
        anotacion = self._propietario_de(identificador)
        if anotacion is None or anotacion.get("propietario") != self._propietario:
            raise LaboratorioNoDisponible(NO_DISPONIBLE)
        laboratorio = self._laboratorio(identificador)
        if laboratorio is None or laboratorio.get("estado") != "activo":
            raise LaboratorioNoDisponible(NO_DISPONIBLE)
        if float(self._reloj()) >= float(laboratorio["vence"]):
            raise LaboratorioNoDisponible(NO_DISPONIBLE)
        return laboratorio, anotacion

    # --- Operaciones ----------------------------------------------------

    def crear(
        self,
        duracion_minutos: float | None = None,
        internet: bool = False,
    ) -> dict:
        """Crea un laboratorio propio; la duración la acota el host."""
        if not isinstance(internet, bool):
            raise SolicitudInvalida("internet debe ser booleano")
        duracion: timedelta | None = None
        if duracion_minutos is not None:
            if (
                isinstance(duracion_minutos, bool)
                or not isinstance(duracion_minutos, (int, float))
                or not math.isfinite(float(duracion_minutos))
                or duracion_minutos <= 0
            ):
                raise SolicitudInvalida("duración no válida")
            duracion = timedelta(minutes=float(duracion_minutos))
        try:
            laboratorio = self._ciclo.crear(
                duracion,
                arrancador=lambda identificador: self._entorno.crear(
                    identificador, internet=internet
                ),
            )
        except DuracionInvalida as exc:
            raise SolicitudInvalida("duración no válida") from exc
        except ErrorInterfaz:
            raise
        except Exception:
            raise OperacionFallida("no se pudo crear el laboratorio") from None
        try:
            self._anotar_propietario(laboratorio["id"], internet)
        except Exception:
            # Sin propietario anotado no debe quedar un contenedor vivo.
            self._ciclo.cerrar(laboratorio["id"])
            raise OperacionFallida("no se pudo registrar el laboratorio") from None
        return {
            "laboratorio": laboratorio["id"],
            "vence": laboratorio["vence"],
            "duracion_segundos": laboratorio["duracion"],
            "internet": internet,
        }

    def ejecutar(self, identificador: object, comando: object) -> dict:
        self._autorizar(identificador)
        if not isinstance(comando, (list, tuple)) or not comando:
            raise SolicitudInvalida("comando no válido")
        if len(comando) > MAX_ARGS_COMANDO:
            raise SolicitudInvalida("comando no válido")
        total = 0
        for parte in comando:
            if not isinstance(parte, str) or "\x00" in parte:
                raise SolicitudInvalida("comando no válido")
            total += len(parte)
        if total > MAX_LONGITUD_COMANDO or not comando[0]:
            raise SolicitudInvalida("comando no válido")
        try:
            resultado = self._ejecutor(identificador, list(comando)) or {}
        except Exception:
            raise OperacionFallida("no se pudo ejecutar el comando") from None
        return {
            "laboratorio": identificador,
            "codigo": int(resultado.get("codigo", 1)),
            "salida": str(resultado.get("salida", "")),
            "error": str(resultado.get("error", "")),
        }

    def transferir(self, identificador: object, ruta: object, contenido: object) -> dict:
        self._autorizar(identificador)
        ruta_valida = _validar_ruta(ruta if isinstance(ruta, str) else "")
        if not isinstance(contenido, str):
            raise SolicitudInvalida("contenido no válido")
        max_codificado = 4 * ((MAX_BYTES_TRANSFERENCIA + 2) // 3)
        if len(contenido) > max_codificado:
            raise SolicitudInvalida("el archivo supera el tamaño máximo")
        try:
            datos = base64.b64decode(contenido.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError):
            raise SolicitudInvalida("contenido no válido") from None
        if len(datos) > MAX_BYTES_TRANSFERENCIA:
            raise SolicitudInvalida("el archivo supera el tamaño máximo")
        destino = f"{RAIZ_TRABAJO}/{ruta_valida}"
        try:
            self._transferidor(identificador, destino, datos)
        except Exception:
            raise OperacionFallida("no se pudo transferir el archivo") from None
        return {
            "laboratorio": identificador,
            "ruta": destino,
            "bytes": len(datos),
        }

    def consultar(self, identificador: object) -> dict:
        laboratorio, anotacion = self._autorizar(identificador)
        restante = max(0.0, float(laboratorio["vence"]) - float(self._reloj()))
        return {
            "laboratorio": laboratorio["id"],
            "estado": "activo",
            "vence": laboratorio["vence"],
            "restante_segundos": restante,
            "internet": bool(anotacion.get("internet", False)),
        }

    def cerrar(self, identificador: object) -> dict:
        self._autorizar(identificador)
        try:
            cerrado = self._ciclo.cerrar(identificador)
        except Exception:
            cerrado = False
        if not cerrado:
            raise OperacionFallida("no se pudo cerrar el laboratorio")
        try:
            self._registro_propietarios.cargar()
            self._registro_propietarios.eliminar(identificador)
        except Exception:
            # El laboratorio ya no existe; la anotación sobrante no autoriza
            # nada porque el registro de ciclo lo da por destruido.
            pass
        return {"laboratorio": identificador, "cerrado": True}


HERRAMIENTAS: list[dict] = [
    {
        "name": "crear",
        "description": (
            "Crea un laboratorio temporal propio. La duración se acota al máximo "
            "del host y sin Internet es el valor por defecto."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "duracion_minutos": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Duración pedida en minutos; el host aplica su máximo.",
                },
                "internet": {
                    "type": "boolean",
                    "default": False,
                    "description": "Salida a Internet solo si se pide aquí.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ejecutar",
        "description": "Ejecuta un comando (lista de argumentos, sin shell) dentro de un laboratorio propio y vigente.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "laboratorio": {"type": "string"},
                "comando": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
            },
            "required": ["laboratorio", "comando"],
            "additionalProperties": False,
        },
    },
    {
        "name": "transferir",
        "description": (
            "Escribe un archivo en el directorio de trabajo del laboratorio "
            "(ruta relativa, tamaño máximo acotado)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "laboratorio": {"type": "string"},
                "ruta": {"type": "string"},
                "contenido_base64": {"type": "string"},
            },
            "required": ["laboratorio", "ruta", "contenido_base64"],
            "additionalProperties": False,
        },
    },
    {
        "name": "consultar",
        "description": "Consulta el estado y la vigencia de un laboratorio propio.",
        "inputSchema": {
            "type": "object",
            "properties": {"laboratorio": {"type": "string"}},
            "required": ["laboratorio"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cerrar",
        "description": "Cierra anticipadamente un laboratorio propio y verifica su eliminación.",
        "inputSchema": {
            "type": "object",
            "properties": {"laboratorio": {"type": "string"}},
            "required": ["laboratorio"],
            "additionalProperties": False,
        },
    },
]


def _esquema_herramientas() -> list[dict]:
    return json.loads(json.dumps(HERRAMIENTAS))


class ServidorMCP:
    """Capa JSON-RPC/MCP sobre :class:`InterfazLaboratorio`."""

    def __init__(
        self,
        interfaz: InterfazLaboratorio,
        *,
        version_interfaz: str = VERSION_INTERFAZ,
    ) -> None:
        self._interfaz = interfaz
        self._version = version_interfaz
        self._despacho: dict[str, tuple[Callable[..., dict], set[str], set[str]]] = {
            "crear": (self._interfaz.crear, set(), {"duracion_minutos", "internet"}),
            "ejecutar": (
                self._interfaz.ejecutar,
                {"laboratorio", "comando"},
                set(),
            ),
            "transferir": (
                self._interfaz.transferir,
                {"laboratorio", "ruta", "contenido_base64"},
                set(),
            ),
            "consultar": (self._interfaz.consultar, {"laboratorio"}, set()),
            "cerrar": (self._interfaz.cerrar, {"laboratorio"}, set()),
        }

    # --- JSON-RPC -------------------------------------------------------

    @staticmethod
    def _error(identificador, codigo: int, mensaje: str) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": identificador,
            "error": {"code": codigo, "message": mensaje},
        }

    def _resultado(self, identificador, resultado: dict) -> dict:
        return {"jsonrpc": "2.0", "id": identificador, "result": resultado}

    def _invocar(self, nombre: str, argumentos: object) -> dict:
        if nombre not in self._despacho:
            raise KeyError(nombre)
        metodo, obligatorias, opcionales = self._despacho[nombre]
        if argumentos is None:
            argumentos = {}
        if not isinstance(argumentos, dict):
            raise SolicitudInvalida("argumentos no válidos")
        claves = set(argumentos)
        if not obligatorias.issubset(claves) or not claves.issubset(
            obligatorias | opcionales
        ):
            raise SolicitudInvalida("argumentos no válidos")
        if nombre == "crear":
            return metodo(
                duracion_minutos=argumentos.get("duracion_minutos"),
                internet=argumentos.get("internet", False),
            )
        if nombre == "ejecutar":
            return metodo(argumentos["laboratorio"], argumentos["comando"])
        if nombre == "transferir":
            return metodo(
                argumentos["laboratorio"],
                argumentos["ruta"],
                argumentos["contenido_base64"],
            )
        return metodo(argumentos["laboratorio"])

    @staticmethod
    def _texto(datos: dict, es_error: bool) -> dict:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(datos, ensure_ascii=False, sort_keys=True),
                }
            ],
            "isError": es_error,
        }

    def manejar(self, mensaje: object) -> dict | None:
        """Procesa un mensaje JSON-RPC ya decodificado. Devuelve la respuesta o None."""
        if not isinstance(mensaje, dict) or mensaje.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "petición no válida")
        metodo = mensaje.get("method")
        if not isinstance(metodo, str):
            return self._error(mensaje.get("id"), -32600, "petición no válida")
        es_notificacion = "id" not in mensaje
        identificador = mensaje.get("id")
        params = mensaje.get("params")
        if params is not None and not isinstance(params, dict):
            if es_notificacion:
                return None
            return self._error(identificador, -32602, "parámetros no válidos")

        if es_notificacion:
            # notifications/initialized, notifications/cancelled, etc.
            return None

        if metodo == "initialize":
            pedida = (params or {}).get("protocolVersion")
            if not isinstance(pedida, str):
                return self._error(identificador, -32602, "parámetros no válidos")
            version = (
                pedida if pedida in VERSIONES_PROTOCOLO else VERSIONES_PROTOCOLO[0]
            )
            return self._resultado(
                identificador,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": NOMBRE_SERVIDOR,
                        "version": self._version,
                    },
                    "instructions": (
                        "Laboratorios temporales del Aprendedor. Solo operan "
                        "sobre laboratorios propios y vigentes."
                    ),
                },
            )
        if metodo == "ping":
            return self._resultado(identificador, {})
        if metodo == "tools/list":
            return self._resultado(identificador, {"tools": _esquema_herramientas()})
        if metodo == "tools/call":
            params = params or {}
            nombre = params.get("name")
            if not isinstance(nombre, str):
                return self._error(identificador, -32602, "parámetros no válidos")
            if nombre not in self._despacho:
                return self._error(identificador, -32602, "herramienta desconocida")
            try:
                datos = self._invocar(nombre, params.get("arguments"))
            except ErrorInterfaz as exc:
                return self._resultado(
                    identificador, self._texto({"error": str(exc)}, True)
                )
            except Exception:
                # No se filtra detalle interno al cliente.
                return self._resultado(
                    identificador, self._texto({"error": "fallo interno"}, True)
                )
            return self._resultado(identificador, self._texto(datos, False))
        return self._error(identificador, -32601, "método no encontrado")

    def procesar_linea(self, linea: str) -> str | None:
        """Procesa una línea de entrada y devuelve la línea de salida o None."""
        try:
            mensaje = json.loads(linea)
        except ValueError:
            return json.dumps(
                self._error(None, -32700, "JSON no válido"),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        respuesta = self.manejar(mensaje)
        if respuesta is None:
            return None
        return json.dumps(respuesta, ensure_ascii=False, separators=(",", ":"))

    def bucle(self, entrada: TextIO, salida: TextIO) -> None:
        """Transporte stdio: una petición JSON-RPC por línea, una respuesta por línea."""
        for linea in entrada:
            if not linea.strip():
                continue
            respuesta = self.procesar_linea(linea)
            if respuesta is not None:
                salida.write(respuesta + "\n")
                salida.flush()


# --- Cableado real del host ---------------------------------------------


def _existe_contenedor(identificador: str) -> bool:
    validar_identificador(identificador)
    resultado = subprocess.run(
        ["docker", "inspect", "--type", "container", identificador],
        capture_output=True,
        text=True,
        check=False,
    )
    return resultado.returncode == 0


def _listar_contenedores() -> list[str]:
    resultado = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=aprendedor.tipo={TIPO_CONTENEDOR}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if resultado.returncode != 0:
        raise RuntimeError("no se pudo listar los contenedores del laboratorio")
    return [linea.strip() for linea in resultado.stdout.splitlines() if linea.strip()]


def construir_servidor(
    propietario: str,
    ruta_registro: str | Path,
    ruta_propietarios: str | Path,
    *,
    entorno: ServicioEntorno | None = None,
    alertar: Callable[[str], None] | None = None,
    reloj: Callable[[], float] = time.time,
) -> ServidorMCP:
    """Arma el servidor stdio real con el entorno del host."""
    entorno = entorno if entorno is not None else ServicioEntorno(PoliticaEntorno())
    ciclo = ServicioCiclo(
        ruta_registro,
        arrancador=lambda identificador: entorno.crear(identificador, internet=False),
        destructor=entorno.destruir,
        existe=_existe_contenedor,
        listar=_listar_contenedores,
        alertar=alertar,
        reloj=reloj,
    )
    interfaz = InterfazLaboratorio(
        propietario,
        ciclo,
        ruta_registro,
        ruta_propietarios,
        entorno=entorno,
        reloj=reloj,
    )
    return ServidorMCP(interfaz)


def main() -> int:
    """Punto de entrada stdio. El cliente debe venir identificado por el host."""
    propietario = os.environ.get("APRENDEDOR_CLIENTE", "").strip()
    if not propietario:
        print(
            "falta APRENDEDOR_CLIENTE: el host debe identificar al cliente",
            file=sys.stderr,
        )
        return 2
    registro = Path(
        os.environ.get(
            "APRENDEDOR_REGISTRO",
            str(Path.home() / ".local/state/aprendedor-laboratorio/registro.json"),
        )
    )
    propietarios = Path(
        os.environ.get(
            "APRENDEDOR_PROPIETARIOS", str(registro) + ".propietarios.json"
        )
    )
    servidor = construir_servidor(
        propietario,
        registro,
        propietarios,
        alertar=lambda mensaje: print(
            f"aprendedor-laboratorio: {mensaje}", file=sys.stderr
        ),
    )
    servidor.bucle(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
