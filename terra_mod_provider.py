# -*- coding: utf-8 -*-

import os

from qgis.PyQt.QtGui import QIcon
from qgis.core import QgsProcessingProvider

from .load_toy_data_algorithm import LoadToyDataAlgorithm
from .platform_algorithm import PlatformPolygonAlgorithm
from .channel_slope_algorithm import ChannelSlopeAlgorithm
from .channel_algorithm import ChannelAlgorithm
from .fill_high_ground_algorithm import FillHighGroundAlgorithm
from .cut_fill_along_line_algorithm import CutFillAlongLineAlgorithm
from .linear_referencing_marks_algorithm import LinearReferencingMarksAlgorithm
from .burn_modifications_algorithm import BurnModificationsAlgorithm
from .cut_fill_volumes_algorithm import CutFillVolumesAlgorithm
from .terrain_visualization_algorithm import TerrainVisualizationAlgorithm


class TerraModProvider(QgsProcessingProvider):
    """Processing provider for TerraMod algorithms."""

    def loadAlgorithms(self):
        self.addAlgorithm(LoadToyDataAlgorithm())
        self.addAlgorithm(PlatformPolygonAlgorithm())
        self.addAlgorithm(ChannelSlopeAlgorithm())
        self.addAlgorithm(ChannelAlgorithm())
        self.addAlgorithm(FillHighGroundAlgorithm())
        self.addAlgorithm(CutFillAlongLineAlgorithm())
        self.addAlgorithm(LinearReferencingMarksAlgorithm())
        self.addAlgorithm(BurnModificationsAlgorithm())
        self.addAlgorithm(CutFillVolumesAlgorithm())
        self.addAlgorithm(TerrainVisualizationAlgorithm())

    def id(self):
        return 'terramod'

    def name(self):
        return self.tr('TerraMod')

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), 'icon.png'))

    def longName(self):
        return self.name()
