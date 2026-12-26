# Esquemas de la DGII

Archivos oficiales descargados el 2026-12-25 de la
[documentación sobre e-CF de la DGII](https://dgii.gov.do/cicloContribuyente/facturacion/comprobantesFiscalesElectronicosE-CF/Paginas/documentacionSobreE-CF.aspx).

| Archivo | Original | SHA-256 del original |
| --- | --- | --- |
| `ecf_31.xsd` | `e-CF 31 v.1.0.xsd` | `6f2909a93d84919518d2ae3c77fead4b35c3e8c95996b8af67b0040c2e2be298` |
| `ecf_32.xsd` | `e-CF 32 v.1.0.xsd` | `151676df03c61335b4ac1eca97f99395488d57ea92793b49353602871e651f3c` |
| `ecf_33.xsd` | `e-CF 33 v.1.0.xsd` | `087cd71beba11c19cf548e22b96363cb4aa210dc6f5c3c8a62122a42c88d2866` |
| `ecf_34.xsd` | `e-CF 34 v.1.0.xsd` | `6c62ebabdea9a6f6d62ae85d9e1c2eb788f44f3f0b61945fe116700c4eaac2da` |
| `rfce_32.xsd` | `RFCE 32 v.1.0.xsd` | `6aad535875661b05eef072963295202fc94b3b320b257791feb8d3c39a5f8ee6` |

`arecf.xsd` (`ARECF v1.0.xsd`) y `acecf.xsd` (`ACECF v.1.0.xsd`) se copiaron el 2026-12-26 del texto de los archivos
de la misma página, sin el original byte por byte, así que no tienen SHA-256.

**Modificaciones**, necesarias para que `lxml` pueda compilar los esquemas:

- `ecf_31.xsd`: se quitó un espacio inicial en el nombre del tipo `" IndicadorServicioTodoIncluidoType"`.
- `rfce_32.xsd` (cuatro veces) y `acecf.xsd` (una): se cambió `(?:` por `(` en las expresiones regulares. XSD no admite grupos sin captura
  y el significado es el mismo.

Los demás archivos no tienen cambios. Hay que repetir estas correcciones al actualizarlos.
