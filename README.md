# On-call Agent

On-call Agent automatiza la investigación de incidentes operativos y prepara correcciones para revisión humana. Recibe alertas por una API autenticada o por webhooks de monitoreo, reúne evidencia de logs, runbooks e incidentes previos, y comprueba si el problema se puede reproducir. Cuando la evidencia alcanza, propone un cambio, lo prueba en una copia aislada y prepara un pull request con el diff y los resultados. Si una etapa queda bloqueada, registra el motivo en una traza consultable.

LangGraph coordina la investigación, MCP conecta las herramientas de contexto y RAG recupera documentación relevante. El despliegue separa la API del worker mediante una cola durable en PostgreSQL. En modo conectado, el agente usa OpenAI, valida los cambios en Docker y puede abrir un borrador en GitHub si la publicación está habilitada. Un flujo independiente consulta OSV y propone actualizaciones de dependencias PyPI para revisión.

Booking Demo es el escenario de laboratorio incluido. Permite recorrer el flujo completo con un simulador determinista, evidencia ficticia y pruebas reales, sin configurar credenciales externas.

## Arquitectura

```mermaid
flowchart TD
    A[Alerta] --> API[FastAPI y Pydantic]
    W[Datadog o Grafana] --> Adapter[Adaptadores de monitoreo]
    Adapter --> API
    Worker --> O[Revisión de lockfile con OSV]
    O --> Report[Informe de dependencias]
    API --> Q[Cola durable PostgreSQL]
    Q --> Worker[Worker]
    Worker --> G[Grafo LangGraph]
    API -->|Demo autónoma| G
    G --> MCP[Cliente MCP]
    MCP --> Server[Incident Context por stdio]
    Server --> F[Logs, runbook e incidentes de ejemplo]
    G --> R[BM25 local o PostgreSQL FTS y pgvector]
    G --> M[Interfaz de modelo y LangChain]
    M --> Demo[Simulador determinista]
    M --> OpenAI[ChatOpenAI]
    G --> S[Copia temporal y pytest]
    S --> G
    G --> PR[Artefacto local de PR]
    PR --> GH[GitHub optativo y draft]
    G --> DB[Estado y eventos en PostgreSQL o SQLite local]
    O --> DB
    DB --> API
```

| Pieza | Rol |
| --- | --- |
| FastAPI + Pydantic | Contrato HTTP, OpenAPI y validación de alertas y respuestas del modelo. |
| LangGraph | Orquestación con estado, rutas de bloqueo y reintentos. |
| LangChain | Herramientas MCP encapsuladas como `StructuredTool`, salidas estructuradas con ChatOpenAI y cliente de embeddings. |
| MCP Python SDK | Cliente que descubre herramientas y servidor stdio de contexto de solo lectura. |
| RAG | BM25 offline, o PostgreSQL full-text más pgvector con fusión por ranking. |
| pytest + evals | Pruebas reales antes y después del cambio y evaluaciones deterministas del flujo. |
| Docker Compose | Imagen reproducible de pruebas y PostgreSQL local. |
| PostgreSQL / SQLite | Estado, resultados y eventos. La demo autónoma usa SQLite. |
| OSV | Cruza pines PyPI, interpreta intervalos publicados y reconsulta versiones candidatas. |

[Documento de arquitectura](docs/architecture.md) · [Integrar otro servicio](docs/integration.md) · [Diseño de los evals](evals/README.md) · [Contrato de Booking Demo](apps/booking-demo/docs/architecture.md)

## Despliegue con Docker Compose

```sh
python3 scripts/init_compose_secrets.py
docker compose up -d --build --wait
```

Este comando inicia la API autenticada, el worker durable y PostgreSQL. La API queda
disponible en loopback. La guía explica cómo cargar los secretos, probar el encolado
antes de arrancar un worker y habilitar un entorno conectado.
[Guía de despliegue](docs/deployment.md) · [Notificaciones y revisión de PR](docs/notifications.md)

## Laboratorio con Grafana

El [laboratorio de incidentes](docs/grafana-lab.md) agrega Booking, Prometheus y Grafana
a Docker Compose. Un timeout observado dispara un webhook autenticado. El agente usa
la telemetría de esa ejecución y valida una corrección antes de preparar el PR.

