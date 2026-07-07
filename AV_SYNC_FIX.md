# Investigation: A/V desync + "hang" on remux (separate audio track)

## Síntomas reportados por el usuario
- Video con audio en español (pista separada, reemplazando el inglés baked-in) tenía
  **"pausas"** durante la reproducción en Jellyfin.
- Al adelantar/retroceder (seek), el audio quedaba **"horriblemente"** desincronizado.

## Contexto técnico
- Sitio: `lamovie.org` (CDN `vimeos.zip`), HLS con audio separado del video:
  - `index-v1-a2.m3u8` → segmentos de video que YA incluyen audio inglés baked-in
    (`seg-N-v1-a2.ts`)
  - `index-a1.m3u8` → segmentos de audio español standalone (`seg-N-a1.ts`)
- `concat_segments()` en `cli.py` arma un M3U8 local por track (`local_video.m3u8`,
  `local_audio.m3u8`) apuntando a los `.ts` ya descargados en disco, y usa el demuxer
  HLS de ffmpeg (`-i local_X.m3u8`) para leerlos y mux-earlos en un solo `.mp4`
  (`-map 0:v:0 -map 1:a:0 -shortest`).

## Pistas falsas descartadas (documentadas para no repetir el error)

### ❌ Teoría 1: "El HLS demuxer alinea por posición de playlist (#EXTINF), no por PTS interno"
Esta fue la justificación original para migrar de `-f concat` al demuxer HLS. **Es
parcialmente incorrecta**: el demuxer SÍ usa el PTS real de los paquetes de cada
segmento para mantener continuidad, no solo el `#EXTINF` declarado.

### ❌ Teoría 2: "Los segmentos de audio duran 9.38s pero el playlist dice 10.000s → gap de 620ms cada 10s"
Basada en el campo `duration` de `ffprobe -show_streams` para el audio-only TS
(`duration=9.380856`). **Es un bug de reporte de ffprobe para TS de solo-audio**, no
refleja el contenido real. Verificado extrayendo el PTS de CADA paquete AAC:
- 431 frames por segmento, PTS continuo de principio a fin del segmento: **9.985s reales**
  (no 9.38s), casi calzando con el video (10.000s, offset de ~22ms).
- Frontera entre segmentos (seg-N fin vs seg-N+1 inicio) muestreada en 99 puntos:
  gap = **0.02322s exactos** (= 1 frame AAC, 1024/44100Hz) en el 100% de los casos.
  Cero drift, cero gaps reales.
- Confirmado a escala completa (686 segmentos, 114 min): video y audio difieren
  **17ms** en su duración total. El approach de HLS demuxer con `#EXTINF:10.000`
  hardcodeado **sí produce sync perfecto** — la teoría del gap de 620ms era falsa.

## Root cause real (confirmada con `ffmpeg -loglevel verbose`)

El M3U8 local generado por `write_local_m3u8()` (en `concat_segments()`) **nunca
incluía `#EXT-X-ENDLIST`**:

```
#EXTM3U
#EXT-X-VERSION:3
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-TARGETDURATION:10
#EXTINF:10.000,
/path/seg-1-v1-a2.ts
...
#EXTINF:10.000,
/path/seg-686-v1-a2.ts
        ← faltaba #EXT-X-ENDLIST aquí
```

Sin `#EXT-X-ENDLIST`, el demuxer HLS de ffmpeg **trata el playlist como un stream
EN VIVO** (aunque tenga `#EXT-X-PLAYLIST-TYPE:VOD`) y, tras consumir el buffer
inicial, se queda **re-sondeando el archivo `.m3u8` completo cada ~5s esperando
segmentos nuevos** que nunca van a aparecer. El log verbose lo muestra explícitamente:

```
[in#0/hls] Skip ('#EXT-X-VERSION:3')
[AVIOContext] Statistics: 89440 bytes read, 0 seeks     ← re-lee el M3U8 entero
... (se repite cada ~5s, para siempre)
```

