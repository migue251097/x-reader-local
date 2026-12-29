# X Reader Local

Lector propio de contenido público de X: una publicación individual, el hilo de su autor y las respuestas de su conversación, mediante endpoints públicos documentados, más un parser local de HTML guardado manualmente. No usa X Developer API, claves, sesiones ni cookies; tampoco descarga páginas HTML completas ni automatiza el sitio. Funciona con Python 3.10+ y solo biblioteca estándar.

## Qué hace

- `scripts/read_post.py`: lee una publicación individual mediante la API pública documentada de FxEmbed; si no está disponible por una causa contemplada, prueba el endpoint oEmbed público de X. El resultado oEmbed es parcial (texto posiblemente truncado, sin fecha, métricas ni medios) y se identifica con `source: "x_oembed"` y `partial: true`. Una redirección 3xx o una estructura malformada de FxEmbed son errores explícitos y no activan el fallback.
- `scripts/read_thread.py`: lee el hilo público de una publicación mediante el endpoint de hilos de FxEmbed, con una única GET sin redirecciones ni reintentos y sin autenticación. Incluye la raíz y solo las publicaciones del mismo autor conectadas verificablemente a la cadena por `replying_to.status`; la coincidencia de autor no alcanza. Excluye y cuenta por separado respuestas de otros autores, publicaciones del autor fuera de la cadena, publicaciones del autor sin relación verificable, duplicados y elementos malformados omitidos. Conserva el orden recibido.
- `scripts/read_replies.py`: lee la conversación de una publicación mediante el endpoint de conversación de FxEmbed, con una única GET sin redirecciones ni reintentos y sin autenticación. La raíz va separada en `status` y todos los elementos de `replies` se conservan en orden en la lista plana `items`, deduplicados por ID y clasificados (`author_thread_continuation`, `direct_reply`, `nested_reply`, `unresolved`) con `position`, `parent_id` y `parent_in_response`.
- `scripts/xreader.py`: parser local que detecta bloques de publicaciones presentes en HTML guardado manualmente, sin acceder a Internet. Es la única herramienta con salida Markdown; los tres lectores devuelven JSON (`--json`) o texto humano.

## Qué no hace

No descarga páginas HTML de X, no consulta GraphQL interno, no gestiona sesiones ni cookies, no extrae tokens, no realiza búsquedas, no pagina timelines ni conversaciones y no intenta sortear bloqueos, CAPTCHA ni controles de acceso. No hay garantía de acceso ilimitado a X: la disponibilidad y los campos devueltos dependen de cada proveedor. Las respuestas de otros usuarios nunca se presentan como parte del hilo del autor, y el parser HTML local solo procesa archivos que el usuario aporta.

## Arquitectura y fuentes públicas

Los tres lectores comparten el parser de referencias y la normalización de publicaciones de `read_post.py`; `read_thread.py` y `read_replies.py` son módulos independientes que reutilizan esa base. El transporte de los tres es sin autenticación, sin redirecciones (un 3xx es error explícito y nunca se consulta `Location`), sin reintentos, con timeout por defecto de 15 segundos y límite de respuesta de 5 MiB.

- Publicación individual: `GET https://api.fxtwitter.com/2/status/{id}` (FxEmbed, respuesta estructurada). Fallback: `GET https://publish.x.com/oembed?url=...` (oEmbed público de X, menor detalle).
- Hilo: `GET https://api.fxtwitter.com/2/thread/{id}` (publicación en `status` y lista `thread` con la misma estructura por publicación).
- Conversación: `GET https://api.fxtwitter.com/2/conversation/{id}` (raíz en `status`, lista plana `replies` que mezcla continuaciones del hilo, respuestas directas y sub-conversaciones reconstruibles por `replying_to.status`, y cursor opaco en `cursor.bottom` cuando viene).

Se consumen las interfaces públicas documentadas, no el código de los proyectos analizados como referencia. Los endpoints difieren en qué entregan: el de hilo trae la cadena del autor, el de conversación mezcla hilo, respuestas y sub-conversaciones, y oEmbed solo una representación parcial de una publicación.

## Limitaciones y completitud

- `partial` indica incompletitud por causa conocida: en `read_post.py`, que el resultado proviene del fallback oEmbed; en `read_thread.py`, que el procesamiento de lo recibido tuvo omisiones, exclusiones o reparaciones.
- `integrity` (`complete`/`partial`, solo en hilos) resume ese procesamiento. `integrity: complete` solo significa que los elementos recibidos se normalizaron sin problemas; no garantiza que el proveedor devuelva siempre el hilo entero.
- `completeness` (hilo y conversación) es siempre `"unknown"`: no se verificó que FxEmbed entregue absolutamente todo. El cursor `cursor.bottom`, cuando viene, se conserva en `pagination` como valor opaco no interpretable con `has_more: null` y `next_page_supported: false`; la paginación no está implementada, ni la presencia ni la ausencia del cursor demuestran completitud, y su valor completo solo aparece en la salida JSON, nunca en la salida humana del CLI, advertencias ni errores.
- En la conversación, `status.metrics.replies` no equivale necesariamente a `count` ni a `received_count`. Las métricas y demás datos dinámicos pueden cambiar entre consultas.
- Una estructura malformada del proveedor produce un error explícito que nombra el campo defectuoso, sin datos inventados; en hilos, un elemento malformado dentro de la cadena se omite con aviso y la raíz malformada es error.

