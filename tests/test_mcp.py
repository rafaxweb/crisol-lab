"""Pruebas de la interfaz MCP del laboratorio temporal.

Cubren la comprobación I de T23: el titular cierra antes de plazo; otro
cliente y un identificador caducado no pueden ejecutar ni transferir. Se usan
dobles de Docker y un reloj controlado; no hace falta Docker real.
"""

from __future__ import annotations

import base64
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from servicio.ciclo import ServicioCiclo  # noqa: E402
from servicio.entorno import PoliticaEntorno, ServicioEntorno  # noqa: E402
from servicio.mcp import (  # noqa: E402
    HERRAMIENTAS,
    MAX_BYTES_TRANSFERENCIA,
    NO_DISPONIBLE,
    NOMBRE_SERVIDOR,
    RAIZ_TRABAJO,
    VERSION_INTERFAZ,
    VERSIONES_PROTOCOLO,
    InterfazLaboratorio,
    LaboratorioNoDisponible,
    OperacionFallida,
    ServidorMCP,
    SolicitudInvalida,
)


class Reloj:
    def __init__(self, inicio: float = 1000.0) -> None:
        self.ahora = inicio

    def __call__(self) -> float:
        return self.ahora

    def avanzar(self, segundos: float) -> None:
        self.ahora += segundos


class DockerFalso:
    """Doble mínimo de la CLI de Docker usada por entorno."""

    def __init__(self) -> None:
        self.contenedores: dict[str, dict] = {}
        self.llamadas: list[list[str]] = []
        self.fallar_destruccion: set[str] = set()

    def __call__(self, argumentos) -> str:
        argumentos = list(argumentos)
        self.llamadas.append(argumentos)
        if argumentos[:2] == ["docker", "run"]:
            nombre = argumentos[argumentos.index("--name") + 1]
            red = argumentos[argumentos.index("--network") + 1]
            if nombre in self.contenedores:
                raise RuntimeError(f"ya existe {nombre}")
            self.contenedores[nombre] = {"red": red}
            return f"cid-{len(self.llamadas)}"
        if argumentos[:2] == ["docker", "rm"]:
            nombre = argumentos[-1]
            if nombre in self.fallar_destruccion:
                raise RuntimeError("docker no responde")
            if nombre not in self.contenedores:
                raise RuntimeError(f"no existe {nombre}")
            del self.contenedores[nombre]
            return ""
        raise AssertionError(f"orden inesperada: {argumentos}")


class EjecutorFalso:
    def __init__(self, docker: DockerFalso) -> None:
        self.docker = docker
        self.llamadas: list[tuple[str, list[str]]] = []

    def __call__(self, identificador: str, comando) -> dict:
        if identificador not in self.docker.contenedores:
            raise RuntimeError("el contenedor no existe")
        self.llamadas.append((identificador, list(comando)))
        return {"codigo": 0, "salida": "ok:" + " ".join(comando), "error": ""}


class TransferidorFalso:
    def __init__(self) -> None:
        self.archivos: dict[tuple[str, str], bytes] = {}

    def __call__(self, identificador: str, ruta: str, datos: bytes) -> None:
        self.archivos[(identificador, ruta)] = datos


class EjecutorProhibido:
    """Si se llama, el cliente denegado estaba operando de más."""

    def __init__(self, nombre: str) -> None:
        self.nombre = nombre
        self.llamadas: list = []

    def __call__(self, *args):
        self.llamadas.append(args)
        raise AssertionError(f"{self.nombre} no debía ejecutar nada")


