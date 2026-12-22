# -*- coding: utf-8 -*-

import os

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingOutputNumber,
    QgsProcessingParameterEnum,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)


RASTER_EXTENSIONS = {'.tif', '.tiff', '.asc', '.img', '.vrt', '.nc'}
VECTOR_EXTENSIONS = {'.shp', '.geojson', '.gpkg', '.gml', '.kml', '.json'}


class LoadToyDataAlgorithm(QgsProcessingAlgorithm):
    INPUT_DATASET = 'INPUT_DATASET'
    OUTPUT_LOADED = 'OUTPUT_LOADED'

    def tr(self, string):
        return QCoreApplication.translate('LoadToyDataAlgorithm', string)

    def name(self):
        return 'load_toy_data'

    def displayName(self):
        return self.tr('Load Toy Data')

    def group(self):
        return self.tr('General')

    def groupId(self):
        return 'general'

    def shortHelpString(self):
        return self.tr(
            'Loads supported raster and vector files from the selected toy dataset into the current QGIS project.'
        )

    def flags(self):
        # Adds layers to the project, which is only safe in the main thread
        return super().flags() | QgsProcessingAlgorithm.FlagNoThreading

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterEnum(
                self.INPUT_DATASET,
                self.tr('Dataset'),
                options=[self.tr('Coarse'), self.tr('Detailed')],
                defaultValue=1,
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                self.OUTPUT_LOADED, self.tr('Loaded layers count')
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        plugin_dir = os.path.dirname(__file__)
        dataset_index = self.parameterAsEnum(
            parameters, self.INPUT_DATASET, context)

        if dataset_index == 0:
            dataset_name = 'coarse_toy'
            data_dir = os.path.join(plugin_dir, 'data', dataset_name)
        else:
            dataset_name = 'detailed_toy'
            data_dir = os.path.join(plugin_dir, 'data', dataset_name)
            if not os.path.isdir(data_dir):
                # Backward compatibility with an existing folder name variant.
                fallback_name = 'detail_toy'
                fallback_dir = os.path.join(plugin_dir, 'data', fallback_name)
                if os.path.isdir(fallback_dir):
                    dataset_name = fallback_name
                    data_dir = fallback_dir

        feedback.pushInfo(
            self.tr('Selected dataset folder: {}').format(dataset_name))

        if not os.path.isdir(data_dir):
            raise QgsProcessingException(
                self.tr('Data folder not found: {}').format(data_dir)
            )

        files = sorted(
            f for f in os.listdir(data_dir)
            if os.path.isfile(os.path.join(data_dir, f))
        )

        loaded = 0
        for fname in files:
            if feedback.isCanceled():
                break

            ext = os.path.splitext(fname)[1].lower()
            fpath = os.path.join(data_dir, fname)
            layer_name = os.path.splitext(fname)[0]

            layer = None
            layer_type = None

            if ext in RASTER_EXTENSIONS:
                layer = QgsRasterLayer(fpath, layer_name)
                layer_type = 'Raster'
            elif ext in VECTOR_EXTENSIONS:
                layer = QgsVectorLayer(fpath, layer_name, 'ogr')
                layer_type = 'Vector'

            if layer is None:
                continue

            if layer.isValid():
                QgsProject.instance().addMapLayer(layer)
                loaded += 1
                feedback.pushInfo(
                    self.tr('Loaded {} layer: {}').format(layer_type, fname)
                )
            else:
                feedback.reportError(
                    self.tr('Failed to load {} layer: {}').format(
                        layer_type, fname),
                    fatalError=False,
                )

        feedback.pushInfo(self.tr('Total layers loaded: {}').format(loaded))
        return {self.OUTPUT_LOADED: loaded}

    def createInstance(self):
        return LoadToyDataAlgorithm()
