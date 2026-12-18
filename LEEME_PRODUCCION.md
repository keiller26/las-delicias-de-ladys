# Las Delicias de Ladys — candidato para producción

Esta versión parte del commit 11b81ad enviado por el propietario. Conserva el diseño y las rutas comerciales. No activa cobros reales por sí sola. No incluye credenciales ni bases de datos.

## Cambios y protecciones
- APP_ENV=sandbox por defecto. APP_ENV=production exige PostgreSQL, una SECRET_KEY de al menos 32 caracteres y una contraseña administrativa de al menos 12.
- Una marca independiente en la base impide usar datos marcados para Sandbox en producción o viceversa. Una base previa con clientes, consumos o pagos sin marca no puede arrancar directamente en producción. Comenzar con un PostgreSQL nuevo (no copiar los datos simulados).
- Claves y API del ambiente correcto, verificación autenticada de transacción, firma de eventos, moneda y monto. Ruta distinta para las notificaciones de producción.
- Los reintentos de la misma referencia se registran en una tabla nueva sin sobrescribir el pago anterior. Cada transacción aprobada verificada cuenta una vez. Si Wompi realmente cobra dos veces, se refleja el saldo a favor; revisar con la administradora y, cuando corresponda, gestionar devolución en Wompi. No se emiten devoluciones automáticamente.
- Una transacción pendiente conocida impide iniciar otra orden. Un intento tardío descubierto luego de vencer una orden se conserva. No es posible garantizar que un checkout abierto previamente no genere otro cobro; revisar las transacciones en Wompi si el cliente informa un cobro duplicado.
- WOMPI_NEW_PAYMENTS_ENABLED=0 permite pausar la creación de nuevas órdenes sin apagar la recepción y verificación de pagos anteriores (mantener WOMPI_PRODUCTION_ENABLED=1 y credenciales válidas).
- Códigos nuevos más aleatorios y largos; el código de acceso ya no aparece en la URL de registro exitoso. Los usuarios nuevos se autentican al terminar registro; las sesiones se renuevan al iniciar sesión. La contraseña de cliente en producción requiere diez caracteres como mínimo.
- Las copias JSON de Drive distinguen el ambiente y los intentos adicionales. No guardan contraseñas ni códigos de acceso. No son un respaldo completo para restaurar PostgreSQL.

## 1. Actualizar y probar Sandbox
Guardar todas las modificaciones actuales y conservar una copia de seguridad del código. Desde la raíz del repositorio verificar rama railway-pruebas y git status. Extraer este ZIP en otra carpeta; copiar los archivos del ZIP sobre los archivos del proyecto sin eliminar la carpeta .git ni .venv ni el archivo ladys-local.env externo. Revisar git diff, correr pruebas y subir a la rama de pruebas:

    git switch railway-pruebas
    git add app.py templates/ tests/ LEEME_PRODUCCION.md
    git commit -m "Preparar ambientes separados y reintentos Wompi"
    git push

Mantener las variables existentes de Railway Sandbox. APP_ENV=sandbox (también es el valor predeterminado). No poner credenciales reales en el ambiente Sandbox.

Reprobar en Railway (PostgreSQL): registro, login, pago aprobado y rechazado con Nequi de prueba; nueva transacción de una misma referencia tras rechazo; evento repetido; saldo y respaldo; comprobar que los registros de prueba previos se conservan. Ejecutar localmente: python -m unittest discover -s tests -v (se usa una base temporal SQLite y respuestas simuladas; no hay llamadas a Wompi ni Drive).

## 2. Crear producción independiente
Tras validar Sandbox, crear una rama nueva a partir del commit probado:

    git switch -c railway-produccion
    git push -u origin railway-produccion

Crear un proyecto Railway independiente y conectar esa rama. Crear un PostgreSQL NUEVO, vacío y persistente. Elegir Virginia (US East) en ambos servicios para mantener la cercanía y reducir latencia entre ellos. No copiar ni conectar el PostgreSQL de Sandbox. No borrar el servicio de pruebas. Mantener una réplica y un worker:

    gunicorn --bind 0.0.0.0:$PORT --workers 1 app:app

