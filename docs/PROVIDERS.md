# Traducir con el programa de un proveedor

AIBook traduce con un modelo local mientras no se elija otra cosa. De forma opcional puede pedir la traducción al programa oficial de un proveedor que ya esté instalado y con sesión iniciada: Codex (OpenAI), Claude Code (Anthropic), Gemini API o Gemini CLI (Google). AIBook no pide, lee ni guarda sus credenciales.

## Qué sale del equipo

| Uso | Qué se envía | Permiso |
|---|---|---|
| Traducción con modelo local | Nada | — |
| Muestra | Los pasajes de la muestra | `sample` |
| Preparar la biblia | **El libro entero, por partes** | `analysis` |
| Traducción | Cada lote, los párrafos anteriores y las entradas del glosario que use | `translation` |
| Revisión editorial | Original y traducción de cada lote | `review` |
| Retraducir un párrafo | Ese párrafo, los vecinos y su traducción | `retranslate` |
| Segunda opinión | Los originales elegidos y las entradas del glosario que usen. Se ven antes de enviarlos | `second_opinion` |
| Enviar a Kindle | El archivo, desde la cuenta de correo de la persona a Amazon. Ver [KINDLE.md](KINDLE.md) | Confirmación de cada envío |

El permiso se guarda por archivo (ruta, tamaño y fecha), proveedor y uso, y se comprueba **antes de cada solicitud**: si se retira, un libro en curso se detiene. Un archivo modificado necesita permiso nuevo. AIBook nunca cambia de proveedor por su cuenta, tampoco si falla el modelo local.

Cada programa añade a la solicitud sus propios datos (versión, sistema, identificador de sesión) según las condiciones de su proveedor. AIBook no los controla.

## Cómo se ejecuta

Todo pasa por `engine/src/folio_engine/llm/cli/process.py`:

- **Qué programa**: una lista fija de nombres, buscados en `PATH` y en las carpetas habituales. Se rechazan los scripts propios, los archivos que otros usuarios puedan modificar y los de otro dueño. En Windows no se ejecutan `.cmd`: se resuelve el paquete de npm que hay detrás.
- **Cómo**: argumentos separados, sin shell. El texto va por la entrada estándar y las instrucciones en un archivo privado, nunca en los argumentos, que otros usuarios pueden ver.
- **Con qué**: carpeta temporal vacía y entorno mínimo. `FOLIO_TOKEN` y las claves de otros servicios no se heredan.
- **Límites**: tiempo, 4 MB de entrada y 8 MB de salida. Al pausar, cerrar o agotar el tiempo se termina el árbol completo de procesos.
- **Registros**: se anotan proveedor, resultado y duración. No se anotan texto, prompts, respuestas ni errores sin depurar.

Los interruptores que cierran herramientas, shell, web, MCP, memoria, extensiones e instrucciones heredadas están en `adapters.py`. **Si la versión instalada no tiene alguno, el proveedor aparece como incompatible y no se usa.** Si aun así una respuesta muestra que se pidió una herramienta, se descarta y el libro se pausa con `provider_isolation`.

Cuando se agota la cuota, caduca la sesión, falla la red o se alcanza el límite de solicitudes, el libro queda **en pausa** con lo ya traducido guardado. Al continuar no se repiten los lotes terminados.

## Qué se comprobó con cada programa real

Comprobado el 23 de diciembre de 2026 en macOS 27.3 (Apple M4) con los binarios oficiales, una carpeta de usuario vacía, claves inventadas y **un servidor local que imita la API de cada proveedor**. No se usó ninguna cuenta ni cuota.

| | Codex 0.180.0 | Claude Code 2.1.357 | gemini-api 0.8.0 | Gemini CLI 0.74.1 |
|---|---|---|---|---|
| Argumentos aceptados y texto intacto (Unicode, varias líneas) | ✅ | ✅ | ✅ | ✅ |
| Instrucciones y glosario entregados | ✅ | ✅ | ✅ | ✅ |
| Herramientas ofrecidas al modelo | Ninguna utilizable ¹ | Ninguna | Ninguna | Ninguna |
| `store: false` | ✅ | No aplica | ✅ | No aplica |
| Sesión caducada y cuota agotada reconocidas | ✅ | ✅ | ✅ | ✅ |
| Petición de herramienta rechazada | ✅ real | Con doble de prueba | Con doble de prueba | Con doble de prueba |
| Coste de arrancar el programa ² | ≈ 8 s | 0,1–0,3 s | 0,03 s | 1,1 s |
| Acceso | Cuenta de ChatGPT o clave | Cuenta de Claude o clave | Clave de pago por uso | Solo `GEMINI_API_KEY` |

¹ Codex sigue enviando un bloque `additional_tools`. Si el modelo pide una, la respuesta se descarta.
² Contra el servidor local, sin el tiempo del modelo. El de Codex incluye varios intentos de WebSocket que el servidor de prueba no admite; con el servicio real será otro.

**Sin comprobar**: traducir con una cuenta real, la calidad de cada modelo, los mensajes de cuota reales de cada plan, Windows, y si las condiciones de una suscripción permiten traducir libros enteros. Eso debe consultarlo cada persona con su proveedor.

Las pruebas automáticas usan ejecutables que imitan las cuatro interfaces: `engine/tests/fake_cli.py`, `test_cli_providers.py`, `test_cli_jobs.py` y `test_journeys.py`.

## Cuánto se envía

Medido con un EPUB sintético de 10 capítulos y unos 45.000 tokens, y un ejecutable de prueba:

| Calidad | Solicitudes | Por capítulo | Texto enviado frente al del libro |
|---|---|---|---|
| Rápida | 21 | 1–2 | 1,7 veces |
| Alta | 27 (6 para la biblia) | 1–2 | 2,8 veces |
| Impecable | 48 (6 biblia, 21 traducción, 21 revisión) | 2–4 | 5,4 veces |

El texto enviado incluye instrucciones, contexto y glosario; no incluye lo que añade cada programa. En PDF digital los lotes son por página y salen más solicitudes. La latencia real depende del modelo y del plan, y no se ha medido. Cada libro guarda su consumo por uso y por capítulo en `job.stats.usage`.

## Riesgos que quedan

- Una organización puede imponer ajustes a Claude Code que AIBook no puede anular.
- Si el sistema mata el motor sin aviso (`SIGKILL`), la solicitud en curso puede terminar y contar en la cuota. En Windows el objeto de trabajo lo evita.
- Los programas cambian con frecuencia. Una versión nueva que retire un interruptor deja el proveedor como incompatible hasta revisar su adaptador.
- El número de solicitudes que muestra la app es orientativo.

## Añadir o revisar un proveedor

1. Escribe o ajusta su clase en `adapters.py`: `needs` (interruptores obligatorios), `ask` y `reply`.
2. Añade su imitación en `tests/fake_cli.py`; las pruebas de `test_cli_providers.py` recorren todos los adaptadores.
3. Comprueba el binario real con una carpeta de usuario vacía y un servidor local, y anota aquí la versión.
