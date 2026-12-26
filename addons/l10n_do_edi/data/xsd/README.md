# Esquemas de la DGII

`ecf_31.xsd` es el archivo oficial `e-CF 31 v.1.0.xsd`, descargado el 2026-12-25 de la
[documentación sobre e-CF de la DGII](https://dgii.gov.do/cicloContribuyente/facturacion/comprobantesFiscalesElectronicosE-CF/Paginas/documentacionSobreE-CF.aspx).

SHA-256 del original: `6f2909a93d84919518d2ae3c77fead4b35c3e8c95996b8af67b0040c2e2be298`

**Única modificación:** se quitó un espacio inicial en el nombre del tipo
`" IndicadorServicioTodoIncluidoType"`. Con ese espacio, `lxml` no puede compilar el esquema.
Hay que repetir esta corrección al actualizar el archivo.
