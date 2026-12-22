# -*- coding: utf-8 -*-


import numpy as np

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterMatrix,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessing,
)

try:
    from osgeo import gdal
    gdal.UseExceptions()
except ImportError as e:
    raise ImportError(
        'GDAL Python bindings are required for CutFillAlongLineAlgorithm.'
    ) from e

from .aoi import bbox_to_window, grow_aoi, read_window  # noqa: E402
from .raster_output import write_output  # noqa: E402
from .segments import (  # noqa: E402
    build_segments, get_line_parts, nearest_on_segments,
)


class CutFillAlongLineAlgorithm(QgsProcessingAlgorithm):
    """
    Cuts and/or fills the terrain to form a trapezoidal cross-section along
    a user-defined line — suitable for roads, channels, or any linear
    feature that may need both excavation and embankment.

    The grade elevation profile is defined by a user-supplied table of
    (distance along line, elevation) breakpoints.  Between breakpoints the
    grade elevation is linearly interpolated; beyond the last breakpoint the
    end elevation is held constant.

    Both cut and fill are performed:
      - Where the designed surface is below the existing terrain the terrain
        is lowered (cut).
      - Where the designed surface is above the existing terrain the terrain
        is raised (fill).

    Cross-section at any station along the line (looking downstream):

        CUT side                                            FILL side
                     ___________________________________
        terrain ╲   |                                   |   ╱ terrain
                 ╲  |  left slope        line width     |  ╱  right slope
                  ╲ |                                   | ╱
                   ╲|___________________________________|╱
                                                          ╲───── terrain

                             ↕ z_grade = interpolated from profile table

    Left and right are defined relative to the flow direction (start → end of
    line, i.e. as drawn by the user).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_LINE = 'INPUT_LINE'
    LINE_WIDTH = 'LINE_WIDTH'
    CUT_SLOPE_LEFT = 'CUT_SLOPE_LEFT'
    CUT_SLOPE_RIGHT = 'CUT_SLOPE_RIGHT'
    FILL_SLOPE_LEFT = 'FILL_SLOPE_LEFT'
    FILL_SLOPE_RIGHT = 'FILL_SLOPE_RIGHT'
    PROFILE_TABLE = 'PROFILE_TABLE'
    FLAT_ENDS = 'FLAT_ENDS'
    PATCH_ONLY = 'PATCH_ONLY'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    _PROFILE_HEADERS = ['Distance (m)', 'Elevation (m)']

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('CutFillAlongLineAlgorithm', string)

    def name(self):
        return 'cut_fill_along_line'

    def displayName(self):
        return self.tr('Cut/Fill Along Line')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Cuts and/or fills the terrain to form a trapezoidal '
            'cross-section along a line using a user-defined grade '
            'elevation profile.\n\n'
            'The profile table defines breakpoints as '
            '(distance along line, elevation) pairs.  The grade elevation '
            'between breakpoints is linearly interpolated.  Distance 0 '
            'corresponds to the start vertex of the line.\n\n'
            'Both cut and fill are performed — wherever the designed '
            'surface is below the terrain the terrain is lowered (cut), '
            'and wherever the designed surface is above the terrain the '
            'terrain is raised (fill).\n\n'
            'Line width is the flat top/bottom width of the cross-section '
            'in CRS units.\n\n'
            'Four slopes are provided, expressed as H:V ratios '
            '(e.g. 2 means 2 m horizontal per 1 m vertical).  '
            'Left and right are defined looking downstream (from the line '
            'start toward the line end).  Cut slopes apply where the '
            'terrain is above the grade (excavation); fill slopes apply '
            'where the terrain is below the grade (embankment).\n\n'
            'By default the cross-section also wraps around both ends of the '
            'line.  Enable "Stop at the line ends" to finish it exactly '
            'there with a vertical face, for example to join another '
            'structure.\n\n'
            'The output is a patch raster covering only the modified AOI, '
            'or a full modified DEM depending on the Export patch only flag.'
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_DEM,
                self.tr('Input DEM'),
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_LINE,
                self.tr('Centerline'),
                types=[QgsProcessing.TypeVectorLine],
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.LINE_WIDTH,
                self.tr('Line width'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=5.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CUT_SLOPE_LEFT,
                self.tr('Left cut slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=2.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CUT_SLOPE_RIGHT,
                self.tr('Right cut slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=2.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.FILL_SLOPE_LEFT,
                self.tr('Left fill slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=2.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.FILL_SLOPE_RIGHT,
                self.tr('Right fill slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=2.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterMatrix(
                self.PROFILE_TABLE,
                self.tr('Grade profile (distance vs elevation)'),
                headers=self._PROFILE_HEADERS,
                defaultValue=[0.0, 100.0,
                              100.0, 101.0],
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.FLAT_ENDS,
                self.tr('Stop at the line ends (no slopes beyond them)'),
                defaultValue=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.PATCH_ONLY,
                self.tr('Export patch raster only (skip full DEM copy)'),
                defaultValue=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_RASTER,
                self.tr('Output modified DEM'),
            )
        )

    # ------------------------------------------------------------------ #
    # Main processing — orchestration only                                #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):

        # ── Step 1: read inputs ─────────────────────────────────────── #
        dem_layer, line_source, line_width, \
            cut_slope_left, cut_slope_right, \
            fill_slope_left, fill_slope_right, \
            profile_dist, profile_elev, \
            patch_only, output_path = \
            self._read_inputs(parameters, context, feedback)

        flat_ends = self.parameterAsBoolean(
            parameters, self.FLAT_ENDS, context)

        # ── Step 2: open DEM ────────────────────────────────────────── #
        dem_meta = self._open_dem(dem_layer.source(), feedback)

        # ── Step 3: get line vertices in DEM CRS ────────────────────── #
        parts = get_line_parts(line_source, dem_layer.crs(), feedback)
        vertices = [vertex for part in parts for vertex in part]

        # ── Step 4: build segment array + cumulative stations ─────────── #
        segments, stations = build_segments(parts)
        total_length = stations[-1]
        feedback.pushInfo(
            self.tr('Line length: {:.2f} m').format(total_length))

        if profile_dist[-1] < total_length:
            feedback.pushWarning(
                self.tr(
                    'Profile last station ({:.2f} m) is shorter than the '
                    'line length ({:.2f} m).  Grade elevation will be held '
                    'constant at the last profile elevation beyond that '
                    'station.'
                ).format(profile_dist[-1], total_length)
            )

        # ── Step 5: estimate initial AOI buffer ──────────────────────── #
        bbox, buffer_m = self._estimate_buffer(
            vertices, dem_meta,
            profile_elev,
            line_width,
            cut_slope_left, cut_slope_right,
            fill_slope_left, fill_slope_right, feedback)

        # ── Step 7: compute designed surface and apply cut/fill ───────── #
        def compute(dem_aoi, nodata_mask, aoi_gt):
            return self._apply_cut_fill(
                dem_aoi, nodata_mask, aoi_gt,
                segments, stations,
                profile_dist, profile_elev,
                line_width,
                cut_slope_left, cut_slope_right,
                fill_slope_left, fill_slope_right,
                dem_meta['nodata'], feedback, flat_ends)

        z_new, aoi_xoff, aoi_yoff, aoi_gt = grow_aoi(
            dem_meta, bbox, buffer_m, compute, feedback)

        dem_meta['ds'] = None   # release file handle

        # ── Step 8: write output ─────────────────────────────────────── #
        write_output(
            output_path, z_new, aoi_xoff, aoi_yoff, aoi_gt,
            dem_layer.source(), dem_meta['nodata'], patch_only, feedback)

        return {self.OUTPUT_RASTER: output_path}

    # ------------------------------------------------------------------ #
    # Step 1 — Read and validate algorithm parameters                     #
    # ------------------------------------------------------------------ #

    def _read_inputs(self, parameters, context, feedback):
        dem_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_DEM, context)
        if dem_layer is None or not dem_layer.isValid():
            raise QgsProcessingException(self.tr('Invalid DEM layer.'))

        line_source = self.parameterAsSource(
            parameters, self.INPUT_LINE, context)
        if line_source is None:
            raise QgsProcessingException(
                self.tr('Invalid centerline source.'))

        line_width = self.parameterAsDouble(
            parameters, self.LINE_WIDTH, context)
        cut_slope_left = self.parameterAsDouble(
            parameters, self.CUT_SLOPE_LEFT, context)
        cut_slope_right = self.parameterAsDouble(
            parameters, self.CUT_SLOPE_RIGHT, context)
        fill_slope_left = self.parameterAsDouble(
            parameters, self.FILL_SLOPE_LEFT, context)
        fill_slope_right = self.parameterAsDouble(
            parameters, self.FILL_SLOPE_RIGHT, context)
        patch_only = self.parameterAsBoolean(
            parameters, self.PATCH_ONLY, context)
        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RASTER, context)

        # ── Parse profile table ─────────────────────────────────────── #
        raw = self.parameterAsMatrix(parameters, self.PROFILE_TABLE, context)

        if len(raw) < 4 or len(raw) % 2 != 0:
            raise QgsProcessingException(
                self.tr(
                    'Profile table must have at least 2 rows and exactly '
                    '2 columns (Distance, Elevation).'))

        try:
            pairs = [(float(raw[i]), float(raw[i + 1]))
                     for i in range(0, len(raw), 2)]
        except (TypeError, ValueError):
            raise QgsProcessingException(
                self.tr('Profile table contains non-numeric values.'))

        pairs.sort(key=lambda p: p[0])

        if pairs[0][0] < 0.0:
            raise QgsProcessingException(
                self.tr('Profile distances must be >= 0.'))

        dist_arr = np.array([p[0] for p in pairs], dtype=np.float64)
        elev_arr = np.array([p[1] for p in pairs], dtype=np.float64)

        if np.any(np.diff(dist_arr) == 0):
            raise QgsProcessingException(
                self.tr('Profile table contains duplicate distance values.'))

        feedback.pushInfo(
            self.tr('Profile: {} breakpoints, elevation range [{:.3f}, {:.3f}]'
                    ).format(len(pairs), elev_arr.min(), elev_arr.max()))

        return (dem_layer, line_source, line_width,
                cut_slope_left, cut_slope_right,
                fill_slope_left, fill_slope_right,
                dist_arr, elev_arr, patch_only, output_path)

    # ------------------------------------------------------------------ #
    # Step 2 — Open DEM and collect metadata                              #
    # ------------------------------------------------------------------ #

    def _open_dem(self, dem_path, feedback):
        feedback.pushInfo(self.tr('Reading DEM metadata...'))
        ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException(
                self.tr('Cannot open DEM: {}').format(dem_path))

        gt = ds.GetGeoTransform()
        band = ds.GetRasterBand(1)
        px_w = gt[1]
        px_h = abs(gt[5])

        meta = {
            'ds':      ds,
            'band':    band,
            'gt':      gt,
            'crs_wkt': ds.GetProjection(),
            'nx':      ds.RasterXSize,
            'ny':      ds.RasterYSize,
            'nodata':  band.GetNoDataValue(),
            'px_w':    px_w,
            'px_h':    px_h,
            'xmin':    gt[0],
            'ymax':    gt[3],
            'xmax':    gt[0] + ds.RasterXSize * px_w,
            'ymin':    gt[3] - ds.RasterYSize * px_h,
        }

        feedback.pushInfo(
            self.tr('DEM: {}×{} px, res={:.4f}×{:.4f}').format(
                meta['nx'], meta['ny'], px_w, px_h))

        return meta

    # ------------------------------------------------------------------ #
    # Step 5 — Estimate the initial AOI buffer                           #
    # ------------------------------------------------------------------ #

    def _estimate_buffer(self, vertices, dem_meta,
                         profile_elev,
                         line_width,
                         cut_slope_left, cut_slope_right,
                         fill_slope_left, fill_slope_right,
                         feedback):
        """
        Estimates the maximum horizontal reach of the cross-section
        accounting for both cut and fill worst cases.
        """
        gt = dem_meta['gt']

        xs = [v[0] for v in vertices]
        ys = [v[1] for v in vertices]
        line_xmin, line_xmax = min(xs), max(xs)
        line_ymin, line_ymax = min(ys), max(ys)

        xoff, yoff, xsize, ysize = bbox_to_window(
            line_xmin, line_ymin, line_xmax, line_ymax,
            gt, dem_meta['nx'], dem_meta['ny'])

        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                self.tr('Centerline is outside the DEM extent.'))

        preview, preview_mask = read_window(
            dem_meta, xoff, yoff, xsize, ysize)
        valid = ~preview_mask

        if not valid.any():
            raise QgsProcessingException(
                self.tr(
                    'No valid DEM pixels within centerline bounding box.'))

        terrain_min = float(preview[valid].min())
        terrain_max = float(preview[valid].max())
        del preview

        max_grade = float(profile_elev.max())
        min_grade = float(profile_elev.min())

        # Fill reach: grade above lowest terrain
        fill_height = max(0.0, max_grade - terrain_min)
        # Cut reach: terrain above lowest grade
        cut_height = max(0.0, terrain_max - min_grade)

        max_fill_slope = max(fill_slope_left, fill_slope_right)
        max_cut_slope = max(cut_slope_left, cut_slope_right)
        fill_reach = fill_height * max_fill_slope
        cut_reach = cut_height * max_cut_slope

        buffer_m = line_width / 2.0 + max(fill_reach, cut_reach)
        buffer_m = max(buffer_m, line_width)
        buffer_m *= 1.05   # 5 % safety margin

        return (line_xmin, line_ymin, line_xmax, line_ymax), buffer_m

    # ------------------------------------------------------------------ #
    # Step 7 — Compute designed surface and apply cut/fill (vectorized)   #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_cut_fill(dem_aoi, nodata_mask, aoi_gt,
                        segments, stations,
                        profile_dist, profile_elev,
                        line_width,
                        cut_slope_left, cut_slope_right,
                        fill_slope_left, fill_slope_right,
                        nodata, feedback, flat_ends=False):
        """
        For every AOI pixel:
          1. Find nearest point on the polyline → perpendicular distance,
             station along line, and signed side (left / right).
          2. Interpolate grade elevation from the profile table:
               z_grade = np.interp(station, profile_dist, profile_elev)
          3. Compute designed surface elevation:
               half_width = line_width / 2
               if perp <= half_width:
                   z_design = z_grade   (flat section — always applied)
               else:
                   On a CUT side (terrain >= z_grade):
                       z_design = z_grade + (perp - half_width) / slope
                       z_new = min(terrain, z_design)
                   On a FILL side (terrain < z_grade):
                       z_design = z_grade - (perp - half_width) / slope
                       z_new = max(terrain, z_design)

        Left / right: cross product of segment direction with pixel vector;
        positive → left bank.
        """
        ny, nx = dem_aoi.shape

        # ── Compute max perpendicular reach for spatial culling ───── #
        valid_terrain = dem_aoi[~nodata_mask]
        if valid_terrain.size == 0:
            return dem_aoi.copy()
        terrain_min = float(valid_terrain.min())
        terrain_max = float(valid_terrain.max())
        max_grade = float(profile_elev.max())
        min_grade = float(profile_elev.min())

        fill_height = max(0.0, max_grade - terrain_min)
        cut_height = max(0.0, terrain_max - min_grade)
        max_fill_slope = max(fill_slope_left, fill_slope_right)
        max_cut_slope = max(cut_slope_left, cut_slope_right)
        max_reach = (line_width / 2.0
                     + max(fill_height * max_fill_slope,
                           cut_height * max_cut_slope))
        max_reach = max(max_reach, line_width)
        max_reach *= 1.10   # safety margin

        min_perp, min_station, min_side = nearest_on_segments(
            segments, stations, aoi_gt, (ny, nx), max_reach, feedback,
            flat_ends)

        # Interpolate grade elevation from the profile table.
        z_grade = np.interp(min_station, profile_dist, profile_elev)

        half_width = line_width / 2.0
        on_flat = min_perp <= half_width

        # Determine cut vs fill per pixel based on terrain vs grade
        is_cut = dem_aoi >= z_grade

        # Select per-pixel slope based on side AND cut/fill
        on_left = min_side >= 0.0
        with np.errstate(divide='ignore', invalid='ignore'):
            cut_slope = np.where(on_left, cut_slope_left, cut_slope_right)
            fill_slope = np.where(on_left, fill_slope_left, fill_slope_right)
            cut_run = (min_perp - half_width) / cut_slope
            fill_run = (min_perp - half_width) / fill_slope

        # Cut slopes rise from grade edge; fill slopes descend from grade edge
        z_design_cut = z_grade + cut_run     # rises to meet terrain
        z_design_fill = z_grade - fill_run   # descends to meet terrain

        # Start with original terrain
        z_new = dem_aoi.copy()
        valid = ~nodata_mask

        # ── Flat section: force to grade ────────────────────────────── #
        flat_valid = on_flat & valid
        z_new[flat_valid] = z_grade[flat_valid]

        # ── Slope section — cut: lower terrain to cut surface ─────── #
        cut_slope = (~on_flat) & is_cut & valid
        z_new[cut_slope] = np.minimum(dem_aoi[cut_slope],
                                      z_design_cut[cut_slope])

        # ── Slope section — fill: raise terrain to fill surface ───── #
        fill_slope = (~on_flat) & (~is_cut) & valid
        z_new[fill_slope] = np.maximum(dem_aoi[fill_slope],
                                       z_design_fill[fill_slope])

        if nodata is not None:
            z_new[nodata_mask] = nodata

        cut_count = int(((z_new < dem_aoi) & valid).sum())
        fill_count = int(((z_new > dem_aoi) & valid).sum())
        feedback.pushInfo(
            'Cut {} pixels, filled {} pixels out of {} AOI pixels.'.format(
                cut_count, fill_count, ny * nx))

        return z_new

    def createInstance(self):
        return CutFillAlongLineAlgorithm()
