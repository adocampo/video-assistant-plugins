# WORKING — nota local carril P / va-movistar (no trackear)

Agente W (sesión `ses_d6586e967ffe`) haciendo P1 por indicación del dueño mientras el agente de VA atiende V1. Base: `main`@`1baffab`, va-movistar 0.1.1. Prueba base: 39 passed, import desde el árbol de prueba verificado.

## P1 — inspección (completada 21-12-2026)

### estructura de sesiones (`va_movistar/__init__.py`)

- `_Stream`: kind (`live`/`vod`), key=ref, body setUp, `idx` (índice propio por dispositivo, del `scope` del setUp), `device`, `dtok` del dispositivo que abrió (un DELETE con token ajeno da 400 — §6), `max_life`, banderas `dead/closed/closed_ok`, tarea heartbeat.
- `_Sessions.open(kind, key, body, max_life)`: lock; mismo ref+dispositivo vivo → reusa; si no, **teardown del slot anterior del mismo kind**; 403 → `sweep_own` + reintento; 403 otra vez → error accionable (cuenta = 2 streams, dice cuántos abiertos y cómo cerrar). Un slot por kind.
- `_heartbeat`: muere por `max_life`, por rotación de dispositivo (no alimenta zombis) o por keepAlive fallido; en `finally` hace teardown si no estaba cerrado.
- `_teardown(s)`: idempotente (`closed`/`closed_ok`); cancela heartbeat; DELETE con el dtok de apertura y reintento con token fresco del dispositivo (initData sigue respondiendo para dispositivos retirados — eso hace closables sus huérfanas); 200/204/404 = cerrado confirmado.
- `pre_rotate_close(dev)`: antes de rotar cierra TODO lo del dispositivo saliente con su token; si falla, **la rotación se rechaza** (nada de huérfanas).
- `sweep_own` / `_close_device`: cierran sesiones huérfanas de dispositivos propios (actual + historial); nunca tocan ajenas (TV del usuario, portal).
- `close_index(idx)`: mapea posición de GET /sessions a (device, índice propio); solo dispositivos propios.
- `close_all()`: teardown de todos los slots del registro. **`POST /api/x-movistar/stop` llama `close_all()`** — confirmado: jamás usarlo como cierre individual (advertencia del doc P, en el código está).
- `_arranque`: login + `sweep_own`; `_paro`: `close_all` + cerrar http.

### Comportamiento clave para el contrato P2

1. **Cada `resolve` rota dispositivo** (`_fresh_license`: la licencia sin firmar solo se concede una vez por dispositivo — §9). La rotación cierra las sesiones del dispositivo saliente → **hoy un segundo resolve mata cualquier reproducción activa del plugin**, aunque sea de otro kind. Esto es exactamente el caso «ocupado» del P3.1: `open_playback` debe responder *busy* sin interrumpir la existente, no rotar a ciegas.
2. `resolve` devuelve ya el contrato DRM del core (`url`, `license_url` = endpoint propio `/api/x-movistar/license?h=…`, `keySystem`, `headers.x-tcdn-token`). El endpoint de licencia re-minta la cadena en cada POST (c-token de un solo uso).
3. `Registry.resolve` del core (`vass/plugins.py:597`) y `_resolve_plugin` (`vass/playback.py:1079`): hoy `_resolve_plugin` rechaza DRM en cualquier player que no sea `browser` (FASE 3). La ruta webplayer nueva debe decidir **antes** de este flujo (V3.6).
4. Extensión P2 viable sin romper nada: métodos opcionales detectados por `getattr` (patrón ya usado para `browse`/`detail`/`sections`), firmas del doc P. `open_playback` necesitará guardar `playback_id → _Stream` (con generación) y negarse si hay otra reproducción activa que la rotación mataría; `release_playback` usará `_teardown` de ese stream concreto (ya es idempotente y con el token correcto).

### Tests actuales (39) — qué cubren del cierre

- Carrusel 4 plays → 0 sesiones (repro del dueño); rotación cierra el dispositivo viejo antes de rotar; rotación se niega si el cierre falla; heartbeat no alimenta sesiones de dispositivo retirado; sweep cierra huérfanas propias sin tocar ajenas; límite 2 streams con error accionable; licencia renueva cadena por request.
- `FakeMovistar` simula el estado del portal (2 slots, scope por dispositivo, initData 403 con slots llenos, DELETE por índice propio, hook `refuse_deletes`). Buen suelo para la matriz P4 con barreras asyncio.

### Pendiente para P2 (bloqueado por acuerdo con el agente de VA)

- Firmas exactas de `playback_requirements` / `open_playback` / `release_playback` y dónde registra VA el `playback_id` (doc P §P2 propone `launch_id → usuario, destino, proveedor, playback_id`).
- Decidir semántica «busy» cuando la rotación mataría una reproducción ajena al id pedido (mi lectura: `open_playback` NO debe rotar si hay otra sesión viva; responder ocupado).
- No tocar el repo VA desde este carril.

## 24-12 — P completado (0.1.3, `111a623`)

`open_playback`/`release_playback` en ambos providers, delegando al
registro de sesiones: el stream recuerda su `owner_pid`; guard P3.1 (slot
con otro dueño → *busy*, el plugin jamás cierra por esta puerta lo que no
abrió por ella); retención acotada del mapa id→stream (P3.5). Veredictos
del contrato probados contra el FakeMovistar con estado (6 tests nuevos,
46/46). E2E real con VA: orden web de «La luz» → stop → plaza liberada
sola (`released`). Login, negociación DRM y protección del proveedor:
intactas.