def _montar(directorio: Path, propietario: str = "ana"):
    ruta_registro = directorio / "registro.json"
    ruta_propietarios = directorio / "propietarios.json"
    reloj = Reloj()
    docker = DockerFalso()
    alertas: list[str] = []
    entorno = ServicioEntorno(
        PoliticaEntorno(red_con_internet="red-aprobada"), ejecutar=docker
    )
    contador = itertools.count(1)
    ciclo = ServicioCiclo(
        ruta_registro,
        arrancador=lambda ident: entorno.crear(ident, internet=False),
        destructor=entorno.destruir,
        existe=lambda ident: ident in docker.contenedores,
        alertar=alertas.append,
        reloj=reloj,
        generador_id=lambda: f"lab-{next(contador)}",
    )
    ejecutor = EjecutorFalso(docker)
    transferidor = TransferidorFalso()
    interfaz = InterfazLaboratorio(
        propietario,
        ciclo,
        ruta_registro,
        ruta_propietarios,
        entorno=entorno,
        ejecutor=ejecutor,
        transferidor=transferidor,
        reloj=reloj,
    )
    return SimpleNamespace(
        interfaz=interfaz,
        ciclo=ciclo,
        entorno=entorno,
        docker=docker,
        ejecutor=ejecutor,
        transferidor=transferidor,
        reloj=reloj,
        alertas=alertas,
        ruta_registro=ruta_registro,
        ruta_propietarios=ruta_propietarios,
    )


def _cliente(m, propietario: str) -> tuple[InterfazLaboratorio, EjecutorProhibido, EjecutorProhibido]:
    ejecutor = EjecutorProhibido(propietario)
    transferidor = EjecutorProhibido(f"{propietario}-transferir")
    interfaz = InterfazLaboratorio(
        propietario,
        m.ciclo,
        m.ruta_registro,
        m.ruta_propietarios,
        entorno=m.entorno,
        ejecutor=ejecutor,
        transferidor=transferidor,
        reloj=m.reloj,
    )
    return interfaz, ejecutor, transferidor


def _denegado(funcion, *args) -> str:
    try:
        funcion(*args)
    except LaboratorioNoDisponible as exc:
        return str(exc)
    raise AssertionError(f"debía denegarse: {funcion.__name__}{args!r}")


def _texto_resultado(respuesta: dict) -> tuple[dict, bool]:
    resultado = respuesta["result"]
    datos = json.loads(resultado["content"][0]["text"])
    return datos, bool(resultado.get("isError"))


def test_titular_cierra_antes_de_plazo() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        creado = m.interfaz.crear(duracion_minutos=10)
        assert creado["laboratorio"] == "lab-1"
        assert creado["vence"] == 1000.0 + 600.0
        assert creado["internet"] is False
        assert m.docker.contenedores["lab-1"]["red"] == "none"
        assert (Path(tmp) / "propietarios.json").exists()

        salida = m.interfaz.ejecutar("lab-1", ["python3", "-c", "print(1)"])
        assert salida["codigo"] == 0
        assert salida["salida"].startswith("ok:")
        assert m.ejecutor.llamadas[-1] == ("lab-1", ["python3", "-c", "print(1)"])

        contenido = base64.b64encode(b"hola laboratorio").decode("ascii")
        transferido = m.interfaz.transferir("lab-1", "datos/entrada.txt", contenido)
        assert transferido["ruta"] == f"{RAIZ_TRABAJO}/datos/entrada.txt"
        assert transferido["bytes"] == len(b"hola laboratorio")
        assert m.transferidor.archivos == {
            ("lab-1", f"{RAIZ_TRABAJO}/datos/entrada.txt"): b"hola laboratorio"
        }

        consulta = m.interfaz.consultar("lab-1")
        assert consulta["estado"] == "activo"
        assert consulta["restante_segundos"] == 600.0

        m.reloj.avanzar(120)
        cerrado = m.interfaz.cerrar("lab-1")
        assert cerrado == {"laboratorio": "lab-1", "cerrado": True}
        assert "lab-1" not in m.docker.contenedores

        registro = json.loads(m.ruta_registro.read_text(encoding="utf-8"))
        assert registro["laboratorios"]["lab-1"]["estado"] == "destruido"
        assert m.ciclo.revisar() == []
        assert m.alertas == []

        # Cerrado antes de plazo, el identificador ya no sirve para nada.
        for operacion, args in (
            (m.interfaz.ejecutar, ("lab-1", ["true"])),
            (m.interfaz.transferir, ("lab-1", "x.txt", "")),
            (m.interfaz.consultar, ("lab-1",)),
            (m.interfaz.cerrar, ("lab-1",)),
        ):
            assert _denegado(operacion, *args) == NO_DISPONIBLE


