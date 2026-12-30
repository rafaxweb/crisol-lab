# Crisol (`crisol-lab`) · servicio de laboratorio (repo L)

Crisol es el servicio del host que administra los laboratorios temporales del Aprendedor.
El host es el dueño del ciclo de vida; el agente es solo cliente.
Repositorio: `rafaxweb/crisol-lab`.

## Estado

- **T21 · ciclo de vida**: implementado en `servicio/ciclo.py` con pruebas en
  `tests/test_ciclo.py`.
- **T22 · entorno** (`servicio/entorno.py`): pendiente.
- **T23 · MCP** (`servicio/mcp.py`): pendiente.

## Qué hace `servicio/ciclo.py`

- Registra el vencimiento **antes** de arrancar el laboratorio y lo guarda en
  un JSON escrito de forma atómica.
- Aplica la política de duración: **30 minutos por defecto**, **24 horas de
  máximo**, sin prórroga. Una duración superior al máximo se recorta al máximo
  configurado; una duración no positiva se rechaza.
- Destruye al vencer aunque el cliente haya desaparecido.
- Limpia huérfanos al reiniciar (`recuperar()`) y en cada revisión
  (`revisar()`): vencidos, fallos pendientes y contenedores del host sin
  registro.
- Comprueba que la eliminación se produjo. Si destruir o verificar falla,
  alerta por el canal inyectado, conserva el registro en estado `fallo` y
  reintenta en la siguiente pasada.

No habla con Docker ni con Hermes: el arranque, la destrucción, la existencia,
el inventario, el aviso y el reloj se inyectan como callables. Las pruebas usan
dobles y un reloj controlado.

## Uso

```python
from datetime import timedelta
from servicio.ciclo import ServicioCiclo

servicio = ServicioCiclo(
    "registro.json",
    arrancador=host.arrancar,
    destructor=host.destruir,
    existe=host.existe,
    listar=host.listar,
    alertar=avisar,
    reloj=time.time,
)

laboratorio = servicio.crear(timedelta(minutes=10))  # None -> 30 min
servicio.revisar()   # destruye vencidos y huérfanos
servicio.recuperar() # barrido de arranque tras reiniciar el servicio
```

## Pruebas

```bash
python3 tests/test_ciclo.py
```

Solo biblioteca estándar; no requiere Docker ni dependencias externas.
