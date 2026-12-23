# Recuperación de texto: antes y después

Compara `b35a2e8` (0.1.12) con el análisis por regiones, sobre las mismas 26 páginas anotadas y con RapidOCR 3.10.0 real.

**Alcance**: páginas sintéticas, tipografiadas y limpias, en inglés (23), español (1), japonés (1) y chino (1). Sirven para comparar versiones. **No predicen la precisión en escaneos reales**, que tendrán más errores.

Equipo: Apple M4, 16 GB, macOS 27.3, Python 3.12. Una pasada en frío por página, sin medir, y una en caliente medida. Diciembre de 2026. El equipo tenía otros procesos en marcha, así que los tiempos son orientativos; los errores y el orden no dependen de eso.

| Tipo | Páginas | Error de caracteres | Regiones omitidas | Orden de lectura | p50 | p95 |
|---|---|---|---|---|---|---|
| Digital | 5 | 15,5 % → **0,8 %** | 0 → 0 de 17 | 0,90 → 1,00 | 0,07 → 0,11 s | 0,11 → 0,12 s |
| Escaneada | 9 | 18,7 % → **0,1 %** | 1 → 0 de 31 | 0,96 → 1,00 | 1,03 → 1,08 s | 1,42 → 2,11 s |
| Japonés y chino | 2 | 0 % → 0 % | 0 → 0 de 6 | 1,00 → 1,00 | 0,65 → 0,59 s | 0,85 → 0,65 s |
| Girada, tumbada o recortada | 7 | 53,2 % → **0 %** | 10 → 0 de 28 | 0,29 → 1,00 | 1,17 → 1,95 s | 1,29 → 4,43 s |
| Mixta (texto digital y escaneo) | 3 | 57,2 % → **0 %** | 8 → 0 de 13 | 1,00 → 1,00 | 0,14 → 1,21 s | 0,15 → 2,09 s |

- Ninguna región duplicada en ninguna versión.
- Pico de memoria: 2.350 MB → 2.360 MB.
- El único bloque marcado para revisar fue una tabla escaneada, que se conserva como imagen.
- **Coste**: las páginas giradas y las mixtas tardan más, porque antes se daban por ilegibles o no se reconocían. Una página tumbada hacia el lado menos frecuente necesita varios intentos (4,4 s).
- En CJK se mide por caracteres, no por palabras.

## ¿Hace falta PP-StructureV3?

**No por ahora.** El encargo pedía compararlo si las columnas y las tablas seguían siendo el principal error, y en esta muestra ya no lo son: las columnas salen en orden y con 0 % de error, las tablas digitales tienen un 4,1 % y las escaneadas se conservan como imagen. No se midió ese modelo. Añadirlo supondría otra descarga y más memoria en equipos de 8 GB sin una mejora que se pueda demostrar aquí.

Conviene reabrir la decisión si, con escaneos reales de dominio público, el orden de lectura baja de 0,95 o las tablas escaneadas pasan a ser la queja principal. En ese caso, como descarga opcional verificada.

## Repetir la medición

```bash
git worktree add /tmp/ref b35a2e8
uv run --project engine --extra pdf python scripts/ocr_benchmark.py --json new.json
uv run --project engine --extra pdf python scripts/ocr_benchmark.py --src /tmp/ref/engine/src --json ref.json
```
