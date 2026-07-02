# DarkDM-PY — Fast HLS Downloader

CLI Python para descargar videos HLS (M3U8) con async downloads paralelos.

## ✨ Características

- ✅ **Async downloads** — 16 workers paralelos por defecto
- ✅ **Progress bar** — tqdm con velocidad en tiempo real
- ✅ **Auto-detect calidad** — selecciona automáticamente la mejor resolución
- ✅ **Reusa capture.js** — flow probado de v1 (85 Mbps baseline)
- ✅ **Simple** — 200 líneas de Python vs 2000+ de Rust

## 📦 Instalación

```bash
cd darkdm-py
sudo ln -sf $(pwd)/darkdm/cli.py /usr/local/bin/darkdm-py
sudo chmod +x /usr/local/bin/darkdm-py
```

## 🚀 Uso

### Básico

```bash
darkdm-py 'https://lamovie.org/peliculas/12-monos-1995/'
```

### Con opciones

```bash
# 8 workers (más lento pero menos agresivo)
darkdm-py <url> -w 8

# Directorio de salida personalizado
darkdm-py <url> -o ~/Videos

# Combinado
darkdm-py <url> -w 16 -o ~/Descargas/Peliculas
```

### Ayuda

```bash
darkdm-py --help
```

## 📊 Performance

**Test**: 12 Monos (1995) — 778 segments

| Workers | Velocidad | Tiempo estimado |
|---------|-----------|-----------------|
| 8       | ~4 it/s   | ~3 min          |
| 16      | ~6-7 it/s | ~2 min          |

**Nota**: vimeos.net actualmente throttling (5-7 Mbps vs 85 Mbps baseline 2026-06-29)

## 🔧 Arquitectura

```
darkdm-py <url>
    ↓
[1] capture.js → encuentra M3U8
    ↓
[2] Download master.m3u8
    ↓
[3] Parse variants → selecciona mejor calidad
    ↓
[4] Async download segments (16 workers)
    ↓
[5] ffmpeg concat → video final
```

## 🆚 vs Rust CLI

| Aspecto          | Python          | Rust            |
|------------------|-----------------|-----------------|
| Compilación      | ❌ No necesita  | ✅ Sí (lento)   |
| Velocidad        | ~6-7 it/s       | ~6-7 it/s       |
| Código           | 200 líneas      | 2000+ líneas    |
| Iteración        | ⚡ Instantánea  | 🐌 Compilar     |
| Dependencias     | pip install     | cargo build     |

**Conclusión**: Python es más fluido para desarrollo rápido, mismo resultado.

## 📝 Dependencias

- Python 3.9+
- aiohttp (async HTTP)
- aiofiles (async file I/O)
- tqdm (progress bars)
- Node.js (para capture.js)

## 🐛 Troubleshooting

### Error: "No stream found"

capture.js no encontró M3U8. Posibles causas:

1. **Timeout muy corto** — el sitio es lento
2. **Cloudflare challenge** — necesita FlareSolverr
3. **Player no soportado** — capture.js solo detecta ciertos players

### Error: "list index out of range"

capture.js devolvió `streams: []` vacío. Verificar:

```bash
node /usr/local/lib/darkdm/capture.js '<url>'
```

### Downloads lentos

vimeos.net actualmente throttling. Soluciones:

1. Usar más workers: `-w 32`
2. Esperar a que CDN mejore
3. Probar otro sitio/mirror

## 📄 Licencia

MIT
