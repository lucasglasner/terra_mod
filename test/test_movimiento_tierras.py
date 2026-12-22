# -*- coding: utf-8 -*-
"""
Pruebas de los cálculos de TerraMod con terrenos sintéticos.

Cada caso compara el DEM que entrega la herramienta con una solución
analítica. Se ejecutan con el Python de QGIS: ver probar.ps1.
"""
import os
import shutil
import sys
import tempfile
import unittest

import numpy as np
from osgeo import gdal, osr
from qgis.core import (
    QgsApplication, QgsFeature, QgsGeometry, QgsProcessingContext,
    QgsProcessingFeedback, QgsProcessingUtils, QgsProject, QgsVectorLayer,
)

gdal.UseExceptions()

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(RAIZ))

APP = QgsApplication.instance() or QgsApplication([], False)
APP.initQgis()
sys.path.append(os.path.join(QgsApplication.pkgDataPath(), 'python', 'plugins'))

PAQUETE = os.path.basename(RAIZ)
Proveedor = __import__(
    PAQUETE + '.terra_mod_provider', fromlist=['TerraModProvider']
).TerraModProvider
PROVEEDOR = Proveedor()
QgsApplication.processingRegistry().addProvider(PROVEEDOR)

X0, Y0 = 350000.0, 6200000.0      # esquina superior izquierda, UTM 19S
NY, NX = 200, 300
NODATA = -9999.0
TOL = 1e-3                        # los resultados se guardan en Float32


class Registro(QgsProcessingFeedback):
    """Guarda las advertencias en vez de mostrarlas."""

    def __init__(self):
        super().__init__()
        self.avisos = []

    def pushInfo(self, texto):
        pass

    def pushWarning(self, texto):
        self.avisos.append(texto)


def punto(x, y):
    """Coordenadas locales (m a la derecha, m hacia abajo) a texto WKT."""
    return '{} {}'.format(X0 + x, Y0 - y)


# Eje oeste-este por el centro de la fila 100
EJE = 'LINESTRING({}, {})'.format(punto(50, 100.5), punto(250, 100.5))
CUADRADO = 'POLYGON(({}, {}, {}, {}, {}))'.format(
    punto(100, 80), punto(140, 80), punto(140, 120), punto(100, 120),
    punto(100, 80))
# Distancia de cada fila al eje, y de cada columna al centro del cuadrado
D_EJE = np.abs(np.arange(NY) - 100.0)


class Base(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='terramod_')
        self.fb = Registro()

    def tearDown(self):
        QgsProject.instance().removeAllMapLayers()
        shutil.rmtree(self.dir, ignore_errors=True)

    def dem(self, z, px=1.0, nodata=NODATA, nombre='dem'):
        ruta = os.path.join(self.dir, nombre + '.tif')
        ds = gdal.GetDriverByName('GTiff').Create(
            ruta, z.shape[1], z.shape[0], 1, gdal.GDT_Float32)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32719)
        ds.SetProjection(srs.ExportToWkt())
        ds.SetGeoTransform((X0, px, 0, Y0, 0, -px))
        ds.GetRasterBand(1).SetNoDataValue(nodata)
        ds.GetRasterBand(1).WriteArray(z.astype(np.float32))
        ds = None
        return ruta

    def capa(self, wkt):
        tipo = wkt.split('(')[0]
        capa = QgsVectorLayer(tipo + '?crs=EPSG:32719', 'capa', 'memory')
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt(wkt))
        capa.dataProvider().addFeatures([f])
        QgsProject.instance().addMapLayer(capa)
        return capa

    def algoritmo(self, nombre, contexto=None, **parametros):
        alg = QgsApplication.processingRegistry().createAlgorithmById(
            PROVEEDOR.id() + ':' + nombre)
        r, _ = alg.run(parametros, contexto or QgsProcessingContext(),
                       self.fb, catchExceptions=False)
        return r

    def raster(self, nombre, salida='salida', **parametros):
        parametros.setdefault('PATCH_ONLY', False)
        ruta = os.path.join(self.dir, salida + '.tif')
        self.algoritmo(nombre, OUTPUT_RASTER=ruta, **parametros)
        ds = gdal.Open(ruta)
        z = ds.ReadAsArray().astype(np.float64)
        ds = None
        return z

    def canal(self, z, cota=95.0, eje=EJE, **k):
        nodata = k.pop('nodata', NODATA)
        return self.raster(
            'channel', INPUT_DEM=self.dem(z, nodata=nodata),
            INPUT_LINE=self.capa(eje), BOTTOM_WIDTH=4,
            CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, cota, 200, cota], **k)

    def comparar(self, z, esperado):
        np.testing.assert_allclose(z, esperado, atol=TOL, rtol=0)


