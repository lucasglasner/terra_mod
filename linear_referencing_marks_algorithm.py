# -*- coding: utf-8 -*-

import processing

from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QFont
from qgis.core import (
    Qgis,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterNumber,
    QgsProcessingLayerPostProcessorInterface,
    QgsProcessing,
    QgsFields,
    QgsField,
    QgsFeature,
    QgsWkbTypes,
    QgsVectorLayer,
    QgsMarkerSymbol,
    QgsSingleSymbolRenderer,
    QgsPalLayerSettings,
    QgsTextFormat,
    QgsTextBufferSettings,
    QgsVectorLayerSimpleLabeling,
)


class LinearReferencingMarksPostProcessor(QgsProcessingLayerPostProcessorInterface):
    """
    Applies cross-tick symbology and distance labels to the output marks layer.
    A class-level reference is kept to prevent Python garbage collection before
    QGIS calls postProcessLayer().
    """

    _instance = None  # kept alive to avoid premature GC

    def postProcessLayer(self, layer, context, feedback):
        if not isinstance(layer, QgsVectorLayer):
            return

        # ── Symbol: cross tick marker ──────────────────────────────── #
        symbol = QgsMarkerSymbol.createSimple({
            'name': 'cross',
            'size': '2',
            'size_unit': 'MM',
            'color': '0,0,0,255',
            'outline_color': '0,0,0,255',
            'outline_width': '0.4',
        })
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))

        # ── Labels: distance value ─────────────────────────────────── #
        label_settings = QgsPalLayerSettings()
        label_settings.fieldName = 'label'
        label_settings.enabled = True

        text_format = QgsTextFormat()
        font = QFont('Arial', 7)
        text_format.setFont(font)
        text_format.setSize(8)
        text_format.setSizeUnit(Qgis.RenderUnit.Points)
        text_format.setColor(QColor(255, 255, 255, 255))  # white text

        buffer_settings = QgsTextBufferSettings()
        buffer_settings.setEnabled(True)
        buffer_settings.setSize(0.8)
        buffer_settings.setSizeUnit(Qgis.RenderUnit.Millimeters)
        buffer_settings.setColor(QColor(0, 0, 0, 255))  # black buffer
        text_format.setBuffer(buffer_settings)

        label_settings.setFormat(text_format)

        layer.setLabeling(QgsVectorLayerSimpleLabeling(label_settings))
        layer.setLabelsEnabled(True)
        layer.triggerRepaint()

    @classmethod
    def create(cls):
        cls._instance = cls()
        return cls._instance


