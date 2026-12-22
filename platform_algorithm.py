# -*- coding: utf-8 -*-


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
from .raster_output import write_output  # noqa: E402
from .segments import build_segments, nearest_on_segments  # noqa: E402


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
                geom, dem_aoi, nodata_mask, aoi_gt,
                platform_elev, fill_slope, cut_slope, feedback)
            return self._apply_platform_formula(
                dem_aoi, inside, dist, nodata_mask,
                platform_elev, fill_slope, cut_slope,
                dem_meta['nodata'], feedback)

        bbox = (poly_bbox.xMinimum(), poly_bbox.yMinimum(),
                poly_bbox.xMaximum(), poly_bbox.yMaximum())
        z_new, aoi_xoff, aoi_yoff, aoi_gt = grow_aoi(
            dem_meta, bbox, buffer_m, compute, feedback)

        dem_meta['ds'] = None   # release file handle

        write_output(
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

        def rise(slope):
            # A slope of 0 (H:V) is a vertical wall
            return d / slope if slope > 0 else np.where(d > 0, np.inf, 0.0)

        with np.errstate(divide='ignore', invalid='ignore'):
            z_fill = platform_elev - rise(fill_slope)   # fill ramp elevation
            z_cut = platform_elev + rise(cut_slope)     # cut  ramp elevation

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
    # Utility: distance to the polygon edge                               #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _distance_from_polygon_edge(geom, dem_aoi, nodata_mask, aoi_gt,
                                    platform_elev, fill_slope, cut_slope,
                                    feedback):
        """
        Returns the distance in map units from every pixel centre to the
        polygon boundary itself (not to its rasterized version, which would
        shift the slopes by up to one pixel).  Pixels that no slope can reach
        are left at an infinite distance.
        """
        valid = dem_aoi[~nodata_mask]
        if valid.size == 0:
            return np.full(dem_aoi.shape, np.inf)
        max_reach = max(
            (platform_elev - float(valid.min())) * fill_slope,
            (float(valid.max()) - platform_elev) * cut_slope,
            0.0) * 1.10 + max(aoi_gt[1], abs(aoi_gt[5]))

        polygons = geom.asMultiPolygon() if geom.isMultipart() \
            else [geom.asPolygon()]
        rings = [[(pt.x(), pt.y()) for pt in ring]
                 for polygon in polygons for ring in polygon]
        segments, stations = build_segments(rings)
        dist, _, _ = nearest_on_segments(
            segments, stations, aoi_gt, dem_aoi.shape, max_reach, feedback)
        return dist

    def createInstance(self):
        return PlatformPolygonAlgorithm()