def plano(cota=100.0):
    return np.full((NY, NX), cota)


def por_filas(perfil):
    return np.repeat(np.asarray(perfil, float)[:, None], NX, axis=1)


class Canal(Base):

    def esperado(self, terreno, fondo, ancho=4.0, talud=2.0):
        d = np.maximum(D_EJE - ancho / 2, 0)
        return np.minimum(terreno, fondo + d / talud)

    def test_terreno_plano(self):
        z = self.canal(plano())
        self.comparar(z[:, 150], self.esperado(100.0, 95.0))

    def test_valle_el_terreno_sube_hacia_los_lados(self):
        t = por_filas(100 + 0.3 * D_EJE)
        z = self.canal(t)
        self.comparar(z[:, 150], self.esperado(t[:, 150], 95.0))

    def test_taludes_distintos_a_cada_lado(self):
        # Hacia el este, la izquierda es el norte (filas menores)
        z = self.raster(
            'channel', INPUT_DEM=self.dem(plano()), INPUT_LINE=self.capa(EJE),
            BOTTOM_WIDTH=4, CUT_SLOPE_LEFT=1, CUT_SLOPE_RIGHT=3,
            PROFILE_TABLE=[0, 95, 200, 95])
        talud = np.where(np.arange(NY) <= 100, 1.0, 3.0)
        self.comparar(z[:, 150], self.esperado(100.0, 95.0, talud=talud))

    def test_nodata_nan(self):
        t = por_filas(100 + 0.3 * D_EJE)
        t[:, :100] = np.nan
        z = self.canal(t, nodata=float('nan'))
        self.assertTrue(np.isnan(z[:, :100]).all())
        self.comparar(z[:, 150], self.esperado(t[:, 150], 95.0))

    def test_parche_igual_al_dem_completo(self):
        t = por_filas(100 + 0.3 * D_EJE)
        completo = self.canal(t)
        ruta = os.path.join(self.dir, 'dem.tif')
        self.canal(t, PATCH_ONLY=True, salida='parche')
        unido = self.raster(
            'burn_modifications', salida='unido', INPUT_DEM=ruta,
            INPUT_PATCHES=[os.path.join(self.dir, 'parche.tif')])
        self.comparar(unido, completo)

    def test_avisa_si_el_talud_llega_al_borde_del_dem(self):
        self.canal(por_filas(100 + 0.6 * D_EJE))
        self.assertTrue(self.fb.avisos)

    def test_no_avisa_si_el_talud_cabe(self):
        self.canal(plano())
        self.assertEqual(self.fb.avisos, [])


class CanalConPendiente(Base):

    def correr(self, t):
        return self.raster(
            'channel_slope', INPUT_DEM=self.dem(t), INPUT_LINE=self.capa(EJE),
            BOTTOM_WIDTH=4, CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            LONGITUDINAL_SLOPE=0.05)

    def test_perfiles(self):
        for nombre, t in (('plano', plano()),
                          ('valle', por_filas(100 + 0.3 * D_EJE))):
            z = self.correr(t)
            for col in (100, 150, 240):
                with self.subTest(terreno=nombre, columna=col):
                    fondo = 100 - 0.05 * (col + 0.5 - 50)
                    d = np.maximum(D_EJE - 2, 0)
                    self.comparar(
                        z[:, col], np.minimum(t[:, col], fondo + d / 2))