def test_otro_cliente_no_puede_ejecutar_ni_transferir_ni_cerrar() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp), "ana")
        m.interfaz.crear(duracion_minutos=10)
        luis, ejecutor_luis, transferidor_luis = _cliente(m, "luis")
        servidor_luis = ServidorMCP(luis)

        mensaje_desconocido = _denegado(m.interfaz.consultar, "lab-999")
        for operacion, args in (
            (luis.ejecutar, ("lab-1", ["true"])),
            (luis.transferir, ("lab-1", "x.txt", "")),
            (luis.consultar, ("lab-1",)),
            (luis.cerrar, ("lab-1",)),
        ):
            assert _denegado(operacion, *args) == mensaje_desconocido

        # El intento ajeno no toca nada ni llama a ejecución/transferencia.
        assert ejecutor_luis.llamadas == []
        assert transferidor_luis.llamadas == []
        assert "lab-1" in m.docker.contenedores

        # Por la superficie MCP, la denegación es genérica y sin datos.
        for nombre, argumentos in (
            ("ejecutar", {"laboratorio": "lab-1", "comando": ["true"]}),
            ("transferir", {"laboratorio": "lab-1", "ruta": "x", "contenido_base64": ""}),
            ("cerrar", {"laboratorio": "lab-1"}),
            ("consultar", {"laboratorio": "lab-1"}),
        ):
            respuesta = servidor_luis.manejar(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": nombre, "arguments": argumentos},
                }
            )
            datos, es_error = _texto_resultado(respuesta)
            assert es_error is True
            assert datos == {"error": NO_DISPONIBLE}
            assert "ana" not in json.dumps(respuesta)
        assert ejecutor_luis.llamadas == []
        assert transferidor_luis.llamadas == []

        # El titular conserva su laboratorio intacto y lo cierra él.
        assert m.interfaz.ejecutar("lab-1", ["true"])["codigo"] == 0
        assert m.interfaz.cerrar("lab-1")["cerrado"] is True
        assert "lab-1" not in m.docker.contenedores


def test_identificador_caducado_no_ejecuta_ni_transfiere() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        m.interfaz.crear(duracion_minutos=1)
        m.reloj.avanzar(59)
        assert m.interfaz.ejecutar("lab-1", ["true"])["codigo"] == 0
        llamadas_antes = len(m.ejecutor.llamadas)

        m.reloj.avanzar(1)  # vence exactamente ahora
        for operacion, args in (
            (m.interfaz.ejecutar, ("lab-1", ["true"])),
            (m.interfaz.transferir, ("lab-1", "x.txt", "")),
            (m.interfaz.consultar, ("lab-1",)),
            (m.interfaz.cerrar, ("lab-1",)),
        ):
            assert _denegado(operacion, *args) == NO_DISPONIBLE

        # Aunque el host aún no haya barrido, caducado no ejecuta ni transfiere.
        assert len(m.ejecutor.llamadas) == llamadas_antes
        assert m.transferidor.archivos == {}
        assert "lab-1" in m.docker.contenedores

        assert m.ciclo.revisar() == ["lab-1"]
        assert "lab-1" not in m.docker.contenedores
        assert _denegado(m.interfaz.ejecutar, "lab-1", ["true"]) == NO_DISPONIBLE


