# Pagos por llave Bre-B — Las Delicias de Ladys

Actualización para el proyecto existente (base: "Preparar pagos reales y separar ambientes").

## Antes de desplegar

- Aplica el parche en tu repositorio actual con git apply --check y luego git apply. Si la comprobación falla, no fuerces la aplicación.
- Ejecuta las pruebas con .\.venv\Scripts\python.exe -m unittest discover -s tests -v.
- Haz un respaldo PostgreSQL completo y conserva el archivo .dump fuera del repositorio.
- Verifica que el entorno Railway sea produccion-real y use su propia DATABASE_URL. No borres, reemplaces ni restaures la base de datos en uso.

## Configuración

En el servicio de la aplicación (no en PostgreSQL), configura estas variables de Railway en el ambiente real. Los valores deben coincidir con el registro de Bre-B de la cuenta receptora de Ladys:

- BREB_ENABLED=1
- BREB_LLAVE=la llave activa, tal como aparece en el banco
- BREB_TITULAR=nombre del titular que el cliente debe verificar
- WOMPI_NEW_PAYMENTS_ENABLED=0

Conserva las llaves Wompi, WOMPI_PRODUCTION_ENABLED=1 y su webhook, para que los estados de pagos anteriores sigan conciliándose. BREB_ENABLED=1 también bloquea el inicio de nuevas órdenes de Wompi. No compartas contraseñas ni tokens; no incluyas variables privadas en Git.

La llave y el nombre del titular se muestran al cliente autenticado, no son una credencial de acceso. En APP_ENV=sandbox siempre se muestra una llave ficticia, incluso si las variables reales se configuraron por error. No se debe enviar dinero a la llave de prueba.

## Funcionamiento

El cliente copia la llave, entra a la aplicación bancaria de su elección y verifica al beneficiario antes de transferir. La página no ejecuta transferencias ni tiene acceso al banco. Puede informar el monto en pesos enteros, la fecha y la referencia del movimiento. Su saldo no cambia al reportarlo. Solo se admite un reporte pendiente por cliente; una transacción recibida tarde puede dar lugar a saldo a favor.

La administradora abre el perfil del cliente en /admin/panel. Debe verificar el ingreso directamente en la cuenta receptora, incluyendo monto, fecha, referencia y a qué cliente corresponde. No son suficientes los pantallazos ni las notificaciones del cliente. Si la referencia informada no coincide con la que aparece en la cuenta receptora, rechaza el reporte explicando el motivo y registra el pago con los datos verificados. Puede confirmar un reporte o registrar directamente un ingreso no reportado. La referencia bancaria normalizada (sin espacios y en mayúsculas) solo puede contabilizarse una vez entre todos los clientes. Verifica siempre la referencia real del abono en el banco, utilizando una representación consistente.

Si se confirma por error, "Corregir registro y recalcular saldo" conserva el historial, retira el efecto contable y permite reasignar esa referencia tras verificar nuevamente el movimiento. No devuelve plata al banco. Realiza cualquier devolución a través del banco y regístrala con una explicación; no confirmes otra vez una transferencia realmente devuelta.

## Persistencia y respaldos

Se agrega una tabla pago_breb mediante db.create_all(), sin reemplazar tablas anteriores. Wompi y Bre-B se suman únicamente cuando su estado es aprobado/confirmado. Los consumos existentes se mantienen. No se permite eliminar clientes ni consumos con historial de pagos. Un respaldo fallido no deshace el registro confirmado; la administradora puede reintentar el respaldo desde el historial de Bre-B. El JSON de Drive aumenta a versión 4 y conserva los campos anteriores, agrega registros tipo breb y datos de revisión; no exporta llaves bancarias ni contraseñas. Verifica que tu Apps Script siga aceptando el respaldo y que genere el archivo real.

## Verificación

25 pruebas automatizadas (16 de Wompi y 9 de Bre-B) se ejecutaron en SQLite temporal, simulando servicios externos. No prueban PostgreSQL de Railway ni mueven dinero. Antes de habilitar al público:
1. Prueba la migración en una copia aislada de la base; confirma que clientes, consumos, pagos e importes coinciden con los anteriores.
2. Activa Bre-B en sandbox con BREB_ENABLED=1 y prueba con datos ficticios.
3. En producción, después de respaldar y desplegar, verifica primero los registros existentes y el enlace al historial. Configura la llave real solo cuando esté confirmada.
4. Prueba con una única transferencia real autorizada y de bajo monto. Comprueba que aparece en la cuenta receptora, que el reporte no descuenta la deuda, que la confirmación sí lo hace y que el respaldo figura en Drive. Comprueba una nueva implementación sin borrar datos.
5. No publiques a clientes hasta completar estas comprobaciones. Conserva el .dump y los respaldos.

No hay detección automática de movimientos bancarios ni promesa de comisión cero para cada cuenta o entidad. La conciliación de Bre-B es manual; depende de la verificación de la administradora.
