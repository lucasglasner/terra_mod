# -*- coding: utf-8 -*-

import math

import numpy as np

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessing,
    QgsProject,
)

try:
    from osgeo import gdal, ogr, osr
    gdal.UseExceptions()
except ImportError as e:
    raise ImportError(
        'GDAL Python bindings are required for ChannelSlopeAlgorithm.') from e


class ChannelSlopeAlgorithm(QgsProcessingAlgorithm):
    """
    Excavates a trapezoidal channel along a user-defined line.

    The channel bed elevation follows a constant longitudinal slope starting
    from the DEM elevation at the line's first vertex.  Only excavation is
    performed: pixels where the computed channel surface is at or above the
    existing terrain are left unchanged.

    Cross-section at any station along the line (looking downstream):

        terrain ──────╲                       ╱────── terrain
                       ╲  left cut slope     ╱  right cut slope
                        ╲                   ╱
                         ╲_________________╱
                         |  bottom_width   |
                                 ↕ z_bottom(d) = start_elev − d × longitudinal_slope

    Left and right are defined relative to the flow direction (start → end of
    line, i.e. from higher to lower elevation as drawn by the user).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_LINE = 'INPUT_LINE'
    BOTTOM_WIDTH = 'BOTTOM_WIDTH'
    CUT_SLOPE_LEFT = 'CUT_SLOPE_LEFT'
    CUT_SLOPE_RIGHT = 'CUT_SLOPE_RIGHT'
    LONGITUDINAL_SLOPE = 'LONGITUDINAL_SLOPE'
    PATCH_ONLY = 'PATCH_ONLY'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('ChannelSlopeAlgorithm', string)

    def name(self):
        return 'channel_slope'

    def displayName(self):
        return self.tr('Dig Channel (Slope)')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Excavates a trapezoidal channel along a line at a constant '
            'longitudinal slope.\n\n'
            'The channel bed starts at the DEM elevation of the line\'s '
            'first vertex and descends at the specified longitudinal slope '
            '(m/m).  Only excavation is performed — wherever the computed '
            'channel surface is at or above the existing terrain no '
            'modification is made.\n\n'
            'Bottom width is the flat invert width in CRS units.\n\n'
            'Left cut slope and Right cut slope are each expressed as an '
            'H:V ratio (e.g. 2 means 2 m horizontal per 1 m vertical).  '
            'Left and right are defined looking downstream (from the line '
            'start toward the line end).\n\n'
            'Longitudinal slope is dimensionless (e.g. 0.005 = 0.5 %).\n\n'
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
            QgsProcessingParameterNumber(
                self.LONGITUDINAL_SLOPE,
                self.tr('Longitudinal slope (m/m)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=0.005,
                minValue=0.0,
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
            cut_slope_right, longitudinal_slope, patch_only, output_path = \
            self._read_inputs(parameters, context, feedback)

        # ── Step 2: open DEM ────────────────────────────────────────── #
        dem_meta = self._open_dem(dem_layer.source(), feedback)

        # ── Step 3: get line vertices in DEM CRS ────────────────────── #
        vertices = self._get_line_in_dem_crs(
            line_source, dem_layer, feedback)

        # ── Step 4: sample start elevation from DEM ─────────────────── #
        start_elev = self._sample_elevation(
            dem_meta, vertices[0][0], vertices[0][1], feedback)

        feedback.pushInfo(
            self.tr('Channel start elevation: {:.4f}').format(start_elev))

        # ── Step 5: build segment array + cumulative stations ─────────── #
        segments, stations = self._build_segments(vertices, feedback)
        total_length = stations[-1]
        feedback.pushInfo(
            self.tr('Channel line length: {:.2f} m').format(total_length))

        # ── Step 6: estimate AOI buffer and window ───────────────────── #
        aoi_xoff, aoi_yoff, aoi_xsize, aoi_ysize, aoi_gt = \
            self._compute_aoi_window(
                vertices, stations, dem_meta,
                start_elev, longitudinal_slope,
                bottom_width, cut_slope_left, cut_slope_right, feedback)

        # ── Step 7: read DEM AOI window ──────────────────────────────── #
        dem_aoi, nodata_mask = self._read_dem_window(
            dem_meta, aoi_xoff, aoi_yoff, aoi_xsize, aoi_ysize, feedback)

        dem_meta['ds'] = None   # release file handle

        # ── Step 8: compute channel surface and apply excavation ─────── #
        z_new = self._apply_channel(
            dem_aoi, nodata_mask, aoi_gt,
            segments, stations,
            start_elev, longitudinal_slope,
            bottom_width, cut_slope_left, cut_slope_right,
            dem_meta['nodata'], feedback)

        # ── Step 9: write output ─────────────────────────────────────── #
        self._write_output(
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
        longitudinal_slope = self.parameterAsDouble(
            parameters, self.LONGITUDINAL_SLOPE, context)
        patch_only = self.parameterAsBoolean(
            parameters, self.PATCH_ONLY, context)
        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RASTER, context)

        return (dem_layer, line_source, bottom_width, cut_slope_left,
                cut_slope_right, longitudinal_slope, patch_only, output_path)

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
    # Step 3 — Extract line vertices in DEM CRS                          #
    # ------------------------------------------------------------------ #

    def _get_line_in_dem_crs(self, line_source, dem_layer, feedback):
        """
        Returns an ordered list of (x, y) tuples representing the
        channel centerline vertices in the DEM CRS.
        """
        features = list(line_source.getFeatures(QgsFeatureRequest()))
        if not features:
            raise QgsProcessingException(
                self.tr('Channel line layer contains no features.'))
        if len(features) > 1:
            feedback.pushInfo(
                self.tr('Multiple features found; using only the first.'))

        geom = features[0].geometry()

        line_crs = line_source.sourceCrs()
        dem_crs = dem_layer.crs()
        if line_crs != dem_crs:
            feedback.pushInfo(self.tr('Reprojecting line to DEM CRS...'))
            transform = QgsCoordinateTransform(
                line_crs, dem_crs, QgsProject.instance())
            geom.transform(transform)

        # Extract vertices from the (possibly multi-) line
        vertices = []
        if geom.isMultipart():
            for part in geom.asMultiPolyline():
                for pt in part:
                    vertices.append((pt.x(), pt.y()))
        else:
            for pt in geom.asPolyline():
                vertices.append((pt.x(), pt.y()))

        if len(vertices) < 2:
            raise QgsProcessingException(
                self.tr('Channel line must have at least two vertices.'))

        feedback.pushInfo(
            self.tr('Channel line: {} vertices').format(len(vertices)))

        return vertices

    # ------------------------------------------------------------------ #
    # Step 4 — Sample DEM elevation at a point                           #
    # ------------------------------------------------------------------ #

    def _sample_elevation(self, dem_meta, x, y, feedback):
        """
        Reads the DEM pixel value at map coordinate (x, y).
        Raises if the point falls outside the DEM or lands on NoData.
        """
        gt = dem_meta['gt']
        band = dem_meta['band']

        col = int(math.floor((x - gt[0]) / gt[1]))
        row = int(math.floor((y - gt[3]) / gt[5]))   # gt[5] is negative

        if not (0 <= col < dem_meta['nx'] and 0 <= row < dem_meta['ny']):
            raise QgsProcessingException(
                self.tr('Channel start point is outside the DEM extent.'))

        value = float(band.ReadAsArray(col, row, 1, 1)[0, 0])

        nodata = dem_meta['nodata']
        if nodata is not None and value == nodata:
            raise QgsProcessingException(
                self.tr('Channel start point falls on a NoData pixel.'))

        return value

    # ------------------------------------------------------------------ #
    # Step 5 — Build segment arrays and cumulative station distances       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _build_segments(vertices, feedback):
        """
        Returns:
          segments : list of (x0, y0, x1, y1) for each segment
          stations : list of cumulative distances at each vertex (len = n_vertices)
                     stations[0] = 0, stations[-1] = total_length
        """
        stations = [0.0]
        segments = []
        for i in range(len(vertices) - 1):
            x0, y0 = vertices[i]
            x1, y1 = vertices[i + 1]
            seg_len = math.hypot(x1 - x0, y1 - y0)
            segments.append((x0, y0, x1, y1, seg_len))
            stations.append(stations[-1] + seg_len)
        return segments, stations

    # ------------------------------------------------------------------ #
    # Step 6 — Compute AOI window                                         #
    # ------------------------------------------------------------------ #

    def _compute_aoi_window(self, vertices, stations, dem_meta,
                            start_elev, longitudinal_slope,
                            bottom_width, cut_slope_left, cut_slope_right,
                            feedback):
        """
        Estimates the maximum horizontal reach of the channel cross-section,
        expands the line bounding box by that buffer, snaps to pixel grid,
        and clamps to the DEM extent.  Uses the larger of the two cut slopes
        for the buffer so both sides are fully covered.
        """
        gt = dem_meta['gt']
        band = dem_meta['band']
        nodata = dem_meta['nodata']

        # Bounding box of the line
        xs = [v[0] for v in vertices]
        ys = [v[1] for v in vertices]
        line_xmin, line_xmax = min(xs), max(xs)
        line_ymin, line_ymax = min(ys), max(ys)

        # Quick DEM read over line bbox to estimate max channel depth
        xoff, yoff, xsize, ysize = self._bbox_to_window(
            line_xmin, line_ymin, line_xmax, line_ymax,
            gt, dem_meta['nx'], dem_meta['ny'])

        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                self.tr('Channel line is outside the DEM extent.'))

        preview = band.ReadAsArray(
            xoff, yoff, xsize, ysize).astype(np.float64)
        valid = (preview != nodata) if nodata is not None \
            else np.ones(preview.shape, dtype=bool)

        if not valid.any():
            raise QgsProcessingException(
                self.tr('No valid DEM pixels within channel line bounding box.'))

        terrain_min = float(preview[valid].min())
        total_length = stations[-1]

        # Deepest channel bed elevation along the whole line
        bed_elev_end = start_elev - total_length * longitudinal_slope
        min_bed = min(start_elev, bed_elev_end)

        # Worst-case depth (positive = excavation needed)
        max_depth = max(0.0, min_bed - terrain_min)

        # Horizontal reach = half bottom width + side slope horizontal run.
        # Use the larger of the two cut slopes so both sides are covered.
        max_cut_slope = max(cut_slope_left, cut_slope_right)
        buffer_m = bottom_width / 2.0 + max_depth * max_cut_slope
        buffer_m = max(buffer_m, bottom_width)   # at minimum, cover the bottom
        buffer_m *= 1.05                          # 5 % safety margin

        del preview

        xoff, yoff, xsize, ysize = self._bbox_to_window(
            line_xmin - buffer_m, line_ymin - buffer_m,
            line_xmax + buffer_m, line_ymax + buffer_m,
            gt, dem_meta['nx'], dem_meta['ny'])

        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                self.tr('AOI window has zero size after clamping to DEM.'))

        feedback.pushInfo(
            self.tr('AOI window: offset=({},{}) size={}×{}, buffer={:.2f} m'
                    ).format(xoff, yoff, xsize, ysize, buffer_m))

        aoi_xmin = dem_meta['xmin'] + xoff * dem_meta['px_w']
        aoi_ymax = dem_meta['ymax'] - yoff * dem_meta['px_h']
        aoi_gt = (aoi_xmin, dem_meta['px_w'], 0.0,
                  aoi_ymax, 0.0, -dem_meta['px_h'])

        return xoff, yoff, xsize, ysize, aoi_gt

    # ------------------------------------------------------------------ #
    # Step 7 — Windowed DEM read                                          #
    # ------------------------------------------------------------------ #

    def _read_dem_window(self, dem_meta, xoff, yoff, xsize, ysize, feedback):
        feedback.pushInfo(self.tr('Reading AOI DEM window...'))
        dem_aoi = dem_meta['band'].ReadAsArray(
            xoff, yoff, xsize, ysize).astype(np.float64)

        nodata = dem_meta['nodata']
        nodata_mask = (dem_aoi == nodata) if nodata is not None \
            else np.zeros(dem_aoi.shape, dtype=bool)

        return dem_aoi, nodata_mask

    # ------------------------------------------------------------------ #
    # Step 8 — Compute channel surface and apply excavation (vectorized)  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_channel(dem_aoi, nodata_mask, aoi_gt,
                       segments, stations,
                       start_elev, longitudinal_slope,
                       bottom_width, cut_slope_left, cut_slope_right,
                       nodata, feedback):
        """
        For every AOI pixel:
          1. Find nearest point on the polyline → perpendicular distance,
             station along line, and signed side (left / right of flow).
          2. Compute channel surface elevation:
               z_bottom    = start_elev - station * longitudinal_slope
               half_bottom = bottom_width / 2
               if perp <= half_bottom:  z_channel = z_bottom   (invert)
               else (left side):        z_channel = z_bottom + (perp - half_bottom) / cut_slope_left
               else (right side):       z_channel = z_bottom + (perp - half_bottom) / cut_slope_right
          3. Excavation-only:
               z_new = min(terrain, z_channel)  — but only when z_channel < terrain

        Left / right convention: standing at the line start and looking
        toward the end (flow direction), left is the left bank and right
        is the right bank.  The sign is the cross product of the segment
        direction vector with the vector from the segment start to the
        pixel; positive cross product → left side.
        """
        ny, nx = dem_aoi.shape
        px_w = aoi_gt[1]
        px_h = abs(aoi_gt[5])

        # Build pixel-centre coordinate arrays (1-D)
        col_idx = np.arange(nx, dtype=np.float64)
        row_idx = np.arange(ny, dtype=np.float64)
        px_x = aoi_gt[0] + (col_idx + 0.5) * px_w   # shape (nx,)
        px_y = aoi_gt[3] - (row_idx + 0.5) * px_h   # shape (ny,)
        # px_y is sorted descending (north → south)
        px_y_neg = -px_y   # ascending, for searchsorted

        # ── Compute max perpendicular reach for spatial culling ───── #
        valid_terrain = dem_aoi[~nodata_mask]
        if valid_terrain.size == 0:
            return dem_aoi.copy()
        terrain_max = float(valid_terrain.max())
        total_length = stations[-1]
        bed_elev_end = start_elev - total_length * longitudinal_slope
        min_bed = min(start_elev, bed_elev_end)
        max_depth = max(0.0, terrain_max - min_bed)
        max_cut_slope = max(cut_slope_left, cut_slope_right)
        max_reach = bottom_width / 2.0 + max_depth * max_cut_slope
        max_reach = max(max_reach, bottom_width)
        max_reach *= 1.10   # safety margin

        n_segs = len(segments)
        feedback.pushInfo(
            'Computing nearest-point-on-line for {} segments '
            '(AOI {}×{} px, max reach {:.1f} m)...'.format(
                n_segs, nx, ny, max_reach))

        # Initialise arrays: min perpendicular distance, station, and side sign
        min_perp = np.full((ny, nx), np.inf, dtype=np.float64)
        min_station = np.zeros((ny, nx), dtype=np.float64)
        # side_sign > 0 → left bank, < 0 → right bank (flow direction = start→end)
        min_side = np.zeros((ny, nx), dtype=np.float64)

        for i, (x0, y0, x1, y1, seg_len) in enumerate(segments):
            if feedback.isCanceled():
                break
            if seg_len == 0.0:
                continue

            # ── Per-segment spatial cull ─────────────────────────── #
            seg_xmin = min(x0, x1) - max_reach
            seg_xmax = max(x0, x1) + max_reach
            seg_ymin = min(y0, y1) - max_reach
            seg_ymax = max(y0, y1) + max_reach

            c0 = int(np.searchsorted(px_x, seg_xmin, side='left'))
            c1 = int(np.searchsorted(px_x, seg_xmax, side='right'))
            r0 = int(np.searchsorted(px_y_neg, -seg_ymax, side='left'))
            r1 = int(np.searchsorted(px_y_neg, -seg_ymin, side='right'))

            if c0 >= c1 or r0 >= r1:
                continue

            # 1-D coordinate slices for this segment's subset
            sx = px_x[c0:c1]            # (nc,)
            sy = px_y[r0:r1]            # (nr,)

            # Vector along segment
            dx = x1 - x0
            dy = y1 - y0

            # Broadcast to (nr, nc) via outer operations
            dX = sx[np.newaxis, :] - x0          # (1, nc)
            dY = sy[:, np.newaxis] - y0          # (nr, 1)

            # Parameter t in [0, 1]: projection of pixel onto segment
            t = (dX * dx + dY * dy) / (seg_len * seg_len)
            t = np.clip(t, 0.0, 1.0)

            # Closest point on segment
            cx = x0 + t * dx
            cy = y0 + t * dy

            # Perpendicular distance to this segment
            perp = np.sqrt((sx[np.newaxis, :] - cx) ** 2
                           + (sy[:, np.newaxis] - cy) ** 2)

            # Station of the closest point
            station = stations[i] + t * seg_len

            # Signed side: cross product of direction (dx, dy) with
            # vector from segment start to pixel.
            # Positive → pixel is to the LEFT of flow direction.
            cross = dx * dY - dy * dX

            # Update where this segment is closer
            sub_perp = min_perp[r0:r1, c0:c1]
            sub_station = min_station[r0:r1, c0:c1]
            sub_side = min_side[r0:r1, c0:c1]
            closer = perp < sub_perp
            sub_perp[closer] = perp[closer]
            sub_station[closer] = station[closer]
            sub_side[closer] = cross[closer]

            feedback.setProgress(int(50 * (i + 1) / n_segs))

        # Compute channel surface elevation at every pixel
        z_bottom = start_elev - min_station * longitudinal_slope  # bed elev
        half_bot = bottom_width / 2.0

        inside_bottom = min_perp <= half_bot
        on_left = min_side >= 0.0   # left bank (positive cross product)

        # Side-slope rise from the invert edge outward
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

        # Excavation only: only lower terrain, never raise it
        z_new = dem_aoi.copy()
        excavate = (z_channel < dem_aoi) & (~nodata_mask)
        z_new[excavate] = z_channel[excavate]

        # Restore NoData
        if nodata is not None:
            z_new[nodata_mask] = nodata

        n_excavated = int(excavate.sum())
        feedback.pushInfo(
            'Excavated {} pixels out of {} AOI pixels.'.format(
                n_excavated, ny * nx))

        return z_new

    # ------------------------------------------------------------------ #
    # Step 9 — Write output raster (same logic as PlatformPolygonAlgorithm)#
    # ------------------------------------------------------------------ #

    @staticmethod
    def _write_output(output_path, z_new, aoi_xoff, aoi_yoff, aoi_gt,
                      dem_path, nodata, patch_only, feedback):
        import os
        import shutil

        if patch_only:
            feedback.pushInfo('Writing AOI patch raster only...')
            aoi_nx = z_new.shape[1]
            aoi_ny = z_new.shape[0]
            driver = gdal.GetDriverByName('GTiff')
            out_ds = driver.Create(
                output_path, aoi_nx, aoi_ny, 1, gdal.GDT_Float32,
                options=[
                    'COMPRESS=DEFLATE', 'TILED=YES',
                    'BLOCKXSIZE=256', 'BLOCKYSIZE=256', 'BIGTIFF=IF_SAFER',
                ],
            )
            if out_ds is None:
                raise QgsProcessingException(
                    'Cannot create patch raster: {}'.format(output_path))
            out_ds.SetGeoTransform(aoi_gt)
            src_ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
            if src_ds is not None:
                out_ds.SetProjection(src_ds.GetProjection())
                src_ds = None
            out_band = out_ds.GetRasterBand(1)
            if nodata is not None:
                out_band.SetNoDataValue(nodata)
            out_band.WriteArray(z_new.astype(np.float32))
            out_band.FlushCache()
            out_ds = None
            feedback.pushInfo('Patch raster written successfully.')
            return

        # Full DEM mode: binary copy then patch the AOI window
        feedback.pushInfo('Copying base DEM to output (binary copy)...')

        if not os.path.isfile(dem_path):
            raise QgsProcessingException(
                'DEM path is not a plain file; cannot do binary copy: {}'
                .format(dem_path))

        shutil.copy2(dem_path, output_path)

        for ext in ('.ovr', '.aux.xml', '.prj', '.wld'):
            src_side = dem_path + ext
            if os.path.isfile(src_side):
                shutil.copy2(src_side, output_path + ext)

        feedback.pushInfo('Patching AOI window into output...')

        out_ds = gdal.Open(output_path, gdal.GA_Update)
        if out_ds is None:
            raise QgsProcessingException(
                'Cannot open output raster for update: {}'.format(output_path))

        out_band = out_ds.GetRasterBand(1)
        out_band.WriteArray(z_new.astype(np.float32),
                            xoff=aoi_xoff, yoff=aoi_yoff)
        out_band.FlushCache()
        out_ds = None

        feedback.pushInfo('Modified DEM written successfully.')

    # ------------------------------------------------------------------ #
    # Utility: geographic bbox → snapped pixel window (same as platform)  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _bbox_to_window(xmin, ymin, xmax, ymax, gt, dem_nx, dem_ny):
        dem_xmin = gt[0]
        dem_ymax = gt[3]
        px_w = gt[1]
        px_h = abs(gt[5])

        col0 = int(math.floor((xmin - dem_xmin) / px_w))
        col1 = int(math.ceil((xmax - dem_xmin) / px_w))
        row0 = int(math.floor((dem_ymax - ymax) / px_h))
        row1 = int(math.ceil((dem_ymax - ymin) / px_h))

        col0 = max(col0, 0)
        row0 = max(row0, 0)
        col1 = min(col1, dem_nx)
        row1 = min(row1, dem_ny)

        xsize = col1 - col0
        ysize = row1 - row0
        if xsize <= 0 or ysize <= 0:
            return 0, 0, 0, 0
        return col0, row0, xsize, ysize

    def createInstance(self):
        return ChannelSlopeAlgorithm()
