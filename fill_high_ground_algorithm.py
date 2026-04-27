# -*- coding: utf-8 -*-

import math
import os
import shutil

import numpy as np

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterMatrix,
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
        'GDAL Python bindings are required for FillHighGroundAlgorithm.') from e


class FillHighGroundAlgorithm(QgsProcessingAlgorithm):
    """
    Raises the terrain to form a trapezoidal embankment along a user-defined
    line.

    The embankment crest elevation profile is defined by a user-supplied table
    of (distance along line, elevation) breakpoints.  Between breakpoints the
    crest elevation is linearly interpolated; beyond the last breakpoint the
    end elevation is held constant.

    Only filling is performed: wherever the computed embankment surface is at
    or below the existing terrain the pixel is left unchanged.

    Cross-section at any station along the line (looking downstream):

                         _________________
                        /                 \\
                       /  left fill slope  \\  right fill slope
                      /                     \\
        terrain ─────/                       \\───── terrain
                     |     crest_width       |
                             ↕ z_crest = interpolated from profile table

    Left and right are defined relative to the flow direction (start → end of
    line, i.e. from higher to lower elevation as drawn by the user).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_LINE = 'INPUT_LINE'
    CREST_WIDTH = 'CREST_WIDTH'
    FILL_SLOPE_LEFT = 'FILL_SLOPE_LEFT'
    FILL_SLOPE_RIGHT = 'FILL_SLOPE_RIGHT'
    PROFILE_TABLE = 'PROFILE_TABLE'
    PATCH_ONLY = 'PATCH_ONLY'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    _PROFILE_HEADERS = ['Distance (m)', 'Elevation (m)']

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('FillHighGroundAlgorithm', string)

    def name(self):
        return 'fill_high_ground'

    def displayName(self):
        return self.tr('Fill High Ground')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Raises the terrain to form a trapezoidal embankment along a '
            'line using a user-defined crest elevation profile.\n\n'
            'The profile table defines breakpoints as '
            '(distance along line, elevation) pairs.  The crest elevation '
            'between breakpoints is linearly interpolated.  Distance 0 '
            'corresponds to the start vertex of the line.\n\n'
            'Only filling is performed — wherever the computed embankment '
            'surface is at or below the existing terrain no modification '
            'is made.\n\n'
            'Crest width is the flat top width of the embankment in CRS '
            'units.\n\n'
            'Left fill slope and Right fill slope are each expressed as an '
            'H:V ratio (e.g. 2 means 2 m horizontal per 1 m vertical).  '
            'Left and right are defined looking downstream (from the line '
            'start toward the line end).\n\n'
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
                self.tr('Embankment centerline'),
                types=[QgsProcessing.TypeVectorLine],
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CREST_WIDTH,
                self.tr('Crest width'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=5.0,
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
                self.tr('Embankment crest profile (distance vs elevation)'),
                headers=self._PROFILE_HEADERS,
                # Default: two rows — station 0 and 100 at the same elevation.
                # The user replaces these with actual values.
                defaultValue=[0.0, 100.0,
                              100.0, 101.0],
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
        dem_layer, line_source, crest_width, fill_slope_left, \
            fill_slope_right, profile_dist, profile_elev, \
            patch_only, output_path = \
            self._read_inputs(parameters, context, feedback)

        # ── Step 2: open DEM ────────────────────────────────────────── #
        dem_meta = self._open_dem(dem_layer.source(), feedback)

        # ── Step 3: get line vertices in DEM CRS ────────────────────── #
        vertices = self._get_line_in_dem_crs(
            line_source, dem_layer, feedback)

        # ── Step 4: build segment array + cumulative stations ─────────── #
        segments, stations = self._build_segments(vertices, feedback)
        total_length = stations[-1]
        feedback.pushInfo(
            self.tr('Embankment line length: {:.2f} m').format(total_length))

        # Validate that the profile covers the full line length
        if profile_dist[-1] < total_length:
            feedback.pushWarning(
                self.tr(
                    'Profile last station ({:.2f} m) is shorter than the '
                    'line length ({:.2f} m).  Crest elevation will be held '
                    'constant at the last profile elevation beyond that '
                    'station.'
                ).format(profile_dist[-1], total_length)
            )

        # ── Step 5: estimate AOI buffer and window ───────────────────── #
        aoi_xoff, aoi_yoff, aoi_xsize, aoi_ysize, aoi_gt = \
            self._compute_aoi_window(
                vertices, dem_meta,
                profile_elev,
                crest_width, fill_slope_left, fill_slope_right, feedback)

        # ── Step 6: read DEM AOI window ──────────────────────────────── #
        dem_aoi, nodata_mask = self._read_dem_window(
            dem_meta, aoi_xoff, aoi_yoff, aoi_xsize, aoi_ysize, feedback)

        dem_meta['ds'] = None   # release file handle

        # ── Step 7: compute embankment surface and apply fill ─────────── #
        z_new = self._apply_fill(
            dem_aoi, nodata_mask, aoi_gt,
            segments, stations,
            profile_dist, profile_elev,
            crest_width, fill_slope_left, fill_slope_right,
            dem_meta['nodata'], feedback)

        # ── Step 8: write output ─────────────────────────────────────── #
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
                self.tr('Invalid embankment centerline source.'))

        crest_width = self.parameterAsDouble(
            parameters, self.CREST_WIDTH, context)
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

        return (dem_layer, line_source, crest_width, fill_slope_left,
                fill_slope_right, dist_arr, elev_arr, patch_only, output_path)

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
        embankment centerline vertices in the DEM CRS.
        """
        features = list(line_source.getFeatures(QgsFeatureRequest()))
        if not features:
            raise QgsProcessingException(
                self.tr('Embankment line layer contains no features.'))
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
                self.tr('Embankment line must have at least two vertices.'))

        feedback.pushInfo(
            self.tr('Embankment line: {} vertices').format(len(vertices)))

        return vertices

    # ------------------------------------------------------------------ #
    # Step 4 — Build segment arrays and cumulative station distances       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _build_segments(vertices, feedback):
        """
        Returns:
          segments : list of (x0, y0, x1, y1, seg_len) per segment
          stations : cumulative distances at each vertex (len = n_vertices)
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
    # Step 5 — Compute AOI window                                         #
    # ------------------------------------------------------------------ #

    def _compute_aoi_window(self, vertices, dem_meta,
                            profile_elev,
                            crest_width, fill_slope_left, fill_slope_right,
                            feedback):
        """
        Estimates the maximum horizontal reach of the embankment cross-section
        using the maximum profile elevation and minimum terrain as the
        worst-case fill height.
        """
        gt = dem_meta['gt']
        band = dem_meta['band']
        nodata = dem_meta['nodata']

        xs = [v[0] for v in vertices]
        ys = [v[1] for v in vertices]
        line_xmin, line_xmax = min(xs), max(xs)
        line_ymin, line_ymax = min(ys), max(ys)

        xoff, yoff, xsize, ysize = self._bbox_to_window(
            line_xmin, line_ymin, line_xmax, line_ymax,
            gt, dem_meta['nx'], dem_meta['ny'])

        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                self.tr('Embankment line is outside the DEM extent.'))

        preview = band.ReadAsArray(
            xoff, yoff, xsize, ysize).astype(np.float64)
        valid = (preview != nodata) if nodata is not None \
            else np.ones(preview.shape, dtype=bool)

        if not valid.any():
            raise QgsProcessingException(
                self.tr(
                    'No valid DEM pixels within embankment line bounding box.'))

        terrain_min = float(preview[valid].min())
        del preview

        # Worst-case height: highest crest against lowest terrain
        max_crest = float(profile_elev.max())
        max_height = max(0.0, max_crest - terrain_min)

        max_fill_slope = max(fill_slope_left, fill_slope_right)
        buffer_m = crest_width / 2.0 + max_height * max_fill_slope
        buffer_m = max(buffer_m, crest_width)
        buffer_m *= 1.05   # 5 % safety margin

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
    # Step 6 — Windowed DEM read                                          #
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
    # Step 7 — Compute embankment surface and apply fill (vectorized)     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_fill(dem_aoi, nodata_mask, aoi_gt,
                    segments, stations,
                    profile_dist, profile_elev,
                    crest_width, fill_slope_left, fill_slope_right,
                    nodata, feedback):
        """
        For every AOI pixel:
          1. Find nearest point on the polyline → perpendicular distance,
             station along line, and signed side (left / right).
          2. Interpolate crest elevation from the profile table:
               z_crest = np.interp(station, profile_dist, profile_elev)
          3. Compute embankment surface elevation:
               half_crest = crest_width / 2
               if perp <= half_crest:  z_embank = z_crest   (flat crest)
               else (left side):  z_embank = z_crest - (perp - half_crest) / fill_slope_left
               else (right side): z_embank = z_crest - (perp - half_crest) / fill_slope_right
          4. Fill-only:
               z_new = max(terrain, z_embank) — only when z_embank > terrain

        Left / right: cross product of segment direction with pixel vector;
        positive → left bank.
        """
        ny, nx = dem_aoi.shape

        col_idx = np.arange(nx, dtype=np.float64)
        row_idx = np.arange(ny, dtype=np.float64)
        px_x = aoi_gt[0] + (col_idx + 0.5) * aoi_gt[1]
        px_y = aoi_gt[3] - (row_idx + 0.5) * abs(aoi_gt[5])
        # px_y is sorted descending (north → south)
        px_y_neg = -px_y   # ascending, for searchsorted

        # ── Compute max perpendicular reach for spatial culling ───── #
        valid_terrain = dem_aoi[~nodata_mask]
        if valid_terrain.size == 0:
            return dem_aoi.copy()
        terrain_min = float(valid_terrain.min())
        max_crest = float(profile_elev.max())
        max_height = max(0.0, max_crest - terrain_min)
        max_fill_slope = max(fill_slope_left, fill_slope_right)
        max_reach = crest_width / 2.0 + max_height * max_fill_slope
        max_reach = max(max_reach, crest_width)
        max_reach *= 1.10   # safety margin

        n_segs = len(segments)
        feedback.pushInfo(
            'Computing nearest-point-on-line for {} segments '
            '(AOI {}×{} px, max reach {:.1f} m)...'.format(
                n_segs, nx, ny, max_reach))

        min_perp = np.full((ny, nx), np.inf, dtype=np.float64)
        min_station = np.zeros((ny, nx), dtype=np.float64)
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

            dx = x1 - x0
            dy = y1 - y0

            # Broadcast to (nr, nc) via outer operations
            dX = sx[np.newaxis, :] - x0          # (1, nc)
            dY = sy[:, np.newaxis] - y0          # (nr, 1)

            t = (dX * dx + dY * dy) / (seg_len * seg_len)
            t = np.clip(t, 0.0, 1.0)

            cx = x0 + t * dx
            cy = y0 + t * dy

            perp = np.sqrt((sx[np.newaxis, :] - cx) ** 2
                           + (sy[:, np.newaxis] - cy) ** 2)
            station = stations[i] + t * seg_len

            # Cross product: positive → pixel is LEFT of flow direction
            cross = dx * dY - dy * dX

            sub_perp = min_perp[r0:r1, c0:c1]
            sub_station = min_station[r0:r1, c0:c1]
            sub_side = min_side[r0:r1, c0:c1]
            closer = perp < sub_perp
            sub_perp[closer] = perp[closer]
            sub_station[closer] = station[closer]
            sub_side[closer] = cross[closer]

            feedback.setProgress(int(50 * (i + 1) / n_segs))

        # Interpolate crest elevation from the profile table.
        # np.interp clamps to the endpoint values outside the range.
        z_crest = np.interp(min_station, profile_dist, profile_elev)

        half_crest = crest_width / 2.0
        on_crest = min_perp <= half_crest
        on_left = min_side >= 0.0

        # Side slope drops away from the crest edge downward
        with np.errstate(divide='ignore', invalid='ignore'):
            side_drop = np.where(
                on_left,
                (min_perp - half_crest) / fill_slope_left,
                (min_perp - half_crest) / fill_slope_right,
            )

        z_embank = np.where(
            on_crest,
            z_crest,
            z_crest - side_drop,
        )

        # Fill only: only raise terrain, never lower it
        z_new = dem_aoi.copy()
        fill = (z_embank > dem_aoi) & (~nodata_mask)
        z_new[fill] = z_embank[fill]

        if nodata is not None:
            z_new[nodata_mask] = nodata

        feedback.pushInfo(
            'Filled {} pixels out of {} AOI pixels.'.format(
                int(fill.sum()), ny * nx))

        return z_new

    # ------------------------------------------------------------------ #
    # Step 8 — Write output raster                                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _write_output(output_path, z_new, aoi_xoff, aoi_yoff, aoi_gt,
                      dem_path, nodata, patch_only, feedback):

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
    # Utility: geographic bbox → snapped pixel window                     #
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
        return FillHighGroundAlgorithm()
