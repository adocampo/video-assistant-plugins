# Video Assistant — catálogo de plugins

El índice de plugins de la comunidad para [Video Assistant](https://github.com/adocampo/video-assistant),
al estilo del community catalog de Music Assistant. Este repo **no se importa
nunca**: VA lo lee como catálogo y `pip install`-a cada plugin desde su propia
entrada `pip`.

## Cómo funciona

`catalog.json` es el índice. Cada entrada:

| Campo | Qué es |
|---|---|
| `domain` | id único del plugin (coincide con el entry-point `va.plugins`) |
| `name` / `description` | lo que ve la UI |
| `stage` | `alpha` \| `beta` \| `experimental` \| `stable` |
| `version` | versión publicada; si difiere de la instalada, la UI ofrece «Actualizar» |
| `pkg` | nombre pip del paquete |
| `pip` | URL de instalación (git+, subdirectory si el paquete vive aquí) |
| `documentation` | enlace de ayuda |

VA descarga este fichero (URL configurable en Ajustes → Plugins), lista lo que
falta por instalar y, al pulsar «Instalar», ejecuta `pip install <pip>` en su
propio venv y carga el plugin **en caliente**, sin reiniciar.

## Contribuir con un plugin

1. Crea tu repo con un paquete que declare un entry-point en el grupo
   `va.plugins` y su `manifest.json` (el contrato está en
   [docs/plugins.md](https://github.com/adocampo/video-assistant/blob/main/docs/plugins.md)
   del repo de VA).
2. Abre una PR aquí añadiendo tu entrada a `catalog.json` (y el código si
   quieres que viva en este repo, con una carpeta por plugin; si no, apunta
   `pip` a tu repo).
3. El plugin se lista en la UI de VA para todo el mundo que tenga este
   catálogo configurado.

## Confianza

Igual que en MA: un plugin es código de terceros que corre **dentro** del
proceso de VA. La instalación la hace solo un admin y cada uno apunta al
catálogo en el que confía (por defecto, este). Un plugin roto no tumba VA:
el sistema de plugins lo aísla con circuit breaker y se ve en la propia UI.
