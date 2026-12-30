"""Pruebas del ciclo de vida del laboratorio, con reloj controlado y dobles."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from servicio.ciclo import (  # noqa: E402
    DURACION_MAXIMA,
    DURACION_POR_DEFECTO,
    DuracionInvalida,
    Politica,
    ServicioCiclo,
)


class Reloj:
    def __init__(self, inicio: float = 1000.0) -> None:
        self.ahora = inicio

    def __call__(self) -> float:
        return self.ahora

    def avanzar(self, segundos: float) -> None:
        self.ahora += segundos


class HostFalso:
    """Doble del host: inventario en memoria, sin Docker."""

    def __init__(self) -> None:
        self.contenedores: dict[str, bool] = {}
        self.arranques: list[str] = []
        self.destrucciones: list[str] = []
        self.fallar_destruccion: set[str] = set()
        self.ignorar_destruccion: set[str] = set()
        self.fallar_existe: set[str] = set()
        self.fallar_listar = False

    def arrancar(self, identificador: str) -> None:
        self.arranques.append(identificador)
        self.contenedores[identificador] = True

    def destruir(self, identificador: str) -> None:
        self.destrucciones.append(identificador)
        if identificador in self.fallar_destruccion:
            raise RuntimeError("docker no responde")
        if identificador in self.ignorar_destruccion:
            return
        self.contenedores.pop(identificador, None)

    def existe(self, identificador: str) -> bool:
        if identificador in self.fallar_existe:
            raise RuntimeError("consulta falló")
        return identificador in self.contenedores

    def listar(self) -> list[str]:
        if self.fallar_listar:
            raise RuntimeError("inventario no disponible")
        return list(self.contenedores)


def _registro_json(ruta: Path) -> dict:
    return json.loads(ruta.read_text(encoding="utf-8"))


def _servicio(
    ruta_registro: Path,
    host: HostFalso,
    reloj: Reloj,
    alertas: list[str],
    *,
    politica: Politica | None = None,
    listar: bool = True,
    ids: list[str] | None = None,
) -> ServicioCiclo:
    secuencia = iter(ids or [f"lab-{numero}" for numero in range(1, 100)])
    return ServicioCiclo(
        ruta_registro,
        arrancador=host.arrancar,
        destructor=host.destruir,
        existe=host.existe,
        listar=host.listar if listar else None,
        alertar=alertas.append,
        reloj=reloj,
        politica=politica,
        generador_id=lambda: next(secuencia),
    )


def test_duracion_omitida_usa_el_valor_predeterminado() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear()
        assert laboratorio["duracion"] == DURACION_POR_DEFECTO.total_seconds() == 1800.0
        assert laboratorio["solicitada"] is None
        assert laboratorio["vence"] == laboratorio["creado"] + 1800.0
        assert laboratorio["estado"] == "activo"
        guardado = _registro_json(ruta)["laboratorios"][laboratorio["id"]]
        assert guardado["vence"] == laboratorio["vence"]
        assert host.contenedores == {laboratorio["id"]: True}
        assert alertas == []


def test_duracion_valida_se_respeta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=10))
        assert laboratorio["duracion"] == 600.0
        assert laboratorio["vence"] == laboratorio["creado"] + 600.0
        assert laboratorio["solicitada"] == 600.0


def test_duracion_superior_al_maximo_configurado_se_limita() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(hours=48))
        assert laboratorio["duracion"] == DURACION_MAXIMA.total_seconds() == 86400.0
        assert laboratorio["solicitada"] == 48 * 3600.0
        assert laboratorio["vence"] == laboratorio["creado"] + 86400.0

        politica = Politica(
            por_defecto=timedelta(minutes=10),
            maxima=timedelta(hours=2),
        )
        servicio_corto = _servicio(
            ruta,
            host,
            reloj,
            alertas,
            politica=politica,
            ids=["lab-corto-1", "lab-corto-2"],
        )
        corto = servicio_corto.crear(timedelta(hours=5))
        assert corto["duracion"] == 2 * 3600.0
        assert corto["solicitada"] == 5 * 3600.0
        assert corto["vence"] == corto["creado"] + 2 * 3600.0
        assert servicio_corto.crear()["duracion"] == 600.0


def test_duracion_no_positiva_se_rechaza_sin_arrancar() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        for mala in (timedelta(0), timedelta(seconds=-1)):
            try:
                servicio.crear(mala)
            except DuracionInvalida:
                pass
            else:
                raise AssertionError("debía rechazar una duración no positiva")
        assert host.arranques == []
        assert host.contenedores == {}
        assert not ruta.exists()


def test_registra_el_vencimiento_antes_de_arrancar() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        visto = {}

        def arrancar_con_espia(identificador: str) -> None:
            datos = _registro_json(ruta)["laboratorios"]
            visto["registro"] = datos[identificador]
            host.arrancar(identificador)

        servicio = ServicioCiclo(
            ruta,
            arrancador=arrancar_con_espia,
            destructor=host.destruir,
            existe=host.existe,
            listar=host.listar,
            alertar=alertas.append,
            reloj=reloj,
            generador_id=lambda: "lab-espia",
        )
        servicio.crear(timedelta(minutes=10))
        assert visto["registro"]["id"] == "lab-espia"
        assert visto["registro"]["vence"] == reloj.ahora + 600.0
        assert visto["registro"]["estado"] == "registrado"


def test_arranque_fallido_no_deja_registro_ni_contenedor() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []

        def arrancar_a_medias(identificador: str) -> None:
            host.arrancar(identificador)
            raise RuntimeError("fallo al arrancar")

        servicio = ServicioCiclo(
            ruta,
            arrancador=arrancar_a_medias,
            destructor=host.destruir,
            existe=host.existe,
            listar=host.listar,
            alertar=alertas.append,
            reloj=reloj,
            generador_id=lambda: "lab-roto",
        )
        try:
            servicio.crear(timedelta(minutes=10))
        except RuntimeError:
            pass
        else:
            raise AssertionError("debía propagar el fallo de arranque")
        assert host.contenedores == {}
        assert "lab-roto" not in _registro_json(ruta)["laboratorios"]
        assert alertas == []


def test_no_destruye_antes_de_vencer_y_destruye_al_vencer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=30))
        ident = laboratorio["id"]

        reloj.avanzar(1799)
        assert servicio.revisar() == []
        assert host.existe(ident)
        assert host.destrucciones == []

        reloj.avanzar(1)
        assert servicio.revisar() == [ident]
        assert not host.existe(ident)
        guardado = _registro_json(ruta)["laboratorios"][ident]
        assert guardado["estado"] == "destruido"
        assert guardado["destruido_en"] == laboratorio["vence"]
        assert guardado["vence"] == laboratorio["vence"]
        assert host.destrucciones == [ident]
        assert alertas == []

        assert servicio.revisar() == []
        assert host.destrucciones == [ident]


def test_sin_prorroga_otro_laboratorio_no_extiende_el_primero() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas, ids=["lab-viejo", "lab-nuevo"])
        primero = servicio.crear(timedelta(minutes=10))
        reloj.avanzar(540)
        segundo = servicio.crear(timedelta(minutes=10))
        reloj.avanzar(60)

        assert servicio.revisar() == [primero["id"]]
        assert _registro_json(ruta)["laboratorios"][primero["id"]]["vence"] == (
            primero["creado"] + 600.0
        )
        assert host.existe(segundo["id"])
        assert not host.existe(primero["id"])


def test_matar_cliente_y_reiniciar_servicio_no_deja_vencido() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas, ids=["lab-largo", "lab-corto"])
        servicio.crear(timedelta(minutes=30))
        servicio.crear(timedelta(minutes=10))

        # El cliente desaparece: nadie vuelve a llamar al servicio.
        reloj.avanzar(31 * 60)

        reiniciado = _servicio(ruta, host, reloj, alertas)
        destruidos = reiniciado.recuperar()
        assert sorted(destruidos) == ["lab-corto", "lab-largo"]
        assert host.contenedores == {}
        assert alertas == []
        guardados = _registro_json(ruta)["laboratorios"]
        assert all(dato["estado"] == "destruido" for dato in guardados.values())


def test_huerfano_del_host_se_limpia_al_reiniciar() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        host.contenedores["huerfano-9"] = True
        servicio = _servicio(ruta, host, reloj, alertas)
        assert servicio.recuperar() == ["huerfano-9"]
        assert host.contenedores == {}
        assert "huerfano-9" in host.destrucciones
        assert alertas == []


def test_fallo_al_destruir_alerta_conserva_y_reintenta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=30))
        ident = laboratorio["id"]
        host.fallar_destruccion.add(ident)
        reloj.avanzar(1800)

        assert servicio.revisar() == []
        assert len(alertas) == 1
        assert ident in alertas[0] and "destrucción falló" in alertas[0]
        assert host.existe(ident)
        assert _registro_json(ruta)["laboratorios"][ident]["estado"] == "fallo"

        host.fallar_destruccion.clear()
        assert servicio.revisar() == [ident]
        assert not host.existe(ident)
        assert _registro_json(ruta)["laboratorios"][ident]["estado"] == "destruido"
        assert host.destrucciones.count(ident) == 2
        assert len(alertas) == 1


def test_verificacion_fallida_alerta_no_marca_destruido_y_reintenta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=30))
        ident = laboratorio["id"]
        host.ignorar_destruccion.add(ident)
        reloj.avanzar(1800)

        assert servicio.revisar() == []
        assert len(alertas) == 1
        assert ident in alertas[0] and "sigue existiendo" in alertas[0]
        assert host.existe(ident)
        assert _registro_json(ruta)["laboratorios"][ident]["estado"] == "fallo"

        host.ignorar_destruccion.clear()
        assert servicio.revisar() == [ident]
        assert not host.existe(ident)
        assert _registro_json(ruta)["laboratorios"][ident]["estado"] == "destruido"


def test_error_en_verificacion_alerta_y_reintenta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=30))
        ident = laboratorio["id"]
        host.fallar_existe.add(ident)
        reloj.avanzar(1800)

        assert servicio.revisar() == []
        assert len(alertas) == 1
        assert ident in alertas[0] and "verificación falló" in alertas[0]
        assert _registro_json(ruta)["laboratorios"][ident]["estado"] == "fallo"

        host.fallar_existe.clear()
        assert servicio.revisar() == [ident]
        assert not host.existe(ident)
        assert len(alertas) == 1


def test_fallo_de_inventario_alerta_y_no_impide_destruir_vencidos() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas)
        laboratorio = servicio.crear(timedelta(minutes=30))
        ident = laboratorio["id"]
        host.fallar_listar = True
        reloj.avanzar(1800)

        assert servicio.revisar() == [ident]
        assert not host.existe(ident)
        assert len(alertas) == 1
        assert "no se pudo listar el host" in alertas[0]


def test_crear_varios_no_se_mezclan_y_revisar_solo_mata_vencidos() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / "registro.json"
        host, reloj, alertas = HostFalso(), Reloj(), []
        servicio = _servicio(ruta, host, reloj, alertas, ids=["lab-a", "lab-b"])
        corto = servicio.crear(timedelta(minutes=5))
        largo = servicio.crear(timedelta(minutes=30))
        reloj.avanzar(300)

        assert servicio.revisar() == [corto["id"]]
        assert not host.existe(corto["id"])
        assert host.existe(largo["id"])
        assert _registro_json(ruta)["laboratorios"][largo["id"]]["estado"] == "activo"


if __name__ == "__main__":
    test_duracion_omitida_usa_el_valor_predeterminado()
    test_duracion_valida_se_respeta()
    test_duracion_superior_al_maximo_configurado_se_limita()
    test_duracion_no_positiva_se_rechaza_sin_arrancar()
    test_registra_el_vencimiento_antes_de_arrancar()
    test_arranque_fallido_no_deja_registro_ni_contenedor()
    test_no_destruye_antes_de_vencer_y_destruye_al_vencer()
    test_sin_prorroga_otro_laboratorio_no_extiende_el_primero()
    test_matar_cliente_y_reiniciar_servicio_no_deja_vencido()
    test_huerfano_del_host_se_limpia_al_reiniciar()
    test_fallo_al_destruir_alerta_conserva_y_reintenta()
    test_verificacion_fallida_alerta_no_marca_destruido_y_reintenta()
    test_error_en_verificacion_alerta_y_reintenta()
    test_fallo_de_inventario_alerta_y_no_impide_destruir_vencidos()
    test_crear_varios_no_se_mezclan_y_revisar_solo_mata_vencidos()
    print("OK tests/ciclo")
