# -*- coding: utf-8 -*-
"""
Line and polygon-edge geometry shared by the TerraMod editing tools.
"""

import math

import numpy as np
from qgis.core import (
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsProcessingException,
    QgsProject,
)


def get_line_parts(line_source, dem_crs, feedback):
    """
    Returns the first feature of the source as a list of parts, each one a
    list of (x, y) vertices in the DEM CRS.  Consecutive parts that share an
    endpoint are joined; separated parts are kept apart, so that the gap
    between them is not treated as part of the line.
    """
    features = list(line_source.getFeatures(QgsFeatureRequest()))
    if not features:
        raise QgsProcessingException('The line layer contains no features.')
    if len(features) > 1:
        feedback.pushWarning(
            'The line layer has {} features; only the first one is used.'
            .format(len(features)))

    geom = features[0].geometry()
    if line_source.sourceCrs() != dem_crs:
        feedback.pushInfo('Reprojecting line to DEM CRS...')
        geom.transform(QgsCoordinateTransform(
            line_source.sourceCrs(), dem_crs, QgsProject.instance()))

    lines = geom.asMultiPolyline() if geom.isMultipart() \
        else [geom.asPolyline()]

    parts = []
    for line in lines:
        vertices = [(pt.x(), pt.y()) for pt in line]
        if len(vertices) < 2:
            continue
        if parts and math.dist(parts[-1][-1], vertices[0]) < 1e-6:
            parts[-1].extend(vertices[1:])
        else:
            parts.append(vertices)

    if not parts:
        raise QgsProcessingException(
            'The line must have at least two vertices.')
    if len(parts) > 1:
        feedback.pushWarning(
            'The line has {} separated parts.  The gaps between them are not '
            'modified and do not count as distance along the line.'
            .format(len(parts)))
    return parts


def build_segments(parts):
    """
    Returns (segments, stations): segments is a list of (x0, y0, x1, y1,
    length) and stations[i] is the distance along the line where segment i
    starts.  stations[-1] is the total length.
    """
    segments = []
    stations = [0.0]
    for vertices in parts:
        for (x0, y0), (x1, y1) in zip(vertices[:-1], vertices[1:]):
            length = math.hypot(x1 - x0, y1 - y0)
            if length == 0.0:
                continue
            segments.append((x0, y0, x1, y1, length))
            stations.append(stations[-1] + length)
    return segments, stations


def _free_ends(segments):
    """
    Returns two lists telling, for each segment, whether its start and its end
    are free ends of a part.  Closed parts have none.
    """
    n = len(segments)
    starts = [i == 0 or segments[i - 1][2:4] != segments[i][:2]
              for i in range(n)]
    ends = [i == n - 1 or starts[i + 1] for i in range(n)]

    first = 0
    for i in range(n):
        if starts[i]:
            first = i
        if ends[i] and segments[first][:2] == segments[i][2:4]:
            starts[first] = ends[i] = False
    return starts, ends


def nearest_on_segments(segments, stations, aoi_gt, shape, max_reach,
                        feedback, flat_ends=False):
    """
    For every pixel centre, finds the nearest point on the segments.

    Returns three arrays: distance, station of the nearest point, and side
    (> 0 left, < 0 right, looking from start to end).  Pixels farther than
    max_reach from every segment may keep an infinite distance: each segment
    only visits the pixels it can reach (see SPEC.md, spatial culling).

    With flat_ends, pixels beyond the free ends of the line are also left at
    an infinite distance, so the design stops there instead of wrapping around.
    """
    ny, nx = shape
    px_x = aoi_gt[0] + (np.arange(nx, dtype=np.float64) + 0.5) * aoi_gt[1]
    px_y = aoi_gt[3] - (np.arange(ny, dtype=np.float64) + 0.5) * abs(aoi_gt[5])
    px_y_neg = -px_y   # ascending, for searchsorted

    n_segs = len(segments)
    feedback.pushInfo(
        'Computing nearest point for {} segments (AOI {}×{} px, '
        'max reach {:.1f} m)...'.format(n_segs, nx, ny, max_reach))

    min_dist = np.full(shape, np.inf, dtype=np.float64)
    min_station = np.zeros(shape, dtype=np.float64)
    min_side = np.zeros(shape, dtype=np.float64)
    if flat_ends:
        starts, ends = _free_ends(segments)
        beyond = np.zeros(shape, dtype=bool)

    for i, (x0, y0, x1, y1, length) in enumerate(segments):
        if feedback.isCanceled():
            break
        c0 = int(np.searchsorted(px_x, min(x0, x1) - max_reach, 'left'))
        c1 = int(np.searchsorted(px_x, max(x0, x1) + max_reach, 'right'))
        r0 = int(np.searchsorted(px_y_neg, -max(y0, y1) - max_reach, 'left'))
        r1 = int(np.searchsorted(px_y_neg, -min(y0, y1) + max_reach, 'right'))
        if c0 >= c1 or r0 >= r1:
            continue

        sx = px_x[np.newaxis, c0:c1]
        sy = px_y[r0:r1, np.newaxis]
        dx = x1 - x0
        dy = y1 - y0

        # Projection of each pixel onto the segment, limited to its ends
        t_line = ((sx - x0) * dx + (sy - y0) * dy) / (length * length)
        t = np.clip(t_line, 0.0, 1.0)
        dist = np.sqrt((sx - (x0 + t * dx)) ** 2 + (sy - (y0 + t * dy)) ** 2)
        side = dx * (sy - y0) - dy * (sx - x0)

        window = (slice(r0, r1), slice(c0, c1))
        closer = dist < min_dist[window]
        min_dist[window][closer] = dist[closer]
        min_station[window][closer] = (stations[i] + t * length)[closer]
        min_side[window][closer] = side[closer]
        if flat_ends:
            outside = ((starts[i] & (t_line < 0.0))
                       | (ends[i] & (t_line > 1.0)))
            beyond[window][closer] = outside[closer]

        feedback.setProgress(int(50 * (i + 1) / n_segs))

    if flat_ends:
        min_dist[beyond] = np.inf
    return min_dist, min_station, min_side