## Inicio rápido

Requiere Python 3.12 en macOS o Linux. Instalá las dependencias una vez. El comando de demo usa un servidor HTTP efímero en localhost, SQLite y el intérprete del entorno virtual. Podés ejecutarlo sin configurar credenciales, Docker o acceso a GitHub. La CLI genera en memoria un token efímero para su servidor local.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements.lock -r requirements.txt
python scripts/demo.py
```

Para mostrar el texto de la evidencia, las trazas, el diff y la salida completa de pytest, ejecutá `python scripts/demo.py --details`. La opción `--alert` acepta otro archivo JSON y `--result` guarda la respuesta final completa. El código de salida de la CLI es 0 para `ready_for_review`, 1 para `blocked` o `failed` y 2 si la CLI no puede completar la consulta.

La CLI escribe en `.oncall/<incident_id>/`: `pull-request.md`, `changes.diff` y `proposal.json`. El diff usa rutas relativas a `apps/booking-demo/`. Se correlacionan el ID de ejecución generado por la API y el ID original `alert_id`.

### API persistente

Configurá `ONCALL_API_TOKEN` con un secreto aleatorio de al menos 24 caracteres. Para una
sesión local, podés compartirlo entre la API y la CLI desde el entorno:

```sh
export ONCALL_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
PYTHONPATH=apps/agent-api python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8000
```

Desde una terminal con el entorno virtual activo y el mismo `ONCALL_API_TOKEN`:

```sh
python scripts/demo.py --url http://127.0.0.1:8000 --details
curl -s http://127.0.0.1:8000/health
```

Swagger UI está en [localhost:8000/docs](http://127.0.0.1:8000/docs) y el esquema en [openapi.json](http://127.0.0.1:8000/openapi.json).

| Endpoint | Respuesta |
| --- | --- |
| `POST /incidents` | Acepta una alerta JSON de hasta 4 KiB y devuelve HTTP 202, `incident_id` y `received`. Con PostgreSQL, la API encola el trabajo antes de responder. Con SQLite, lo ejecuta en su propio proceso. |
| `POST /dependency-scans` | Crea una revisión OSV de una combinación de objetivo y lockfile permitida. Devuelve un ID consultable por los endpoints de incidentes. |
| `POST /webhooks/{provider}` | Recibe alertas normalizadas por un adaptador registrado. Requiere configurar un token. |
| `GET /incidents/{incident_id}` | Estado, nodo, alerta y marcas de tiempo. |
| `GET /incidents/{incident_id}/events?after=0&limit=100` | Eventos en orden de secuencia. Para continuar, usá el último `seq` como `after`. |
| `GET /incidents/{incident_id}/result` | `pending: true` durante la ejecución. Al cerrar, devuelve evidencia, hipótesis, pruebas, propuesta y estado de publicación cuando corresponda. |
| `GET /health` | Modo, recuperación, publicación habilitada y credenciales de configuración faltantes. Indica que la API está disponible. |

Los endpoints de incidentes y escaneo requieren el header `Authorization: Bearer <token>`. Un token inválido o ausente devuelve HTTP 401. Health y OpenAPI son públicos. Errores de consulta HTTP 404; entradas inválidas HTTP 422; tamaño excedido HTTP 413; límite de ejecuciones activas HTTP 429. Los errores usan un objeto `{"error":"código"}`. El seguimiento se hace por polling. Con SQLite, cada directorio de datos admite un proceso. Los webhooks pueden devolver HTTP 503 con los IDs pendientes para que el emisor reintente.

### Verificar el defecto y la corrección

El primer check del flujo genera `tests/test_oncall_timeout.py` desde el plan de reproducción
y comprueba que falla por la aserción `expected 504, got 500`. Después de aplicar el cambio
en la copia, el mismo test pasa y la suite completa verifica HTTP 201, 422 y 504.
`--details` muestra comandos y resultados. El código original conserva el defecto intencional.

Para observar el HTTP 500 fuera del agente, iniciá Booking Demo y enviá la referencia de prueba:

```sh
python -m uvicorn app.main:app --app-dir apps/booking-demo --host 127.0.0.1 --port 8001
```

```sh
curl -i http://127.0.0.1:8001/bookings -H 'Content-Type: application/json' -d '{"reference":"fixture-timeout"}'
```

### Pruebas y evals

```sh
python -m pytest -q
python -m pytest -q evals/runners/test_demo.py evals/runners/test_osv.py --junitxml=evals/results/demo.xml
```

Los tests de componentes incluyen contratos simulados de OpenAI y GitHub. Los evals de demo ejercitan la API, el MCP real, la recuperación y pytest. Las pruebas de infraestructura y el eval con modelo real se ejecutan explícitamente. [Guía de evaluaciones](evals/README.md)

## MCP por separado

```sh
python mcp-servers/incident-context/server.py
```

El comando queda a la espera de mensajes MCP por stdin. Para probarlo, usá `python scripts/mcp_probe.py`, que arranca su propia instancia y muestra el descubrimiento y los resultados. FastAPI y LangGraph actúan como host, `app.tools.mcp_client` es el cliente mediante `ClientSession` y `FastMCP` corre el servidor. Los datos provienen de Booking Demo.

| Herramienta | Lectura |
| --- | --- |
| `get_service_info(service_name)` | Arquitectura técnica del servicio. |
| `get_incident_logs(incident_id)` | Logs estructurados asociados al ID exacto. |
| `search_previous_incidents(query)` | Incidentes ficticios que coinciden con palabras de la consulta. |
| `get_runbook(service_name)` | Runbook de timeout del servicio. |

## OSV y revisión de dependencias

```sh
python scripts/demo.py --osv osv-demo --details
```

La demo cruza tres pines con avisos **ficticios** y guarda `dependency-review.md` y
`dependency-review.json`. La primera actualización disponible según el aviso cae en otro
intervalo afectado. El flujo la descarta al reconsultarla y propone la siguiente versión.
También hay un caso que queda para revisión manual. [Salida real de la demo OSV](docs/osv-demo-output.txt)

Para consultar los avisos en la API pública de OSV, iniciá el servicio con
`ONCALL_OSV_SOURCE=live` y luego:

```sh
python scripts/demo.py --url http://127.0.0.1:8000 --osv on-call-agent
```

El inventario principal es `requirements.lock`. También se admiten `--lockfile requirements-embeddings.lock`
y `--lockfile uv.lock` cuando existan en la raíz. El parser de requirements exige pines PyPI exactos e
incondicionales. El de uv lee los pines de los archivos bloqueados, conserva variantes de versión
y admite paquetes del registro oficial de PyPI. Los paquetes locales virtuales o editables se
omiten. Los registros o fuentes ambiguos bloquean la revisión. Los archivos arbitrarios quedan
fuera del contrato HTTP.

La API envía a OSV los nombres, el ecosistema PyPI y las versiones. Valida los límites de intervalos
según PEP 440, comprueba candidatos contra avisos adicionales y conserva los casos inciertos para
revisión manual. Los resultados son propuestas locales. La revisión humana incluye confirmar
la versión en el registro, resolver el lockfile y ejecutar pruebas de compatibilidad.
[API de OSV](https://google.github.io/osv.dev/post-v1-querybatch/) · [Esquema OSV](https://ossf.github.io/osv-schema/)

## Adaptadores de monitoreo

Los webhooks están deshabilitados hasta configurar `ONCALL_WEBHOOK_TOKEN`. El emisor debe
enviar `Authorization: Bearer <token>`. Reintentos con la misma identidad de evento, servicio y
proveedor devuelven el ID de ejecución existente.

- **Datadog**. Usá `POST /webhooks/datadog` con un payload personalizado que incluya
  `alert_id` (por ejemplo `$ALERT_CYCLE_KEY`), `status` (`$ALERT_TRANSITION`), un `service`
  reconocido, `severity` (por ejemplo `$ALERT_PRIORITY`) y un `summary` breve.
  [Webhooks de Datadog](https://docs.datadoghq.com/integrations/webhooks/)
- **Grafana**. Usá `POST /webhooks/grafana` con el payload de alertas agrupadas. Agregá el label
  `service=booking-demo` para este laboratorio. El adaptador procesa `firing`, usa
  `fingerprint` y `startsAt` para la identidad y omite `resolved`. Un grupo truncado se rechaza.
  [Webhooks de Grafana](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/)

Para agregar un proveedor, implementá `MonitorAdapter.alerts(payload)` y
`MonitorAdapter.evidence(alert)`. Registralo en `create_app(monitors=...)` y en `Worker(..., monitors=...)` si usás la cola durable. La opción
`evidence` permite añadir logs normalizados de solo lectura con una referencia rastreable.
Los adaptadores incluidos reciben webhooks. La evidencia de Booking sigue viniendo de sus
fixtures MCP. En los tests, las alertas se envían contra el contrato HTTP local.

## Persistencia y búsqueda híbrida

```sh
python3 scripts/init_compose_secrets.py
docker compose -f docker-compose.yml -f compose.host-db.yml up -d --wait pgvector
export ONCALL_DB_HOST=127.0.0.1 ONCALL_DB_PORT=55432
export ONCALL_DB_PASSWORD_FILE="$PWD/.secrets/db_app_password"
```

Estas variables apuntan al PostgreSQL local desde el host. También podés pasar un
DSN de otro entorno mediante `ONCALL_DSN` o `ONCALL_DSN_FILE`. Con `ONCALL_STORE=postgres`, la API exige PostgreSQL y guarda allí
ejecuciones, eventos, resultados y deduplicación. `auto` selecciona PostgreSQL al recibir
un DSN y SQLite para un arranque offline. El almacén de ejecuciones es independiente de RAG.
El servicio inicializa su esquema al arrancar. Los datos de pruebas y los diffs se copian al
resultado persistido, y los archivos exportados se escriben en el volumen configurado.

| Configuración | Canal léxico | Canal vectorial |
| --- | --- | --- |
| `ONCALL_RAG=local` | BM25 en Python, con mayor peso para encabezados. | Ninguno. |
| `ONCALL_RAG=pgvector` | PostgreSQL full-text search, GIN y `ts_rank_cd`. | Distancia coseno, HNSW y embeddings del proveedor elegido. |

La búsqueda híbrida combina ambas listas con **Reciprocal Rank Fusion**. El índice
conserva ruta, encabezado, sección, metadatos y perfil de embeddings. Cada proveedor y
dimensión tiene su propio perfil. El enfoque sigue la idea de búsqueda híbrida de
`know`, con PostgreSQL como almacenamiento compartido. FAISS es una biblioteca de
búsqueda vectorial. PostgreSQL permite mantener en la misma base el índice léxico,
los metadatos y el historial de ejecuciones.
[PostgreSQL Full Text Search](https://www.postgresql.org/docs/current/textsearch.html) ·
[pgvector](https://github.com/pgvector/pgvector) · [FAISS](https://github.com/facebookresearch/faiss)

1. Para embeddings locales, instalá el runtime opcional y configurá
   `ONCALL_EMBEDDING_PROVIDER=fastembed`. El modelo por defecto es
   `BAAI/bge-small-en-v1.5`, 384 dimensiones sobre ONNX Runtime. La ingesta inicial
   descarga pesos públicos y las consultas reutilizan la caché local.
   [FastEmbed](https://qdrant.tech/documentation/tutorials-basics/generate-embeddings-fastembed/)
2. Para embeddings de OpenAI, configurá `ONCALL_EMBEDDING_PROVIDER=openai` y
   `OPENAI_API_KEY`. El modelo por defecto es `text-embedding-3-small`, 1536 dimensiones.
   La ingesta y las consultas hacen llamadas facturables.
3. Con `ONCALL_RAG=pgvector`, actualizá el índice y reiniciá la API con el mismo perfil.
   La ingesta reemplaza el corpus de ese perfil en una transacción. Reindexá si cambiás
   el proveedor, modelo, dimensión o documentos.

```sh
python -m pip install -c requirements.lock -c requirements-embeddings.lock -r requirements-embeddings.txt
PYTHONPATH=apps/agent-api python -m app.retrieval.engine
```

La demo autónoma usa SQLite y BM25 sin descargar pesos. Una API configurada para
pgvector informa errores de recuperación sin cambiar de motor.

## Operación con cola durable

Compose inicia la API y el worker con `ONCALL_STORE=postgres`. Comparte la
credencial de PostgreSQL y entrega el token de incidentes solo a la API.
El modo base permite validar la cola y el worker sin llamar a un modelo externo.

```sh
python3 scripts/init_compose_secrets.py
docker compose up -d --build --wait
ONCALL_API_TOKEN_FILE=.secrets/api_token python scripts/demo.py --url http://127.0.0.1:8000 --wait 500 --details
```

Para ejecutar el worker fuera de Compose, usá la misma configuración PostgreSQL
y `ONCALL_STORE=postgres`:

```sh
PYTHONPATH=apps/agent-api python -m app.workers.main
```

La CLI se conecta con `python scripts/demo.py --url http://127.0.0.1:8000 --wait 500 --details`.
`python -m app.workers.main --once` consume a lo sumo un trabajo disponible. Cada worker atiende
un trabajo por vez; se puede aumentar la concurrencia ejecutando más procesos. El esquema de
trabajos se agrega al arrancar, junto al historial existente.

