# -*- coding: utf-8 -*-

import math
import os
import shutil

import numpy as np

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessingUtils,
    QgsProcessing,
)

try:
    from osgeo import gdal
    gdal.UseExceptions()
except ImportError as e:
    raise ImportError(
        'GDAL Python bindings are required for BurnModificationsAlgorithm.'
    ) from e


class BurnModificationsAlgorithm(QgsProcessingAlgorithm):
    """
    Applies one or more patch rasters onto a base DEM in a single operation.

    Each patch covers only a small AOI window (as produced by the other
    TerraMod tools when "Export patch raster only" is enabled).  This tool
    copies the base DEM and burns every patch into the copy, overwriting
    only the pixels covered by that patch.

    Patches are applied in the order they appear in the list.  If two patches
    overlap, the last one takes precedence.

    Requirements for each patch:
      - Must be in the same CRS as the base DEM.
      - Must be pixel-aligned with the base DEM (same pixel size and origin
        grid).  A warning is issued and the patch is skipped if this is not
        satisfied.
      - NoData pixels inside a patch are NOT burned (original DEM values are
        preserved under patch NoData).
    """

    INPUT_DEM = 'INPUT_DEM'
    INPUT_PATCHES = 'INPUT_PATCHES'
    OUTPUT_RASTER = 'OUTPUT_RASTER'

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('BurnModificationsAlgorithm', string)

    def name(self):
        return 'burn_modifications'

    def displayName(self):
        return self.tr('Burn Modifications')

    def group(self):
        return self.tr('General')

    def groupId(self):
        return 'general'

    def shortHelpString(self):
        return self.tr(
            'Applies multiple patch rasters onto a base DEM in one step.\n\n'
            'Each patch is typically produced by a TerraMod editing tool '
            '(Platform, Dig Channel, Fill High Ground, …) with the '
            '"Export patch raster only" option enabled.\n\n'
            'The base DEM is copied to the output and every patch is burned '
            'into it in order.  Only valid (non-NoData) patch pixels '
            'overwrite the base DEM.\n\n'
            'Patches must share the same CRS and pixel grid as the base DEM. '
            'Patches that do not satisfy this are skipped with a warning.\n\n'
            'If two patches overlap the one listed last takes precedence.'
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_DEM,
                self.tr('Base DEM'),
            )
        )
        self.addParameter(
            QgsProcessingParameterMultipleLayers(
                self.INPUT_PATCHES,
                self.tr('Patch rasters'),
                layerType=QgsProcessing.TypeRaster,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_RASTER,
                self.tr('Output modified DEM'),
            )
        )

    # ------------------------------------------------------------------ #
    # Main processing                                                      #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):

        dem_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_DEM, context)
        if dem_layer is None or not dem_layer.isValid():
            raise QgsProcessingException(self.tr('Invalid base DEM layer.'))

        # Read patches in the exact order the user specified.
        # parameterAsLayerList() resolves layers via the project registry and
        # does not guarantee preservation of the input order.  Reading the raw
        # parameter value and resolving each entry individually is the only
        # reliable way to honour the user-defined sequence.
        raw_patches = parameters.get(self.INPUT_PATCHES, [])
        if not raw_patches:
            raise QgsProcessingException(
                self.tr('No patch rasters provided.'))

        # raw_patches is a list of layer IDs, file paths, or QgsMapLayer
        # objects depending on how the algorithm was invoked.
        patch_layers = []
        for entry in raw_patches:
            if hasattr(entry, 'source'):  # already a QgsMapLayer
                patch_layers.append(entry)
            else:
                layer = QgsProcessingUtils.mapLayerFromString(
                    str(entry), context)
                if layer is not None:
                    patch_layers.append(layer)
                else:
                    feedback.pushWarning(
                        self.tr(
                            'Could not resolve patch layer "{}"; '
                            'skipping.').format(entry))

        if not patch_layers:
            raise QgsProcessingException(
                self.tr('No valid patch rasters could be resolved.'))

        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RASTER, context)

        dem_path = dem_layer.source()

        # ── Open base DEM and collect metadata ────────────────────────── #
        feedback.pushInfo(self.tr('Reading base DEM metadata...'))
        base_ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
        if base_ds is None:
            raise QgsProcessingException(
                self.tr('Cannot open base DEM: {}').format(dem_path))

        base_gt = base_ds.GetGeoTransform()
        base_crs_wkt = base_ds.GetProjection()
        base_nx = base_ds.RasterXSize
        base_ny = base_ds.RasterYSize
        base_band = base_ds.GetRasterBand(1)
        base_nodata = base_band.GetNoDataValue()
        # Keep base_ds open — we use it as the unchanged reference when
        # building the burn mask for every patch.

        feedback.pushInfo(
            self.tr('Base DEM: {}×{} px').format(base_nx, base_ny))

        # ── Binary copy of base DEM to output ────────────────────────── #
        if not os.path.isfile(dem_path):
            raise QgsProcessingException(
                self.tr(
                    'Base DEM path is not a plain file; '
                    'cannot perform binary copy: {}').format(dem_path))

        feedback.pushInfo(self.tr('Copying base DEM to output...'))
        shutil.copy2(dem_path, output_path)

        for ext in ('.ovr', '.aux.xml', '.prj', '.wld'):
            src_side = dem_path + ext
            if os.path.isfile(src_side):
                shutil.copy2(src_side, output_path + ext)

        # ── Open output for update ────────────────────────────────────── #
        out_ds = gdal.Open(output_path, gdal.GA_Update)
        if out_ds is None:
            raise QgsProcessingException(
                self.tr('Cannot open output for update: {}').format(
                    output_path))

        out_band = out_ds.GetRasterBand(1)

        # base_band / base_ds remain open as the immutable reference for
        # computing per-patch modification masks.

        n_patches = len(patch_layers)
        n_burned = 0
        n_skipped = 0
        total_pixels = 0

        # ── Burn each patch ───────────────────────────────────────────── #
        for idx, patch_layer in enumerate(patch_layers):
            patch_name = patch_layer.name()
            feedback.pushInfo(
                self.tr('Processing patch {}/{}: {}').format(
                    idx + 1, n_patches, patch_name))

            if feedback.isCanceled():
                break

            patch_path = patch_layer.source()
            patch_ds = gdal.Open(patch_path, gdal.GA_ReadOnly)
            if patch_ds is None:
                feedback.pushWarning(
                    self.tr('Cannot open patch "{}"; skipping.').format(
                        patch_name))
                n_skipped += 1
                continue

            patch_gt = patch_ds.GetGeoTransform()
            patch_nx = patch_ds.RasterXSize
            patch_ny = patch_ds.RasterYSize
            patch_crs = patch_ds.GetProjection()

            # ── CRS check ─────────────────────────────────────────────── #
            if patch_crs.strip() and base_crs_wkt.strip() \
                    and patch_crs != base_crs_wkt:
                feedback.pushWarning(
                    self.tr(
                        'Patch "{}" has a different CRS from the base DEM; '
                        'skipping.').format(patch_name))
                patch_ds = None
                n_skipped += 1
                continue

            # ── Pixel-alignment check ─────────────────────────────────── #
            base_px_w = base_gt[1]
            base_px_h = abs(base_gt[5])
            patch_px_w = patch_gt[1]
            patch_px_h = abs(patch_gt[5])

            tol = 1e-6
            if (abs(patch_px_w - base_px_w) > tol * base_px_w or
                    abs(patch_px_h - base_px_h) > tol * base_px_h):
                feedback.pushWarning(
                    self.tr(
                        'Patch "{}" has a different pixel size '
                        '({:.6f}×{:.6f}) than the base DEM '
                        '({:.6f}×{:.6f}); skipping.').format(
                        patch_name,
                        patch_px_w, patch_px_h,
                        base_px_w, base_px_h))
                patch_ds = None
                n_skipped += 1
                continue

            # Check origin grid alignment (sub-pixel offset check).
            # origin_diff_x : columns from base left edge to patch left edge
            # origin_diff_y : rows  from base top  edge to patch top  edge
            origin_diff_x = (patch_gt[0] - base_gt[0]) / base_px_w
            origin_diff_y = (base_gt[3] - patch_gt[3]) / base_px_h
            if (abs(origin_diff_x - round(origin_diff_x)) > tol or
                    abs(origin_diff_y - round(origin_diff_y)) > tol):
                feedback.pushWarning(
                    self.tr(
                        'Patch "{}" is not pixel-aligned with the base DEM '
                        '(sub-pixel offset detected); skipping.').format(
                        patch_name))
                patch_ds = None
                n_skipped += 1
                continue

            # ── Compute overlap window in base DEM pixel coords ───────── #
            # Top-left corner of patch in base pixel coords
            patch_col0 = int(round(origin_diff_x))
            patch_row0 = int(round(origin_diff_y))

            # Intersection with base DEM extent
            base_col0 = max(patch_col0, 0)
            base_row0 = max(patch_row0, 0)
            base_col1 = min(patch_col0 + patch_nx, base_nx)
            base_row1 = min(patch_row0 + patch_ny, base_ny)

            if base_col1 <= base_col0 or base_row1 <= base_row0:
                feedback.pushWarning(
                    self.tr(
                        'Patch "{}" does not overlap the base DEM extent; '
                        'skipping.').format(patch_name))
                patch_ds = None
                n_skipped += 1
                continue

            # Corresponding read offsets within the patch
            read_col0 = base_col0 - patch_col0
            read_row0 = base_row0 - patch_row0
            read_nx = base_col1 - base_col0
            read_ny = base_row1 - base_row0

            # ── Read patch window ─────────────────────────────────────── #
            patch_band = patch_ds.GetRasterBand(1)
            patch_nodata = patch_band.GetNoDataValue()

            patch_data = patch_band.ReadAsArray(
                read_col0, read_row0, read_nx, read_ny).astype(np.float32)

            patch_ds = None   # close patch

            # ── Read the same window from the ORIGINAL base DEM ───────── #
            # Comparing against the original (not the current output) is the
            # only correct way to build the modification mask.  Using the
            # current output would cause earlier patches to be partially
            # reverted by later patches that cover the same area but did not
            # modify those specific pixels.
            orig_window = base_band.ReadAsArray(
                base_col0, base_row0, read_nx, read_ny).astype(np.float32)

            # ── Build burn mask ───────────────────────────────────────── #
            # Burn a pixel only when:
            #   1. The patch pixel is not NoData.
            #   2. The patch value differs from the ORIGINAL base DEM value.
            if patch_nodata is not None:
                not_nodata = patch_data != np.float32(patch_nodata)
            else:
                not_nodata = np.ones(patch_data.shape, dtype=bool)

            changed = patch_data != orig_window
            valid = not_nodata & changed

            n_valid = int(valid.sum())
            if n_valid == 0:
                feedback.pushInfo(
                    self.tr(
                        'Patch "{}" has no pixels that differ from the '
                        'original DEM; skipping.').format(patch_name))
                n_skipped += 1
                continue

            # Read current output window, overwrite only the modified pixels,
            # then write back.
            out_window = out_band.ReadAsArray(
                base_col0, base_row0, read_nx, read_ny).astype(np.float32)
            out_window[valid] = patch_data[valid]

            # ── Write back ────────────────────────────────────────────── #
            out_band.WriteArray(out_window, xoff=base_col0, yoff=base_row0)

            total_pixels += n_valid
            n_burned += 1

            feedback.pushInfo(
                self.tr('  Burned {} valid pixels at offset ({}, {}).').format(
                    n_valid, base_col0, base_row0))

            feedback.setProgress(int((idx + 1) / n_patches * 100))

        out_band.FlushCache()
        out_ds = None
        base_ds = None   # release original DEM

        feedback.pushInfo(
            self.tr(
                'Done. Burned {}/{} patches ({} skipped), '
                '{} total pixels modified.'
            ).format(n_burned, n_patches, n_skipped, total_pixels))

        return {self.OUTPUT_RASTER: output_path}

    def createInstance(self):
        return BurnModificationsAlgorithm()
