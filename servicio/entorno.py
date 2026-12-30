"""Entorno del laboratorio temporal: un único tipo de contenedor hermano.

El laboratorio es un contenedor desechable que el host crea bajo demanda.
Solo existe un tipo: una imagen fija aprobada por el dueño, sin catálogo ni
perfiles tecnológicos. Cada creación decide, por única vez, si el laboratorio
tiene salida a Internet:

- por defecto **sin Internet** (``--network none``);
- con Internet solo si se pide al crear (``internet=True``), y entonces se
  conecta a la red dedicada que haya aprobado el dueño, nunca a ``host`` ni a
  la red ``bridge``/``default`` de Docker.

Restricciones que se aplican siempre en la especificación:

- sin montajes del host, sin la casa y sin redes privadas: no se añaden
  volúmenes, bind mounts ni publicaciones de puertos;
- sin socket de Docker ni SSH para el agente: no se monta el socket y no se
  publica ningún puerto;
- sin acceso root dentro del contenedor (usuario no root, capacidades
  eliminadas, ``no-new-privileges``);
- límites de imagen (imagen única y ``--pull never``) y de recursos (memoria,
  CPU y procesos);
- sin reinicio automático (``--restart no``).

Lo instalado dentro del laboratorio vive en la capa escribible del contenedor;
al destruirlo con ``docker rm --force --volumes`` desaparece y una recreación
parte de la imagen limpia.

Solo usa la biblioteca estándar. El ejecutor de Docker se inyecta en pruebas;
en producción es ``subprocess.run`` sobre la CLI de Docker del host.
"""

from __future__ import annotations

import math
import re
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Sequence

TIPO_CONTENEDOR = "aprendedor-laboratorio"
IMAGEN_POR_DEFECTO = "python:3.12-alpine"
RED_SIN_INTERNET = "none"
RED_CON_INTERNET_POR_DEFECTO = "aprendedor-laboratorio-internet"
USUARIO_POR_DEFECTO = "1000:1000"

REDES_PROHIBIDAS = frozenset({"host", "bridge", "default", "none"})

_RE_IMAGEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_RE_RED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_RE_IDENTIFICADOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RE_USUARIO = re.compile(r"^[0-9]+(?::[0-9]+)?$")


class PoliticaInvalida(ValueError):
    """La política del dueño no cumple las salvaguardas mínimas."""


class IdentificadorInvalido(ValueError):
    """El identificador del laboratorio no es un nombre de contenedor válido."""


@dataclass(frozen=True)
class Recursos:
    """Límites de recursos que el dueño aprueba para cada laboratorio."""

    memoria_mb: int = 512
    cpus: float = 1.0
    pids: int = 128

    def __post_init__(self) -> None:
        if isinstance(self.memoria_mb, bool) or not isinstance(self.memoria_mb, int):
            raise PoliticaInvalida("memoria_mb debe ser un entero")
        if self.memoria_mb <= 0:
            raise PoliticaInvalida("memoria_mb debe ser positiva")
        if isinstance(self.cpus, bool) or not isinstance(self.cpus, (int, float)):
            raise PoliticaInvalida("cpus debe ser un número")
        if not math.isfinite(float(self.cpus)) or self.cpus <= 0:
            raise PoliticaInvalida("cpus debe ser un número positivo y finito")
        if isinstance(self.pids, bool) or not isinstance(self.pids, int):
            raise PoliticaInvalida("pids debe ser un entero")
        if self.pids <= 0:
            raise PoliticaInvalida("pids debe ser positivo")

    def argumentos(self) -> list[str]:
        cpus = f"{float(self.cpus):g}"
        return [
            "--memory",
            f"{self.memoria_mb}m",
            "--cpus",
            cpus,
            "--pids-limit",
            str(self.pids),
        ]


@dataclass(frozen=True)
class PoliticaEntorno:
    """Parámetros aprobados por el dueño del host.

    ``imagen`` es la única imagen del laboratorio. ``red_con_internet`` es la
    red dedicada del host para laboratorios con salida a Internet: el dueño la
    configura de forma que no alcance el host, la casa ni redes privadas. Aquí
    se rechazan las redes de Docker que sí dan ese acceso (``host``,
    ``bridge``, ``default``).
    """

    imagen: str = IMAGEN_POR_DEFECTO
    red_con_internet: str = RED_CON_INTERNET_POR_DEFECTO
    recursos: Recursos = field(default_factory=Recursos)
    usuario: str = USUARIO_POR_DEFECTO

    def __post_init__(self) -> None:
        if not isinstance(self.imagen, str) or not _RE_IMAGEN.match(self.imagen):
            raise PoliticaInvalida(f"imagen no válida: {self.imagen!r}")
        if not isinstance(self.recursos, Recursos):
            raise PoliticaInvalida("recursos debe ser Recursos")
        red = self.red_con_internet
        if not isinstance(red, str) or not _RE_RED.match(red):
            raise PoliticaInvalida(f"red_con_internet no válida: {red!r}")
        if red.lower() in REDES_PROHIBIDAS:
            raise PoliticaInvalida(
                f"red_con_internet no puede ser una red por defecto de Docker: {red!r}"
            )
        usuario = self.usuario
        if not isinstance(usuario, str) or not _RE_USUARIO.match(usuario):
            raise PoliticaInvalida(f"usuario no válido: {usuario!r}")
        uid = usuario.split(":", 1)[0]
        if uid == "0":
            raise PoliticaInvalida("el laboratorio no puede correr como root")