class LinearReferencingMarksAlgorithm(QgsProcessingAlgorithm):
    """
    Creates linear referencing marks along a line, accumulating distance from
    the start.  Always emits a mark at distance = 0 and at the full line length.
    Inner marks are placed either by a fixed interval or by a total count.
    """

    INPUT_LINE = 'INPUT_LINE'
    MODE = 'MODE'
    INTERVAL = 'INTERVAL'
    COUNT = 'COUNT'
    OUTPUT = 'OUTPUT'

    # ------------------------------------------------------------------ #
    # Boilerplate                                                          #
    # ------------------------------------------------------------------ #

    def tr(self, string):
        return QCoreApplication.translate('LinearReferencingMarksAlgorithm', string)

    def name(self):
        return 'linear_referencing_marks'

    def displayName(self):
        return self.tr('Linear Referencing Marks')

    def group(self):
        return self.tr('General')

    def groupId(self):
        return 'general'

    def shortHelpString(self):
        return self.tr(
            'Creates linear referencing marks along a line, showing accumulated '
            'distance from the start.\n\n'
            'A mark is always created at distance = 0 (start) and at the full '
            'line length (end).\n\n'
            'Inner marks can be placed in two modes:\n'
            '  - Interval: one mark every N map units.\n'
            '  - Count: a fixed number of equally spaced marks.\n\n'
            'The output is a point layer with a "distance" (numeric) field and a '
            '"label" (text) field showing the formatted distance.  The layer is '
            'automatically styled with cross markers and distance labels.'
        )

    # ------------------------------------------------------------------ #
    # Parameters                                                           #
    # ------------------------------------------------------------------ #

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_LINE,
                self.tr('Input line layer'),
                types=[QgsProcessing.TypeVectorLine],
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.MODE,
                self.tr('Mark placement mode'),
                options=[self.tr('Interval'), self.tr('Count')],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.INTERVAL,
                self.tr('Interval distance (map units)'),
                type=QgsProcessingParameterNumber.Double,
                defaultValue=100.0,
                minValue=1e-9,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.COUNT,
                self.tr('Number of inner marks'),
                type=QgsProcessingParameterNumber.Integer,
                defaultValue=10,
                minValue=1,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT,
                self.tr('Linear reference marks'),
                type=QgsProcessing.TypeVectorPoint,
            )
        )

    # ------------------------------------------------------------------ #
    # Processing                                                           #
    # ------------------------------------------------------------------ #

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, self.INPUT_LINE, context)
        if source is None:
            raise QgsProcessingException(
                self.invalidSourceError(parameters, self.INPUT_LINE))

        mode = self.parameterAsEnum(parameters, self.MODE, context)
        interval = self.parameterAsDouble(parameters, self.INTERVAL, context)
        count = self.parameterAsInt(parameters, self.COUNT, context)

        if mode == 0 and interval <= 0:
            raise QgsProcessingException(
                self.tr('Interval must be greater than zero.'))
        if mode == 1 and count < 1:
            raise QgsProcessingException(
                self.tr('Number of inner marks must be at least 1.'))

        # ── Output fields ──────────────────────────────────────────── #
        fields = QgsFields()
        fields.append(QgsField('distance', QVariant.Double))
        fields.append(QgsField('label', QVariant.String))

        (sink, dest_id) = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            fields,
            QgsWkbTypes.Point,
            source.sourceCrs(),
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT))

        # Register post-processor so styling is applied when the layer loads
        if context.willLoadLayerOnCompletion(dest_id):
            context.layerToLoadOnCompletionDetails(dest_id).setPostProcessor(
                LinearReferencingMarksPostProcessor.create()
            )

        # ── Determine whether the input is a single LineString ─────── #
        # A single, non-multipart feature can be used directly.
        # Multiple features or multipart geometries are first merged with
        # native:mergelines (joins connected segments across features) and
        # then dissolved into one feature so that interpolate() works over
        # the full continuous length.
        feature_count = source.featureCount()
        is_single_linestring = False
        if feature_count == 1:
            feat = next(source.getFeatures(), None)
            if feat is not None:
                geom = feat.geometry()
                if geom and not geom.isEmpty() and not geom.isMultipart():
                    is_single_linestring = True

        if is_single_linestring:
            working_layer = None  # iterate source directly
        else:
            feedback.pushInfo(self.tr(
                'Multiple or multipart lines detected — running '
                'Merge Lines then Dissolve before processing.'
            ))

            # Step 1: merge connected line segments across features
            merged = processing.run(
                'native:mergelines',
                {
                    'INPUT': parameters[self.INPUT_LINE],
                    'OUTPUT': 'TEMPORARY_OUTPUT',
                },
                context=context,
                feedback=feedback,
            )

            # Step 2: dissolve into a single feature
            dissolved = processing.run(
                'native:dissolve',
                {
                    'INPUT': merged['OUTPUT'],
                    'FIELD': [],
                    'OUTPUT': 'TEMPORARY_OUTPUT',
                },
                context=context,
                feedback=feedback,
            )

            working_layer = dissolved['OUTPUT']

        # ── Iterate features ───────────────────────────────────────── #
        if working_layer is not None:
            working_features = working_layer.getFeatures()
            total = working_layer.featureCount()
        else:
            working_features = source.getFeatures()
            total = feature_count

        progress_step = 100.0 / total if total else 0

        for current, feature in enumerate(working_features):
            if feedback.isCanceled():
                break

            geom = feature.geometry()
            if geom is None or geom.isEmpty():
                feedback.reportError(
                    self.tr('Feature {} has empty geometry — skipped.').format(
                        feature.id()),
                    fatalError=False,
                )
                continue

            line_length = geom.length()
            if line_length <= 0:
                feedback.reportError(
                    self.tr('Feature {} has zero length — skipped.').format(
                        feature.id()),
                    fatalError=False,
                )
                continue

            # Build the list of distances to mark
            distances = [0.0]

            if mode == 0:
                # Interval mode
                d = interval
                while d < line_length:
                    distances.append(d)
                    d += interval
            else:
                # Count mode: evenly distribute inner marks
                step = line_length / (count + 1)
                for i in range(1, count + 1):
                    distances.append(i * step)

            distances.append(line_length)

            # Emit one point per distance
            for dist in distances:
                pt_geom = geom.interpolate(dist)
                if pt_geom is None or pt_geom.isEmpty():
                    continue

                f = QgsFeature(fields)
                f.setGeometry(pt_geom)
                f.setAttributes([dist, '{:.2f}'.format(dist)])
                sink.addFeature(f)

            feedback.setProgress(int(current * progress_step))

        return {self.OUTPUT: dest_id}

    def createInstance(self):
        return LinearReferencingMarksAlgorithm()
