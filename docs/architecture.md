# Arquitectura de On-call Agent

## Recorrido y estado

```mermaid
flowchart TD
  A[received] --> B[normalize_incident]
  B --> C[collect_evidence]
  C --> D[retrieve_context]
  D --> E[form_hypothesis]
  E --> F[prepare_reproduction]
  F --> G[run_baseline_test]
  G --> H[generate_fix]
  H --> I[validate_fix]
  I -->|Queda un intento| H
  I -->|Regresión y suite pasan| J[prepare_pull_request]
  J --> K[finalize]
  E -->|Evidencia insuficiente| K
  G -->|Fallo esperado ausente| K
  H -->|Política de cambios| K
  I -->|Intentos agotados| K
  K --> L[ready_for_review, blocked o failed]
```

Un POST autentica al cliente y registra la alerta. PostgreSQL encola el trabajo en la misma transacción para que lo consuma un worker independiente. La demo SQLite ejecuta el trabajo en el proceso de FastAPI. LangGraph
transporta alerta, estado, documentos, hipótesis, plan de reproducción, llamadas, intentos,
pruebas y propuesta. La API publica los estados de investigación, reproducción, corrección y
validación mientras corre el grafo. `blocked` representa una condición funcional o de
configuración conocida. `failed` representa problemas de infraestructura o tiempo.

La hipótesis necesita referencias al log con la combinación `upstream_timeout`,
`ProviderTimeout` y HTTP 500, además del runbook recuperado. La causa interna del timeout se
mantiene como incierta. La reproducción usa una plantilla de test confiable y un plan Pydantic.
El baseline debe fallar por la aserción de estado HTTP esperada. Los códigos de salida de la
regresión y de la suite se registran antes de preparar un PR.

Con publicación explícita, GitHub compara la base autorizada con el manifiesto de código
y tests validados. El publicador recibe los dos archivos cambiados, sus rutas, el manifiesto y
el cuerpo del PR. La rama deriva de servicio e ID de alerta. El archivo `proposal.json` se
actualiza durante la publicación, incluso si la etapa deja recursos parciales. La propuesta
se puede revisar en el artefacto local aun si falla GitHub.

## Decisiones y fronteras de confianza

- **Estado y trazas.** `RunStore` define el contrato para API, grafo de Booking y revisión de
  dependencias. PostgreSQL usa JSONB, conexiones agrupadas, eventos ordenados, una transacción
  que reserva capacidad y una restricción única para deduplicar webhooks. La reserva tiene un
  vencimiento para que un reinicio de otra instancia no interrumpa una corrida activa. SQLite
  usa un lock de proceso y se usa en la demo sin servicios. El resultado persistido contiene
  diff, pruebas y evidencia. Los archivos exportados son locales al volumen del worker.
- **Datos y herramientas.** Los strings de logs, documentos y código son datos. MCP ofrece cuatro
  herramientas fijas de solo lectura y el grafo elige sus argumentos. El modelo carece de acceso a
  herramientas, terminal, credenciales y configuración del publicador. La redacción filtra patrones
  comunes de tokens, contraseñas, correos y claves; la demo usa datos sintéticos. Una adopción con
  logs reales requeriría redacción y retención adaptadas a sus fuentes.
- **Cambio validado.** Hay una única aplicación y una ruta admitida para el cambio del modelo. El
  análisis de AST restringe el cambio al handler esperado de `ProviderTimeout`. El runner agrega la
  prueba desde su plantilla e inspecciona el conjunto de archivos antes de entregar el diff.
- **Ejecución.** El modo demo confía en sus fixtures y ejecuta pytest con un entorno reducido. El
  conectado usa un contenedor no privilegiado, sin red, sin socket ni credenciales montados. El
  daemon accede al árbol temporal, que se monta de solo lectura. La red para descargar la imagen y
  los paquetes se usa durante la construcción, en una fase separada.
- **Proveedores.** El grafo consume el contrato de modelo y salidas Pydantic. OpenAI se resuelve en
  el adaptador LangChain. Ingestión y recuperación comparten el modelo de embeddings y persisten
  metadatos suficientes para rastrear cada referencia a su origen. PostgreSQL combina FTS y
  búsqueda densa por RRF. Un adaptador de embeddings conecta con OpenAI o ejecuta FastEmbed
  desde una caché local. El flujo BM25 offline no instancia ninguno de ellos.
- **Publicación.** El token de escritura existe en el proceso host. El runner recibe solo el árbol
  de pruebas y el publicador no ejecuta código de aplicación. La autorización de publicación se
  establece mediante configuración, fuera del payload de la alerta.

