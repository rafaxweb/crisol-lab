"""Ciclo de vida del laboratorio temporal en el host.

El host registra el vencimiento **antes** de arrancar el contenedor, impone la
política de duración (30 minutos por defecto y 24 horas de máximo, sin
prórroga), destruye al vencer aunque el cliente haya desaparecido, limpia
huérfanos al reiniciar o en cada revisión y verifica que la eliminación se
produjo. Si la destrucción o la verificación fallan, alerta y conserva el
registro para reintentar en la siguiente pasada.

Solo usa la biblioteca estándar. El arranque, la destrucción, la verificación
y el listado del host se inyectan como dobles; este módulo no habla con Docker.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

DURACION_POR_DEFECTO = timedelta(minutes=30)
DURACION_MAXIMA = timedelta(hours=24)

VERSION_REGISTRO = 1


class DuracionInvalida(ValueError):
    """La duración solicitada no es positiva."""


class RegistroCorrupto(RuntimeError):
    """El fichero de registro existe pero no tiene la forma esperada."""


@dataclass(frozen=True)
class Politica:
    """Límites de duración que impone el host al crear un laboratorio.

    No existe prórroga: el vencimiento se fija una vez al crear y no se
    modifica después.
    """

    por_defecto: timedelta = DURACION_POR_DEFECTO
    maxima: timedelta = DURACION_MAXIMA

    def __post_init__(self) -> None:
        if not isinstance(self.por_defecto, timedelta) or not isinstance(
            self.maxima, timedelta
        ):
            raise TypeError("por_defecto y maxima deben ser timedelta")
        if self.por_defecto <= timedelta(0):
            raise ValueError("por_defecto debe ser positiva")
        if self.maxima <= timedelta(0):
            raise ValueError("maxima debe ser positiva")
        if self.por_defecto > self.maxima:
            raise ValueError("por_defecto no puede superar maxima")

    def resolver(self, solicitada: timedelta | None) -> timedelta:
        """Devuelve la duración efectiva que aplica el host.

        Sin duración se usa el valor predeterminado. Una duración válida se
        respeta y una superior al máximo se recorta al máximo configurado.
        """
        if solicitada is None:
            return self.por_defecto
        if not isinstance(solicitada, timedelta):
            raise TypeError("la duración debe ser timedelta o None")
        if solicitada <= timedelta(0):
            raise DuracionInvalida("la duración debe ser positiva")
        if solicitada > self.maxima:
            return self.maxima
        return solicitada


class Registro:
    """Registro persistente de laboratorios en un JSON escrito de forma atómica."""

    def __init__(self, ruta: str | Path) -> None:
        self.ruta = Path(ruta)
        self._datos: dict = {"version": VERSION_REGISTRO, "laboratorios": {}}
        self.cargar()

    def cargar(self) -> None:
        if not self.ruta.exists():
            self._datos = {"version": VERSION_REGISTRO, "laboratorios": {}}
            return
        bruto = self.ruta.read_text(encoding="utf-8")
        try:
            datos = json.loads(bruto)
        except ValueError as exc:
            raise RegistroCorrupto(f"JSON inválido en {self.ruta}: {exc}") from exc
        if not isinstance(datos, dict) or not isinstance(
            datos.get("laboratorios"), dict
        ):
            raise RegistroCorrupto(f"estructura inesperada en {self.ruta}")
        self._datos = {
            "version": datos.get("version", VERSION_REGISTRO),
            "laboratorios": {
                str(identificador): dict(laboratorio)
                for identificador, laboratorio in datos["laboratorios"].items()
                if isinstance(laboratorio, dict)
            },
        }

    def guardar(self) -> None:
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = self.ruta.with_name(
            f".{self.ruta.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        texto = json.dumps(self._datos, ensure_ascii=False, indent=2, sort_keys=True)
        temporal.write_text(texto, encoding="utf-8")
        os.replace(temporal, self.ruta)

    def obtener(self, identificador: str) -> dict | None:
        laboratorio = self._datos["laboratorios"].get(identificador)
        return dict(laboratorio) if laboratorio is not None else None

    def todos(self) -> list[dict]:
        return [dict(laboratorio) for laboratorio in self._datos["laboratorios"].values()]

    def poner(self, laboratorio: dict) -> None:
        self._datos["laboratorios"][laboratorio["id"]] = dict(laboratorio)
        self.guardar()

    def eliminar(self, identificador: str) -> None:
        self._datos["laboratorios"].pop(identificador, None)
        self.guardar()


class ServicioCiclo:
    """Registra, limita y destruye los laboratorios del host.

    Parámetros inyectables (dobles en pruebas, implementación real en el
    servicio del host):
    - ``arrancador(identificador)``: arranca el contenedor.
    - ``destructor(identificador)``: intenta destruirlo.
    - ``existe(identificador) -> bool``: comprueba si sigue existiendo en el
      host tras destruirlo.
    - ``listar() -> Iterable[str]``: inventario de contenedores del host; si se
      da, los contenedores sin registro se tratan como huérfanos.
    - ``alertar(texto)``: canal de aviso ante fallo de destrucción o
      verificación.
    - ``reloj() -> float``: segundos epoch; por defecto ``time.time``.
    """

    def __init__(
        self,
        ruta_registro: str | Path,
        *,
        arrancador: Callable[[str], None],
        destructor: Callable[[str], None],
        existe: Callable[[str], bool],
        listar: Callable[[], Iterable[str]] | None = None,
        alertar: Callable[[str], None] | None = None,
        reloj: Callable[[], float] = time.time,
        politica: Politica | None = None,
        generador_id: Callable[[], str] | None = None,
    ) -> None:
        self._registro = Registro(ruta_registro)
        self._arrancador = arrancador
        self._destructor = destructor
        self._existe = existe
        self._listar = listar
        self._alertar_cb = alertar
        self._reloj = reloj
        self._politica = politica if politica is not None else Politica()
        self._generador_id = generador_id or (
            lambda: f"lab-{uuid.uuid4().hex}"
        )

    def _alertar(self, mensaje: str) -> None:
        logger.error("laboratorio: %s", mensaje)
        if self._alertar_cb is not None:
            self._alertar_cb(mensaje)

    def crear(
        self,
        duracion: timedelta | None = None,
        *,
        arrancador: Callable[[str], None] | None = None,
    ) -> dict:
        """Registra el vencimiento, arranca el laboratorio y lo devuelve.

        ``arrancador`` permite a quien crea decidir, por esta creación, cómo se
        arranca el contenedor (por ejemplo, con o sin Internet); si se omite se
        usa el arrancador del servicio.
        """
        aplicada = self._politica.resolver(duracion)
        ahora = float(self._reloj())
        identificador = self._generador_id()
        arranque = arrancador if arrancador is not None else self._arrancador
        laboratorio = {
            "id": identificador,
            "creado": ahora,
            "vence": ahora + aplicada.total_seconds(),
            "duracion": aplicada.total_seconds(),
            "solicitada": None if duracion is None else duracion.total_seconds(),
            "estado": "registrado",
            "destruido_en": None,
            "fallo": None,
        }
        # El vencimiento queda en disco antes de arrancar nada.
        self._registro.poner(laboratorio)
        try:
            arranque(identificador)
        except Exception as exc:
            self._registro.poner(
                {
                    **laboratorio,
                    "estado": "fallo",
                    "fallo": f"arranque falló: {exc}",
                }
            )
            if self._destruir_y_verificar(identificador, ahora):
                self._registro.eliminar(identificador)
            raise
        laboratorio["estado"] = "activo"
        self._registro.poner(laboratorio)
        return dict(laboratorio)

    def cerrar(self, identificador: str) -> bool:
        """Cierre anticipado de un laboratorio activo, con verificación.

        Devuelve ``True`` si quedó eliminado y registrado como ``destruido``.
        Si la destrucción o la verificación fallan, registra el fallo, alerta
        y devuelve ``False`` para reintentar en la siguiente revisión. Un
        laboratorio desconocido o ya cerrado no se toca.
        """
        laboratorio = self._registro.obtener(identificador)
        if laboratorio is None or laboratorio.get("estado") != "activo":
            return False
        return self._destruir_y_verificar(identificador, float(self._reloj()))

    def revisar(self) -> list[str]:
        """Destruye vencidos, fallos pendientes y huérfanos del host.

        Devuelve los identificadores cuya eliminación se verificó en esta
        pasada. Un fallo se registra, se alerta y se reintenta en la siguiente.
        """
        ahora = float(self._reloj())
        destruidos: list[str] = []

        for laboratorio in self._registro.todos():
            if laboratorio.get("estado") == "destruido":
                continue
            vencido = ahora >= float(laboratorio["vence"])
            pendiente = laboratorio.get("estado") == "fallo"
            if not (vencido or pendiente):
                continue
            if self._destruir_y_verificar(laboratorio["id"], ahora):
                destruidos.append(laboratorio["id"])

        if self._listar is not None:
            try:
                en_host = [str(identificador) for identificador in self._listar()]
            except Exception as exc:
                self._alertar(f"no se pudo listar el host: {exc}")
                en_host = []
            for identificador in en_host:
                if self._registro.obtener(identificador) is not None:
                    continue
                if self._destruir_y_verificar(identificador, ahora):
                    destruidos.append(identificador)

        return destruidos

    def recuperar(self) -> list[str]:
        """Barrido de arranque: recarga el registro y limpia vencidos/huérfanos."""
        self._registro.cargar()
        return self.revisar()

    def _registrar_fallo(self, identificador: str, motivo: str, ahora: float) -> None:
        laboratorio = self._registro.obtener(identificador)
        if laboratorio is not None:
            laboratorio["estado"] = "fallo"
            laboratorio["fallo"] = motivo
            self._registro.poner(laboratorio)
        self._alertar(f"{identificador}: {motivo}")

    def _destruir_y_verificar(self, identificador: str, ahora: float) -> bool:
        try:
            self._destructor(identificador)
        except Exception as exc:
            self._registrar_fallo(identificador, f"destrucción falló: {exc}", ahora)
            return False
        try:
            sigue_existiendo = bool(self._existe(identificador))
        except Exception as exc:
            self._registrar_fallo(identificador, f"verificación falló: {exc}", ahora)
            return False
        if sigue_existiendo:
            self._registrar_fallo(
                identificador,
                "el laboratorio sigue existiendo tras la destrucción",
                ahora,
            )
            return False
        laboratorio = self._registro.obtener(identificador)
        if laboratorio is not None:
            laboratorio["estado"] = "destruido"
            laboratorio["destruido_en"] = ahora
            laboratorio["fallo"] = None
            self._registro.poner(laboratorio)
        return True
