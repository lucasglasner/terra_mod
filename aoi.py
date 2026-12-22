# -*- coding: utf-8 -*-
"""
Area Of Interest (AOI) handling shared by the TerraMod editing tools.

The distance a side slope needs to meet the terrain depends on terrain that is
not known until it is read.  grow_aoi() therefore starts from an estimated
buffer, applies the edit, and enlarges the window while modified pixels still
touch its border, so slopes are never truncated by the window itself.
"""

import math

import numpy as np
from qgis.core import QgsProcessingException


def bbox_to_window(xmin, ymin, xmax, ymax, gt, dem_nx, dem_ny):
    """
    Converts a map bounding box to a pixel window (xoff, yoff, xsize, ysize)
    aligned to the DEM grid and clamped to its extent.  Returns (0, 0, 0, 0)
    when entirely outside.
    """
    px_w = gt[1]
    px_h = abs(gt[5])

    col0 = max(int(math.floor((xmin - gt[0]) / px_w)), 0)
    col1 = min(int(math.ceil((xmax - gt[0]) / px_w)), dem_nx)
    row0 = max(int(math.floor((gt[3] - ymax) / px_h)), 0)
    row1 = min(int(math.ceil((gt[3] - ymin) / px_h)), dem_ny)

    if col1 <= col0 or row1 <= row0:
        return 0, 0, 0, 0
    return col0, row0, col1 - col0, row1 - row0


def read_window(dem_meta, xoff, yoff, xsize, ysize):
    """
    Reads a DEM window.  Returns (values as float64, NoData mask).  NaN pixels
    are always masked, whatever the declared NoData value.
    """
    values = dem_meta['band'].ReadAsArray(
        xoff, yoff, xsize, ysize).astype(np.float64)
    mask = np.isnan(values)
    if dem_meta['nodata'] is not None:
        mask |= (values == dem_meta['nodata'])
    return values, mask


def grow_aoi(dem_meta, bbox, buffer_m, compute, feedback):
    """
    Applies an edit inside a window large enough to contain it completely.

    bbox     : (xmin, ymin, xmax, ymax) of the design geometry, in DEM CRS.
    buffer_m : initial buffer around bbox, in map units.
    compute  : function (dem_aoi, nodata_mask, aoi_gt) -> modified elevations.

    Returns (z_new, xoff, yoff, aoi_gt).  Warns when the edit reaches the edge
    of the DEM, where it cannot be completed.
    """
    gt = dem_meta['gt']
    nx, ny = dem_meta['nx'], dem_meta['ny']
    px_w, px_h = dem_meta['px_w'], dem_meta['px_h']
    buffer_m = max(buffer_m, 2.0 * max(px_w, px_h))

    while True:
        xoff, yoff, xsize, ysize = bbox_to_window(
            bbox[0] - buffer_m, bbox[1] - buffer_m,
            bbox[2] + buffer_m, bbox[3] + buffer_m, gt, nx, ny)
        if xsize == 0 or ysize == 0:
            raise QgsProcessingException(
                'AOI window has zero size after clamping to DEM.')

        feedback.pushInfo(
            'AOI window: offset=({},{}) size={}×{}, buffer={:.2f} m'.format(
                xoff, yoff, xsize, ysize, buffer_m))

        dem_aoi, nodata_mask = read_window(dem_meta, xoff, yoff, xsize, ysize)
        aoi_gt = (gt[0] + xoff * px_w, px_w, 0.0,
                  gt[3] - yoff * px_h, 0.0, -px_h)
        z_new = compute(dem_aoi, nodata_mask, aoi_gt)

        # Each side: (edit touches it, it is also the edge of the DEM)
        changed = (z_new != dem_aoi) & ~nodata_mask
        sides = (
            (changed[:, 0].any(), xoff == 0),
            (changed[:, -1].any(), xoff + xsize == nx),
            (changed[0, :].any(), yoff == 0),
            (changed[-1, :].any(), yoff + ysize == ny),
        )
        truncated = any(touched and not edge for touched, edge in sides)

        if not truncated or feedback.isCanceled():
            if any(touched and edge for touched, edge in sides):
                feedback.pushWarning(
                    'The modified area reaches the edge of the DEM; its '
                    'slopes and volumes are incomplete there.')
            return z_new, xoff, yoff, aoi_gt

        feedback.pushInfo('Slopes reach the AOI border; enlarging the window.')
        buffer_m *= 2.0