## Uso

Leer una publicación individual (URL o ID):

```bash
python3 scripts/read_post.py 'https://x.com/usuario/status/1234567890' --json
```

`--lang IDIOMA` existe solo en `read_post.py` (traducción inline si FxEmbed la ofrece). Los tres lectores aceptan `--timeout SEGUNDOS` y `--json`; sin `--json` imprimen texto humano. La referencia debe ser un ID numérico o una URL exacta `https://x.com/{usuario}/status/{id}` en un host permitido, sin segmentos adicionales.

Leer el hilo público de una publicación (URL o ID):

```bash
python3 scripts/read_thread.py 'https://x.com/usuario/status/1234567890' --json
```

El resultado es un sobre con `source`, `partial`, `integrity`, `count`, `requested_post_included`, contadores (`duplicates_removed`, `excluded_other_authors`, `excluded_outside_chain`, `excluded_unverifiable`, `skipped_posts`), `warnings`, `pagination`, `completeness: "unknown"` y `posts[]` con el esquema de publicación de `read_post.py`.

Leer las respuestas de una publicación (URL o ID):

```bash
python3 scripts/read_replies.py 'https://x.com/usuario/status/1234567890' --json
```

El resultado trae `status` (raíz normalizada), `items[]` en el orden del endpoint con el esquema de publicación más `replying_to`, `position`, `parent_id`, `parent_in_response` y `kind`, además de `count`, `received_count`, `summary` por clasificación, `duplicates_removed`, `pagination`, `completeness: "unknown"` y `warnings`.

Procesar un HTML guardado manualmente:

```bash
python3 scripts/xreader.py fixtures/example_saved_page.html --format json
python3 scripts/xreader.py fixtures/example_saved_page.html --format markdown
```

Para procesar una página real: abrila vos en el navegador y guardala como HTML. Adjuntá el archivo guardado a Muse y pedile que ejecute esta skill. La salida depende de qué contenido quedó realmente incluido en el HTML; una página guardada antes de que cargue el timeline puede contener muy poco.

## Pruebas y fixtures

```bash
python3 -m unittest discover -s tests -v
```

La suite incluye **119 pruebas** automatizadas, todas offline con fixtures locales y fetchers simulados, sin consultas reales: parser HTML (3), publicación individual (30: referencias estrictas, normalización FxEmbed y oEmbed, estructuras malformadas, URLs validadas y transporte sin redirecciones ni reintentos), conversación (26: clasificación —incluida identidad de autor no verificable—, relaciones, orden, deduplicación, raíz separada, cursor opaco solo en JSON y transporte de una única GET) e hilo (35: cadena verificada por `replying_to.status`, exclusiones dentro y fuera de la cadena, relaciones no verificables, contadores coherentes, completitud desconocida, cursor, malformados, fixtures identificadas y transporte heredado). Las pruebas no demuestran disponibilidad permanente del proveedor ni completitud de sus respuestas.

Fixtures:

- `fixtures/fxembed_real_post_shape.json`: forma reducida de la respuesta real de FxEmbed para la publicación `2137730328710295827`, para probar la normalización sin repetir llamadas externas.
- `fixtures/x_oembed_real_response.json`: respuesta real de X oEmbed para la misma publicación; no trae campo `title` y su `html` trunca el texto.
- `fixtures/fxembed_thread_shape.json`: fixture sintética identificada dentro de su propio JSON con la clave `_fixture` (`type: "synthetic"`): la estructura y la raíz toman como referencia una respuesta real, pero las continuaciones fueron construidas para probar orden, deduplicación, cadena y filtrado sin red.
- `fixtures/fxembed_conversation_synthetic.json`: fixture sintética claramente identificada como tal en su clave `_fixture` (IDs, autores, textos y cursor inventados; no es una respuesta real de FxEmbed).
- `fixtures/example_saved_page.html`: HTML sintético de ejemplo para el parser local, identificado con un comentario al inicio del archivo. Las fixtures reales (`fxembed_real_post_shape.json`, `x_oembed_real_response.json`) no llevan marca de sintéticas.

## Decisiones de arquitectura tomadas tras estudiar proyectos públicos

Se estudiaron como referencias arquitectónicas (no como dependencias ni código fuente integrado):

- `nirholas/XActions`: separación entre cliente, descubrimiento de estructura y capa de extracción. No se reprodujeron sus peticiones a endpoints internos, gestión de sesión ni mecanismos de firma.
- `ythx-101/x-tweet-fetcher`: adaptadores, esquema de salida común y errores explícitos. `read_post.py` aplica esa separación con dos fuentes públicas documentadas.
- `JustAnotherArchivist/snscrape`: extractores separados y normalización por plataforma. Aquí se implementó un parser propio con `HTMLParser`.
- `1220moritz/reverse-twitter-scraper` y `LXGIC-Studios/xfetch`: se identificó su dependencia de cookies/sesiones; esas técnicas no se incorporaron.

## Licencia y procedencia

Código nuevo escrito para este proyecto. No se copiaron archivos ni fragmentos de los repositorios examinados. El HTML procesado sigue sujeto a los derechos y condiciones aplicables a su contenido.