- La API confirma el incidente, el evento de admisión y el trabajo en una sola transacción.
  El worker reclama con `FOR UPDATE SKIP LOCKED` y renueva la reserva. El resultado y la
  confirmación de consumo se escriben juntos. [Bloqueos de PostgreSQL](https://www.postgresql.org/docs/17/sql-select.html)
- Ante una caída, otro worker puede recuperar el mismo ID cuando vence la reserva. Reinicia
  el flujo desde el principio, con un nuevo intento y archivos temporales propios. Una
  reserva vencida ya no puede escribir eventos ni resultados. Los errores transitorios se
  reintentan con demora exponencial y las decisiones funcionales `blocked` quedan registradas.
- Por defecto hay tres intentos, una reserva de 30 segundos renovada cada 10 y una primera
  demora de cinco segundos. Ajustá `ONCALL_QUEUE_MAX_ATTEMPTS`, `ONCALL_QUEUE_LEASE_SECONDS`,
  `ONCALL_QUEUE_RETRY_SECONDS` y `ONCALL_QUEUE_POLL_SECONDS` según el entorno.
- Si la publicación en GitHub pudo haber empezado, una caída conserva el último punto de
  control y requiere reconciliación humana. La cola vuelve a ejecutar el análisis cuando aún no empezó la publicación.
- Revisá `queue.state`, el contador de intentos y los eventos de la ejecución. El estado
  de espera se puede consultar aunque el worker esté apagado. Los artefactos exportados de
  cada intento se guardan bajo `ONCALL_DATA/queue-attempts/`. El resultado está en PostgreSQL.
- Para tráfico compartido, usá TLS en el proxy o gateway y un gestor de secretos. El token
  de incidentes tiene alcance de servicio y es distinto al de monitoreo. Aplicá los backups,
  la retención y el monitoreo de la base al esquema de trabajos.

## Modelo conectado y sandbox

```sh
docker compose build sandbox-image
ONCALL_MODE=connected ONCALL_PUBLISH=false PYTHONPATH=apps/agent-api \
  python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8000
```

Configurá `OPENAI_API_KEY` y, opcionalmente, `ONCALL_MODEL`. Enviá la alerta con
`python scripts/demo.py --url http://127.0.0.1:8000 --details`. LangChain pide hipótesis,
reproducción, corrección y resumen con esquemas Pydantic. Los eventos registran proveedor,
modelo y tokens cuando la API los informa. El modelo recibe evidencia acotada y el código
relevante de Booking Demo. Este modo hace llamadas facturables. [Integración ChatOpenAI](https://docs.langchain.com/oss/python/integrations/chat/openai)

El contenedor recibe una copia temporal de `app/` y `tests/` en modo lectura, con UID 65534, sin
red, sin capacidades, con raíz de solo lectura, 1 CPU, 256 MiB, 48 procesos y un `tmpfs` limitado.
El proceso de pruebas usa un tiempo máximo y Docker elimina el contenedor al salir. El
host intenta eliminarlo si la prueba vence. Las pruebas de demo se ejecutan sobre una copia
temporal de código de laboratorio confiable en el host. Cuando Docker falla en modo conectado,
el resultado se bloquea o falla y conserva la traza. [Opciones de Docker run](https://docs.docker.com/reference/cli/docker/container/run/)

Los límites por defecto son 120 segundos por ejecución, 20 por comando, dos intentos de corrección,
seis llamadas al modelo, dos archivos y 12 000 bytes de evidencia por solicitud. Todos se
configuran en `.env.example`. El agente acepta un único cambio al handler de Booking y genera
el test de regresión desde una plantilla propia. El Docker daemon y la máquina que los aloja
forman parte del entorno de confianza.

## Publicación opcional en GitHub

1. Usá un repositorio autorizado que contenga esta estructura de monorepo en `ONCALL_GITHUB_BASE`. La integración compara la subcarpeta `apps/booking-demo/app` y sus tests con la base que se validó localmente. Revisá que los workflows del repositorio de prueba sean apropiados para ramas y PR en borrador.
2. Configurá `ONCALL_GITHUB_REPO=owner/repo`, un `GITHUB_TOKEN` de alcance restringido, `ONCALL_MODE=connected` y `ONCALL_PUBLISH=true`. Dejá el interruptor en `false` para generar solo el artefacto.
3. Para solicitar personas o equipos, configurá `ONCALL_REVIEWERS=login,team:slug`. Definí `ONCALL_LABELS_HIGH` y `ONCALL_LABELS_MEDIUM` si querés reemplazar las reglas iniciales. La etiqueta de prioridad se deriva de servicio y severidad declarados. Los reviewers de la demo son ficticios. Esta implementación usa configuración explícita de reviewers.
4. Ejecutá la alerta y revisá `proposal.publication`. El publicador usa el resultado validado para crear árbol, commit, rama y borrador. Busca PRs existentes con la rama determinista. Aplica solo labels existentes y guarda los resultados de cada operación. Si una operación queda parcial, el registro conserva los recursos confirmados y se puede revisar desde el artefacto.

Permisos de repositorio para un token de granularidad fina o GitHub App: **Contents: write** para
árbol, commit y rama, **Pull requests: write** para borrador, reviewers y labels en el PR, además
de los metadatos de repositorio que GitHub concede al token. La cuenta o instalación debe tener
acceso al repo y a los reviewers solicitados. Abrir un borrador depende de las capacidades del
repositorio. El agente termina su acción en el borrador y deja merge y despliegue fuera de su flujo.
[Git Data](https://docs.github.com/en/rest/git/trees) · [Draft PR](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) · [Labels](https://docs.github.com/en/rest/issues/labels#add-labels-to-an-issue) · [Reviewers](https://docs.github.com/en/rest/pulls/review-requests#request-reviewers-for-a-pull-request)

## Estado de verificación y solución de problemas

| Camino | Verificación |
| --- | --- |
| Demo | Verificada de punta a punta por HTTP, con el servidor MCP y las pruebas reales de Booking Demo. |
| Infraestructura | Verificados Docker, estado PostgreSQL desde dos pools y RAG híbrido con vectores sintéticos y con FastEmbed en caché. También se verificaron la recuperación tras matar un worker y los reintentos de la cola. |
| OSV y monitoreo | Verificados el corpus OSV ficticio, la API pública OSV para el lockfile principal y los contratos HTTP de Datadog y Grafana. |
| OpenAI y GitHub | Adaptadores cubiertos por tests de contrato. El modelo, los embeddings y la publicación contra los servicios externos requieren credenciales para verificación en vivo. |
| Futuro | Identidades por usuario o equipo, lectores de logs específicos por proveedor y exportación OpenTelemetry. |

- Si el estado es `blocked`, consultá `reason`, eventos y resultados previos. Una alerta sin logs correlacionados se detiene antes de proponer cambios.
- Si Docker devuelve un error, verificá que el daemon esté activo, que `on-call-agent-sandbox:local` exista y que el directorio local pueda montarse.
- Si pgvector falla, verificá el puerto local, DSN, permisos de la extensión e índice para el modelo configurado.
- Si la API indica otro proceso activo, usá `--url` contra ese proceso o configurá otro `ONCALL_DATA`. Con SQLite, las ejecuciones se marcan como interrumpidas al reiniciar. Con PostgreSQL, un worker recupera los trabajos cuya reserva venció.
- Si GitHub confirmó una rama o PR pero falló una acción posterior, revisá `publication.operations` y el enlace confirmado antes de volver a intentar.

## Salida de una ejecución real

La captura de texto de la CLI se incluye en [docs/demo-output.txt](docs/demo-output.txt).
