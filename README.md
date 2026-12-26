# odoo-do

> 🚧 **En construcción** 🚧
>
> Este proyecto está en desarrollo inicial y todavía no se puede usar para emitir facturas electrónicas. El módulo `l10n_do_ecf_direct` ya genera, firma y envía a la DGII facturas de crédito fiscal (31) y de consumo (32), notas de débito (33), notas de crédito (34), compras (41) y gastos menores (43), y recibe las de tus proveedores. Los intercambios con la DGII y con otras empresas solo se han probado con sistemas simulados: falta probarlos con un certificado real.

Módulo de Odoo 20 para la facturación electrónica en la República Dominicana. Firmará digitalmente las facturas y las enviará a la Dirección General de Impuestos Internos (DGII), según lo exige la Ley 32-23.

## Alcance previsto

- [x] Numerar las facturas con los rangos de e-NCF autorizados por la DGII.
- [x] Generar el XML del comprobante fiscal electrónico (e-CF) tipo 31 a partir de una factura publicada y validarlo con el esquema oficial.
- [x] Firmar el XML con el certificado digital (`.p12` / `.pfx`).
- [x] Facturas de consumo (32) con su resumen (RFCE) si son menores a RD$250,000, notas de débito (33) y notas de crédito (34).
- [x] Representación impresa con código QR, según los modelos de la DGII.
- [x] Comprobantes que emite la empresa por sus propias compras: compras a personas no registradas (41) y gastos menores (43).
- [x] Autenticarse en los servicios web de la DGII, enviar el e-CF firmado y registrar la respuesta en la factura (aceptado, aceptado condicional o rechazado).
- [x] Recibir e-CF de proveedores y aprobaciones comerciales mediante servicios web públicos, un requisito para certificarse.
- [x] Entregar los e-CF aceptados a los clientes que también son electrónicos.
- [ ] Certificarse como emisor electrónico ante la DGII.

## Primeros pasos

Necesitas Docker con Docker Compose.

1. Crea tu configuración local:

   ```sh
   cp config/odoo.conf.example config/odoo.conf
   ```

   Define `admin_passwd` y verifica que `db_password` coincida con la contraseña de la base de datos en `docker-compose.yml`.

2. Inicia los servicios:

   ```sh
   docker compose up --build
   ```

3. Abre Odoo en <http://localhost:8069> y crea una base de datos.

Mailpit captura el correo saliente en <http://localhost:8025>.

### Depuración

Para ejecutar Odoo con `debugpy`, escuchando en el puerto 5678:

```sh
docker compose -f docker-compose.yml -f docker-compose.debug.yml up --build
```

## Usar el módulo

1. En **Aplicaciones**, actualiza la lista e instala *Dominican Republic - Electronic Invoicing (e-CF)*.
2. Completa el RNC y la dirección de tu empresa, y activa **Usar documentos** en el diario de ventas.
3. En **Facturación > Configuración > Ajustes**, sección *Dominican Electronic Invoicing (e-CF)*, agrega el certificado y los rangos de e-NCF.
4. En la misma sección, pulsa **Test Connection** para comprobar que la DGII acepta el certificado. No envía ninguna factura.
5. Publica una factura en DOP y pulsa **Send to DGII**. El botón dice **(Test)** si el ambiente no es el de producción; en producción pide confirmación. El XML firmado y la respuesta quedan en la pestaña **e-CF**.
6. Cuando la DGII la acepte, usa **Print** o **Send**: el PDF sigue el formato de la DGII e incluye el código QR.
7. Para corregir una factura ya aceptada, usa los botones **Credit Note** o **Debit Note** de esa factura.

### Recibir e-CF

1. Los e-CF de tus proveedores aparecen en **Facturación > Proveedores > Received e-CFs**, con el XML original y el acuse de recibo firmado.
2. Odoo consulta a la DGII si cada uno es válido. Mientras no lo confirme verás un aviso: cualquiera puede enviar un archivo a una dirección pública, y la firma sola no prueba quién lo hizo.
3. **Create Bill** crea una factura de proveedor en borrador, o enlaza la que ya registraste a mano. Revisa las cuentas y los impuestos antes de confirmarla.
4. **Approve** y **Reject** envían la aprobación o el rechazo comercial al proveedor y a la DGII. Es opcional y no se puede cambiar. Si no respondes, reportar la factura en el 606 equivale a aceptarla.

