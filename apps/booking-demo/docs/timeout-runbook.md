# Runbook de timeout del proveedor

Ante HTTP 500 al reservar, correlacionar la alerta con el evento estructurado
`upstream_timeout` y la excepción `ProviderTimeout`. Reproducir con la referencia
`fixture-timeout` y un cliente HTTP que capture la respuesta 500. El contrato esperado
es HTTP 504 con el detalle público `Booking provider timed out`. Verificar también una
reserva exitosa (HTTP 201). La evidencia no permite concluir la causa del timeout dentro
del proveedor.
