# Bot SEMAR para Discord

Bot de gestión de placas, ascensos, descensos y sanciones. Todos los comandos están restringidos al rol con ID `1537908459406762176`.

## Antes de iniciarlo

1. En el [Discord Developer Portal](https://discord.com/developers/applications), crea una aplicación y un bot.
2. En **Bot**, activa el intent privilegiado **Server Members Intent**.
3. En **OAuth2 → URL Generator**, marca `bot` y `applications.commands`; da al bot permisos para ver/enviar mensajes, insertar enlaces, leer historial y usar comandos de aplicación. Invítalo al servidor.
4. Copia `.env.example` como `.env` y escribe el token del bot. Opcionalmente, agrega el ID de tu servidor en `GUILD_ID` para registrar comandos inmediatamente durante las pruebas.
5. Instala dependencias y ejecuta el bot:

   ```powershell
   py -m pip install -r requirements.txt
   py bot.py
   ```

El primer inicio crea el embed de **PLACAS SEMAR ⚓** en el canal configurado. Después solo edita ese mismo mensaje al asignar o retirar una placa. Los datos quedan guardados en `semar.db`, incluso si reinicias el bot.

## Comandos

| Comando | Resultado |
|---|---|
| `/dar-placa usuario placa` | Asigna una placa disponible. Cada usuario puede tener una. |
| `/quitar-placa usuario` | Libera la placa actual del usuario. |
| `/ascender usuario rango_viejo rango_nuevo encargado` | Publica el anuncio; no toca roles de Discord. |
| `/descender usuario rango_viejo rango_nuevo encargado` | Publica el anuncio; no toca roles de Discord. |
| `/sancionar usuario razon encargado` | Añade una sanción y publica el total acumulado. |
| `/retirar-sancion usuario encargado` | Resta una sanción, sin permitir totales negativos. |
| `/iniciar-jornada` | Inicia el cronómetro personal de jornada. |
| `/mi-jornada` | Consulta el tiempo acumulado de tu jornada activa. |
| `/terminar-jornada reporte` | Detiene el cronómetro y publica el reporte en logs. |
| `/ver-jornada usuario` | Consulta la jornada activa de otra persona (solo rol autorizado). |
| `/crear-panel-jornada` | Publica un embed con botones y guía de uso en el canal de logs (solo rol autorizado). |
| `/resumen-jornadas usuario periodo` | Horas y jornadas cerradas de los últimos 7 o 30 días. |
| `/historial usuario` | Últimos 10 movimientos registrados de un usuario. |
| `/historial-sanciones usuario` | Sanciones detalladas, con razón, fecha y encargado. |
| `/crear-respaldo` | Envía una copia de seguridad de la base de datos al canal de logs. |
| `/crear-panel-admin` | Publica un panel del personal autorizado con estado de placas y jornadas. |

Los ascensos y descensos se publican en `1537908240090923058`; las sanciones en `1537908310962077747`; y cada operación queda registrada en `1537908199187808330`.

Cada usuario puede iniciar y cerrar su propia jornada. El cronómetro y las jornadas activas se guardan en la base de datos, por lo que un reinicio del bot no elimina el tiempo registrado. Al cerrar, el reporte incluye inicio, fin, duración y las actividades escritas en el comando.

El panel de jornada contiene botones de **Ingreso a Servicio**, **Salida de Servicio** y **Mi cronómetro**. El botón de salida abre un formulario para que el usuario escriba su reporte antes de cerrar la jornada.

Las acciones de retirar placa, aplicar o retirar sanciones y cerrar jornadas piden confirmación antes de efectuarse. El bot también revisa las jornadas cada 30 minutos, envía un recordatorio por mensaje directo tras 8 horas de actividad y genera un respaldo automático cada 24 horas en el canal de logs.
