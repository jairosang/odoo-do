# odoo-do

> 🚧 **En construcción** 🚧
>
> Este proyecto está en desarrollo inicial y todavía no se puede usar para emitir facturas electrónicas. El entorno de desarrollo está listo, pero el módulo en sí aún no se ha escrito.

Módulo de Odoo 20 para la facturación electrónica en la República Dominicana. Firmará digitalmente las facturas y las enviará a la Dirección General de Impuestos Internos (DGII), según lo exige la Ley 32-23.

## Alcance previsto

1. Generar el XML del comprobante fiscal electrónico (e-CF) a partir de una factura publicada en Odoo.
2. Firmar el XML con el certificado digital de la empresa (`.p12` / `.pfx`).
3. Autenticarse en los servicios web de la DGII y enviar el e-CF firmado.
4. Registrar en la factura la respuesta de la DGII (aceptado, aceptado condicional o rechazado).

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

## Estructura del proyecto

| Ruta | Contenido |
| --- | --- |
| `addons/` | Módulos de Odoo, montados en `/mnt/extra-addons` |
| `config/` | Configuración de Odoo |
| `dev-secrets/` | Certificados locales para desarrollo (ignorados por git) |
| `requirements.txt` | Dependencias adicionales de Python que se instalan en la imagen |

## Referencias

- [DGII](https://dgii.gov.do)