## Estructura

| Ubicación | Responsabilidad |
| --- | --- |
| `apps/agent-api/app/api` | Contratos HTTP, admisión de ejecuciones y adaptadores de entrada. |
| `apps/agent-api/app/agent` | Grafo de Booking y revisión OSV, cada uno con su política. |
| `apps/agent-api/app/domain`, `config` y `models` | Contratos de dominio, configuración y proveedores. |
| `apps/agent-api/app/retrieval`, `tools` y `sandbox` | Recuperación, cliente MCP y ejecución de pruebas. |
| `apps/agent-api/app/persistence`, `observability` e `integrations` | Almacenes, redacción y adaptadores externos. |
| `apps/booking-demo` | Servicio intencionalmente defectuoso, tests, docs, logs, runbook e historial. |
| `mcp-servers/incident-context` | Servidor MCP stdio con herramientas de lectura. |
| `evals/datasets` y `evals/runners` | Escenario versionado, evaluación de flujo, infraestructura y modelo opcional. |
| `apps/agent-api/app/workers` | Consumidor de trabajos con heartbeat y reintentos. |
| `scripts` | CLI HTTP de demo y diagnóstico independiente de MCP. |
| `.oncall` | Base y resultados locales generados. |

## Flujo de dependencias y monitoreo

```mermaid
flowchart LR
  A[POST dependency-scans] --> L[Lockfile permitido]
  L --> P[Pines PyPI exactos]
  P --> O[Fuente de avisos OSV]
  O --> R[Intervalos y versiones corregidas]
  R --> C[Reconsulta de candidatos]
  C --> H[Informe para revisión humana]
```

El flujo de dependencias comparte estados, trazas y resultados con Booking. El lector de
lockfiles valida que los orígenes sean los admitidos. La fuente OSV ofrece dos adaptadores, uno
de fixtures y otro HTTP con paginación y presupuestos. La política elige la menor versión
estable reportada como corregida que no tenga avisos activos en la fuente consultada. La
publicación del informe es local. La aplicación de una actualización, el resolver de
dependencias y los tests de compatibilidad quedan para la revisión humana.

Los webhooks de Datadog y Grafana se traducen a alertas del dominio a través de
`MonitorAdapter`. La API autentica el webhook y deduplica la entrega en el almacén al reservar
la ejecución. Los adaptadores preservan una identidad de evento y pueden aportar evidencia de
solo lectura. La falta de logs correlacionados sigue siendo una condición de bloqueo.

## Cola y autenticación

```mermaid
flowchart LR
  API[API con Bearer] -->|Admisión atómica| Q[oncall_runs y oncall_jobs]
  Q -->|Claim y lease| W[Worker]
  W -->|Heartbeat| Q
  W -->|Resultado y ACK| D[Terminado]
  W -->|Fallo transitorio o lease vencida| R[Backoff]
  R -->|Quedan intentos| Q
  R -->|Presupuesto o publicación incierta| E[Revisión humana]
```

Cada trabajo fija el tipo de flujo, el modo y su presupuesto de reintentos. Los cambios de
estado, el avance de publicación y los eventos requieren la reserva vigente. PostgreSQL
bloquea la fila al reclamar o recuperar y usa un token de lease por intento para impedir
que un worker rezagado confirme el resultado de otro. El worker registra el resultado
terminal y el ACK en una sola transacción. Una caída reinicia todo el flujo, sin retomar
desde un nodo intermedio. Los intentos escriben archivos en directorios distintos. La evidencia
y los resultados se pueden consultar en la base desde cualquier réplica de la API.

El publicador registra un punto de control durable antes de iniciar acciones externas y lo
actualiza al confirmar operaciones. Una reserva vencida después de ese punto produce un
resultado fallido con la última evidencia de publicación. El operador puede verificar
la rama y el PR antes de decidir cómo seguir.

El Bearer de incidentes protege alta, estado, eventos, resultados y el disparo de OSV.
FastAPI falla al arrancar si no se configuró la credencial. La CLI autónoma crea una
credencial temporal para su API de loopback. El webhook de monitoreo conserva su token
propio y un contrato de entrada independiente.

El token de incidentes autentica al cliente como servicio. La autorización por usuario o equipo
queda para una integración con un proveedor de identidad. Los volúmenes de exportación,
el acceso a PostgreSQL y la terminación TLS forman parte de la configuración de despliegue.