Se reciben los tipos 31, 32, 33, 34, 44 y 45. Los tipos 41, 43, 46 y 47 no los emite un proveedor local, así que solo se reciben fuera de producción, para las pruebas de la DGII.

### Compras (41) y gastos menores (43)

Estos comprobantes los emite tu empresa, no el proveedor. Crea una factura de proveedor en un diario que use documentos y elige el tipo. Al confirmarla toma un e-NCF de tus rangos, y se envía a la DGII con el mismo botón que las ventas.

- **Compras (41):** para bienes o servicios de personas no registradas como contribuyentes. Consulta antes en la web de la DGII que el proveedor no tenga RNC activo; Odoo no puede hacerlo. El proveedor necesita cédula o RNC.
- **Retenciones del tipo 41:** hay que retener el 100% del ITBIS. Usa los impuestos **100%** para bienes, y **15% Serv.** o **3% Mat.** para servicios, que también retienen ISR. Odoo avisa si un servicio no retiene ISR: consulta con tu contador cuál corresponde. Las líneas sin producto cuentan como servicios.
- **Gastos menores (43):** para gastos de trabajo pagados por tu personal (consumibles, transporte público, estacionamiento y peajes). Quita los impuestos y escribe el monto total pagado. El ITBIS no se puede deducir.
- **Correcciones:** el tipo 41 se corrige con una nota de crédito. No se admiten notas de crédito del tipo 43 ni notas de débito de ninguno de los dos.

### Publicar los servicios

La DGII y las demás empresas deben poder llegar a tu Odoo desde internet:

| Servicio | Dirección |
| --- | --- |
| Recepción de e-CF | `https://tu-dominio/fe/recepcion/api/ecf` |
| Aprobación comercial | `https://tu-dominio/fe/aprobacioncomercial/api/ecf` |

- Pon Odoo detrás de un proxy inverso (nginx, Caddy, etc.) con HTTPS en el puerto 443 y un certificado SSL válido.
- En `odoo.conf`, activa `proxy_mode = True` y limita `dbfilter` a una sola base de datos. Con varias, los servicios responden 404.
- Limita en el proxy la cantidad de solicitudes a `/fe/` y su tamaño (5 MB). Si solo quieres exponer estos servicios, bloquea las demás rutas.
- Sin un certificado digital vigente, el servicio de recepción responde 503 y no guarda nada.
- Registra tu dominio (`https://tu-dominio`) ante la DGII. El servicio de autenticación es opcional y este módulo no lo ofrece.

### Certificarse ante la DGII

Las pruebas se hacen en **Facturación > Configuración > e-CF Certification**, separadas de tus facturas y de tu contabilidad. Todo se envía al ambiente `certecf`, sin importar el que tenga la empresa.

1. **Set de datos:** sube el Excel que da la DGII y pulsa **Check File**. Odoo genera cada e-CF con los campos de su fila y lo valida con el esquema oficial, sin enviar nada. Si algún valor no tiene lugar en el XML, indica la celda y no permite enviar.
2. **Envío:** los e-CF se envían uno por uno, los originales antes que sus notas y las facturas de consumo al final. Se detiene en el primer rechazo, porque la DGII reinicia el set completo.
3. **Facturas de consumo menores a RD$250,000:** descarga el ZIP con los XML completos y súbelos al portal de la DGII.
4. **Aprobaciones comerciales:** sube el segundo Excel en otro registro y sigue los mismos pasos.
5. **Simulación:** cambia el ambiente de la empresa a certificación, emite facturas representativas y usa la acción **Files for the DGII simulation (ZIP)** de la lista de facturas para descargar los PDF.
6. **Comunicación:** publica los servicios (ver arriba) y deja el ambiente en certificación. Odoo recibe todos los tipos de e-CF y acepta aprobaciones de facturas que no emitió, como hace la DGII en sus pruebas.

El lector del Excel se hizo a partir de descripciones de terceros y se probó con archivos inventados. Puede necesitar ajustes con el archivo real. Desde las facturas de Odoo todavía no se pueden emitir los tipos 44, 45, 46 y 47.

### Reglas que aplica el módulo