def test_transferencia_acotada_por_ruta_y_tamano() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        m.interfaz.crear(duracion_minutos=10)

        for ruta in (
            "",
            "/etc/passwd",
            "../fuera.txt",
            "a/../../b",
            "a//b",
            "a/./b",
            "a\\b",
            "a b",
            "x" * 201,
        ):
            try:
                m.interfaz.transferir("lab-1", ruta, "")
            except SolicitudInvalida:
                pass
            else:
                raise AssertionError(f"ruta {ruta!r} debía rechazarse")

        for contenido in ("no es base64***", 123, None):
            try:
                m.interfaz.transferir("lab-1", "ok.txt", contenido)  # type: ignore[arg-type]
            except SolicitudInvalida:
                pass
            else:
                raise AssertionError(f"contenido {contenido!r} debía rechazarse")

        demasiado = base64.b64encode(b"x" * (MAX_BYTES_TRANSFERENCIA + 1)).decode("ascii")
        for contenido in (demasiado, "A" * 2_000_000):
            try:
                m.interfaz.transferir("lab-1", "grande.bin", contenido)
            except SolicitudInvalida as exc:
                assert "tamaño" in str(exc)
            else:
                raise AssertionError("un archivo por encima del tope debía rechazarse")

        assert m.transferidor.archivos == {}

        justo = base64.b64encode(b"y" * MAX_BYTES_TRANSFERENCIA).decode("ascii")
        assert m.interfaz.transferir("lab-1", "lleno.bin", justo)["bytes"] == MAX_BYTES_TRANSFERENCIA
        assert len(m.transferidor.archivos[("lab-1", f"{RAIZ_TRABAJO}/lleno.bin")]) == MAX_BYTES_TRANSFERENCIA


def test_crear_valida_entrada_y_red_aprobada() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        con = m.interfaz.crear(duracion_minutos=5, internet=True)
        assert con["internet"] is True
        assert m.docker.contenedores["lab-1"]["red"] == "red-aprobada"
        assert m.interfaz.consultar("lab-1")["internet"] is True

        sin = m.interfaz.crear()
        assert sin["duracion_segundos"] == 30 * 60
        assert sin["internet"] is False
        assert m.docker.contenedores["lab-2"]["red"] == "none"

        maximo = m.interfaz.crear(duracion_minutos=99999)
        assert maximo["duracion_segundos"] == 24 * 3600

        for duracion in (0, -5, True, "10", float("nan"), float("inf")):
            try:
                m.interfaz.crear(duracion_minutos=duracion)  # type: ignore[arg-type]
            except SolicitudInvalida:
                pass
            else:
                raise AssertionError(f"duración {duracion!r} debía rechazarse")
        for internet in ("sí", 1, None):
            try:
                m.interfaz.crear(internet=internet)  # type: ignore[arg-type]
            except SolicitudInvalida:
                pass
            else:
                raise AssertionError(f"internet={internet!r} debía rechazarse")
        # No hay parámetro de imagen ni de política en la interfaz.
        try:
            m.interfaz.crear(imagen="otra:1")  # type: ignore[call-arg]
        except TypeError:
            pass
        else:
            raise AssertionError("crear no debía aceptar imagen")

        try:
            m.interfaz.ejecutar("lab-1", [])
        except SolicitudInvalida:
            pass
        else:
            raise AssertionError("un comando vacío debía rechazarse")
        for comando in ("echo hola", [123], ["x\x00y"], ["a"] * 65):
            try:
                m.interfaz.ejecutar("lab-1", comando)  # type: ignore[arg-type]
            except SolicitudInvalida:
                pass
            else:
                raise AssertionError(f"comando {comando!r} debía rechazarse")