Esto reproduce **exactamente** de forma determinística: el proceso siempre se
congelaba en el mismo frame (`frame=1724`, t≈28.7s, ~segmento 3), sin importar:
- si era `-map` dual (video+audio) o un solo input,
- si tenía `-movflags +faststart` o no,
- reinicios del proceso (siempre el mismo punto exacto).

CPU al momento del "hang": **0.3%** (proceso realmente inactivo, bloqueado en
`__futex_wait`, no lento ni con carga).

Esto explica el síntoma de "pausas": el remux **nunca terminaba** — el proceso de
merge quedaba trabado para siempre, dejando el `.mp4` incompleto/corrupto o
directamente sin generar.

## Bug secundario: falta `-movflags +faststart`

Aunque el remux hubiera terminado, el `moov` atom (índice del MP4) quedaba al
**final** de un archivo de 1.6GB (`mdat` empieza en el byte 40, `moov` no aparece
en los primeros 50MB). Para reproducción vía HTTP (Jellyfin), esto obliga al
servidor a leer/estimar sin índice disponible al inicio → explica el "desface
horrible al adelantar" (seek por posición de byte estimada, que falla porque
video y audio tienen bitrates muy distintos).

## Fix aplicado (`darkdm/cli.py`, función `concat_segments` / `write_local_m3u8`)

1. Agregar `#EXT-X-ENDLIST` al final de cada M3U8 local generado.
2. Agregar `-movflags +faststart` a ambos comandos ffmpeg de remux (con audio
   separado y sin audio separado).

```python
lines.append("#EXT-X-ENDLIST")
...
subprocess.run([
    "ffmpeg", "-y", "-loglevel", "error", "-stats",
    "-i", str(m3u8_video), "-i", str(m3u8_audio),
    "-c", "copy", "-map", "0:v:0", "-map", "1:a:0",
    "-shortest",
    "-movflags", "+faststart",
    str(temp_out),
], check=True)
```

## Verificación

Comando que colgaba indefinidamente (varios intentos, siempre el mismo punto)
completó tras el fix en **3.5 segundos** para 686 segmentos.

Test end-to-end completo (`darkdm-py <url> -o ...`), película real de 114 min:

| Métrica | Resultado |
|---|---|
| faststart | ✅ `moov` (11.4MB) antes de `mdat` |
| Video span (packet-level) | 6838.7167s |
| Audio span (packet-level) | 6838.7178s |
| **Diff A/V** | **1.2 ms** en 114 minutos |
| Gaps anómalos | 2 de 294,519 paquetes (ambos redondeo, no reales) |
| Segmentos faltantes | 2/686 audio (<0.3%, bajo el umbral de auto-concat) |

## Lección aprendida (bug #1)
Cuando ffmpeg parece "colgarse" o "ir muy lento" en un demuxer HLS sobre archivos
locales completos, **sospechar primero de `#EXT-X-ENDLIST` faltante** antes de
teorizar sobre PTS/timestamps — el síntoma (congelado en un frame fijo, CPU
~0%, siempre el mismo punto) es indistinguible de un problema de sync a simple
vista, pero el log `-loglevel verbose` lo delata de inmediato (relectura
periódica del propio archivo `.m3u8`).

---

## Bug #2 (encontrado DESPUÉS del fix de arriba): desync permanente a partir de un punto

### Síntoma
Usuario reportó: "del min 1:27 perdió la sync" — el archivo sonaba perfecto
hasta cierto punto, y desde ahí quedaba desincronizado el resto de la
película (no era un problema puntual, era permanente desde ese punto en
adelante).

### Root cause
`write_local_m3u8()` construye el M3U8 de video y el de audio **de forma
independiente**: recorre `seg_list`, y si el archivo `.ts` no existe en disco,
simplemente lo **omite** de la lista (no inserta ningún marcador de hueco).

El problema: ffmpeg's HLS demuxer empareja video y audio **por POSICIÓN en la
playlist**, no por número de segmento. Si el segmento de audio N falta pero
el de video N existe:

