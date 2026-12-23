# Enviar a Kindle

Hay dos vías, y ninguna pide la contraseña de Amazon:

- **Web**: AIBook abre `amazon.com/sendtokindle` y muestra el archivo para arrastrarlo. Funciona siempre, sin configurar nada. AIBook no sabe si se envió.
- **Directa**: AIBook adjunta el archivo a un correo que sale de la cuenta de Gmail de la persona hacia su dirección `@kindle.com`. Necesita que quien distribuye la app registre un cliente de Google.

Sin ese registro, la app solo ofrece la vía web y lo dice.

La app distingue «aceptado por Gmail» de «está en tu Kindle»: lo segundo lo decide Amazon y AIBook no lee la bandeja de entrada para averiguarlo. Si la conexión se corta a mitad del envío, el resultado queda como **incierto** y no se repite solo.

## Registrar el cliente de Google

1. En [Google Cloud Console](https://console.cloud.google.com/) crea un proyecto y activa **Gmail API**.
2. En **Google Auth Platform**, completa la marca (la página principal y la política de privacidad salen de `site/`), elige público **externo** y añade tres permisos: `https://www.googleapis.com/auth/gmail.send`, que permite enviar y nada más, y `openid` y `.../auth/userinfo.email`, que dicen qué cuenta se eligió para que nadie tenga que escribirla. Ninguno permite leer el correo.
3. Crea un cliente de tipo **App de escritorio**. El retorno es `http://127.0.0.1:{puerto}`, que ese tipo admite sin registrarlo.
4. Mientras la app esté en **Testing**, añade como usuarios de prueba las cuentas que vayan a usarla. En ese estado la autorización caduca a los 7 días y hay que volver a conectar.
5. Para distribuirla, pasa a **In production** y solicita la verificación. `gmail.send` es un permiso *sensible*: Google pide dominio propio, política de privacidad y una demostración en vídeo. Los plazos y los límites los fija Google; compruébalos en su consola.

El «secreto» de un cliente de escritorio viaja dentro de la app y no es confidencial: la seguridad está en PKCE y en el estado de un solo uso. Aun así, no lo subas al repositorio.

## Probar con credenciales de desarrollo

```bash
export AIBOOK_GOOGLE_CLIENT_ID="….apps.googleusercontent.com"
export AIBOOK_GOOGLE_CLIENT_SECRET="…"
cd app && pnpm tauri dev
```

Las mismas variables, presentes al compilar, quedan incluidas en el binario. `release.yml` las toma de los secretos del repositorio con esos mismos nombres; si faltan, la versión publicada ofrece solo la vía web.

Usa cuentas de prueba y un libro de dominio público. Antes, añade la dirección de Gmail a la *lista de correos personales aprobados* de Amazon (**Administrar contenido y dispositivos → Preferencias**); si falta, Gmail acepta el mensaje y Amazon lo descarta.

El permiso de renovación se guarda en el llavero del sistema. La lista de envíos guarda nombre, fecha y resultado, sin direcciones ni credenciales.

## Qué está probado

| | Estado |
|---|---|
| Autorización (PKCE, estado único, rechazo, cancelación), renovación, revocación | Simulado: `cargo test kindle` |
| Archivo íntegro, doble clic, cambio tras confirmar, corte a mitad, límites | Simulado |
| Llavero de macOS | Real, con un secreto inventado: `cargo test system_vault -- --ignored` |
| EPUB producidos por el motor | Entrega simulada: ver abajo |
| Cuenta de Google real, Amazon, un Kindle físico, llavero de Windows | **Pendiente** |

```bash
export AIBOOK_JOURNEY_DIR=$(mktemp -d)
(cd engine && uv run --locked --extra pdf pytest -q tests/test_journeys.py)
(cd app/src-tauri && cargo test journey -- --nocapture)
```
