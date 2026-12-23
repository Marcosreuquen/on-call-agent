# Notificaciones y revisión de pull requests

## Etiquetas, responsable y revisores en GitHub

El worker aplica etiquetas existentes, asigna responsables y solicita revisores
según configuración. Los tres resultados se registran por separado en
`proposal.publication`. La asignación usa `ONCALL_ASSIGNEES`; la solicitud de
revisión usa `ONCALL_REVIEWERS`. Elegí revisores distintos del autor del PR.

Para el laboratorio, con la configuración habitual del worker conectado:

```sh
export ONCALL_LABELS_HIGH=incident,priority-high
export ONCALL_ASSIGNEES=Marcosreuquen
# ONCALL_REVIEWERS acepta usuarios y equipos en formato team:slug.
```

En un repositorio nuevo, provisioná las etiquetas una vez desde GitHub o con una
cuenta del repositorio autorizada a administrarlas:

```sh
gh label create incident --color d73a4a --description 'Operational incident'
gh label create priority-high --color b60205 --description 'High-priority operational issue'
```

El agente aplica las etiquetas existentes. Cuando GitHub omite una asignación o
rechaza un permiso, el resultado conserva el borrador y registra lo pendiente.
El token del worker necesita **Contents: write** y **Pull requests: write** para
publicar y gestionar la metadata del PR. [Asignados en GitHub](https://docs.github.com/en/rest/issues/assignees#add-assignees-to-an-issue) ·
[Etiquetas en GitHub](https://docs.github.com/en/rest/issues/labels#add-labels-to-an-issue)

## Elegir un destino de notificación

Cada worker puede configurar un destino. Usá la misma configuración de destino en
sus réplicas. Con `ONCALL_NOTIFICATION_CHANNEL` vacío, el envío queda desactivado.
El aviso contiene el identificador, servicio, severidad y resumen de la alerta,
el resumen de la corrección y el enlace directo al PR en borrador. El destino y
sus credenciales se configuran en el worker, fuera de la alerta y de la respuesta
del modelo.

### Webhook

Guardá la URL completa del webhook en `.secrets/notification_webhook_url`. Para un
worker que corre en el host, configurá:

```sh
export ONCALL_NOTIFICATION_CHANNEL=slack
export ONCALL_NOTIFICATION_WEBHOOK_URL_FILE="$PWD/.secrets/notification_webhook_url"
```

Para un worker conectado en Docker, agregá `-f compose.notify-webhook.yml` a los
archivos de Compose y definí `ONCALL_NOTIFICATION_CHANNEL` antes de recrearlo.
Elegí el adaptador según el destino:

| Valor | Configuración del canal |
| --- | --- |
| `slack` | Creá un Incoming Webhook para el canal. El aviso incluye un botón para abrir el PR. [Slack](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/) |
| `google_chat` | Creá un webhook entrante en el espacio. El aviso incluye el enlace en el texto. [Google Chat](https://developers.google.com/workspace/chat/quickstart/webhooks) |
| `teams` | Creá un Workflow de Teams para publicar en un canal al recibir un webhook. Usá un trigger que acepte la URL generada como credencial. El aviso llega como Adaptive Card con un botón. [Teams Workflows](https://learn.microsoft.com/en-us/microsoftteams/platform/webhooks-and-connectors/how-to/add-incoming-webhook) |
| `discord` | Creá un webhook de canal. El aviso incluye un embed con enlace al PR y menciones desactivadas. [Discord](https://docs.discord.com/developers/resources/webhook#execute-webhook) |
| `webhook` | Configurá una URL HTTPS que acepte JSON. Recibe el evento `incident.draft_ready` y el header `X-Oncall-Event-ID`. |

El webhook genérico recibe `type`, `incident_id`, `alert_id`, `service`,
`severity`, `alert`, `fix` y `pr_url`.

### Email

El adaptador de email usa Resend y envía texto plano. Guardá la clave en
`.secrets/notification_email_key` y configurá un remitente del dominio verificado
en Resend y la dirección del destinatario:

```sh
export ONCALL_NOTIFICATION_CHANNEL=email
export ONCALL_NOTIFICATION_EMAIL_KEY_FILE="$PWD/.secrets/notification_email_key"
export ONCALL_NOTIFICATION_EMAIL_FROM=oncall@example.com
export ONCALL_NOTIFICATION_EMAIL_TO=engineering@example.com
```

Para un worker conectado en Docker, agregá `-f compose.notify-email.yml` y
definí el remitente y destinatario en el entorno de Compose. La clave se monta
solo en el worker. La solicitud lleva una clave de idempotencia por ejecución.
[Enviar email con Resend](https://resend.com/docs/api-reference/emails/send-email) ·
[Idempotencia](https://resend.com/docs/dashboard/emails/idempotency-keys)

## Verificar la entrega

El worker encola el aviso en PostgreSQL en la misma transacción que finaliza un
incidente conectado con borrador confirmado. Se guarda un aviso por destino y
PR. La entrega ocurre después de ese commit y su resultado queda en los eventos
del incidente bajo el nodo `notification`.

Podés ver `queued`, `sent`, `retry_scheduled`, `failed` o `unconfirmed` en
`GET /incidents/{id}/events`. `sent` registra la aceptación HTTP del proveedor.
La cola reintenta hasta tres veces cuando el destino rechaza por límite de tasa
o falla el establecimiento de la conexión. Una respuesta ambigua o la pérdida
de la reserva durante el envío queda como `unconfirmed` para revisar el canal.
El estado del PR y los tests se conservan cualquiera sea el resultado de la entrega.
