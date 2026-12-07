# Architecture (v0.2.0)

The service runs as one self-contained Python container with a layered, modular architecture:

```mermaid
flowchart TB
    CLI["cli.py (serve / doctor / inspect)"] --> Web["web/app.py (FastAPI + UI + Metrics)"]
    Web --> Config["config.py (mtime-cached YAML SSOT)"]
    Web --> State["state.py (SQLite WAL + schema migrations)"]
    Web --> Worker["pipeline/worker.py (Orchestrator + Disk Guard)"]
    Worker --> Watcher["pipeline/inotify.py + scanner.py (inotify + FTP backoff)"]
    Watcher --> Integrity["media/integrity.py (64-bit MP4 & JPEG gate)"]
    Worker --> Processor["pipeline/processor.py (Bounded Concurrency)"]
    Processor --> FastMeta["media/metadata.py (Sony XML / MP4 mvhd / JPEG EXIF)"]
    FastMeta -.fallback.-> ExifPool["media/exiftool.py (stay_open Pool + LargeFileSupport=1)"]
    Processor --> Live["livephoto/converter.py (VAAPI + Parallel Marks + Fallback)"]
    Live --> MovMeta["livephoto/maker_note.py + mov_metadata.py"]
    Processor --> Publish["pipeline/retention.py (Atomic / Cross-FS Safe Move)"]
    Processor --> Hooks["pipeline/hooks.py (after_publish / on_failure / Webhook)"]
```

## Key Design Guarantees

1. **Zero-subprocess fast path for regular media**: Sony MP4 (`NonRealTimeMeta`), generic MP4/MOV (`moov/mvhd`), and JPEG (`APP1 EXIF`) extract capture timestamps in pure Python (~0.2–1ms), falling back to a stay-open `ExifToolPool` with `-api LargeFileSupport=1` and `-api QuickTimeUTC=1`.
2. **Hardware-accelerated parallel Live Photo pipeline**: Probes Intel VAAPI (`/dev/dri/renderD128`) at startup with automatic transparent fallback to `libx264` on unsupported streams, runs multiple Shot Marks concurrently, validates tags in one batched persistent ExifTool call, and preserves byte-exact Apple AVFoundation `MakerNote` + `mebx` `still-image-time` compatibility.
3. **FTP transfer integrity gate & zero silent loss**: Inspects 64-bit MP4 box structure (`ftyp` + non-truncated `mdat` + complete `moov`) and JPEG SOI/EOI before consumption. Incomplete uploads wait with exponential backoff instead of permanently failing on Wi-Fi stalls. Persistent stuck-file diagnostics are surfaced in Web UI and `/health` and never overwritten by subsequent successful jobs.
4. **Crash safety**: Cleans orphan `shotmark-*` staging directories on startup, rolls back partially published Live Photo pairs on error, handles cross-filesystem moves safely, guards against low disk space, and terminates active child subprocesses cleanly on shutdown.
