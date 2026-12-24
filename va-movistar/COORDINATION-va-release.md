# P — liberar exclusivamente la reproducción de VA que termina

Nota local para el agente de plugins. Lee primero [el plan general W](../../techo5-webplayer/COORDINATION-va-webplayer.md) y [V5 del servidor](../../video-assistant/COORDINATION-techo5-webplayer.md). El trabajo de este carril es acotar la vida de la reproducción propia y evitar fugas o cierres cruzados. No cambies el login, la negociación DRM ni el sistema de protección del proveedor.

## P0. Entender el incidente y el alcance

- `va-movistar` 0.1.1, revisión base `1baffab`, entorno de desarrollo instalado anteriormente en modo editable. Cambiar el código en el árbol activo puede afectar a VA tras una recarga. Trabaja en una rama y un árbol aislados y confirma qué módulo importan las pruebas.
- La prueba del complemento con la **web oficial** dejó dos emisiones registradas mientras `va-movistar` indicaba cero activas propias. Son dos orígenes distintos. El plugin no puede atribuirse una sesión ajena porque coincidan canal, nombre o momento. No intentes cerrar las emisiones del televisor ni de otros navegadores. No presupongas un plazo de limpieza de la cuenta.
- `POST /api/x-movistar/stop` llama a `sessions.close_all()`. Nunca lo uses como cierre de un destino individual. Los diagnósticos de estado no prueban por sí solos la identidad ni la propiedad de una emisión.
- No uses una cuenta real para desarrollar, depurar ni ejecutar la batería de pruebas. No leas ni copies `.movistar-creds`, bases de datos, tokens o historiales. Usa los dobles y datos ficticios de `tests/`. No publiques metadatos de cuenta ni información de dispositivos.

## P1. Inspección y pruebas iniciales

Desde `~/development/video-assistant-plugins/va-movistar`:

```sh
git status -sb
git log -1 --oneline
../../video-assistant/.venv/bin/python -c 'import va_movistar; print(va_movistar.__file__)'
../../video-assistant/.venv/bin/python -m pytest -q tests/test_va_movistar.py
```

En otro worktree usa las rutas equivalentes. Si el módulo importado no procede del árbol de prueba, detente y corrige el entorno aislado. Lee primero las fixtures y comprueba que no haya tráfico real. Inspecciona:

1. `va_movistar/__init__.py`: `_Stream`, `_Sessions.open`, `_heartbeat`, `_teardown`, `close_all`, `stop_playback`, `MovistarLiveProvider.resolve` y `_MovistarVodProvider.resolve`.
2. `tests/test_va_movistar.py`: qué simula la cuenta, cómo reemplaza una reproducción y cómo se comprueba el cierre. No debilites las pruebas existentes para adaptar resultados.
3. En el árbol del servidor consulta `vass/plugins.py:Provider`, `Registry.resolve`, `vass/playback.py:_resolve_plugin` y la guía V. No edites el repo de VA desde este carril. Pacta con su agente las firmas antes de implementar ambos extremos.

## P2. Contrato propuesto, interno al servidor

Primero añade un proveedor falso en los tests del servidor y una prueba del contrato en este repo. Estos métodos son **nuevos y opcionales**. Las implementaciones antiguas conservan el flujo existente. Ninguna clase de la interfaz pública debe obligar a todos los plugins a implementar la extensión.

```python
async def playback_requirements(ref: str) -> dict: ...
async def open_playback(ref: str, *, playback_id: str) -> dict: ...
async def release_playback(playback_id: str) -> str: ...
```

- `playback_requirements` devuelve una descripción sin efectos, por ejemplo `{"key_system":"com.widevine.alpha","individual_release":true}` cuando sea cierto. No crear una reproducción ni iniciar sesión para calcularlo. Rechazar referencias inválidas. Si no se puede determinar, devolver «desconocido» de manera segura.
- `playback_id` lo genera y registra VA antes de la apertura. Es un identificador interno único para un intento de reproducción; no es una clave de acceso, el nombre de un dispositivo, un índice de la cuenta, el `ref` ni el `player_id`. El servidor vincula `launch_id → usuario, destino, proveedor, playback_id`. El plugin conserva `playback_id → recurso propio exacto`, con su generación. No pasar este mapa al navegador ni a HA.
- `open_playback` devuelve la descripción de reproducción normal, mantiene el marco de autorización del servicio y registra qué recurso tiene que liberar. Si falla tras abrir el recurso, la propia función debe limpiarlo. Cuando el proveedor exija derechos o interfaces que no estén disponibles para esta vía, marcar la función como no soportada. No fabricar compatibilidad.
- `release_playback` afecta solo a la reproducción que corresponde exactamente al identificador. Resultado propuesto: `released`, `already_released`, `pending` o `unknown`. `already_released` requiere constancia de cierre anterior. Una referencia desconocida no equivale a un cierre confirmado. No crear un nuevo endpoint administrativo de cierre global.
- Si una librería ya ofrece un objeto de reproducción con `close()` o un gestor de contexto equivalente, reutilízalo tras acordarlo con VA. Lo importante es que haya un dueño, un único resultado y una operación de cierre inequívoca.

