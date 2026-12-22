# -*- coding: utf-8 -*-
"""
Raster writing shared by the TerraMod tools.
"""

import math
import os
import shutil

import numpy as np
from osgeo import gdal
from qgis.core import QgsProcessingException

_FLOAT_TYPES = (gdal.GDT_Float32, gdal.GDT_Float64)
_CREATION_OPTIONS = [
    'COMPRESS=DEFLATE', 'TILED=YES',
    'BLOCKXSIZE=256', 'BLOCKYSIZE=256', 'BIGTIFF=IF_SAFER',
]


def write_output(output_path, z_new, xoff, yoff, aoi_gt, dem_path, nodata,
                 patch_only, feedback):
    """
    Writes the edited window, either as a small patch raster (patch_only) or
    burned into a full copy of the DEM.
    """
    if patch_only:
        _write_patch(output_path, z_new, aoi_gt, dem_path, nodata)
        feedback.pushInfo('Patch raster written successfully.')
        return

    copy_dem(dem_path, output_path, feedback)
    feedback.pushInfo('Patching AOI window into output...')
    out_ds = gdal.Open(output_path, gdal.GA_Update)
    out_ds.GetRasterBand(1).WriteArray(
        z_new.astype(np.float32), xoff=xoff, yoff=yoff)
    out_ds = None
    refresh_derived(
        output_path, [(xoff, yoff, z_new.shape[1], z_new.shape[0])])
    feedback.pushInfo('Modified DEM written successfully.')


def _write_patch(output_path, z_new, aoi_gt, dem_path, nodata):
    ny, nx = z_new.shape
    out_ds = gdal.GetDriverByName('GTiff').Create(
        output_path, nx, ny, 1, gdal.GDT_Float32, options=_CREATION_OPTIONS)
    out_ds.SetGeoTransform(aoi_gt)
    out_ds.SetProjection(gdal.Open(dem_path).GetProjection())
    band = out_ds.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(nodata)
    band.WriteArray(z_new.astype(np.float32))
    band = None
    out_ds = None


def copy_dem(dem_path, output_path, feedback):
    """
    Copies the DEM so that it can be edited in place.  Floating point DEMs are
    copied byte by byte, which is fast.  Integer DEMs are converted to Float32
    because they cannot store the decimals of the design elevations.
    """
    if not os.path.isfile(dem_path):
        raise QgsProcessingException(
            'DEM path is not a plain file; it cannot be copied: {}'
            .format(dem_path))
    if os.path.exists(output_path) and os.path.samefile(dem_path, output_path):
        raise QgsProcessingException(
            'The output cannot overwrite the input DEM: {}'.format(dem_path))

    # Sidecars of a previous output would describe the wrong raster
    for ext in ('.ovr', '.aux.xml'):
        if os.path.isfile(output_path + ext):
            os.remove(output_path + ext)

    src_ds = gdal.Open(dem_path)
    data_type = src_ds.GetRasterBand(1).DataType
    if data_type not in _FLOAT_TYPES:
        feedback.pushInfo(
            'The DEM stores integers ({}); the output is written as Float32 '
            'to keep decimals.'.format(gdal.GetDataTypeName(data_type)))
        out_ds = gdal.Translate(
            output_path, src_ds, format='GTiff', outputType=gdal.GDT_Float32,
            creationOptions=_CREATION_OPTIONS)
        out_ds = None
        src_ds = None
        return
    src_ds = None

    feedback.pushInfo('Copying base DEM to output (binary copy)...')
    shutil.copy2(dem_path, output_path)
    for ext in ('.ovr', '.aux.xml', '.prj', '.wld'):
        if os.path.isfile(dem_path + ext):
            shutil.copy2(dem_path + ext, output_path + ext)


def refresh_derived(path, windows):
    """
    Updates what a raster stores about itself after editing some windows
    (xoff, yoff, xsize, ysize): overviews are recomputed only there, and saved
    statistics are discarded.
    """
    ds = gdal.Open(path, gdal.GA_Update)
    band = ds.GetRasterBand(1)
    nx, ny = ds.RasterXSize, ds.RasterYSize

    metadata = band.GetMetadata()
    kept = {k: v for k, v in metadata.items()
            if not k.startswith('STATISTICS_')}
    if len(kept) != len(metadata):
        band.SetMetadata(kept)

    if band.GetOverviewCount():
        # Second handle that ignores overviews: otherwise GDAL would answer
        # the reduced reads below from the outdated ones.
        full = gdal.OpenEx(path, gdal.OF_RASTER,
                           open_options=['OVERVIEW_LEVEL=NONE'])
        full_band = full.GetRasterBand(1)
        for i in range(band.GetOverviewCount()):
            ov = band.GetOverview(i)
            fx, fy = nx / ov.XSize, ny / ov.YSize
            for xoff, yoff, xsize, ysize in windows:
                c0, r0 = int(xoff / fx), int(yoff / fy)
                c1 = min(math.ceil((xoff + xsize) / fx), ov.XSize)
                r1 = min(math.ceil((yoff + ysize) / fy), ov.YSize)
                data = full_band.ReadAsArray(
                    c0 * fx, r0 * fy,
                    min((c1 - c0) * fx, nx - c0 * fx),
                    min((r1 - r0) * fy, ny - r0 * fy),
                    buf_xsize=c1 - c0, buf_ysize=r1 - r0,
                    resample_alg=gdal.GRIORA_Average)
                ov.WriteArray(data, c0, r0)
            ov = None
        full_band = None
        full = None
    band = None
    ds = None
