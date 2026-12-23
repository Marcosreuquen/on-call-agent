# Laboratorio de incidentes con Grafana

El laboratorio conecta seis servicios en Compose. Booking Demo genera un error real
al agotar el tiempo de espera del proveedor. Prometheus lee el contador HTTP, Grafana
evalúa la regla y envía un webhook autenticado a On-call Agent. La API encola el caso
en PostgreSQL. El worker consulta los eventos producidos por Booking, investiga el
timeout y prepara un pull request para revisión humana.

```mermaid
flowchart LR
  B[Booking HTTP 500] --> P[Prometheus]
  P --> G[Regla de Grafana]
  G -->|Webhook Bearer| A[API On-call Agent]
  A --> Q[Cola PostgreSQL]
  Q --> W[Worker]
  B -->|Telemetría de la ejecución| W
  W --> R[Regresión y suite]
  R --> PR[Propuesta local o borrador GitHub]
```

## Laboratorio sin credenciales externas

Usá un nombre de proyecto dedicado y puertos locales. La API queda en 19080, Booking en
18081 y Grafana en 13000. Si cambiás alguno, usá `ONCALL_API_PORT`, `ONCALL_BOOKING_PORT`
u `ONCALL_GRAFANA_PORT` al arrancar.

```sh
source .venv/bin/activate
python scripts/init_compose_secrets.py --grafana
ONCALL_API_PORT=19080 docker compose -p oncall-grafana-lab \
  -f docker-compose.yml -f compose.grafana.yml up -d --build --wait
python scripts/grafana_lab.py --api http://127.0.0.1:19080 --output .oncall/grafana-lab --details
```

El script hace una reserva exitosa, espera a que Prometheus tome una muestra inicial
y luego envía seis solicitudes que provocan el timeout. La regla de Grafana se activa
a partir del contador de HTTP 500. El agente verifica los eventos estructurados que
Booking generó durante esas solicitudes y muestra el resultado de pytest y el diff.
La hipótesis debe citar evidencia con el prefijo `monitor/booking-live/`.
En este modo, el modelo es un simulador y el PR es un artefacto local.

Abrí [Grafana en localhost:13000](http://127.0.0.1:13000) con el usuario `admin`. Su
contraseña está en `.secrets/grafana_admin_password`. En **Alerting → Alert rules**
buscá **Booking HTTP 500 after upstream timeout**. El webhook usa un token distinto
al de la API y Grafana lo lee de un secreto de Compose. Para repetir la prueba,
esperá a que la regla vuelva a **Normal**. La ventana de Prometheus es de 40 segundos.
[Provisionamiento de alertas en Grafana](https://grafana.com/docs/grafana/latest/alerting/set-up/provision-alerting-resources/file-provisioning/) ·
[Autenticación del webhook](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/)

La telemetría se mantiene en memoria dentro del Booking instrumentado. Está limitada a
este laboratorio y reiniciar Booking reinicia las métricas. El código defectuoso
que analiza el agente sigue en `apps/booking-demo/app/`. La instrumentación del
laboratorio vive fuera de ese árbol.

## Crear un PR real en borrador

El flujo conectado necesita una clave de **OpenAI** y un token de **GitHub** autorizado
para el repositorio de prueba. Guardalos en `.secrets/openai_api_key` y
`.secrets/github_token`. Usá los permisos **Contents: write** y **Pull requests: write**
en el repositorio autorizado. El publicador verifica que el Booking de la rama base
coincida con el snapshot que probó. El [repositorio de este proyecto](https://github.com/Marcosreuquen/on-call-agent)
incluye ese snapshot. También podés usar un fork de prueba.

Con un daemon Docker dedicado, seguí primero la preparación de
[worker conectado](deployment.md#worker-conectado). Luego arrancá Docker Compose con
los overrides de Grafana, worker conectado y publicación:

```sh
export ONCALL_GITHUB_REPO=Marcosreuquen/on-call-agent
export ONCALL_GITHUB_BASE=main
export ONCALL_API_PORT=19080
docker compose -p oncall-grafana-lab -f docker-compose.yml -f compose.grafana.yml \
  -f compose.connected.yml -f compose.grafana-pr.yml up -d --build --wait
python scripts/grafana_lab.py --api http://127.0.0.1:19080 --expect-draft --details
```

Si Docker corre en tu máquina y preferís evitar un daemon TLS dedicado para esta
prueba local, podés mantener la API y el monitoreo en Compose y ejecutar **solo el
worker en el host**. Detené el worker de Compose del laboratorio si estaba activo.
La base se expone únicamente en loopback mediante `compose.host-db.yml`.

```sh
export ONCALL_GITHUB_REPO=Marcosreuquen/on-call-agent ONCALL_GITHUB_BASE=main
export ONCALL_API_PORT=19080 ONCALL_DB_HOST_PORT=15432
docker compose -p oncall-grafana-lab -f docker-compose.yml -f compose.grafana.yml stop worker
docker compose -p oncall-grafana-lab -f docker-compose.yml -f compose.grafana.yml \
  -f compose.host-db.yml -f compose.grafana-pr.yml up -d --build --wait api booking prometheus grafana
docker compose build sandbox-image
```

En otra terminal, con el entorno virtual activo y las mismas variables de repositorio:

```sh
export ONCALL_STORE=postgres ONCALL_MODE=connected ONCALL_PUBLISH=true
export ONCALL_GITHUB_REPO=Marcosreuquen/on-call-agent ONCALL_GITHUB_BASE=main
export ONCALL_DB_HOST=127.0.0.1 ONCALL_DB_PORT=15432
export ONCALL_DB_PASSWORD_FILE="$PWD/.secrets/db_app_password"
export ONCALL_GRAFANA_EVIDENCE_URL=http://127.0.0.1:18081/_lab/timeouts
export OPENAI_API_KEY_FILE="$PWD/.secrets/openai_api_key"
export GITHUB_TOKEN_FILE="$PWD/.secrets/github_token"
PYTHONPATH=apps/agent-api python -m app.workers.main
```

Con el worker activo y la regla en **Normal**, ejecutá `scripts/grafana_lab.py` con
`--expect-draft`. El script exige la URL y la confirmación de borrador en el resultado.
El flujo prepara el PR y lo deja abierto para revisión humana.

Para asignar responsables y configurar un aviso al cierre, seguí la
[guía de notificaciones y revisión](notifications.md).