def test_cierre_fallido_no_se_declara_cerrado_y_se_reintenta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        m.interfaz.crear(duracion_minutos=10)
        m.docker.fallar_destruccion.add("lab-1")

        try:
            m.interfaz.cerrar("lab-1")
        except OperacionFallida as exc:
            assert "cerrar" in str(exc)
        else:
            raise AssertionError("un cierre fallido no debía declararse cerrado")

        assert "lab-1" in m.docker.contenedores
        assert m.alertas and "docker no responde" in m.alertas[0]
        registro = json.loads(m.ruta_registro.read_text(encoding="utf-8"))
        assert registro["laboratorios"]["lab-1"]["estado"] == "fallo"

        m.docker.fallar_destruccion.clear()
        assert m.ciclo.revisar() == ["lab-1"]
        assert "lab-1" not in m.docker.contenedores
        assert _denegado(m.interfaz.consultar, "lab-1") == NO_DISPONIBLE


def test_superficie_mcp_no_expone_administracion_del_host() -> None:
    nombres = [herramienta["name"] for herramienta in HERRAMIENTAS]
    assert nombres == ["crear", "ejecutar", "transferir", "consultar", "cerrar"]
    claves = []
    for herramienta in HERRAMIENTAS:
        claves.extend(herramienta["inputSchema"].get("properties", {}))
    superficie = " ".join(nombres + claves).lower()
    for prohibido in ("docker", "host", "imagen", "política", "politica", "reiniciar", "admin"):
        assert prohibido not in superficie

    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        servidor = ServidorMCP(m.interfaz)
        lista = servidor.manejar(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert [t["name"] for t in lista["result"]["tools"]] == nombres
        assert all(
            herramienta["inputSchema"].get("additionalProperties") is False
            for herramienta in lista["result"]["tools"]
        )

        # Un argumento de administración colado en crear se rechaza.
        respuesta = servidor.manejar(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "crear", "arguments": {"imagen": "otra:1"}},
            }
        )
        datos, es_error = _texto_resultado(respuesta)
        assert es_error is True and "error" in datos
        assert m.docker.contenedores == {}
        assert m.docker.llamadas == []

        desconocida = servidor.manejar(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "administrar_host", "arguments": {}},
            }
        )
        assert desconocida["error"]["code"] == -32602


def test_bucle_stdio_initialize_lista_y_llamadas() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        servidor = ServidorMCP(m.interfaz)
        entrada = io.StringIO(
            "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-11-25",
                                "capabilities": {},
                                "clientInfo": {"name": "prueba", "version": "1"},
                            },
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "crear",
                                "arguments": {"duracion_minutos": 5},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {
                                "name": "consultar",
                                "arguments": {"laboratorio": "lab-1"},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 5,
                            "method": "tools/call",
                            "params": {
                                "name": "cerrar",
                                "arguments": {"laboratorio": "lab-1"},
                            },
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping"}),
                ]
            )
            + "\n"
        )
        salida = io.StringIO()
        servidor.bucle(entrada, salida)
        lineas = salida.getvalue().splitlines()
        assert len(lineas) == 6  # la notificación no responde
        respuestas = [json.loads(linea) for linea in lineas]
        assert [r["id"] for r in respuestas] == [1, 2, 3, 4, 5, 6]

        inicio = respuestas[0]["result"]
        assert inicio["protocolVersion"] == "2025-11-25"
        assert inicio["serverInfo"]["name"] == NOMBRE_SERVIDOR
        assert inicio["serverInfo"]["version"] == VERSION_INTERFAZ
        assert "tools" in inicio["capabilities"]

        assert len(respuestas[1]["result"]["tools"]) == 5

        datos, es_error = _texto_resultado(respuestas[2])
        assert es_error is False and datos["laboratorio"] == "lab-1"
        datos, es_error = _texto_resultado(respuestas[3])
        assert es_error is False and datos["estado"] == "activo"
        datos, es_error = _texto_resultado(respuestas[4])
        assert es_error is False and datos["cerrado"] is True
        assert respuestas[5]["result"] == {}

        # Una versión desconocida cae a la más reciente que sí se soporta.
        negocia = servidor.manejar(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "initialize",
                "params": {"protocolVersion": "1900-01-01"},
            }
        )
        assert negocia["result"]["protocolVersion"] == VERSIONES_PROTOCOLO[0]
        assert "lab-1" not in m.docker.contenedores


