TerraMod - Terrain Modification Plugin for QGIS
================================================

TerraMod is a QGIS Processing plugin for editing Digital Elevation Models
(DEMs) to represent civil engineering earthworks such as channels, embankments,
levees, and graded platforms. It is designed around a patch-based workflow:
edits are applied only inside local Areas of Interest (AOIs) and stored as
small delta rasters, keeping the original DEM immutable and allowing fast,
iterative design without full-raster rewrites.

Author: Lucas Glasner <lgvivanco96@gmail.com>
License: See LICENSE
QGIS minimum version: 3.0
Dependencies: GDAL (with Python bindings), NumPy


Overview
--------
The plugin exposes a set of Processing algorithms grouped into two categories:

Tools
  - Dig Channel
      Lowers the terrain along a user-defined line to create an open trapezoidal
      channel. The bed elevation profile is defined by a breakpoint table of
      (distance along line, elevation) pairs that are linearly interpolated;
      side slopes (H:V) are specified independently for each bank.

  - Dig Channel (Slope)
      Like Dig Channel, but derives the channel invert elevation from a
      user-supplied longitudinal slope rather than a fixed depth, allowing
      hydraulically consistent channel profiles.

  - Fill High Ground
      Raises the terrain along a line to form a trapezoidal embankment
      (e.g. a levee or dam). Crest elevation is defined by a breakpoint
      table and interpolated linearly along the alignment. Only genuine
      filling is applied; pixels already above the embankment surface are
      left unchanged.

  - Platform (Polygon)
      Grades the terrain inside a polygon to a flat elevation, representing
      a cut/fill platform or pad.

  - Platform (Point)
      Convenience wrapper around Platform (Polygon): buffers a point layer by
      a user-specified distance (with configurable end cap and join style) and
      then runs the full platform creation on the resulting polygon.

Misc
  - Burn Modifications
      Composites a set of patch rasters produced by the Tools algorithms
      onto the base DEM and writes a single output raster, materialising
      the full edited surface for export or downstream analysis.

  - Linear Referencing Marks
      Generates station marks along a line feature at a fixed interval or a
      total count (always including marks at the start and end of the line).
      Useful for annotating alignment drawings and cross-section positions.

  - Load Toy Data
      Loads all supported raster and vector files from a selected bundled
      dataset (Coarse or Detailed) into the current QGIS project for quick
      testing and demonstration.


Design Philosophy
-----------------
- The base DEM is treated as read-only.
- Every edit produces a small patch raster covering only the affected AOI.
- Patches are composed onto the base DEM virtually for interactive review
  and only baked into a full raster at export time (Burn Modifications).
- All patches are pixel-aligned to the base DEM to prevent resampling drift.
- Processing is windowed to the AOI extent to keep large-raster editing fast.

See SPEC.md for the full design specification and performance principles.


Installation
------------
1. Copy the terra_mod/ directory into your QGIS Python plugins folder:
     Windows : %APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\
     Linux   : ~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/
     macOS   : ~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/

2. Compile the Qt resource file:
     pyrcc5 -o resources.py resources.qrc

3. Enable the plugin in QGIS: Plugins > Manage and Install Plugins > TerraMod.

4. The TerraMod algorithms appear in the Processing Toolbox under "TerraMod".


Development
-----------
Run the test suite:
  make test

Recompile UI and resource files after changes:
  make

The Makefile requires GNU make. See pb_tool.cfg for pb_tool-based deployment.
