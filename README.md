# Map Search

A search service for Project Nomad that indexes place names, street names, and points of interest from downloaded PMTiles map packages. Provides full-text search with an interactive map viewer.

## What It Does

Map Search reads the vector tile data inside your existing PMTiles map files, extracts all named features (places, roads, POIs, water bodies, landforms), and builds a searchable index. Users can search for any location by name and see results on a map.

**Searchable layers:**
- **Places** — cities, towns, neighborhoods, counties
- **Roads** — streets, highways, routes
- **POIs** — airports, parks, schools, hospitals
- **Water** — rivers, lakes, bays, streams
- **Earth** — mountains, islands, peninsulas

## Changes in this fork

Based on [acrossi/nomad-map-search](https://github.com/acrossi/nomad-map-search). Changed files: `indexer.py`, `server.py`, `Dockerfile`, `requirements.txt`, `README.md`; new: `search.py`, `boundaries.py`, `tests/`, `LICENSE`.

- Street + place search, limited to the municipality using the boundary lines in the map tiles
- Filters for radius and municipality, search on button or Enter
- Faster queries; existing indexes are upgraded without reading the maps again
- Sync and Rebuild keep the old index until the new one is complete
- Index changes from other websites are refused, open CORS access removed, libraries updated
- The map starts at the area covered by the installed maps

Developed with the help of Claude Code.

## Features

- Full-text search with prefix matching (type "Rich" to find "Richmond")
- Street + place search: `Hauptstraße, Köln`, `Hauptstraße Köln` or `Köln Hauptstraße`
- Street results show the town they belong to (`Hauptstraße – Köln`)
- `ß` and `ss` are interchangeable
- Interactive MapLibre GL map with fly-to navigation
- Per-file incremental indexing — only processes new or changed map packages
- Background indexing with live progress tracking
- Sync, rebuild, and cancel controls in the UI
- Results ranked by type (places first) and population
- Proxies map tiles from Project Nomad (no CORS configuration needed)

## Architecture

Map Search runs as a standalone Docker container alongside the Project Nomad stack:

- **Python/FastAPI** backend with background indexing thread
- **SQLite FTS5** for full-text search (no additional database dependencies)
- **Custom PMTiles reader + MVT decoder** (no heavy geo dependencies)
- Mounts the existing PMTiles directory read-only
- Connects to the Project Nomad Docker network to proxy map tiles

## Street + Place Search

- With a comma, the query is read as "what, where". If nothing is found there, the plain search runs.
- Without a comma, the plain search runs first. Only if it finds no street, the query is also split into street and place.
- The place is looked up by exact name, then by prefix, then by population. A city over 100,000 also counts as an exact match for its short name ("Frankfurt").
- Municipalities without a town of the same name (such as Swisttal) are found through their administrative entry, with a radius of 6 km. Hits in villages come before hits in neighbouring towns.
- The search radius (2.5 to 25 km) follows the population. Exact street names come first, then hits in the requested town, then the nearest.
- Segments of the same street are merged in place searches. The plain search still lists them individually.

### Municipality boundaries and filters

The map tiles contain municipality boundaries as unnamed lines. Starting at the place, the enclosed area is determined at search time (nothing is stored in the index). Hits inside it come first, even beyond the usual radius; hits nearby follow. If no plausible closed boundary is found, only the radius applies.

The **Filters** panel offers the type, a fixed radius (sorted by distance) and "Only within the municipality", which is on by default. If there are no hits within the municipality, the surroundings are shown with a note, up to 20 km if necessary. Radius and municipality need a search with a place.

The town shown next to a street is still an estimate based on distance and town size.

### Upgrading an existing index

The additional database indexes are created automatically in the background on first start, without reading the map files again. Plain search keeps working meanwhile. Allow for roughly 50% more disk space for the index plus about the same again temporarily.

## Safe Indexing

Sync and Rebuild work on a separate copy (`map_search.db.new`) and replace the live index only when everything succeeded. Search keeps working meanwhile, and after a cancel, an error or a crash the previous index is still there. This temporarily needs free space of about twice the current index size; the job stops with a message if there is less. An incomplete index is repaired on start.

Requests that change the index are refused when they come from another website.

## Storage Requirements

The search index size scales with the number and size of map packages indexed:

| Scope | PMTiles Size | Index Size | Features |
|-------|-------------|------------|----------|
| 1 state (Virginia) | 446 MB | ~100 MB | ~430,000 |
| 10 states | ~3 GB | ~500 MB | ~3,000,000 |
| All 50 US states | 16 GB | ~2.5 GB | ~15,800,000 |

The index is stored in a Docker volume (`map-search-index`). Indexing all 50 US states takes approximately 45-60 minutes on modest hardware. The index can be deleted and rebuilt at any time from the UI.

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Search UI with map viewer |
| `GET` | `/api/search?q=Richmond&limit=20&layer=places` | Search features. Response has `place` (the place that was recognised, or `null`); results may have `place` and `distance_km` |
| | `...&radius=10&inside=true` | Radius in km (1 to 50) and only hits within the municipality (both off by default in the API). `place.boundary` tells whether a boundary was found, `place.fallback` that nothing was inside and nearby hits are returned instead; results then have `inside` |
| `GET` | `/api/map/bounds` | Area covered by the installed maps |
| `GET` | `/api/index/status` | Indexing status, file counts, progress |
| `POST` | `/api/index/sync` | Index new/changed map packages |
| `POST` | `/api/index/rebuild` | Rebuild the index from scratch, then replace the old one |
| `POST` | `/api/index/cancel` | Cancel running indexing operation |
| `GET` | `/health` | Health check |

## Running Standalone (Development)

```yaml
# docker-compose.yml
services:
  map-search:
    build: .
    container_name: nomad_map_search
    restart: unless-stopped
    ports:
      - "8400:8080"
    volumes:
      - /opt/project-nomad/storage/maps/pmtiles:/data/pmtiles:ro
      - map-search-index:/data/index
    environment:
      - PMTILES_DIR=/data/pmtiles
      - INDEX_DIR=/data/index
      - NOMAD_HOST=nomad_admin:8080
    networks:
      - default
      - nomad_net

volumes:
  map-search-index:

networks:
  nomad_net:
    external: true
    name: project-nomad_default
```

```bash
docker compose build
docker compose up -d
```

Then open `http://localhost:8400` and click **Sync** to begin indexing your map packages.

## Tests

```bash
python -m unittest discover tests
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PMTILES_DIR` | `/data/pmtiles` | Path to directory containing `.pmtiles` files |
| `INDEX_DIR` | `/data/index` | Path to store the SQLite search index |
| `NOMAD_HOST` | `localhost:8080` | Hostname of the Project Nomad admin container |

## Project Nomad Integration

To integrate as a Project Nomad installable service, add the following:

**Service name constant:**
```javascript
MAP_SEARCH: 'nomad_map_search'
```

**Service seeder entry:**
```javascript
{
    service_name: SERVICE_NAMES.MAP_SEARCH,
    friendly_name: 'Map Search',
    powered_by: null,
    display_order: 5,
    description: 'Search for places, streets, and points of interest in your downloaded maps',
    icon: 'IconMapSearch',
    container_image: 'ghcr.io/crosstalk-solutions/project-nomad-map-search:latest',
    source_repo: 'https://github.com/Crosstalk-Solutions/project-nomad-map-search',
    container_command: null,
    container_config: JSON.stringify({
        HostConfig: {
            RestartPolicy: { Name: 'unless-stopped' },
            Binds: [
                `${ServiceSeeder.NOMAD_STORAGE_ABS_PATH}/maps/pmtiles:/data/pmtiles:ro`,
                `${ServiceSeeder.NOMAD_STORAGE_ABS_PATH}/map-search:/data/index`,
            ],
            PortBindings: { '8080/tcp': [{ HostPort: '8400' }] },
        },
        ExposedPorts: { '8080/tcp': {} },
        Env: [
            'PMTILES_DIR=/data/pmtiles',
            'INDEX_DIR=/data/index',
            'NOMAD_HOST=nomad_admin:8080',
        ],
    }),
    ui_location: '8400',
    installed: false,
    installation_status: 'idle',
    is_dependency_service: false,
    depends_on: null,
}
```

## How Indexing Works

1. Reads PMTiles v3 files (Hilbert-curve tile ID encoding)
2. Decodes Mapbox Vector Tile (MVT) protobuf from zoom levels 10-14
3. Extracts features with `name` properties from searchable layers
4. Computes approximate lat/lng coordinates from tile geometry
5. Deduplicates features within each file (by name, layer, kind, and rounded coordinates)
6. Builds SQLite FTS5 full-text search index
7. Builds the indexes for place search and ranking

The indexer tracks each file by name, size, and modification time. On sync, it compares the PMTiles directory against the index and only processes new or changed files.

## License

Apache License 2.0