def test_errores_jsonrpc() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        m = _montar(Path(tmp))
        servidor = ServidorMCP(m.interfaz)

        assert json.loads(servidor.procesar_linea("{"))["error"]["code"] == -32700
        assert (
            servidor.manejar({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"][
                "code"
            ]
            == -32600
        )
        assert (
            servidor.manejar({"jsonrpc": "2.0", "id": 1, "method": "otra"})["error"][
                "code"
            ]
            == -32601
        )
        assert (
            servidor.manejar(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 5},
                }
            )["error"]["code"]
            == -32602
        )
        # Argumentos con claves de más o que faltan: error de herramienta.
        for argumentos in ({"laboratorio": "lab-1", "extra": 1}, {}):
            respuesta = servidor.manejar(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "consultar", "arguments": argumentos},
                }
            )
            datos, es_error = _texto_resultado(respuesta)
            assert es_error is True and "error" in datos
        assert servidor.manejar({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_proceso_stdio_real() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        entorno = dict(os.environ)
        entorno["CRISOL_CLIENTE"] = "prueba-stdio"
        entorno["APRENDEDOR_REGISTRO"] = str(Path(tmp) / "registro.json")
        entorno["APRENDEDOR_PROPIETARIOS"] = str(Path(tmp) / "propietarios.json")
        peticiones = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        proceso = subprocess.run(
            [sys.executable, "-m", "servicio.mcp"],
            input="\n".join(json.dumps(p) for p in peticiones) + "\n",
            capture_output=True,
            text=True,
            cwd=RAIZ,
            env=entorno,
            timeout=30,
            check=False,
        )
        assert proceso.returncode == 0, proceso.stderr
        respuestas = [json.loads(linea) for linea in proceso.stdout.splitlines()]
        assert [r["id"] for r in respuestas] == [1, 2]
        assert respuestas[0]["result"]["serverInfo"]["version"] == VERSION_INTERFAZ
        assert len(respuestas[1]["result"]["tools"]) == 5
        assert not (Path(tmp) / "registro.json").exists()  # sin laboratorios

        sin_cliente = dict(entorno)
        sin_cliente.pop("CRISOL_CLIENTE")
        malo = subprocess.run(
            [sys.executable, "-m", "servicio.mcp"],
            input="",
            capture_output=True,
            text=True,
            cwd=RAIZ,
            env=sin_cliente,
            timeout=30,
            check=False,
        )
        assert malo.returncode == 2
        assert malo.stdout == ""
        assert "CRISOL_CLIENTE" in malo.stderr


def test_version_de_interfaz_en_pyproject() -> None:
    datos = tomllib.loads((RAIZ / "pyproject.toml").read_text(encoding="utf-8"))
    assert datos["tool"]["crisol-lab"]["mcp_interfaz"] == VERSION_INTERFAZ
    assert (
        datos["project"]["scripts"]["crisol-mcp"]
        == "servicio.mcp:main"
    )
    assert datos["project"]["name"] == "crisol-lab"
    assert NOMBRE_SERVIDOR == "crisol"
    assert datos["project"]["dependencies"] == []


if __name__ == "__main__":
    test_titular_cierra_antes_de_plazo()
    test_otro_cliente_no_puede_ejecutar_ni_transferir_ni_cerrar()
    test_identificador_caducado_no_ejecuta_ni_transfiere()
    test_transferencia_acotada_por_ruta_y_tamano()
    test_crear_valida_entrada_y_red_aprobada()
    test_cierre_fallido_no_se_declara_cerrado_y_se_reintenta()
    test_superficie_mcp_no_expone_administracion_del_host()
    test_bucle_stdio_initialize_lista_y_llamadas()
    test_errores_jsonrpc()
    test_proceso_stdio_real()
    test_version_de_interfaz_en_pyproject()
    print("OK tests/mcp (11 pruebas)")
