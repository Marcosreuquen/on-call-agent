# Integrar On-call Agent con otro servicio

La API, la cola PostgreSQL y el worker forman la infraestructura común. El flujo
operativo incluido está implementado para Booking Demo. Para incorporar otro
servicio, agregá su contrato de alertas y evidencia, su flujo de diagnóstico, su
entorno de pruebas y su política de publicación.

## 1. Recibir alertas y correlacionar evidencia

Una integración puede enviar un incidente por `POST /incidents` con el Bearer de
la API. Este ejemplo usa el único servicio operativo que acepta el flujo actual.

```json
{
  "alert_id": "booking-timeout-001",
  "service": "booking-demo",
  "severity": "high",
  "summary": "Aumentaron los HTTP 500 en reservas por timeout del proveedor"
}
```

El alta responde `202` con un `incident_id`. Los webhooks de monitoreo usan su
propia credencial y deduplican por proveedor, servicio e identidad de alerta.
En Grafana, configurá un contact point de tipo webhook a
`POST /webhooks/grafana`, con autenticación Bearer y etiquetas `service` y `severity`.
Usá una anotación `summary` con el síntoma que disparó la regla.

Para otro proveedor, implementá `MonitorAdapter.alerts(payload)` y
`MonitorAdapter.evidence(alert)` en [el paquete de integraciones](../apps/agent-api/app/integrations/).
Registrá el mismo adaptador en la API y en el worker. Conservá un ID estable durante
los reintentos de una misma alerta. En la evidencia incluí la referencia a la fuente,
el timestamp, la operación afectada y el código o excepción observados. Para logs
de producción, limitá la consulta a un rango temporal y a campos necesarios para
el diagnóstico. Aplicá redacción de datos sensibles antes de enviarlos al modelo.

## 2. Agregar el flujo específico del servicio

Usá el [flujo de Booking](../apps/agent-api/app/agent/booking.py) y el
[despacho del worker](../apps/agent-api/app/workers/main.py) como referencia.

1. Registrá cómo se selecciona el flujo a partir de `alert.service`. Definí qué
   combinación de métricas y logs permite avanzar y cuándo conviene bloquear.
2. Prepará runbooks e incidentes previos con referencias a archivos o secciones.
   [MCP](../mcp-servers/incident-context/server.py) y la
   [recuperación](../apps/agent-api/app/retrieval/) pueden ampliarse con fuentes
   y filtros específicos del servicio.
3. Definí una prueba que falle por el síntoma esperado antes del cambio y la
   suite que debe aprobarse después. Adaptá el
   [runner](../apps/agent-api/app/sandbox/runner.py) a las dependencias, archivos
   permitidos y comandos del servicio. Ejecutá los tests sobre una copia verificable
   del código en un contenedor sin red ni secretos de publicación.
4. Adaptá el [publicador](../apps/agent-api/app/integrations/github.py) para
   comparar la rama base autorizada con ese mismo snapshot y aceptar solo el diff
   revisado por la política del servicio. La implementación incluida permite únicamente
   el handler de Booking y su test de regresión. Usá un token acotado al
   repositorio de prueba con **Contents: write** y **Pull requests: write**. El
   destino es un PR en borrador para revisión humana.

## 3. Ver una ejecución mientras avanza

Todos los eventos del worker se correlacionan por `execution_id`. Los logs
muestran etapas de investigación, llamadas al modelo, comandos y códigos de salida
de los tests y operaciones de GitHub. Para ver la ejecución desde un cliente, usá
los endpoints autenticados de seguimiento.

| Vista | Qué muestra |
| --- | --- |
| `GET /incidents/{id}` | Estado, etapa y datos de cola disponibles. |
| `GET /incidents/{id}/events?after=0&limit=100` | Eventos estructurados. Para seguirlos, usá el último número `seq` como cursor `after`. |
| `GET /incidents/{id}/result` | Estado pendiente o resultado final, con evidencia, pruebas, diff y URL del borrador cuando se confirmó. |
| `GET /incidents?source=grafana` | Ejecuciones recientes recibidas desde Grafana. |

Si el worker corre en Docker, seguí su salida con
`docker compose -p oncall-grafana-lab -f docker-compose.yml -f compose.grafana.yml logs -f worker`.
Si lo corrés en el host con `python -m app.workers.main`, la terminal donde lo
iniciaste muestra la misma actividad. Usá `logs -f api grafana` en otra terminal
para seguir la entrega de la alerta. En el modo host, Docker Desktop levanta
contenedores de tests breves cuando el worker entra al sandbox.

Empezá con una alerta conocida en un entorno de prueba y confirmá que los eventos
llevan desde la recepción hasta el resultado. Para reproducir el timeout, ejecutar
un modelo real y exigir un borrador en GitHub, seguí la
[guía del laboratorio de Grafana](grafana-lab.md#crear-un-pr-real-en-borrador).

Para enviar la alerta, la corrección y el enlace al borrador a otro sistema,
configurá un destino en la [guía de notificaciones](notifications.md).