@dataclass(frozen=True)
class EspecificacionContenedor:
    """Todo lo necesario para arrancar el contenedor hermano del laboratorio."""

    identificador: str
    imagen: str
    red: str
    internet: bool
    recursos: Recursos
    usuario: str

    def argumentos_docker(self) -> list[str]:
        """Argumentos de ``docker run`` que aplican las salvaguardas."""
        return [
            "docker",
            "run",
            "--detach",
            "--name",
            self.identificador,
            "--label",
            f"aprendedor.tipo={TIPO_CONTENEDOR}",
            "--label",
            f"aprendedor.laboratorio={self.identificador}",
            "--restart",
            "no",
            "--pull",
            "never",
            "--network",
            self.red,
            "--user",
            self.usuario,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--env",
            "HOME=/tmp",
            "--workdir",
            "/tmp",
            *self.recursos.argumentos(),
            self.imagen,
            "sleep",
            "infinity",
        ]


def validar_identificador(identificador: str) -> str:
    if not isinstance(identificador, str) or not _RE_IDENTIFICADOR.match(
        identificador
    ):
        raise IdentificadorInvalido(
            f"identificador no válido para un contenedor: {identificador!r}"
        )
    return identificador


def ejecutar_docker(argumentos: Sequence[str]) -> str:
    """Ejecuta la CLI de Docker en el host y devuelve su salida estándar."""
    resultado = subprocess.run(
        list(argumentos),
        capture_output=True,
        text=True,
        check=False,
    )
    if resultado.returncode != 0:
        detalle = (resultado.stderr or resultado.stdout).strip()
        raise RuntimeError(
            f"docker falló con código {resultado.returncode}: {detalle}"
        )
    return resultado.stdout


class ServicioEntorno:
    """Crea y destruye el único tipo de contenedor hermano del laboratorio.

    El ejecutor se inyecta para pruebas: recibe la lista de argumentos de
    Docker y devuelve la salida estándar. En producción es ``ejecutar_docker``.
    """

    def __init__(
        self,
        politica: PoliticaEntorno | None = None,
        *,
        ejecutar: Callable[[Sequence[str]], str] | None = None,
    ) -> None:
        self._politica = politica if politica is not None else PoliticaEntorno()
        self._ejecutar = ejecutar if ejecutar is not None else ejecutar_docker

    @property
    def politica(self) -> PoliticaEntorno:
        return self._politica

    def especificar(
        self,
        identificador: str,
        *,
        internet: bool = False,
    ) -> EspecificacionContenedor:
        """Calcula la especificación sin tocar Docker.

        La elección de Internet es solo de creación: el valor por defecto es
        sin Internet y la especificación resultante es inmutable.
        """
        validar_identificador(identificador)
        if not isinstance(internet, bool):
            raise TypeError("internet debe ser bool (True solo si se pide al crear)")
        red = (
            self._politica.red_con_internet if internet else RED_SIN_INTERNET
        )
        return EspecificacionContenedor(
            identificador=identificador,
            imagen=self._politica.imagen,
            red=red,
            internet=internet,
            recursos=self._politica.recursos,
            usuario=self._politica.usuario,
        )

    def crear(self, identificador: str, *, internet: bool = False) -> dict:
        """Arranca un laboratorio nuevo del único tipo disponible."""
        especificacion = self.especificar(identificador, internet=internet)
        argumentos = especificacion.argumentos_docker()
        salida = self._ejecutar(argumentos)
        return {
            "id": especificacion.identificador,
            "contenedor_id": str(salida).strip(),
            "imagen": especificacion.imagen,
            "red": especificacion.red,
            "internet": especificacion.internet,
            "recursos": {
                "memoria_mb": especificacion.recursos.memoria_mb,
                "cpus": especificacion.recursos.cpus,
                "pids": especificacion.recursos.pids,
            },
            "argumentos": argumentos,
        }

    def destruir(self, identificador: str) -> None:
        """Elimina el contenedor, su capa escribible y sus volúmenes anónimos."""
        validar_identificador(identificador)
        self._ejecutar(
            ["docker", "rm", "--force", "--volumes", identificador]
        )
