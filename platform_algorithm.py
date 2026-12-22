# -*- coding: utf-8 -*-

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
        'GDAL Python bindings are required for PlatformAlgorithm.') from e

from .aoi import bbox_to_window, grow_aoi, read_window  # noqa: E402


class PlatformPolygonAlgorithm(QgsProcessingAlgorithm):
    """
    Creates a terrain platform: flat at a user-defined elevation inside a
    polygon, with fill and cut slopes radiating outward until they meet the
    unmodified terrain.  Only reads/writes the AOI window of the DEM (SPEC
    compliant).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_POLYGON = 'INPUT_POLYGON'
    PLATFORM_ELEVATION = 'PLATFORM_ELEVATION'
    FILL_SLOPE = 'FILL_SLOPE'
    CUT_SLOPE = 'CUT_SLOPE'
    PATCH_ONLY = 'PATCH_ONLY'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('PlatformPolygonAlgorithm', string)

    def name(self):
        return 'platform_polygon'

    def displayName(self):
        return self.tr('Platform (Polygon)')

    def group(self):
        return self.tr('Tools')

    def groupId(self):
        return 'tools'

    def shortHelpString(self):
        return self.tr(
            'Creates a flat platform at a user-defined elevation inside a '
            'polygon, with cut or fill slopes that connect the platform edge '
            'smoothly to the surrounding unmodified terrain.\n\n'
            'Fill slope and Cut slope are expressed as H:V ratios '
            '(e.g. 3 means 3 m horizontal per 1 m vertical).\n\n'
            'The output is a patch raster covering only the modified area.'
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
                self.INPUT_POLYGON,
                self.tr('Platform polygon'),
                types=[QgsProcessing.TypeVectorPolygon],
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.PLATFORM_ELEVATION,
                self.tr('Platform elevation'),
                type=QgsProcessingParameterNumber.Double,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.FILL_SLOPE,
                self.tr('Fill slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=3.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CUT_SLOPE,
                self.tr('Cut slope (H:V)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=2.0,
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
                self.tr('Output raster'),
            )
        )

    # ------------------------------------------------------------------ #
    # Main processing — orchestration only                                #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):

        dem_layer, poly_source, platform_elev, fill_slope, cut_slope, \
            patch_only, output_path = self._read_inputs(
                parameters, context, feedback)

        dem_meta = self._open_dem(dem_layer.source(), feedback)

        geom, poly_bbox = self._get_polygon_in_dem_crs(
            poly_source, dem_layer, feedback)

        buffer_m = self._estimate_slope_buffer(
            dem_meta, poly_bbox, platform_elev, fill_slope, cut_slope,
            feedback)

        def compute(dem_aoi, nodata_mask, aoi_gt):
            ysize, xsize = dem_aoi.shape
            inside = self._rasterize_polygon(
                geom, aoi_gt, xsize, ysize, dem_meta['crs_wkt'], feedback)
            dist = self._distance_from_polygon_edge(
                inside, dem_meta['px_w'], dem_meta['px_h'], feedback)
            return self._apply_platform_formula(
                dem_aoi, inside, dist, nodata_mask,
                platform_elev, fill_slope, cut_slope,
                dem_meta['nodata'], feedback)

        bbox = (poly_bbox.xMinimum(), poly_bbox.yMinimum(),
                poly_bbox.xMaximum(), poly_bbox.yMaximum())
        z_new, aoi_xoff, aoi_yoff, aoi_gt = grow_aoi(
            dem_meta, bbox, buffer_m, compute, feedback)

        dem_meta['ds'] = None   # release file handle

        self._write_output(
            output_path, z_new, aoi_xoff, aoi_yoff, aoi_gt,
            dem_layer.source(), dem_meta['nodata'], patch_only, feedback)

        return {self.OUTPUT_RASTER: output_path}

    # ------------------------------------------------------------------ #
    # Step 1 — Read and validate algorithm parameters                     #
    # ------------------------------------------------------------------ #

    def _read_inputs(self, parameters, context, feedback):
        """Extracts and validates all user-supplied parameters."""
        dem_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_DEM, context)
        if dem_layer is None or not dem_layer.isValid():
            raise QgsProcessingException(self.tr('Invalid DEM layer.'))

        poly_source = self.parameterAsSource(
            parameters, self.INPUT_POLYGON, context)
        if poly_source is None:
            raise QgsProcessingException(self.tr('Invalid polygon source.'))

        platform_elev = self.parameterAsDouble(
            parameters, self.PLATFORM_ELEVATION, context)
        fill_slope = self.parameterAsDouble(
            parameters, self.FILL_SLOPE, context)
        cut_slope = self.parameterAsDouble(
            parameters, self.CUT_SLOPE, context)
        patch_only = self.parameterAsBoolean(
            parameters, self.PATCH_ONLY, context)
        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RASTER, context)

        return dem_layer, poly_source, platform_elev, fill_slope, \
            cut_slope, patch_only, output_path

    # ------------------------------------------------------------------ #
    # Step 2 — Open DEM and collect metadata                              #
    # ------------------------------------------------------------------ #

    def _open_dem(self, dem_path, feedback):
        """
        Opens the DEM with GDAL and returns a dict with all metadata needed
        by downstream steps.  The caller is responsible for setting
        meta['ds'] = None when reads are done.
        """
        feedback.pushInfo(self.tr('Reading DEM metadata...'))
        ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException(
                self.tr('Cannot open DEM: {}').format(dem_path))

        gt = ds.GetGeoTransform()   # (xmin, px_w, rot_x, ymax, rot_y, -px_h)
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
    # Step 3 — Extract polygon and reproject to DEM CRS if needed         #
    # ------------------------------------------------------------------ #

    def _get_polygon_in_dem_crs(self, poly_source, dem_layer, feedback):
        """
        Reads the first feature from the polygon source, reprojects its
        geometry to the DEM CRS when necessary, and returns (geom, bbox).
        """
        features = list(poly_source.getFeatures(QgsFeatureRequest()))
        if not features:
            raise QgsProcessingException(
                self.tr('Polygon layer contains no features.'))
        if len(features) > 1:
            feedback.pushInfo(
                self.tr('Multiple features found; using only the first.'))

        geom = features[0].geometry()

        poly_crs = poly_source.sourceCrs()
        dem_crs = dem_layer.crs()
        if poly_crs != dem_crs:
            feedback.pushInfo(self.tr('Reprojecting polygon to DEM CRS...'))
            transform = QgsCoordinateTransform(
                poly_crs, dem_crs, QgsProject.instance())
            geom.transform(transform)

        return geom, geom.boundingBox()

    # ------------------------------------------------------------------ #
    # Step 4 — Estimate the slope buffer around the polygon               #
    # ------------------------------------------------------------------ #

    def _estimate_slope_buffer(self, dem_meta, poly_bbox, platform_elev,
                               fill_slope, cut_slope, feedback):
        """
        Does a first-pass read of DEM pixels within the polygon bounding box
        to determine terrain min/max, then estimates the horizontal
        distance that fill and cut slopes can reach.  Returns buffer_m.
        """
        gt = dem_meta['gt']

        xoff, yoff, xsize, ysize = bbox_to_window(
            poly_bbox.xMinimum(), poly_bbox.yMinimum(),
            poly_bbox.xMaximum(), poly_bbox.yMaximum(),
            gt, dem_meta['nx'], dem_meta['ny'])

        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                self.tr('Polygon is outside the DEM extent.'))

        preview, preview_mask = read_window(
            dem_meta, xoff, yoff, xsize, ysize)
        valid = ~preview_mask

        if not valid.any():
            raise QgsProcessingException(
                self.tr('No valid DEM pixels within polygon bounding box.'))

        terrain_min = float(preview[valid].min())
        terrain_max = float(preview[valid].max())
        del preview

        fill_run = max(0.0, platform_elev - terrain_min) * fill_slope
        cut_run = max(0.0, terrain_max - platform_elev) * cut_slope
        buffer_m = max(fill_run, cut_run) * 1.05   # 5 % safety margin

        feedback.pushInfo(
            self.tr('Terrain range [{:.2f}, {:.2f}], slope buffer = {:.2f} m'
                    ).format(terrain_min, terrain_max, buffer_m))

        return buffer_m

    # ------------------------------------------------------------------ #
    # Step 7 — Apply platform elevation and slope formula                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_platform_formula(dem_aoi, inside, dist, nodata_mask,
                                platform_elev, fill_slope, cut_slope,
                                nodata, feedback):
        """
        Builds the modified elevation array z_new:

          Interior (inside polygon):
            z_new = platform_elev  (flat pad)

          Exterior:
            fill ramp: z_fill = platform_elev - distance / fill_slope
              → rises from terrain up to platform edge (fill region)
            cut ramp:  z_cut  = platform_elev + distance / cut_slope
              → drops from terrain down to platform edge (cut region)

            At every exterior pixel exactly one ramp is geometrically active:
              - fill active when platform > terrain: use max(z_fill, terrain)
              - cut  active when platform < terrain: use min(z_cut,  terrain)
              - level terrain: both ramps equal terrain → no change

          NoData pixels are preserved unchanged.
        """
        z_new = dem_aoi.copy()

        # ── Interior: flat platform ────────────────────────────────────── #
        z_new[inside == 1] = platform_elev

        # ── Exterior: slope transition ─────────────────────────────────── #
        exterior = (inside == 0) & (~nodata_mask)
        d = dist[exterior]
        z_terrain_ext = dem_aoi[exterior]

        with np.errstate(divide='ignore', invalid='ignore'):
            z_fill = platform_elev - d / fill_slope   # fill ramp elevation
            z_cut = platform_elev + d / cut_slope     # cut  ramp elevation

            # For fill areas: clamp ramp so it never goes below original terrain
            z_after_fill = np.maximum(z_fill, z_terrain_ext)

            # For cut areas: clamp ramp so it never goes above original terrain
            z_after_cut = np.minimum(z_cut, z_terrain_ext)

            # Select: if fill ramp raised the terrain, use it; otherwise use cut
            z_new[exterior] = np.where(
                z_after_fill > z_terrain_ext,
                z_after_fill,
                z_after_cut,
            )

        # ── Preserve NoData ────────────────────────────────────────────── #
        if nodata is not None:
            z_new[nodata_mask] = nodata

        return z_new

    # ------------------------------------------------------------------ #
    # Step 8 — Write output raster                                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _write_output(output_path, z_new, aoi_xoff, aoi_yoff, aoi_gt,
                      dem_path, nodata, patch_only, feedback):
        """
        Two modes controlled by patch_only:

        patch_only=False (default):
          1. OS-level binary copy of the full base DEM via shutil.copy2
             (no decompression / recompression — much faster than CreateCopy).
          2. Open the copy in GA_Update mode; GDAL rewrites only the blocks
             that overlap the AOI window.

        patch_only=True:
          Writes a small GeoTIFF covering the AOI extent only, skipping the
          full-DEM copy entirely.  Useful for previewing or SPEC patch stacks.
        """
        if patch_only:
            feedback.pushInfo('Writing AOI patch raster only...')
            aoi_nx = z_new.shape[1]
            aoi_ny = z_new.shape[0]
            driver = gdal.GetDriverByName('GTiff')
            out_ds = driver.Create(
                output_path, aoi_nx, aoi_ny, 1, gdal.GDT_Float32,
                options=[
                    'COMPRESS=DEFLATE',
                    'TILED=YES',
                    'BLOCKXSIZE=256',
                    'BLOCKYSIZE=256',
                    'BIGTIFF=IF_SAFER',
                ],
            )
            if out_ds is None:
                raise QgsProcessingException(
                    'Cannot create patch raster: {}'.format(output_path))
            out_ds.SetGeoTransform(aoi_gt)
            # Reuse projection from the source DEM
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

        # ── Full DEM mode ──────────────────────────────────────────────── #
        feedback.pushInfo('Copying base DEM to output (binary copy)...')

        if not os.path.isfile(dem_path):
            raise QgsProcessingException(
                'DEM path is not a plain file; cannot do binary copy: {}'
                .format(dem_path))

        shutil.copy2(dem_path, output_path)

        # Copy sidecar files so the output is self-consistent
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
    # Utility: rasterize a QgsGeometry polygon into a numpy mask          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _rasterize_polygon(geom, aoi_gt, nx, ny, crs_wkt, feedback):
        """
        Burns a QgsGeometry polygon into an in-memory array of shape
        (ny, nx).  Returns a uint8 array: 1 = inside, 0 = outside.
        """
        wkt = geom.asWkt()
        ogr_geom = ogr.CreateGeometryFromWkt(wkt)
        if ogr_geom is None:
            raise QgsProcessingException(
                'Failed to convert polygon geometry to OGR.')

        # Build an in-memory OGR layer containing the polygon
        mem_driver = ogr.GetDriverByName('Memory')
        mem_ds = mem_driver.CreateDataSource('memdata')
        srs = osr.SpatialReference()
        srs.ImportFromWkt(crs_wkt)
        lyr = mem_ds.CreateLayer('poly', srs=srs, geom_type=ogr.wkbPolygon)
        feat = ogr.Feature(lyr.GetLayerDefn())
        feat.SetGeometry(ogr_geom)
        lyr.CreateFeature(feat)

        # Burn into an in-memory GDAL raster
        mem_raster_driver = gdal.GetDriverByName('MEM')
        mask_ds = mem_raster_driver.Create('', nx, ny, 1, gdal.GDT_Byte)
        mask_ds.SetGeoTransform(aoi_gt)
        mask_ds.SetProjection(crs_wkt)
        mask_band = mask_ds.GetRasterBand(1)
        mask_band.Fill(0)
        gdal.RasterizeLayer(mask_ds, [1], lyr, burn_values=[1])

        inside = mask_band.ReadAsArray().astype(np.uint8)
        mask_ds = None
        mem_ds = None
        return inside

    # ------------------------------------------------------------------ #
    # Utility: Euclidean distance to the nearest polygon edge pixel       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _distance_from_polygon_edge(inside, px_w, px_h, feedback):
        """
        Returns an array (same shape as `inside`) with the Euclidean distance
        in map units from every pixel to the nearest polygon-edge pixel.

        Uses scipy.ndimage.distance_transform_edt when available (fast,
        anisotropy-aware).  Falls back to a chunked numpy scan otherwise.
        """
        try:
            from scipy.ndimage import distance_transform_edt
            # sampling=(row_size, col_size) converts pixels → map units
            dist = distance_transform_edt(
                inside == 0, sampling=(px_h, px_w))
            return dist.astype(np.float64)
        except ImportError:
            feedback.pushInfo(
                'scipy not available; using numpy distance approximation.')

        # ── Numpy fallback ─────────────────────────────────────────────── #
        # Edge pixels: inside == 1 with at least one outside neighbour
        ny, nx = inside.shape
        padded = np.pad(inside, 1, mode='constant', constant_values=0)
        neighbor_sum = (
            padded[:-2, 1:-1] + padded[2:, 1:-1] +
            padded[1:-1, :-2] + padded[1:-1, 2:]
        )
        edge = (inside == 1) & (neighbor_sum < 4)
        edge_rows, edge_cols = np.where(edge)

        if edge_rows.size == 0:
            return np.zeros(inside.shape, dtype=np.float64)

        ext_rows, ext_cols = np.where(inside == 0)
        dist = np.zeros(inside.shape, dtype=np.float64)

        chunk = 4096
        for start in range(0, ext_rows.size, chunk):
            er = ext_rows[start:start + chunk]
            ec = ext_cols[start:start + chunk]
            dr = (er[:, None] - edge_rows[None, :]).astype(np.float64) * px_h
            dc = (ec[:, None] - edge_cols[None, :]).astype(np.float64) * px_w
            dist[er, ec] = np.sqrt(dr ** 2 + dc ** 2).min(axis=1)

        return dist

    def createInstance(self):
        return PlatformPolygonAlgorithm()
