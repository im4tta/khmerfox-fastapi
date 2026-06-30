# khmerfox-fastapi

FastAPI port of [khmerfox](https://github.com/im4tta/khmerfox).

## Setup

```bash
uv sync
uv run fastapi dev
```

## Structure

- `khmerfox_fastapi/` — FastAPI app, templates, static files
- `khmerfox` (GitHub dep) — scraping core: Config, GmapsScraper, export_places

## API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Dashboard UI |
| POST | `/scrape` | Start scrape (ScrapeRequest JSON) |
| POST | `/stop` | Signal stop |
| GET | `/status` | Status + logs |
| GET | `/results` | List exported files |
| GET | `/places-data` | Raw data for map |
| GET | `/download/{name}` | Download file |

## Notes

- `khmerfox` installed from `git+https://github.com/im4tta/khmerfox.git` — change to PyPI pin when published
- Camoufox browser binaries needed at runtime
- Output files in `data/` — ephemeral on cloud, use S3 for persistence
- Deploy: `fastapi deploy` (entrypoint set in pyproject.toml)
