# TerraMod SPEC

## Purpose
This document defines the core performance philosophy for editing very large DEM datasets with localized terrain modifications (for example small dams, levees, channels, or earthworks).

The goal is to keep TerraMod interactive and scalable by avoiding full-raster reads/writes during iterative edits.

## Core Philosophy
1. Treat the original DEM as immutable base data.
2. Perform edits only inside local Areas Of Interest (AOIs).
3. Store modifications as small delta/patch rasters, not full rewritten DEMs.
4. Compose results virtually for visualization and iterative design.
5. Materialize a full DEM only when exporting final deliverables.

## Performance Principles

### 1) Minimize I/O First
- I/O is the main bottleneck for large rasters.
- Always read/write by windows/blocks limited to AOI extents.
- Never load full DEM arrays for local edits.

### 2) Use COG/Tiled Rasters
- Prefer Cloud Optimized GeoTIFF (COG) or tiled GeoTIFF for base DEM.
- Build overviews for fast display/zoom operations.
- Keep internal tiling and compression optimized for partial access.

### 3) Local Edit Pipeline
For each user edit:
1. Build AOI = geometry bounding box + safety buffer.
2. Snap AOI window to DEM pixel grid.
3. Read only AOI pixels.
4. Apply terrain transform locally.
5. Save patch raster and optional mask raster.
6. Register patch in project composition stack.

### 4) Per-Segment Spatial Culling for Line-Based Tools
Line-based algorithms (channels, embankments, roads, etc.) iterate over polyline segments to compute nearest-point-on-line distances for every AOI pixel. Without culling, each segment operates on the **entire AOI array**, which becomes the dominant bottleneck on large rasters.

**Required pattern:**
1. Before the segment loop, compute `max_reach` — the maximum perpendicular distance any pixel can be affected, derived from half-width + worst-case height × largest slope ratio. Add a 10% safety margin.
2. Build 1-D sorted coordinate arrays `px_x` (ascending) and `px_y_neg = -px_y` (ascending, since `px_y` is north-to-south descending).
3. For each segment, compute a bounding box expanded by `max_reach` and use `np.searchsorted` on the 1-D arrays to find the row/column index range that falls inside.
4. Operate only on the resulting subset: compute `t`, `perp`, `station`, `cross` on sub-arrays sized `(nr, nc)` instead of `(ny, nx)`.
5. Update the full tracking arrays (`min_perp`, `min_station`, `min_side`) via named slice views (e.g., `sub_perp = min_perp[r0:r1, c0:c1]`).
6. Check `feedback.isCanceled()` each iteration and report progress via `feedback.setProgress()`.

**Do not** allocate full `(ny, nx)` 2-D coordinate grids (`X`, `Y`). Use 1-D `px_x` / `px_y` arrays and broadcast inside each segment's subset.

This reduces per-segment work from O(ny × nx) to O(nr × nc) where nr, nc are proportional to segment length + 2 × max_reach, typically orders of magnitude smaller than the full AOI.

### 4) Compose, Do Not Rewrite
- Use virtual composition (e.g., VRT concept) to combine base + patches.
- Computation model examples:
  - final = base + sum(delta_patches)
  - final = where(mask, patched_values, base)
- Keep patch layers ordered and metadata-driven.

### 5) Deterministic Alignment
- All patches must match base DEM CRS and resolution.
- Pixel origin and grid alignment must be consistent.
- Avoid repeated resampling to prevent drift artifacts.

### 6) Two Modes of Output
- Interactive mode: virtual composed DEM for fast iteration.
- Export mode: optional baked full DEM output for downstream tools.

## Data Model Recommendations
- Base DEM: read-only raster path and metadata.
- Patch catalog: table/list with
  - patch id
  - edit type
  - source geometry id
  - raster path
  - mask path (optional)
  - timestamp
  - z-priority/order
- Session state: active patch stack and visibility toggles.

## Dam/Floodplain-Specific Guidance
- Represent engineering features as vectors first.
- Rasterize only within AOI.
- Apply local elevation rules:
  - crest elevation constraints
  - side-slope transition rules
  - tie-in/blending at boundaries
- Keep hydrologic/hydraulic recomputation optional and staged.

## What To Avoid
- Full DEM rewrites after every edit.
- Global raster algebra when edit footprint is small.
- Using display overviews as final engineering analysis resolution.
- Unaligned patch grids that require repeated reprojection.

## Suggested TerraMod Tool Roadmap
1. Load Base DEM
2. Create/Edit Patch (AOI-based)
3. Compose DEM (base + patch stack)
4. Validate Alignment/Resolution
5. Bake Final DEM (export only)

## LLM Workflow Requirements
Future code generation and automation agents should:
1. Prioritize AOI windowed processing APIs.
2. Preserve immutable base DEM + patch architecture.
3. Avoid introducing full-raster operations in interactive tools.
4. Keep composition reversible and auditable.
5. Add clear metadata for every generated patch artifact.
6. Before implementing any QGIS, raster, or DEM-processing feature, explicitly consult the official APIs and align the implementation with them.

### Mandatory API References
Any future LLM workflow working on TerraMod must read and follow these official references before proposing or generating code related to raster access, DEM processing, layer handling, geoprocessing, or export logic:

- **GDAL API**: https://gdal.org/en/stable/api/index.html
- **QGIS PyQGIS API**: https://qgis.org/pyqgis/master/

### Enforcement Rule for Future LLM Sessions
- Do not invent API names, classes, signatures, or capabilities when working with GDAL or QGIS.
- Verify relevant classes/functions against the official GDAL and PyQGIS documentation first.
- If an implementation depends on raster windowing, VRT composition, geotransforms, providers, processing algorithms, or layer IO, the LLM must consult the official documentation before coding.
- When uncertain, prefer documented API behavior over assumptions.

## Success Criteria
- Edits on large DEMs remain interactive.
- Memory usage scales with AOI size, not full raster size.
- Exported outputs are reproducible from base + patch history.
- Users can iterate quickly on many small modifications.
