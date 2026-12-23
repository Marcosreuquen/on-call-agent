# Evals de On-call Agent

Los [datos versionados](datasets/booking-timeout.json) fijan una alerta, una variante sin
evidencia y expectativas comprobables. Los tests de componentes viven en `apps/*/tests/`.
Los evals de demo viven en `runners/test_demo.py`. Ningún evaluador depende de un modelo juez.

| Eval | Mide | Límite |
| --- | --- | --- |
| 01 Recuperación | El buscador local recupera el runbook referenciado. | Un corpus pequeño y una consulta versionada. |
| 02 Hipótesis | Cita el log y el runbook y expresa incertidumbre. | Evalúa la hipótesis del simulador, no razonamiento de OpenAI. |
| 03 Reproducción | pytest falla por la aserción 500 frente a 504. | Usa el proveedor simulado. |
| 04 Corrección | Pasa la misma prueba en la copia corregida. | Cubre la ruta de timeout. |
| 05 Regresión | Pasan además las reservas exitosas y la validación de entrada. | Cubre los tests incluidos en Booking Demo. |
| 06 MCP | Se descubren y ejecutan las cuatro herramientas vía stdio. | Usa datos locales. |
| 07 Reintentos | El flujo consume el presupuesto tras dos fallos de validación. | Inyecta un fallo después de un baseline real. |
| 08 Política de archivos | Se bloquea un cambio a CI. | Una ruta prohibida en este eval y casos adicionales en tests de componentes. |
| 09 PR | Secciones requeridas, referencias, resultados y diff persistido. | Evalúa el artefacto local. |
| 10 Revisión | Se aplican las reglas de prioridad y se sugiere el reviewer ficticio. | No prueba membresías ni permisos. |
| 11 Evidencia ausente | Se bloquea antes de llamar al modelo. | La alerta de prueba carece de un ID con logs correlacionados. |
| 12 Validación fallida | La ruta de PR no se ejecuta aun con publicación habilitada. | Inyecta un fallo y usa un doble de modelo. |
| 13 Límite de llamadas | Un presupuesto de una llamada bloquea la segunda. | Ejercita el contador con el simulador. |

```sh
python -m pytest -q
python -m pytest -q evals/runners/test_demo.py --junitxml=evals/results/demo.xml
```

## Infraestructura y modelo real

La evaluación Docker usa el runner conectado con un doble de modelo. La evaluación pgvector
comprueba inserción, actualización y recuperación por distancia coseno con vectores sintéticos.
Usá un PostgreSQL local desechable y configurá `ONCALL_TEST_DSN` según la [guía de despliegue](../docs/deployment.md#postgresql-desde-el-host):

```sh
docker compose build sandbox-image
docker compose -f docker-compose.yml -f compose.host-db.yml up -d --wait pgvector
ONCALL_TEST_DOCKER=1 \
  python -m pytest -q evals/runners/test_infrastructure.py
```

El eval opcional usa OpenAI y Docker con publicación desactivada. Requiere `OPENAI_API_KEY`,
la imagen anterior y un modelo que admita respuestas estructuradas. Consume hasta seis llamadas
por defecto, facturadas según los tokens y el modelo. El rango real depende de la evidencia y los
reintentos. La traza local indica el uso comunicado por el proveedor.

```sh
ONCALL_TEST_REAL_MODEL=1 python -m pytest -q evals/runners/test_real_model.py
```

Este eval comprueba que el camino con modelo real produzca un candidato válido y supere pytest
en Docker. La cobertura de contratos de OpenAI y GitHub usa dobles aislados de red en los tests
de componentes. La ingesta con embeddings reales requiere una ejecución manual documentada en el README.

## Dependencias, monitoreo y recuperación

`runners/test_osv.py` comprueba matching de pines, candidatos que caen en un segundo aviso,
revisión manual, intervalos inclusivos/exclusivos, fuentes ambiguas, inventario uv y paginación
de OSV. Los fixtures son ficticios y la red se reemplaza por `httpx.MockTransport` en las pruebas
de contrato. El comprobante de ejecución real se conserva como un informe local independiente.

```sh
python -m pytest -q evals/runners/test_osv.py
```

Los webhooks tienen tests de contrato en `apps/agent-api/tests/test_monitoring.py`. La prueba
de PostgreSQL comprueba deduplicación concurrente con dos pools y lectura compartida de
eventos. La prueba de recuperación usa vectores sintéticos para aislar SQL y ranking del
modelo de embeddings. El README documenta el ejercicio adicional con FastEmbed.

## Cola durable y autenticación

Los tests de componentes comprueban Bearer válido, credenciales ausentes o incorrectas,
desafío HTTP 401, separación del token de webhook y arranque cerrado sin configuración.

```sh
python -m pytest -q evals/runners/test_durable_queue.py
```

El runner de infraestructura crea un esquema aislado por prueba. Verifica admisión durable
al cerrar la API, Booking y OSV desde el worker, reintentos y backoff, heartbeat, reclamos
concurrentes y deduplicación de webhooks. Un caso lanza y mata un proceso worker y espera
a que otro recupere el mismo trabajo. Otro comprueba que se rechacen escrituras de un
worker rezagado y que una publicación incierta no se repita.
