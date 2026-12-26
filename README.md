# odoo-do

> 🚧 **En construcción** 🚧
>
> Este proyecto está en desarrollo inicial y todavía no se puede usar para emitir facturas electrónicas. El módulo `l10n_do_edi` ya genera, firma y envía a la DGII facturas de crédito fiscal (31) y de consumo (32), notas de débito (33) y notas de crédito (34), pero el envío solo se ha probado con una DGII simulada: falta probarlo con un certificado real.

Módulo de Odoo 20 para la facturación electrónica en la República Dominicana. Firmará digitalmente las facturas y las enviará a la Dirección General de Impuestos Internos (DGII), según lo exige la Ley 32-23.

## Alcance previsto

- [x] Numerar las facturas con los rangos de e-NCF autorizados por la DGII.
- [x] Generar el XML del comprobante fiscal electrónico (e-CF) tipo 31 a partir de una factura publicada y validarlo con el esquema oficial.
- [x] Firmar el XML con el certificado digital (`.p12` / `.pfx`).
- [x] Facturas de consumo (32) con su resumen (RFCE) si son menores a RD$250,000, notas de débito (33) y notas de crédito (34).
- [x] Representación impresa con código QR, según los modelos de la DGII.
- [x] Autenticarse en los servicios web de la DGII, enviar el e-CF firmado y registrar la respuesta en la factura (aceptado, aceptado condicional o rechazado).
- [ ] Recibir e-CF de proveedores y aprobaciones comerciales mediante servicios web públicos, un requisito para certificarse.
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

### Reglas que aplica el módulo

- **Comprador:** las facturas de crédito fiscal exigen el RNC. Las de consumo de RD$250,000 o más exigen RNC, cédula o pasaporte.
- **Resumen:** las facturas de consumo menores a RD$250,000 generan dos archivos firmados. La DGII recibe solo el resumen; la factura completa debe conservarse 10 años.
- **Notas:** la DGII debe haber aceptado el documento original en el mismo ambiente, y las notas de crédito no pueden sumar más que su total.
- **Notas de crédito después de 30 días:** no se pueden publicar si incluyen ITBIS, porque la DGII no permite devolverlo. Consulta con tu contador cómo emitirlas.
- **Ambiente:** cada e-CF se envía al ambiente con el que se firmó, aunque luego cambies el de la empresa.
- **Sin conexión:** si no hay respuesta de la DGII, Odoo sigue intentándolo en segundo plano. Mientras tanto puedes entregar el PDF, que incluye el aviso de contingencia. La DGII debe recibir el e-CF en un máximo de 72 horas; Odoo avisa al responsable de la factura a las 48.
- **Respuesta perdida:** antes de reenviar, Odoo consulta si la DGII ya recibió el e-CF. En `certecf` esa consulta no existe para los e-CF completos, así que decides tú con **Retry Now**.
- **Rechazos:** devuelve la factura a borrador, corrígela y envíala de nuevo. Si la DGII no permite reutilizar el e-NCF, la factura recibe otro número al publicarla.
- **PDF:** una factura publicada no se puede imprimir ni enviar hasta que la DGII la acepte, salvo sin conexión. El PDF toma sus datos del XML firmado. Los que se firman en el ambiente `testecf` indican que no tienen validez fiscal.
- **Diseño del documento:** la vista previa de Odoo muestra el formato de la DGII. Solo cambian el logo, el color principal, la fuente y el tamaño del papel; las demás opciones no afectan a los e-CF.
- **Varias páginas:** la división en páginas se decide al firmar, porque la DGII exige incluirla en el XML.

Todavía no se admiten otras monedas, propina legal, ISC, retenciones ni notas sobre comprobantes en papel (B01, B02).

Con el módulo instalado, no se puede publicar una factura con e-NCF si su número no está en un rango autorizado y vigente.

## Pruebas

```sh
docker compose run --rm odoo odoo -d test_ecf -i l10n_do_edi \
  --test-tags /l10n_do_edi --stop-after-init --no-http
```

Las pruebas crean su propio certificado, simulan los servicios de la DGII y usan la base de datos `test_ecf`, separada de la tuya.

## Estructura del proyecto

| Ruta | Contenido |
| --- | --- |
| `addons/` | Módulos de Odoo, montados en `/mnt/extra-addons` |
| `addons/l10n_do_edi/` | Módulo de facturación electrónica |
| `config/` | Configuración de Odoo |
| `dev-secrets/` | Certificados locales para desarrollo (ignorados por git) |
| `requirements.txt` | Dependencias adicionales de Python que se instalan en la imagen |

## Referencias

- [DGII](https://dgii.gov.do)
