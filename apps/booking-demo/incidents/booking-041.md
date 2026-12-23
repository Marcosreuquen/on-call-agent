# BOOKING-041

Incidente ficticio. Un timeout upstream produjo HTTP 500 en el límite de una integración
de reservas. El servicio empezó a responder HTTP 504 para distinguir un timeout del
proveedor de un fallo interno.
