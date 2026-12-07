# Vendored browser libraries

Shipped as-is so the UI works with no network and no build step.

| Library | Version | Files | License |
| --- | --- | --- | --- |
| [MapLibre GL JS](https://github.com/maplibre/maplibre-gl-js) | 6.21.0 | `maplibre/maplibre-gl.mjs`, `maplibre/maplibre-gl-worker.mjs`, `maplibre/maplibre-gl.css` | BSD-3-Clause (`maplibre/LICENSE.txt`) |
| [@protomaps/basemaps](https://github.com/protomaps/basemaps) | 5.7.2 | `basemaps/basemaps.js` | BSD-3-Clause (`basemaps/LICENSE.md`) |

Source-map comments were removed; the code is otherwise the npm `dist/` build.
`tests/test_vendor.py` pins these hashes so an accidental edit fails CI.

Map data is © OpenStreetMap contributors (ODbL), served from the
[Protomaps](https://protomaps.com) daily build you download with `mcx maps download`.
