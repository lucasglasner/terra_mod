# -*- coding: utf-8 -*-

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsColorRampShader,
    QgsHillshadeRenderer,
    QgsLineSymbol,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterEnum,
    QgsProcessingParameterRasterLayer,
    QgsProcessingOutputNumber,
    QgsProject,
    QgsRasterContourRenderer,
    QgsRasterMinMaxOrigin,
    QgsRasterShader,
    QgsSingleBandPseudoColorRenderer,
    QgsStyle,
)


class TerrainVisualizationAlgorithm(QgsProcessingAlgorithm):
    """
    Creates three styled duplicate layers of a DEM for terrain
    visualization without writing any new raster files.
    """

    INPUT_DEM = 'INPUT_DEM'
    COLOR_RAMP = 'COLOR_RAMP'
    OUTPUT_COUNT = 'OUTPUT_COUNT'

    COLOR_RAMP_NAMES = [
        'Turbo', 'Viridis', 'Magma', 'Inferno', 'Plasma',
        'Spectral', 'RdYlGn', 'RdYlBu',
    ]

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate(
            'TerrainVisualizationAlgorithm', string)

    def name(self):
        return 'terrain_visualization'

    def displayName(self):
        return self.tr('Terrain Visualization')

    def group(self):
        return self.tr('General')

    def groupId(self):
        return 'general'

    def shortHelpString(self):
        return self.tr(
            'Creates three styled duplicates of a DEM for terrain '
            'visualization:\n\n'
            '1. Color palette \u2014 pseudocolor with the chosen ramp, '
            'cumulative count cut min/max, updated-canvas statistics.\n'
            '2. Hillshade \u2014 classic hillshade at 33 % transparency.\n'
            '3. Contours \u2014 raster contour lines every 10 map units '
            '(width 0.1 mm), index contours every 50 (width 0.25 mm).\n\n'
            'No new files are created; all layers reference the original DEM.'
        )

    # ------------------------------------------------------------------ #
    # Parameters                                                           #
    # ------------------------------------------------------------------ #

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_DEM,
                self.tr('Input DEM'),
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.COLOR_RAMP,
                self.tr('Color palette'),
                options=self.COLOR_RAMP_NAMES,
                defaultValue=0,
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                self.OUTPUT_COUNT, self.tr('Layers added')
            )
        )

    # ------------------------------------------------------------------ #
    # Processing                                                           #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):
        dem_layer = self.parameterAsRasterLayer(
            parameters, self.INPUT_DEM, context)
        if dem_layer is None:
            raise QgsProcessingException(
                self.invalidSourceError(parameters, self.INPUT_DEM))

        ramp_index = self.parameterAsEnum(parameters, self.COLOR_RAMP, context)
        ramp_name = self.COLOR_RAMP_NAMES[ramp_index]

        base_name = dem_layer.name()
        band = 1

        # Get initial band statistics for shader classification
        provider = dem_layer.dataProvider()
        stats = provider.bandStatistics(band)
        band_min = stats.minimumValue
        band_max = stats.maximumValue

        loaded = 0

        # ── 1. Color palette layer ─────────────────────────────────── #
        feedback.pushInfo(self.tr('Creating color palette layer\u2026'))
        color_layer = dem_layer.clone()
        color_layer.setName('{} \u2014 Color'.format(base_name))

        color_ramp = QgsStyle.defaultStyle().colorRamp(ramp_name)
        if color_ramp is None:
            feedback.reportError(
                self.tr('Color ramp "{}" not found \u2013 falling back to '
                        '"Spectral".').format(ramp_name), fatalError=False)
            color_ramp = QgsStyle.defaultStyle().colorRamp('Spectral')

        shader_func = QgsColorRampShader(band_min, band_max, color_ramp)
        shader_func.setColorRampType(QgsColorRampShader.Interpolated)
        shader_func.classifyColorRamp(5)

        shader = QgsRasterShader()
        shader.setRasterShaderFunction(shader_func)

        color_renderer = QgsSingleBandPseudoColorRenderer(
            color_layer.dataProvider(), band, shader)

        mm_origin = QgsRasterMinMaxOrigin()
        mm_origin.setLimits(QgsRasterMinMaxOrigin.CumulativeCut)
        mm_origin.setExtent(QgsRasterMinMaxOrigin.UpdatedCanvas)
        mm_origin.setStatAccuracy(QgsRasterMinMaxOrigin.Estimated)
        color_renderer.setMinMaxOrigin(mm_origin)

        color_layer.setRenderer(color_renderer)
        QgsProject.instance().addMapLayer(color_layer)
        loaded += 1

        # ── 2. Hillshade layer ─────────────────────────────────────── #
        feedback.pushInfo(self.tr('Creating hillshade layer\u2026'))
        hill_layer = dem_layer.clone()
        hill_layer.setName('{} \u2014 Hillshade'.format(base_name))

        hill_renderer = QgsHillshadeRenderer(
            hill_layer.dataProvider(), band, 315.0, 45.0)
        hill_layer.setRenderer(hill_renderer)
        hill_layer.setOpacity(1.0 - 0.33)  # 33 % transparency

        QgsProject.instance().addMapLayer(hill_layer)
        loaded += 1

        # ── 3. Contour layer ───────────────────────────────────────── #
        feedback.pushInfo(self.tr('Creating contour layer\u2026'))
        contour_layer = dem_layer.clone()
        contour_layer.setName('{} \u2014 Contours'.format(base_name))

        contour_renderer = QgsRasterContourRenderer(
            contour_layer.dataProvider())
        contour_renderer.setInputBand(band)
        contour_renderer.setContourInterval(10.0)
        contour_renderer.setContourIndexInterval(50.0)

        contour_symbol = QgsLineSymbol.createSimple({
            'color': '0,0,0,255',
            'width': '0.1',
            'width_unit': 'MM',
        })
        contour_renderer.setContourSymbol(contour_symbol)

        index_symbol = QgsLineSymbol.createSimple({
            'color': '0,0,0,255',
            'width': '0.25',
            'width_unit': 'MM',
        })
        contour_renderer.setContourIndexSymbol(index_symbol)

        contour_layer.setRenderer(contour_renderer)
        QgsProject.instance().addMapLayer(contour_layer)
        loaded += 1

        feedback.pushInfo(
            self.tr('Added {} visualization layers.').format(loaded))
        return {self.OUTPUT_COUNT: loaded}

    def createInstance(self):
        return TerrainVisualizationAlgorithm()
