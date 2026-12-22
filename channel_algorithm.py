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
        'GDAL Python bindings are required for ChannelAlgorithm.') from e

from .aoi import bbox_to_window, grow_aoi, read_window  # noqa: E402
from .raster_output import write_output  # noqa: E402
from .segments import (  # noqa: E402
    build_segments, get_line_parts, nearest_on_segments,
)


class ChannelAlgorithm(QgsProcessingAlgorithm):
    """
    Excavates a trapezoidal channel along a user-defined line.

    The channel bed elevation profile is defined by a user-supplied table of
    (distance along line, elevation) breakpoints.  Between breakpoints the
    bed elevation is linearly interpolated; beyond the last breakpoint the
    end elevation is held constant.

    Only excavation is performed: wherever the computed channel surface is at
    or above the existing terrain the pixel is left unchanged.

    Cross-section at any station along the line (looking downstream):

        terrain ──────╲                       ╱────── terrain
                       ╲  left cut slope     ╱  right cut slope
                        ╲                   ╱
                         ╲_________________╱
                         |  bottom_width   |
                                 ↕ z_bottom = interpolated from profile table

    Left and right are defined relative to the flow direction (start → end of
    line, i.e. from higher to lower elevation as drawn by the user).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_LINE = 'INPUT_LINE'
    BOTTOM_WIDTH = 'BOTTOM_WIDTH'
    CUT_SLOPE_LEFT = 'CUT_SLOPE_LEFT'
    CUT_SLOPE_RIGHT = 'CUT_SLOPE_RIGHT'
    PROFILE_TABLE = 'PROFILE_TABLE'
    FLAT_ENDS = 'FLAT_ENDS'
    PATCH_ONLY = 'PATCH_ONLY'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    _PROFILE_HEADERS = ['Distance (m)', 'Elevation (m)']

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('ChannelAlgorithm', string)

    def name(self):
        return 'channel'

    def displayName(self):
        return self.tr('Dig Channel')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Excavates a trapezoidal channel along a line using a '
            'user-defined bed elevation profile.\n\n'
            'The profile table defines breakpoints as '
            '(distance along line, elevation) pairs.  The bed elevation '
            'between breakpoints is linearly interpolated.  Distance 0 '
            'corresponds to the start vertex of the line.\n\n'
            'Only excavation is performed — wherever the computed channel '
            'surface is at or above the existing terrain no modification '
            'is made.\n\n'
            'Bottom width is the flat invert width in CRS units.\n\n'
            'Left cut slope and Right cut slope are each expressed as an '
            'H:V ratio (e.g. 2 means 2 m horizontal per 1 m vertical).  '
            'Left and right are defined looking downstream (from the line '
            'start toward the line end).\n\n'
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
                self.tr('Channel centerline'),
                types=[QgsProcessing.TypeVectorLine],
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.BOTTOM_WIDTH,
                self.tr('Channel bottom width'),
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
            QgsProcessingParameterMatrix(
                self.PROFILE_TABLE,
                self.tr('Channel bed profile (distance vs elevation)'),
                headers=self._PROFILE_HEADERS,
                # Default: two rows — station 0 and 100 at the same elevation.
                # The user replaces these with actual values.
                defaultValue=[0.0, 100.0,
                              100.0, 99.0],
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
        dem_layer, line_source, bottom_width, cut_slope_left, \
            cut_slope_right, profile_dist, profile_elev, \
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
            self.tr('Channel line length: {:.2f} m').format(total_length))

        # Validate that the profile covers the full line length
        if profile_dist[-1] < total_length:
            feedback.pushWarning(
                self.tr(
                    'Profile last station ({:.2f} m) is shorter than the '
                    'line length ({:.2f} m).  Bed elevation will be held '
                    'constant at the last profile elevation beyond that '
                    'station.'
                ).format(profile_dist[-1], total_length)
            )

        # ── Step 5: estimate initial AOI buffer ──────────────────────── #
        bbox, buffer_m = self._estimate_buffer(
            vertices, dem_meta,
            profile_elev,
            bottom_width, cut_slope_left, cut_slope_right, feedback)

        # ── Step 7: compute channel surface and apply excavation ─────── #
        def compute(dem_aoi, nodata_mask, aoi_gt):
            return self._apply_channel(
                dem_aoi, nodata_mask, aoi_gt,
                segments, stations,
                profile_dist, profile_elev,
                bottom_width, cut_slope_left, cut_slope_right,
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
                self.tr('Invalid channel centerline source.'))

        bottom_width = self.parameterAsDouble(
            parameters, self.BOTTOM_WIDTH, context)
        cut_slope_left = self.parameterAsDouble(
            parameters, self.CUT_SLOPE_LEFT, context)
        cut_slope_right = self.parameterAsDouble(
            parameters, self.CUT_SLOPE_RIGHT, context)
        patch_only = self.parameterAsBoolean(
            parameters, self.PATCH_ONLY, context)
        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RASTER, context)

        # ── Parse profile table ─────────────────────────────────────── #
        # parameterAsMatrix returns a flat list [d0, e0, d1, e1, ...]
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

        # Sort by distance (ascending) and validate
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

        return (dem_layer, line_source, bottom_width, cut_slope_left,
                cut_slope_right, dist_arr, elev_arr, patch_only, output_path)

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
                         bottom_width, cut_slope_left, cut_slope_right,
                         feedback):
        """
        Estimates the maximum horizontal reach of the channel cross-section
        using the minimum profile elevation as the deepest possible bed.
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
                self.tr('Channel line is outside the DEM extent.'))

        preview, preview_mask = read_window(
            dem_meta, xoff, yoff, xsize, ysize)
        valid = ~preview_mask

        if not valid.any():
            raise QgsProcessingException(
                self.tr(
                    'No valid DEM pixels within channel line bounding box.'))

        terrain_max = float(preview[valid].max())
        del preview

        # Worst-case depth: highest terrain against lowest bed elevation
        min_bed = float(profile_elev.min())
        max_depth = max(0.0, terrain_max - min_bed)

        max_cut_slope = max(cut_slope_left, cut_slope_right)
        buffer_m = bottom_width / 2.0 + max_depth * max_cut_slope
        buffer_m = max(buffer_m, bottom_width)
        buffer_m *= 1.05   # 5 % safety margin

        return (line_xmin, line_ymin, line_xmax, line_ymax), buffer_m

    # ------------------------------------------------------------------ #
    # Step 7 — Compute channel surface and apply excavation (vectorized)  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_channel(dem_aoi, nodata_mask, aoi_gt,
                       segments, stations,
                       profile_dist, profile_elev,
                       bottom_width, cut_slope_left, cut_slope_right,
                       nodata, feedback, flat_ends=False):
        """
        For every AOI pixel:
          1. Find nearest point on the polyline → perpendicular distance,
             station along line, and signed side (left / right of flow).
          2. Interpolate bed elevation from the profile table:
               z_bottom = np.interp(station, profile_dist, profile_elev)
               (clamped to endpoint elevations beyond the profile range)
          3. Compute channel surface elevation:
               half_bottom = bottom_width / 2
               if perp <= half_bottom:  z_channel = z_bottom   (invert)
               else (left side):  z_channel = z_bottom + (perp - half_bottom) / cut_slope_left
               else (right side): z_channel = z_bottom + (perp - half_bottom) / cut_slope_right
          4. Excavation-only:
               z_new = min(terrain, z_channel) — only when z_channel < terrain

        Left / right: cross product of segment direction with pixel vector;
        positive → left bank.
        """
        ny, nx = dem_aoi.shape

        # ── Compute max perpendicular reach for spatial culling ───── #
        valid_terrain = dem_aoi[~nodata_mask]
        if valid_terrain.size == 0:
            return dem_aoi.copy()
        terrain_max = float(valid_terrain.max())
        min_bed = float(profile_elev.min())
        max_depth = max(0.0, terrain_max - min_bed)
        max_cut_slope = max(cut_slope_left, cut_slope_right)
        max_reach = bottom_width / 2.0 + max_depth * max_cut_slope
        max_reach = max(max_reach, bottom_width)
        max_reach *= 1.10   # safety margin

        min_perp, min_station, min_side = nearest_on_segments(
            segments, stations, aoi_gt, (ny, nx), max_reach, feedback,
            flat_ends)

        # Interpolate bed elevation from the profile table.
        # np.interp clamps to the endpoint values outside the range.
        z_bottom = np.interp(min_station, profile_dist, profile_elev)

        half_bot = bottom_width / 2.0
        inside_bottom = min_perp <= half_bot
        on_left = min_side >= 0.0

        with np.errstate(divide='ignore', invalid='ignore'):
            side_run = np.where(
                on_left,
                (min_perp - half_bot) / cut_slope_left,
                (min_perp - half_bot) / cut_slope_right,
            )

        z_channel = np.where(
            inside_bottom,
            z_bottom,
            z_bottom + side_run,
        )

        z_new = dem_aoi.copy()
        excavate = (z_channel < dem_aoi) & (~nodata_mask)
        z_new[excavate] = z_channel[excavate]

        if nodata is not None:
            z_new[nodata_mask] = nodata

        feedback.pushInfo(
            'Excavated {} pixels out of {} AOI pixels.'.format(
                int(excavate.sum()), ny * nx))

        return z_new

    def createInstance(self):
        return ChannelAlgorithm()