- **Comprador:** las facturas de crédito fiscal exigen el RNC. Las de consumo de RD$250,000 o más exigen RNC, cédula o pasaporte.
- **Resumen:** las facturas de consumo menores a RD$250,000 generan dos archivos firmados. La DGII recibe solo el resumen; la factura completa debe conservarse 10 años.
- **Notas:** la DGII debe haber aceptado el documento original en el mismo ambiente, y las notas de crédito no pueden sumar más que su total.
- **Notas de crédito después de 30 días:** no se pueden publicar si incluyen ITBIS, porque la DGII no permite devolverlo. Consulta con tu contador cómo emitirlas.
- **Ambiente:** cada e-CF se envía al ambiente con el que se firmó, aunque luego cambies el de la empresa.
- **Sin conexión:** si no hay respuesta de la DGII, Odoo sigue intentándolo en segundo plano. Mientras tanto puedes entregar el PDF, que incluye el aviso de contingencia. La DGII debe recibir el e-CF en un máximo de 72 horas; Odoo avisa al responsable de la factura a las 48.
- **Respuesta perdida:** antes de reenviar, Odoo consulta si la DGII ya recibió el e-CF. En `certecf` esa consulta no existe para los e-CF completos, así que decides tú con **Retry Now**.
- **Rechazos:** devuelve la factura a borrador, corrígela y envíala de nuevo. Si la DGII no permite reutilizar el e-NCF, la factura recibe otro número al publicarla.
- **Clientes electrónicos:** en producción, Odoo entrega cada e-CF aceptado al sistema del cliente, si aparece en el directorio de la DGII, y lo reintenta hasta 4 días. En pruebas usa **Send to Customer's System (Test)**.
- **Respuesta del cliente:** si rechaza un e-CF, la factura muestra el motivo y Odoo avisa a su responsable. No cambia nada más: si estás de acuerdo, emite una nota de crédito.
- **PDF:** una factura publicada no se puede imprimir ni enviar hasta que la DGII la acepte, salvo sin conexión. El PDF toma sus datos del XML firmado. Los que se firman en el ambiente `testecf` indican que no tienen validez fiscal.
- **Diseño del documento:** la vista previa de Odoo muestra el formato de la DGII. Solo cambian el logo, el color principal, la fuente y el tamaño del papel; las demás opciones no afectan a los e-CF.
- **Varias páginas:** la división en páginas se decide al firmar, porque la DGII exige incluirla en el XML.

Todavía no se admiten otras monedas, propina legal, ISC, retenciones ni notas sobre comprobantes en papel (B01, B02).

Con el módulo instalado, no se puede publicar una factura con e-NCF si su número no está en un rango autorizado y vigente.

## Pruebas

```sh
docker compose run --rm odoo odoo -d test_ecf -i l10n_do_ecf_direct \
  --test-tags /l10n_do_ecf_direct --stop-after-init
```

Las pruebas crean su propio certificado, simulan los servicios de la DGII y de otras empresas, y usan la base de datos `test_ecf`, separada de la tuya.

## Integración continua

En cada push a `main` y en cada pull request, GitHub Actions (`.github/workflows/ci.yml`) construye la imagen de producción y ejecuta las pruebas con ella. No necesita secretos: la DGII está simulada.

Si las pruebas pasan en `main`, publica esa misma imagen, con el módulo incluido:

- `ghcr.io/jairosang/odoo-do:latest`
- `ghcr.io/jairosang/odoo-do:sha-<commit>`, para fijar una versión o volver a una anterior

Todavía no se instala en ningún servidor. Al hacerlo, respalda la base de datos y actualiza el módulo (`odoo -d <base> -u l10n_do_ecf_direct --stop-after-init`) antes de iniciar la versión nueva.

## Estructura del proyecto

| Ruta | Contenido |
| --- | --- |
| `addons/` | Módulos de Odoo, montados en `/mnt/extra-addons` |
| `addons/l10n_do_ecf_direct/` | Módulo de facturación electrónica |
| `config/` | Configuración de Odoo |
| `.github/workflows/` | Integración continua |
| `dev-secrets/` | Certificados locales para desarrollo (ignorados por git) |
| `requirements.txt` | Dependencias adicionales de Python que se instalan en la imagen |

## Referencias

- [DGII](https://dgii.gov.do)