## P3. Implementación en orden

1. Modela los estados `opening`, `active`, `closing`, `released` y `unknown`. Protege las transiciones concurrentes. Haz que dos aperturas de la misma orden compartan resultado o esperen la primera. Si no se puede abrir otra reproducción sin afectar a una existente, responde «ocupado» sin interrumpirla.
2. Registra la orden antes de cualquier operación que reserve plaza. Asocia el resultado al objeto de reproducción concreto al completarse. Si entre medias ha llegado un `stop`, no publiques el resultado al cliente; libera el recurso recién obtenido. El camino de cancelación debe funcionar aunque se interrumpa la tarea que hizo la petición.
3. Al cerrar, marca primero la reproducción como `closing` y detén únicamente su tarea de mantenimiento. Espera su terminación con un plazo acotado. Una respuesta tardía de esa tarea no debe resucitar la reproducción ni actualizar una nueva. No mantengas un bloqueo de toda la cuenta durante peticiones de red.
4. Usa exclusivamente la operación de cierre autorizada que ya soporte el proveedor para el recurso propio. No deduzcas la identidad de una entrada por posición en una lista, ni por coincidencia de canal. Si no se puede demostrar la propiedad, devuelve `unknown` y no alteres la cuenta. Si el proveedor rechaza la operación, respeta el rechazo y notifícalo al servidor.
5. Cierre idempotente: dos llamadas simultáneas esperan el mismo trabajo. Una llamada posterior devuelve el resultado previo sin tocar la reproducción siguiente. Acota la retención de resultados terminados; evita crecimiento ilimitado del registro. Si falla el cierre y es seguro reintentarlo, conservar el estado mínimo hasta la limpieza programada, con intentos y plazos limitados. No emitir latidos para mantener artificialmente una reproducción terminada.
6. Al reiniciar o descargar el plugin coordina con VA la limpieza de órdenes propias pendientes. Ante pérdida de identidad del recurso, informa de que el cierre no está confirmado. No cierres todas las reproducciones del usuario para poner a cero un contador. No reabras canales ni cambies de dispositivo para superar un límite.
7. Mantén el flujo convencional de `resolve(ref)` y sus pruebas. Comprueba que las llamadas del navegador normal no puedan reemplazar el recurso de un Echo activo. Si la exclusión solo funciona entre lanzamientos remotos, todavía hay riesgo de cierre cruzado.

## P4. Matriz mínima con simulador

| Prueba | Verificación obligatoria |
|---|---|
| Consultar requisitos repetidamente | Cero accesos a red, cero aperturas y cero tareas nuevas. |
| Dos llamadas `open` con el mismo id | Una sola reserva. |
| `stop` dos veces y también concurrente | Una sola liberación efectiva, sin tareas vivas. |
| Cerrar A mientras B está activo | Solo se cierra A. Incluir caso del mismo canal y sesiones externas del televisor. |
| A termina tarde tras volver a abrir el mismo canal como B | Ni el cierre ni un latido de A cambian B. |
| `stop` durante una apertura bloqueada | Si A llega a abrirse, se libera y nunca se anuncia como activa. |
| Fallo después de reservar y antes de devolver | El recurso se compensa aunque el cliente nunca haya recibido respuesta. |
| Dos plazas ocupadas o proveedor deniega acceso | Error accionable y cero cierres ajenos, sin bucle. |
| Timeout de cierre o sin prueba de propiedad | Estado `pending` o `unknown`, sin falso éxito. |
| Apagado, reinicio o recarga del plugin | No quedan tareas duplicadas ni cierres de sesiones no atribuibles. |
| Cliente remoto y Firefox convencional a la vez | No se sustituyen entre sí. El flujo antiguo sigue pasando sus tests. |

Usa barreras de `asyncio` y reloj simulado para reproducir carreras. Comprueba contadores de aperturas, liberaciones y tareas, no solo códigos HTTP. Repite la suite completa desde este directorio con `../../video-assistant/.venv/bin/python -m pytest -q tests` y `git diff --check`. Añade en VA la prueba conjunta servidor-proveedor simulado antes de activar la ruta real.

## Entrega al orquestador

Devuelve revisión, firmas reales, lista de resultados y limitaciones. Deja `individual_release` en falso mientras el cierre individual no sea fiable. No incrementes el catálogo entero: si se autoriza una publicación, sincroniza únicamente versión de este plugin en `pyproject.toml`, `va_movistar/manifest.json`, `__version__` y su entrada particular de `../catalog.json`. No hagas despliegue ni reinicio por tu cuenta.

Antes de una prueba comercial, el orquestador debe comprobar las plazas disponibles, registrar la línea base, lanzar un solo directo y verificar al terminar que las reproducciones previas permanecen intactas. Si no se libera la plaza, cortar la tanda y comunicar el estado exacto; un cierre pendiente bloquea la prueba de diez ciclos.