Generar dominio HTTPS para la aplicación real. Railway puede cobrar por ambos proyectos mientras estén activos; revisar uso y plan. Configurar respaldos programados propios del volumen PostgreSQL y comprobar la recuperación en una base aislada, nunca restaurar sobre producción sin plan de recuperación. Crear otro Google Apps Script y carpeta privada de Drive para producción (token nuevo con al menos 32 caracteres), usando el mismo contrato {token, respaldo:{clientes:[...]}}. No compartir token ni información de clientes. Los JSON son complementarios a los respaldos completos de PostgreSQL.

Configurar en el servicio Flask real, con variables de Railway (no archivos versionados):

    APP_ENV=production
    DATABASE_URL=${{Postgres.DATABASE_URL}}
    SECRET_KEY=<nueva clave aleatoria, exclusiva de producción>
    ADMIN_USUARIO=<usuario real>
    ADMIN_PASSWORD=<contraseña larga y única>
    BACKUP_URL=<URL /exec del script de producción>
    BACKUP_TOKEN=<token nuevo, exclusivo de producción>
    WOMPI_SANDBOX_ENABLED=0
    WOMPI_PRODUCTION_ENABLED=0
    WOMPI_NEW_PAYMENTS_ENABLED=0
    WOMPI_RETURN_URL=https://<dominio-real>/pagos/retorno

Después configurar credenciales Wompi de producción recién rotadas:
    WOMPI_PUBLIC_KEY=pub_prod_...
    WOMPI_PRIVATE_KEY=prv_prod_...
    WOMPI_EVENTS_SECRET=prod_events_...
    WOMPI_INTEGRITY_SECRET=prod_integrity_...

Nunca copiar credenciales a chat, GitHub, capturas o logs. Las que se compartieron antes deben regenerarse/revocarse; confirmar con Wompi si los secretos de eventos e integridad necesitan soporte para rotación. Confirmar que el comercio esté aprobado, los medios habilitados, tarifas y liquidación aceptadas.

URL de Eventos SOLO en producción:
    https://<dominio-real>/pagos/wompi/eventos-produccion
Mantener la URL del Sandbox existente en su propia configuración.

Iniciar producción con los dos indicadores de pago en 0. Comprobar registro de usuario real autorizado, saldo y respaldo (el alta debe crear JSON en carpeta real). No registrar consumos ficticios como deudas reales.

## 3. Activación piloto
Cuando se confirme que el PostgreSQL y respaldo son correctos, el comercio está aprobado, las pruebas de arriba están completas y las llaves son correctas, habilitar WOMPI_PRODUCTION_ENABLED=1 y WOMPI_NEW_PAYMENTS_ENABLED=1 conscientemente. Realizar una compra real pequeña acordada, con el titular del método de pago y fondos reales; verificar importe bruto en Wompi, estado en aplicación, historial, saldo y evento HTTP 200, además del nuevo respaldo. Conciliar comisiones y liquidación desde Wompi. No usar números de prueba en producción. Antes de invitar clientes, verificar acceso, tratamiento y privacidad de los datos, e instaurar revisión diaria de pagos pendientes, cobros, devoluciones y copias de seguridad.

Si ocurre un error, pausar nuevos cobros usando WOMPI_NEW_PAYMENTS_ENABLED=0. No rehacer un pago incierto; revisar su ID en Wompi y reconciliarlo desde Ver mis consumos > Consultar un pago por ID. Mantener la verificación de pagos anteriores habilitada y no eliminar registros. Si un cliente no encuentra su pago, el administrador debe verificarlo con Wompi antes de cualquier ajuste.

## Límites comprobados de esta entrega
16 pruebas automatizadas locales sobre SQLite con Wompi/Drive simulados pasaron. Se probó también compatibilidad de una base SQLite de la versión anterior con un pago aprobado, y que producción rechaza SQLite. No se ha ejecutado esta versión en el PostgreSQL de Railway, no se probaron cobros de producción ni recuperación completa de PostgreSQL en esta sesión. Esto no es una auditoría de seguridad; el registro por teléfono no verifica titularidad y las devoluciones/reconciliaciones excepcionales requieren revisión humana. Se recomienda limitar el piloto a usuarios conocidos y no publicar acceso hasta verificar las pruebas de producción.
