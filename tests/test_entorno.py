"""Pruebas del entorno del laboratorio (contenedor hermano único)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from servicio.entorno import (  # noqa: E402
    PoliticaEntorno,
    PoliticaInvalida,
    Recursos,
    ServicioEntorno,
    TIPO_CONTENEDOR,
)


class SinInternet(RuntimeError):
    """El laboratorio no tiene salida a red."""


class DockerFalso:
    """Doble de la CLI de Docker con capa escribible y red simuladas."""

    def __init__(self) -> None:
        self.llamadas: list[list[str]] = []
        self.contenedores: dict[str, dict] = {}
        self.paquetes_descargados: list[tuple[str, str]] = []

    def __call__(self, argumentos) -> str:
        argumentos = list(argumentos)
        self.llamadas.append(argumentos)
        if argumentos[:2] == ["docker", "run"]:
            return self._arrancar(argumentos)
        if argumentos[:2] == ["docker", "rm"]:
            self._eliminar(argumentos)
            return ""
        raise AssertionError(f"orden de Docker inesperada: {argumentos}")

    def _arrancar(self, argumentos: list[str]) -> str:
        opciones = self._opciones(argumentos)
        nombre = opciones["--name"]
        if nombre in self.contenedores:
            raise RuntimeError(f"el contenedor {nombre} ya existe")
        self.contenedores[nombre] = {
            "red": opciones["--network"],
            "archivos": {},
            "paquetes": set(),
        }
        return f"cid-{len(self.llamadas)}"

    @staticmethod
    def _opciones(argumentos: list[str]) -> dict[str, str]:
        con_valor = {
            "--name",
            "--label",
            "--restart",
            "--pull",
            "--network",
            "--user",
            "--cap-drop",
            "--security-opt",
            "--env",
            "--workdir",
            "--memory",
            "--cpus",
            "--pids-limit",
        }
        opciones: dict[str, str] = {}
        indice = 2
        while indice < len(argumentos):
            token = argumentos[indice]
            if token in con_valor:
                opciones[token] = argumentos[indice + 1]
                indice += 2
            elif token in {"--detach", "python:3.12-alpine", "sleep", "infinity"}:
                indice += 1
            else:
                # Imagen (y cualquier opción sin valor) se ignoran aquí.
                indice += 1
        return opciones

    def _eliminar(self, argumentos: list[str]) -> None:
        nombre = argumentos[-1]
        if nombre not in self.contenedores:
            raise RuntimeError(f"no existe el contenedor {nombre}")
        del self.contenedores[nombre]

    def instalar_local(self, nombre: str, paquete: str) -> None:
        """Aportar un paquete local no usa la red."""
        self.contenedores[nombre]["paquetes"].add(paquete)

    def descargar(self, nombre: str, paquete: str) -> None:
        estado = self.contenedores[nombre]
        if estado["red"] == "none":
            raise SinInternet(f"{paquete} no se puede descargar sin Internet")
        estado["paquetes"].add(paquete)
        self.paquetes_descargados.append((nombre, paquete))

    def tiene(self, nombre: str, paquete: str) -> bool:
        return paquete in self.contenedores[nombre]["paquetes"]


def _valor(argumentos: list[str], opcion: str) -> str:
    return argumentos[argumentos.index(opcion) + 1]


def _servicio_falso(
    *,
    red_con_internet: str = "aprendedor-laboratorio-internet",
    imagen: str = "python:3.12-alpine",
    recursos: Recursos | None = None,
) -> tuple[ServicioEntorno, DockerFalso]:
    fake = DockerFalso()
    politica = PoliticaEntorno(
        imagen=imagen,
        red_con_internet=red_con_internet,
        recursos=recursos if recursos is not None else Recursos(),
    )
    return ServicioEntorno(politica, ejecutar=fake), fake


def test_por_defecto_sin_internet_local_si_descarga_no() -> None:
    servicio, fake = _servicio_falso()
    datos = servicio.crear("lab-sin-internet")

    assert datos["internet"] is False
    assert datos["red"] == "none"
    assert _valor(datos["argumentos"], "--network") == "none"
    assert fake.contenedores["lab-sin-internet"]["red"] == "none"

    fake.instalar_local("lab-sin-internet", "rueda-local")
    assert fake.tiene("lab-sin-internet", "rueda-local")

    try:
        fake.descargar("lab-sin-internet", "six")
    except SinInternet:
        pass
    else:
        raise AssertionError("sin Internet no debía poder descargar")
    assert fake.paquetes_descargados == []


def test_con_internet_instala_y_desaparece_al_destruir_y_recrear() -> None:
    servicio, fake = _servicio_falso(red_con_internet="red-aprobada")
    datos = servicio.crear("lab-con-internet", internet=True)

    assert datos["internet"] is True
    assert datos["red"] == "red-aprobada"
    assert _valor(datos["argumentos"], "--network") == "red-aprobada"
    assert fake.contenedores["lab-con-internet"]["red"] == "red-aprobada"

    fake.descargar("lab-con-internet", "six")
    assert fake.tiene("lab-con-internet", "six")
    assert fake.paquetes_descargados == [("lab-con-internet", "six")]

    servicio.destruir("lab-con-internet")
    assert "lab-con-internet" not in fake.contenedores
    assert fake.llamadas[-1] == [
        "docker",
        "rm",
        "--force",
        "--volumes",
        "lab-con-internet",
    ]

    servicio.crear("lab-con-internet", internet=True)
    assert not fake.tiene("lab-con-internet", "six")


def test_internet_solo_se_elige_al_crear() -> None:
    servicio, _ = _servicio_falso()
    assert servicio.especificar("lab-1").internet is False
    assert servicio.especificar("lab-1").red == "none"
    assert servicio.especificar("lab-1", internet=True).internet is True

    for malo in ("sí", 1, None):
        try:
            servicio.especificar("lab-1", internet=malo)  # type: ignore[arg-type]
        except TypeError:
            pass
        else:
            raise AssertionError(f"internet={malo!r} debía rechazarse")

    # La elección no se hereda ni se cambia después en el mismo identificador.
    servicio.crear("lab-2", internet=True)
    datos = servicio.crear("lab-3")
    assert datos["internet"] is False and datos["red"] == "none"


def test_restricciones_de_red_host_casa_y_privadas() -> None:
    servicio, _ = _servicio_falso(red_con_internet="red-aprobada")
    for internet in (False, True):
        datos = servicio.crear(f"lab-red-{internet}", internet=internet)
        args = datos["argumentos"]
        assert args.count("--network") == 1
        red = _valor(args, "--network")
        assert red == ("red-aprobada" if internet else "none")
        assert red not in {"host", "bridge", "default"}
        assert not any(
            bandera in args
            for bandera in (
                "--privileged",
                "--volume",
                "-v",
                "--mount",
                "--publish",
                "-p",
                "--expose",
                "--cap-add",
                "--pid",
                "--ipc",
                "--uts",
                "--userns",
                "--add-host",
            )
        )
        assert not any("docker.sock" in arg for arg in args)
        assert not any("ssh" in arg.lower() for arg in args)
        assert _valor(args, "--cap-drop") == "ALL"
        assert _valor(args, "--security-opt") == "no-new-privileges"
        assert args[args.index("--user") + 1] == "1000:1000"
        assert _valor(args, "--label") == f"aprendedor.tipo={TIPO_CONTENEDOR}"


def test_politica_rechaza_redes_por_defecto_de_docker() -> None:
    for mala in ("host", "bridge", "default", "none", "Host", "", "red con espacio"):
        try:
            PoliticaEntorno(red_con_internet=mala)
        except PoliticaInvalida:
            pass
        else:
            raise AssertionError(f"red {mala!r} debía rechazarse")


def test_limites_de_imagen_recursos_y_sin_reinicio() -> None:
    recursos = Recursos(memoria_mb=256, cpus=0.5, pids=64)
    servicio, _ = _servicio_falso(imagen="python:3.12-alpine", recursos=recursos)
    datos = servicio.crear("lab-recursos")
    args = datos["argumentos"]

    assert _valor(args, "--memory") == "256m"
    assert _valor(args, "--cpus") == "0.5"
    assert _valor(args, "--pids-limit") == "64"
    assert _valor(args, "--pull") == "never"
    assert _valor(args, "--restart") == "no"
    assert args[-3:] == ["python:3.12-alpine", "sleep", "infinity"]
    assert "always" not in args
    assert "unless-stopped" not in args
    assert "on-failure" not in args

    # No hay parámetro para elegir imagen al crear: único tipo.
    try:
        servicio.crear("lab-otro", imagen="otra:1")  # type: ignore[call-arg]
    except TypeError:
        pass
    else:
        raise AssertionError("crear no debía aceptar imagen")


def test_validaciones_de_politica_y_recursos() -> None:
    for mala_imagen in ("", "dos imagenes", "con\nespacio"):
        try:
            PoliticaEntorno(imagen=mala_imagen)
        except PoliticaInvalida:
            pass
        else:
            raise AssertionError(f"imagen {mala_imagen!r} debía rechazarse")

    for usuario in ("root", "0", "0:0", "1000", "1000:1000:1000", "a:b"):
        try:
            PoliticaEntorno(usuario=usuario)
        except PoliticaInvalida:
            continue
        if usuario == "1000":
            # uid sin gid es válido pero sigue siendo no root; se acepta.
            pass
        else:
            raise AssertionError(f"usuario {usuario!r} debía rechazarse")

    for kwargs in (
        {"memoria_mb": 0},
        {"memoria_mb": -1},
        {"memoria_mb": True},
        {"cpus": 0},
        {"cpus": -0.5},
        {"cpus": float("inf")},
        {"cpus": float("nan")},
        {"pids": 0},
        {"pids": -3},
    ):
        try:
            Recursos(**kwargs)
        except PoliticaInvalida:
            pass
        else:
            raise AssertionError(f"recursos {kwargs!r} debían rechazarse")


def test_identificador_se_valida_antes_de_tocar_docker() -> None:
    servicio, fake = _servicio_falso()
    for malo in ("", "-privileged", "a b", "a/b", "lab;rm", "x" * 65):
        try:
            servicio.crear(malo)
        except ValueError:
            pass
        else:
            raise AssertionError(f"identificador {malo!r} debía rechazarse")
        try:
            servicio.destruir(malo)
        except ValueError:
            pass
        else:
            raise AssertionError(f"identificador {malo!r} debía rechazarse al destruir")
    assert fake.llamadas == []

    assert servicio.crear("lab-1_ok.bien")["id"] == "lab-1_ok.bien"


def test_fallo_al_crear_se_propaga_sin_borrar_contenedores_ajenos() -> None:
    servicio, fake = _servicio_falso()
    servicio.crear("lab-existente")
    llamadas_antes = len(fake.llamadas)
    try:
        servicio.crear("lab-existente")
    except RuntimeError as exc:
        assert "ya existe" in str(exc)
    else:
        raise AssertionError("debía propagar el fallo de docker")
    # No se intenta limpiar a ciegas: podría ser un contenedor ajeno.
    assert len(fake.llamadas) == llamadas_antes + 1
    assert all(
        llamada[:2] != ["docker", "rm"] for llamada in fake.llamadas
    )
    assert "lab-existente" in fake.contenedores


def _docker_disponible(imagen: str) -> bool:
    if shutil.which("docker") is None:
        return False
    resultado = subprocess.run(
        ["docker", "image", "inspect", imagen],
        capture_output=True,
        text=True,
        check=False,
    )
    return resultado.returncode == 0


def _inspeccionar(nombre: str) -> dict:
    resultado = subprocess.run(
        ["docker", "inspect", nombre],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(resultado.stdout)[0]


def _existe(nombre: str) -> bool:
    resultado = subprocess.run(
        ["docker", "inspect", nombre],
        capture_output=True,
        text=True,
        check=False,
    )
    return resultado.returncode == 0


def _exec(nombre: str, *comando: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", nombre, *comando],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def test_real_docker_sin_y_con_internet() -> bool:
    """Comprobación I con Docker real; se omite si no hay Docker o imagen."""
    imagen = "python:3.12-alpine"
    if not _docker_disponible(imagen):
        print(
            f"OMITIDA prueba real de Docker: hace falta Docker y la imagen {imagen}"
        )
        return False

    sufijo = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    red = f"aprendedor-prueba-{sufijo}"
    id_sin = f"lab-{sufijo}-sin"
    id_con = f"lab-{sufijo}-con"
    subprocess.run(
        ["docker", "network", "create", red],
        capture_output=True,
        text=True,
        check=True,
    )
    politica = PoliticaEntorno(
        imagen=imagen,
        red_con_internet=red,
        recursos=Recursos(memoria_mb=256, cpus=1.0, pids=128),
    )
    servicio = ServicioEntorno(politica)
    try:
        # --- Sin Internet: paquete local sí, descarga no ---
        servicio.crear(id_sin, internet=False)
        assert _existe(id_sin)
        config = _inspeccionar(id_sin)
        host = config["HostConfig"]
        assert host["NetworkMode"] == "none"
        assert host["RestartPolicy"]["Name"] == "no"
        assert "ALL" in (host.get("CapDrop") or [])
        assert any(
            opcion.startswith("no-new-privileges")
            for opcion in (host.get("SecurityOpt") or [])
        )
        assert host.get("Memory") == 256 * 1024 * 1024
        assert host.get("PidsLimit") == 128
        assert config["Config"]["User"] == "1000:1000"
        assert not host.get("Binds")
        assert not host.get("Ports")
        assert not host.get("PortBindings")
        assert not config.get("Mounts")
        assert host.get("Privileged") is False

        local = _exec(
            id_sin,
            "sh",
            "-c",
            "mkdir -p /tmp/local_pkg && printf 'VALOR = 42\\n' > /tmp/local_pkg/valor.py "
            "&& PYTHONPATH=/tmp/local_pkg python3 -c 'import valor; print(valor.VALOR)'",
        )
        assert local.returncode == 0, local.stderr
        assert local.stdout.strip() == "42"

        descarga = _exec(
            id_sin,
            "python3",
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--retries",
            "0",
            "--timeout",
            "3",
            "six",
            timeout=60,
        )
        assert descarga.returncode != 0, "sin Internet no debía instalar desde PyPI"

        servicio.destruir(id_sin)
        assert not _existe(id_sin)

        # --- Con Internet: instala, y desaparece al destruir y recrear ---
        servicio.crear(id_con, internet=True)
        config = _inspeccionar(id_con)
        host = config["HostConfig"]
        assert host["NetworkMode"] == red
        assert host.get("NanoCpus") == 1_000_000_000
        assert host.get("Memory") == 256 * 1024 * 1024
        assert host.get("PidsLimit") == 128
        assert not host.get("Binds")
        assert not config.get("Mounts")

        instalacion = _exec(
            id_con,
            "python3",
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "six",
        )
        assert instalacion.returncode == 0, instalacion.stderr
        uso = _exec(id_con, "python3", "-c", "import six; print(six.__version__)")
        assert uso.returncode == 0 and uso.stdout.strip(), uso.stderr

        servicio.destruir(id_con)
        assert not _existe(id_con)

        servicio.crear(id_con, internet=True)
        assert _existe(id_con)
        importacion = _exec(id_con, "python3", "-c", "import six")
        assert importacion.returncode != 0, (
            "la dependencia instalada debía desaparecer al recrear el laboratorio"
        )
        servicio.destruir(id_con)
        assert not _existe(id_con)
        return True
    finally:
        for nombre in (id_sin, id_con):
            subprocess.run(
                ["docker", "rm", "--force", "--volumes", nombre],
                capture_output=True,
                text=True,
                check=False,
            )
        subprocess.run(
            ["docker", "network", "rm", red],
            capture_output=True,
            text=True,
            check=False,
        )


if __name__ == "__main__":
    test_por_defecto_sin_internet_local_si_descarga_no()
    test_con_internet_instala_y_desaparece_al_destruir_y_recrear()
    test_internet_solo_se_elige_al_crear()
    test_restricciones_de_red_host_casa_y_privadas()
    test_politica_rechaza_redes_por_defecto_de_docker()
    test_limites_de_imagen_recursos_y_sin_reinicio()
    test_validaciones_de_politica_y_recursos()
    test_identificador_se_valida_antes_de_tocar_docker()
    test_fallo_al_crear_se_propaga_sin_borrar_contenedores_ajenos()
    real = test_real_docker_sin_y_con_internet()
    print(f"OK tests/entorno (9 pruebas y prueba real Docker={'sí' if real else 'omitida'})")
