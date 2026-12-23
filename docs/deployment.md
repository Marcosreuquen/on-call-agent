# Despliegue con Docker Compose

El Compose base inicia una API autenticada, un worker y PostgreSQL 17 con pgvector.
API y worker usan la misma imagen y corren como UID 10001. PostgreSQL y el worker
comparten una red interna. La API se publica únicamente en el loopback del host.
El worker ejecuta Booking Demo con el simulador y RAG local. OSV usa sus fixtures.
Los datos de PostgreSQL y los artefactos del worker están en volúmenes separados.

## Arranque

```sh
python3 scripts/init_compose_secrets.py
docker compose up -d --build --wait
docker compose ps
```

El inicializador conserva los archivos existentes. Compose espera a que PostgreSQL
acepte conexiones antes de iniciar la API y el worker. La API valida su token y abre
la base antes de informar que está disponible. Para consultar el estado y ejecutar
Booking Demo desde el host, usá el entorno virtual del README:

```sh
curl -fsS http://127.0.0.1:8000/health
ONCALL_API_TOKEN_FILE=.secrets/api_token python scripts/demo.py --url http://127.0.0.1:8000 --details
```

Para verificar la separación de procesos con un proyecto de prueba nuevo, iniciá
solo la API en otro puerto, enviá la alerta autenticada y consultá su resultado.
`queue.state` debe ser `queued`. Después arrancá el worker del mismo proyecto;
el resultado pasa a `ready_for_review` y aparece el evento `acknowledged`.

```sh
ONCALL_API_PORT=18070 docker compose -p oncall-verify up -d --build --wait api
```

En otra terminal, enviá la alerta con la CLI y dejala esperando:

```sh
ONCALL_API_TOKEN_FILE=.secrets/api_token python scripts/demo.py --url http://127.0.0.1:18070 --details
```

Arrancá el worker en la primera terminal. Al terminar, `docker compose down` en el
proyecto de prueba detiene sus servicios y conserva los volúmenes.

```sh
ONCALL_API_PORT=18070 docker compose -p oncall-verify up -d --no-build worker
```

## Secretos y roles

| Archivo en `.secrets/` | Consumidores | Uso |
| --- | --- | --- |
| `api_token` | API y operador que llama a la API | Bearer de incidentes y escaneos. |
| `db_admin_password` | PostgreSQL | Credencial de inicialización del administrador `oncall_admin`. |
| `db_app_password` | PostgreSQL, API y worker | Rol `oncall`, dueño de la base de la aplicación y sin permisos de superusuario. |
| `openai_api_key` | Worker conectado | Llamadas de modelo y embeddings del perfil configurado. |
| `docker-client/{ca,cert,key}.pem` | Worker conectado | Cliente TLS del daemon Docker dedicado al sandbox. |

Los servicios leen los secretos desde archivos montados en `/run/secrets`.
El directorio del host queda con permisos `0700`. Los archivos generados son legibles
por los UID de los servicios una vez montados de forma individual. Compose permite indicar
otro directorio con `ONCALL_SECRET_DIR`. En un servicio compartido, abastecé esos archivos
desde el gestor de secretos y terminá TLS en el proxy de entrada.
[Secretos en Docker Compose](https://docs.docker.com/compose/how-tos/use-secrets/)

Para variables de la aplicación se admite la forma directa o `*_FILE`. Las combinaciones
ambiguas provocan un error de arranque. El proveedor de base arma el DSN a partir de
`ONCALL_DB_HOST`, `ONCALL_DB_PORT`, `ONCALL_DB_NAME`, `ONCALL_DB_USER` y
`ONCALL_DB_PASSWORD_FILE`. Para el token de webhook, montá el archivo solo en la API y
configurá `ONCALL_WEBHOOK_TOKEN_FILE`. Usá un valor distinto al Bearer de incidentes.

Para rotar el Bearer, actualizá el archivo y recreá la API con
`docker compose up -d --force-recreate api`. Para rotar una contraseña de PostgreSQL,
primero sincronizá el rol mediante el canal administrativo y luego recreá los servicios
que leen ese archivo. Los scripts de arranque de PostgreSQL se ejecutan una sola vez por
volumen nuevo. El volumen `postgres-data` es nuevo respecto al Compose anterior
(`pgdata`). Migrá los datos que quieras conservar mediante dump y restore.
[Orden de arranque en Compose](https://docs.docker.com/compose/how-tos/startup-order/)

## PostgreSQL desde el host

La base queda en la red interna por defecto. Para pruebas o ingestión desde el host,
el override expone el puerto 55432 únicamente en loopback:

```sh
docker compose -f docker-compose.yml -f compose.host-db.yml up -d --wait pgvector
export ONCALL_DB_HOST=127.0.0.1 ONCALL_DB_PORT=55432
export ONCALL_DB_PASSWORD_FILE="$PWD/.secrets/db_app_password"
```

Si usás los runners de infraestructura desde el host, el ejemplo local de DSN se puede
generar sin mostrar la contraseña por pantalla:

```sh
export PYTHONPATH=apps/agent-api
export ONCALL_TEST_DSN="$(python -c 'from app.config.settings import settings_from_env; print(settings_from_env().dsn.get_secret_value())')"
python -m pytest -q evals/runners/test_durable_queue.py evals/runners/test_infrastructure.py
unset ONCALL_TEST_DSN
```

## Worker conectado

El override `compose.connected.yml` habilita OpenAI y la salida de red del worker.
Requiere un daemon Docker **dedicado**, accesible por TLS mutuo, y un volumen de trabajo
compartido entre el host de Compose y ese daemon. Montá el mismo directorio de scratch
en ambos, con UID 10001 para el worker y permisos de lectura para el UID de prueba 65534.
El servidor Docker recibe solo el snapshot de pruebas en modo lectura. Los contenedores
de pruebas tienen red desactivada y carecen de acceso al socket y los secretos.

1. Cargá la imagen `on-call-agent-sandbox:local` en el daemon dedicado.
2. Guardá la API key de OpenAI en `.secrets/openai_api_key` y los certificados de cliente
   en `.secrets/docker-client/`. Hacé esos archivos legibles al UID del worker cuando
   estén dentro de su montaje y mantené privado el directorio en el host.
3. Configurá `ONCALL_CONNECTED_DATA_DIR` con el path local de scratch,
   `ONCALL_SANDBOX_REMOTE_DATA_DIR` con su path absoluto en el daemon y
   `ONCALL_SANDBOX_DOCKER_HOST=tcp://<daemon>:2376`.
4. Ejecutá `docker compose -f docker-compose.yml -f compose.connected.yml up -d --build --wait`.
   La publicación de PR en GitHub sigue deshabilitada. Las opciones
   `ONCALL_CONNECTED_RAG=pgvector` y `ONCALL_CONNECTED_OSV_SOURCE=live` activan
   sus respectivos caminos. Para RAG vectorial, indexá primero desde el worker con
   `docker compose -f docker-compose.yml -f compose.connected.yml run --rm worker python -m app.retrieval.engine`.

La conexión en vivo requiere credenciales y un daemon del operador. El despliegue base
se verificó de punta a punta con el simulador y el worker separado.