class Terraplen(Base):

    def test_perfiles(self):
        for nombre, t in (('plano', plano()),
                          ('loma', por_filas(100 - 0.3 * D_EJE))):
            with self.subTest(terreno=nombre):
                z = self.raster(
                    'fill_high_ground', INPUT_DEM=self.dem(t),
                    INPUT_LINE=self.capa(EJE), CREST_WIDTH=4,
                    FILL_SLOPE_LEFT=2, FILL_SLOPE_RIGHT=2,
                    PROFILE_TABLE=[0, 105, 200, 105])
                d = np.maximum(D_EJE - 2, 0)
                self.comparar(z[:, 150], np.maximum(t[:, 150], 105 - d / 2))


class CorteRelleno(Base):

    def test_media_ladera(self):
        t = por_filas(100 + 0.3 * (np.arange(NY) - 100))
        z = self.raster(
            'cut_fill_along_line', INPUT_DEM=self.dem(t),
            INPUT_LINE=self.capa(EJE), LINE_WIDTH=8,
            CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            FILL_SLOPE_LEFT=2, FILL_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, 100, 200, 100])
        d = np.maximum(D_EJE - 4, 0)
        p = t[:, 150]
        esperado = np.where(p >= 100, np.minimum(p, 100 + d / 2),
                            np.maximum(p, 100 - d / 2))
        esperado[d == 0] = 100
        self.comparar(z[:, 150], esperado)


class Plataforma(Base):

    def correr(self, t, cota):
        return self.raster(
            'platform_polygon', INPUT_DEM=self.dem(t),
            INPUT_POLYGON=self.capa(CUADRADO), PLATFORM_ELEVATION=cota,
            FILL_SLOPE=3, CUT_SLOPE=2)

    def test_taludes(self):
        # d: distancia al último píxel interior, como la mide la herramienta
        col = np.arange(NX)
        d = np.maximum(np.maximum(100 - col, col - 139), 0)
        lejos = np.maximum(np.maximum(100 - col, col - 139), 0)
        casos = (('relleno en plano', 100.0 + 0 * lejos, 105.0),
                 ('corte en valle', 100 + 0.3 * lejos, 98.0),
                 ('relleno en loma', 100 - 0.2 * lejos, 102.0))
        for nombre, perfil, cota in casos:
            with self.subTest(caso=nombre):
                z = self.correr(np.repeat(perfil[None, :], NY, axis=0), cota)
                esperado = np.where(
                    cota >= perfil, np.maximum(perfil, cota - d / 3),
                    np.minimum(perfil, cota + d / 2))
                esperado[d == 0] = cota
                self.comparar(z[100], esperado)


class Volumenes(Base):

    def test_prismas(self):
        t, m = plano(), plano()
        m[50:60, 50:60] = 98
        m[100:110, 100:120] = 103
        ctx = QgsProcessingContext()
        r = self.algoritmo(
            'cutfillvolumes', ctx,
            INPUT_ORIGINAL_DEM=self.dem(t, nombre='original'),
            INPUT_MODIFIED_DEM=self.dem(m, nombre='modificado'),
            OUTPUT_CUT='memory:', OUTPUT_FILL='memory:')
        for clave, area, volumen in (('OUTPUT_CUT', 100, 200),
                                     ('OUTPUT_FILL', 200, 600)):
            capa = QgsProcessingUtils.mapLayerFromString(r[clave], ctx)
            filas = [(f['area'], f['volume']) for f in capa.getFeatures()]
            self.assertEqual(len(filas), 1)
            self.assertAlmostEqual(filas[0][0], area, places=3)
            self.assertAlmostEqual(filas[0][1], volumen, places=3)


if __name__ == '__main__':
    programa = unittest.main(exit=False, verbosity=2)
    sys.stdout.flush()
    sys.stderr.flush()
    # Salida directa: QGIS puede fallar al desmontarse sin interfaz
    os._exit(0 if programa.result.wasSuccessful() else 1)
