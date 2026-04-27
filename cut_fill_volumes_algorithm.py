# -*- coding: utf-8 -*-

import math

import numpy as np

from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterRasterLayer,
    QgsWkbTypes,
)

try:
    from osgeo import gdal, ogr, osr
    gdal.UseExceptions()
except ImportError as e:
    raise ImportError(
        'GDAL Python bindings are required for CutFillVolumesAlgorithm.'
    ) from e


class CutFillVolumesAlgorithm(QgsProcessingAlgorithm):
    """
    Computes cut/fill volumes between an original and a modified DEM.

    For each connected region where the modified terrain is lower than the
    original (cut / excavation) or higher (fill / embankment), the algorithm
    creates a polygon feature with geometric and volumetric attributes.

    Both DEMs must share the same CRS, pixel size, and grid alignment.
    Only the overlapping extent is processed (windowed I/O).
    """

    INPUT_ORIGINAL_DEM = 'INPUT_ORIGINAL_DEM'
    INPUT_MODIFIED_DEM = 'INPUT_MODIFIED_DEM'
    OUTPUT_CUT = 'OUTPUT_CUT'
    OUTPUT_FILL = 'OUTPUT_FILL'

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('CutFillVolumesAlgorithm', string)

    def name(self):
        return 'cutfillvolumes'

    def displayName(self):
        return self.tr('Cut/Fill Volumes')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Computes cut and fill volumes between an original DEM and '
            'a modified DEM.\n\n'
            'The algorithm identifies connected regions where the terrain '
            'was excavated (cut) or filled and creates polygon features '
            'for each region.\n\n'
            'Each polygon includes: area, perimeter, mean/max/min '
            'elevation from the modified DEM, and the earth volume '
            'computed from the elevation difference.\n\n'
            'Both DEMs must share the same CRS, pixel size, and grid '
            'alignment.'
        )

    def createInstance(self):
        return CutFillVolumesAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_ORIGINAL_DEM,
                self.tr('Original DEM'),
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_MODIFIED_DEM,
                self.tr('Modified DEM'),
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_CUT,
                self.tr('Cut (excavation) polygons'),
                type=QgsProcessing.TypeVectorPolygon,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_FILL,
                self.tr('Fill (embankment) polygons'),
                type=QgsProcessing.TypeVectorPolygon,
            )
        )

    # ------------------------------------------------------------------ #
    # Main processing — orchestration only                                #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):

        # ── Step 1: read and validate inputs ────────────────────────── #
        orig_layer, mod_layer = self._read_inputs(parameters, context)

        # ── Step 2: open DEMs and collect metadata ──────────────────── #
        orig_meta = self._open_dem(orig_layer.source(), 'Original', feedback)
        mod_meta = self._open_dem(mod_layer.source(), 'Modified', feedback)

        # ── Step 3: validate CRS and grid alignment ─────────────────── #
        self._validate_alignment(orig_meta, mod_meta, feedback)

        # ── Step 4: compute overlap window ──────────────────────────── #
        win = self._compute_overlap_window(orig_meta, mod_meta, feedback)

        # ── Step 5: read overlap arrays and compute difference ──────── #
        mod_arr, diff_arr, nodata_mask = self._read_and_diff(
            orig_meta, mod_meta, win, feedback)

        # Release file handles
        orig_meta['ds'] = None
        mod_meta['ds'] = None

        feedback.setProgress(10)

        # ── Step 6: build output fields and sinks ───────────────────── #
        fields = self._build_fields()
        crs = QgsCoordinateReferenceSystem(orig_meta['crs_wkt'])

        (cut_sink, cut_dest) = self.parameterAsSink(
            parameters, self.OUTPUT_CUT, context,
            fields, QgsWkbTypes.Polygon, crs)
        (fill_sink, fill_dest) = self.parameterAsSink(
            parameters, self.OUTPUT_FILL, context,
            fields, QgsWkbTypes.Polygon, crs)

        if cut_sink is None or fill_sink is None:
            raise QgsProcessingException(
                self.tr('Could not create output sinks.'))

        # ── Step 7: polygonize and write cut regions ────────────────── #
        pixel_area = orig_meta['px_w'] * orig_meta['px_h']
        overlap_gt = win['gt']

        feedback.pushInfo(self.tr('Processing cut regions...'))
        cut_count = self._polygonize_and_write(
            diff_arr, mod_arr, nodata_mask,
            overlap_gt, pixel_area, 'CUT',
            cut_sink, fields, feedback, progress_base=10, progress_span=40)

        # ── Step 8: polygonize and write fill regions ───────────────── #
        feedback.pushInfo(self.tr('Processing fill regions...'))
        fill_count = self._polygonize_and_write(
            diff_arr, mod_arr, nodata_mask,
            overlap_gt, pixel_area, 'FILL',
            fill_sink, fields, feedback, progress_base=50, progress_span=40)

        feedback.setProgress(100)
        feedback.pushInfo(
            self.tr('Done — Cut polygons: {}, Fill polygons: {}').format(
                cut_count, fill_count))

        return {
            self.OUTPUT_CUT: cut_dest,
            self.OUTPUT_FILL: fill_dest,
        }

    # ------------------------------------------------------------------ #
    # Step 1 — Read and validate algorithm parameters                     #
    # ------------------------------------------------------------------ #

    def _read_inputs(self, parameters, context):
        orig_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_ORIGINAL_DEM, context)
        if orig_layer is None or not orig_layer.isValid():
            raise QgsProcessingException(
                self.tr('Invalid original DEM layer.'))

        mod_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_MODIFIED_DEM, context)
        if mod_layer is None or not mod_layer.isValid():
            raise QgsProcessingException(
                self.tr('Invalid modified DEM layer.'))

        return orig_layer, mod_layer

    # ------------------------------------------------------------------ #
    # Step 2 — Open DEM and collect metadata                              #
    # ------------------------------------------------------------------ #

    def _open_dem(self, dem_path, label, feedback):
        feedback.pushInfo(
            self.tr('Reading {} DEM metadata...').format(label))
        ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException(
                self.tr('Cannot open {} DEM: {}').format(label, dem_path))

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
            self.tr('{} DEM: {}x{} px, res={:.4f}x{:.4f}').format(
                label, meta['nx'], meta['ny'], px_w, px_h))

        return meta

    # ------------------------------------------------------------------ #
    # Step 3 — Validate CRS and grid alignment                            #
    # ------------------------------------------------------------------ #

    def _validate_alignment(self, orig, mod, feedback):
        orig_crs = osr.SpatialReference(orig['crs_wkt'])
        mod_crs = osr.SpatialReference(mod['crs_wkt'])
        if not orig_crs.IsSame(mod_crs):
            raise QgsProcessingException(
                self.tr('DEMs must share the same CRS.'))

        tol = 1e-6

        if (abs(orig['px_w'] - mod['px_w']) > tol or
                abs(orig['px_h'] - mod['px_h']) > tol):
            raise QgsProcessingException(
                self.tr(
                    'DEMs must have the same pixel size. '
                    'Original: {:.6f}x{:.6f}, Modified: {:.6f}x{:.6f}'
                ).format(orig['px_w'], orig['px_h'],
                         mod['px_w'], mod['px_h']))

        x_offset = (mod['xmin'] - orig['xmin']) / orig['px_w']
        y_offset = (orig['ymax'] - mod['ymax']) / orig['px_h']
        if (abs(x_offset - round(x_offset)) > tol or
                abs(y_offset - round(y_offset)) > tol):
            raise QgsProcessingException(
                self.tr('DEMs are not pixel-aligned on the same grid.'))

        feedback.pushInfo(self.tr('Alignment validation passed.'))

    # ------------------------------------------------------------------ #
    # Step 4 — Compute overlap window in pixel coordinates                #
    # ------------------------------------------------------------------ #

    def _compute_overlap_window(self, orig, mod, feedback):
        ox_min = max(orig['xmin'], mod['xmin'])
        ox_max = min(orig['xmax'], mod['xmax'])
        oy_min = max(orig['ymin'], mod['ymin'])
        oy_max = min(orig['ymax'], mod['ymax'])

        if ox_min >= ox_max or oy_min >= oy_max:
            raise QgsProcessingException(
                self.tr('DEMs do not overlap.'))

        o_gt = orig['gt']
        m_gt = mod['gt']

        orig_col = int(round((ox_min - o_gt[0]) / o_gt[1]))
        orig_row = int(round((o_gt[3] - oy_max) / abs(o_gt[5])))
        mod_col = int(round((ox_min - m_gt[0]) / m_gt[1]))
        mod_row = int(round((m_gt[3] - oy_max) / abs(m_gt[5])))

        nx = int(round((ox_max - ox_min) / orig['px_w']))
        ny = int(round((oy_max - oy_min) / orig['px_h']))

        overlap_gt = (ox_min, o_gt[1], 0.0, oy_max, 0.0, o_gt[5])

        feedback.pushInfo(
            self.tr('Overlap window: {}x{} px').format(nx, ny))

        return {
            'orig_col': orig_col, 'orig_row': orig_row,
            'mod_col': mod_col, 'mod_row': mod_row,
            'nx': nx, 'ny': ny,
            'gt': overlap_gt,
        }

    # ------------------------------------------------------------------ #
    # Step 5 — Read overlap arrays and compute difference                  #
    # ------------------------------------------------------------------ #

    def _read_and_diff(self, orig_meta, mod_meta, win, feedback):
        feedback.pushInfo(self.tr('Reading overlap regions...'))

        orig_arr = orig_meta['band'].ReadAsArray(
            win['orig_col'], win['orig_row'], win['nx'], win['ny'])
        mod_arr = mod_meta['band'].ReadAsArray(
            win['mod_col'], win['mod_row'], win['nx'], win['ny'])

        if orig_arr is None or mod_arr is None:
            raise QgsProcessingException(
                self.tr('Failed to read raster data in overlap window.'))

        orig_arr = orig_arr.astype(np.float64)
        mod_arr = mod_arr.astype(np.float64)

        nodata_mask = np.zeros(orig_arr.shape, dtype=bool)
        if orig_meta['nodata'] is not None:
            nodata_mask |= (orig_arr == orig_meta['nodata'])
        if mod_meta['nodata'] is not None:
            nodata_mask |= (mod_arr == mod_meta['nodata'])

        diff_arr = mod_arr - orig_arr
        diff_arr[nodata_mask] = 0.0

        valid = ~nodata_mask
        if np.any(valid):
            feedback.pushInfo(
                self.tr('Difference range: [{:.4f}, {:.4f}]').format(
                    float(np.min(diff_arr[valid])),
                    float(np.max(diff_arr[valid]))))
        else:
            feedback.pushWarning(
                self.tr('No valid (non-nodata) pixels in overlap.'))

        return mod_arr, diff_arr, nodata_mask

    # ------------------------------------------------------------------ #
    # Step 6 — Build output field definitions                              #
    # ------------------------------------------------------------------ #

    def _build_fields(self):
        fields = QgsFields()
        fields.append(QgsField('area', QVariant.Double))
        fields.append(QgsField('perimeter', QVariant.Double))
        fields.append(QgsField('elev_mean', QVariant.Double))
        fields.append(QgsField('elev_max', QVariant.Double))
        fields.append(QgsField('elev_min', QVariant.Double))
        fields.append(QgsField('volume', QVariant.Double))
        return fields

    # ------------------------------------------------------------------ #
    # Step 7 — Polygonize mask and write features with zonal stats         #
    # ------------------------------------------------------------------ #

    def _polygonize_and_write(self, diff_arr, mod_arr, nodata_mask,
                              overlap_gt, pixel_area, zone_type,
                              sink, fields, feedback,
                              progress_base=0, progress_span=50):
        """
        Build a binary mask for *zone_type* ('CUT' or 'FILL'), polygonize
        it, compute per-polygon zonal statistics, and write QgsFeatures
        to *sink*.  Returns the number of features written.
        """
        # ── Build binary mask ────────────────────────────────────────── #
        if zone_type == 'CUT':
            mask = (~nodata_mask) & (diff_arr < 0)
        else:
            mask = (~nodata_mask) & (diff_arr > 0)

        if not np.any(mask):
            feedback.pushInfo(
                self.tr('No {} regions found.').format(zone_type.lower()))
            return 0

        # ── Create in-memory raster for the mask ─────────────────────── #
        ny, nx = mask.shape
        mem_drv = gdal.GetDriverByName('MEM')
        mask_ds = mem_drv.Create('', nx, ny, 1, gdal.GDT_Byte)
        mask_ds.SetGeoTransform(overlap_gt)
        mask_band = mask_ds.GetRasterBand(1)
        mask_band.SetNoDataValue(0)
        mask_band.WriteArray(mask.astype(np.uint8))

        # ── Create in-memory OGR layer for polygonize output ─────────── #
        ogr_drv = ogr.GetDriverByName('Memory')
        ogr_ds = ogr_drv.CreateDataSource('')
        ogr_lyr = ogr_ds.CreateLayer('polygons', geom_type=ogr.wkbPolygon)
        dn_field = ogr.FieldDefn('DN', ogr.OFTInteger)
        ogr_lyr.CreateField(dn_field)

        # ── Polygonize — mask_band used as both source and validity ──── #
        gdal.Polygonize(mask_band, mask_band, ogr_lyr, 0)

        feat_count = ogr_lyr.GetFeatureCount()
        feedback.pushInfo(
            self.tr('{} raw polygons: {}').format(zone_type, feat_count))

        # ── Iterate polygons, compute stats, write to sink ───────────── #
        ogr_lyr.ResetReading()
        written = 0
        ogr_feat = ogr_lyr.GetNextFeature()

        while ogr_feat is not None:
            if feedback.isCanceled():
                break

            geom = ogr_feat.GetGeometryRef()
            if geom is None or geom.IsEmpty():
                ogr_feat = ogr_lyr.GetNextFeature()
                continue

            stats = self._compute_polygon_stats(
                geom, mod_arr, diff_arr, nodata_mask,
                overlap_gt, pixel_area)

            if stats is not None:
                qgs_geom = QgsGeometry.fromWkt(geom.ExportToWkt())
                feat = QgsFeature(fields)
                feat.setGeometry(qgs_geom)
                feat.setAttributes([
                    stats['area'],
                    stats['perimeter'],
                    stats['elev_mean'],
                    stats['elev_max'],
                    stats['elev_min'],
                    stats['volume'],
                ])
                sink.addFeature(feat)
                written += 1

            # Progress reporting
            if feat_count > 0:
                pct = progress_base + progress_span * (written / feat_count)
                feedback.setProgress(int(pct))

            ogr_feat = ogr_lyr.GetNextFeature()

        # Cleanup GDAL objects
        mask_ds = None
        ogr_ds = None

        return written

    # ------------------------------------------------------------------ #
    # Zonal statistics for a single polygon                                #
    # ------------------------------------------------------------------ #

    def _compute_polygon_stats(self, geom, mod_arr, diff_arr, nodata_mask,
                               overlap_gt, pixel_area):
        """
        Rasterize *geom* into a small window matching its bounding box,
        then sample *mod_arr* and *diff_arr* to compute area, perimeter,
        elevation statistics, and earth volume.

        Returns a dict with the computed values, or None if no valid
        pixels fall inside the polygon.
        """
        env = geom.GetEnvelope()  # (minX, maxX, minY, maxY)
        px_w = overlap_gt[1]
        px_h = abs(overlap_gt[5])

        # ── Polygon bbox → pixel coordinates in overlap arrays ───────── #
        col_min = int(math.floor((env[0] - overlap_gt[0]) / px_w))
        col_max = int(math.ceil((env[1] - overlap_gt[0]) / px_w))
        row_min = int(math.floor((overlap_gt[3] - env[3]) / px_h))
        row_max = int(math.ceil((overlap_gt[3] - env[2]) / px_h))

        col_min = max(0, col_min)
        row_min = max(0, row_min)
        col_max = min(mod_arr.shape[1], col_max)
        row_max = min(mod_arr.shape[0], row_max)

        sub_nx = col_max - col_min
        sub_ny = row_max - row_min
        if sub_nx <= 0 or sub_ny <= 0:
            return None

        # ── Geotransform for the sub-window ──────────────────────────── #
        sub_gt = (
            overlap_gt[0] + col_min * px_w,
            px_w,
            0.0,
            overlap_gt[3] - row_min * px_h,
            0.0,
            -px_h,
        )

        # ── Rasterize polygon into small mask ────────────────────────── #
        mem_drv = gdal.GetDriverByName('MEM')
        small_ds = mem_drv.Create('', sub_nx, sub_ny, 1, gdal.GDT_Byte)
        small_ds.SetGeoTransform(sub_gt)
        small_band = small_ds.GetRasterBand(1)
        small_band.Fill(0)

        tmp_ogr_drv = ogr.GetDriverByName('Memory')
        tmp_ogr_ds = tmp_ogr_drv.CreateDataSource('')
        tmp_lyr = tmp_ogr_ds.CreateLayer('tmp', geom_type=ogr.wkbPolygon)
        tmp_feat = ogr.Feature(tmp_lyr.GetLayerDefn())
        tmp_feat.SetGeometry(geom)
        tmp_lyr.CreateFeature(tmp_feat)

        gdal.RasterizeLayer(small_ds, [1], tmp_lyr, burn_values=[1])

        rast_mask = small_band.ReadAsArray()

        small_ds = None
        tmp_ogr_ds = None

        # ── Sample underlying arrays ─────────────────────────────────── #
        mod_sub = mod_arr[row_min:row_max, col_min:col_max]
        diff_sub = diff_arr[row_min:row_max, col_min:col_max]
        nd_sub = nodata_mask[row_min:row_max, col_min:col_max]

        valid = (rast_mask == 1) & (~nd_sub)
        if not np.any(valid):
            return None

        mod_vals = mod_sub[valid]
        diff_vals = diff_sub[valid]

        # ── Geometric properties from OGR geometry ───────────────────── #
        area = geom.Area()

        perimeter = 0.0
        for i in range(geom.GetGeometryCount()):
            ring = geom.GetGeometryRef(i)
            perimeter += ring.Length()

        return {
            'area':      area,
            'perimeter': perimeter,
            'elev_mean': float(np.mean(mod_vals)),
            'elev_max':  float(np.max(mod_vals)),
            'elev_min':  float(np.min(mod_vals)),
            'volume':    float(np.sum(np.abs(diff_vals)) * pixel_area),
        }
