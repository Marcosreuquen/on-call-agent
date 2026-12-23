# Booking Demo

Aplicación de laboratorio con un defecto intencional. FastAPI valida la referencia y
llama a un proveedor simulado. Con la referencia `fixture-timeout`, el proveedor lanza
`ProviderTimeout`. La ruta deja escapar la excepción y responde HTTP 500. La operación
normal responde HTTP 201 con el estado confirmado.

El contrato corregido exige HTTP 504 con `{"detail":"Booking provider timed out"}`,
sin mensajes internos del proveedor. Los errores de validación deben seguir dando HTTP 422.