```
video M3U8:  seg-1, seg-2, seg-3, seg-4, seg-5, seg-6, seg-7, ...
audio M3U8:  seg-1, seg-2, seg-3, seg-4,        seg-6, seg-7, ...  (falta el 5)
                                          ↑
                              posición 5 del audio M3U8 = contenido real de seg-6
```

A partir de ahí, la posición N del audio M3U8 corresponde al contenido real
del segmento N+1 (o más, si faltan varios) — el audio queda **permanentemente
adelantado** ~10s por cada segmento faltante en un solo lado, sin volver a
alinearse jamás.

**Por qué no se detectaba en los chequeos anteriores**: el PTS interno de
CADA track por separado sigue siendo perfectamente continuo (el demuxer solo
concatena lo que está en la lista, sin insertar gaps de tiempo) — el chequeo
de "gaps anómalos en el PTS" no ve nada raro. Solo se nota comparando el
CONTENIDO real contra el tiempo real, o —como en este caso— escuchando la
película.

### Verificación del mecanismo (test controlado)
Video con 10 segmentos completos, audio con 9 (falta el seg-5):
- El contenido real del seg-6 (que pertenece a t=50s) apareció sonando en
  t=40s del output.
- PTS interno del audio: sin gaps anómalos (parecía perfecto).
- Esto confirma: el desync es por **desalineación posicional**, no por un
  gap de tiempo detectable con PTS.

### Fix aplicado (`concat_segments()`, antes de llamar a `write_local_m3u8`)
Calcular la **intersección** de números de segmento presentes en disco para
video Y audio, y filtrar ambas listas a esa intersección antes de armar los
M3U8. Un segmento faltante en cualquiera de los dos lados se descarta de
**ambos**, así video y audio saltan el mismo hueco juntos (queda un pequeño
"salto" de contenido de ~10s en ese punto, pero el sync se mantiene perfecto
antes y después):

```python
def seg_number(seg: str) -> int | None:
    m = re.search(r"seg-(\d+)-", Path(seg.split("?")[0]).name)
    return int(m.group(1)) if m else None

video_present = {n for s in segments if (n := seg_number(s)) is not None
                  and (seg_dir / Path(s.split("?")[0]).name).exists()}
audio_present = {n for s in audio_segments if (n := seg_number(s)) is not None
                  and (audio_seg_dir / Path(s.split("?")[0]).name).exists()}
common = video_present & audio_present

segments_aligned = [s for s in segments if seg_number(s) in common]
audio_segments_aligned = [s for s in audio_segments if seg_number(s) in common]
```

### Verificación final
Test a escala real (caché con 3 segmentos de video y 4 de audio faltantes,
distintos entre sí — 7 números distintos en total):

| Métrica | Sin alinear (bug) | Con alineación (fix) |
|---|---|---|
| Comportamiento | Desync permanente creciente desde el 1er hueco | 2 saltos limpios de 10.0078s c/u |
| Diff A/V total (113 min) | (no medido — sería ~70s+ acumulado) | **51ms** |

Re-corrida contra el sitio real con caché casi completa (685/686, 1 segmento
de video sin par en audio): mensaje `⚠️ Aligning tracks: dropping 1 video-only
+ 0 audio-only segment(s)`, output final con **27ms** de diff A/V en 114 min,
0 gaps anómalos en el resto del archivo.

## Lección aprendida (bug #2)
Cuando se arman playlists locales separadas para video y audio a partir de
archivos ya descargados, **nunca asumir que "faltante = simplemente se
omite"** — si el emparejamiento final es por posición (como hace el demuxer
HLS), un hueco de un solo lado desalinea todo lo que viene después de forma
permanente y silenciosa (el PTS interno de cada track sigue viéndose
perfecto). Siempre alinear por **identificador de segmento** (número), no por
índice de lista, antes de construir cualquier playlist que vaya a mux-earse
con otra.
