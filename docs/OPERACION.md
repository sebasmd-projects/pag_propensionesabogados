# Operación del gestor de procesos

## Paz y salvo: certificación y respaldo por cron

La certificación del paz y salvo en gea es **inmediata**: corre en línea (en el
mismo request, justo después de confirmar la transacción) cuando el despacho

- autoriza el paz y salvo (casilla del asunto o botón del listado),
- **archiva** un asunto con paz y salvo autorizado y sin certificar, o
- pulsa «Reintentar certificación» en la ficha del asunto.

Por eso el cron **no es el camino normal**: solo recoge los documentos que
quedaron `PENDING` o `FAILED` porque gea estaba caído o sin configurar, y
termina las revocaciones que no se pudieron pedir. Reintentar es seguro: cada
documento manda siempre la misma `idempotency_key`, y gea devuelve el ya
emitido.

### Línea de cron recomendada (cPanel → Cron Jobs)

Cada 12 horas, con el Python del entorno virtual y la ruta de `manage.py`
(sustituir los marcadores) y la salida añadida a un registro:

```cron
0 */12 * * * /RUTA/AL/VENV/bin/python /RUTA/AL/PROYECTO/manage.py certify_pending_paz_y_salvo >> /RUTA/A/LOGS/certify_paz_y_salvo.log 2>&1
```

Opciones útiles para ejecutarlo a mano: `--case <uuid>` (solo ese asunto) y
`--force` (ignora `PAZ_Y_SALVO_MAX_ATTEMPTS`).

## Asuntos archivados y vigencia del paz y salvo

- **Archivar** no da de baja: el asunto sale de «Asuntos» y pasa a la pestaña
  «Archivados», pero sigue en la ficha del cliente y en el portal, y su paz y
  salvo sigue consultable y descargable. El dinero que se debe se sigue
  contando en el panel.
- **Vigencia mínima**: `PAZ_Y_SALVO_MIN_VALIDITY_DAYS` (730 días, dos años).
  gea no devuelve fecha de caducidad, así que se calcula aquí: desde que se
  certifica (o se autoriza, si aún no está certificado) y, en un asunto
  archivado, nunca antes de la fecha de archivo más esos días. Se muestra como
  «Válido hasta».
- Dentro de esa vigencia el paz y salvo de un asunto **archivado** no se puede
  retirar desde el listado ni desde el formulario del asunto. El superusuario
  puede retirarlo desde el admin de Django (queda un aviso `WARNING` en el
  registro). Desarchivar levanta la protección.
- `purge_deleted` no purga un asunto archivado cuyo paz y salvo siga dentro de
  su vigencia.
