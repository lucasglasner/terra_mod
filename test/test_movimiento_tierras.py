# -*- coding: utf-8 -*-
"""
Pruebas de los cálculos de TerraMod con terrenos sintéticos.

Cada caso compara el DEM que entrega la herramienta con una solución
analítica. Se ejecutan con el Python de QGIS: ver probar.ps1.
"""
import math
import os
import shutil
import sys
import tempfile
import unittest

import numpy as np
from osgeo import gdal, osr
from qgis.core import (
    QgsApplication, QgsFeature, QgsGeometry, QgsProcessingContext,
    QgsProcessingFeedback, QgsProcessingUtils, QgsProject, QgsStyle,
    QgsVectorLayer,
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

    def dem(self, z, px=1.0, nodata=NODATA, nombre='dem',
            tipo=gdal.GDT_Float32):
        ruta = os.path.join(self.dir, nombre + '.tif')
        ds = gdal.GetDriverByName('GTiff').Create(
            ruta, z.shape[1], z.shape[0], 1, tipo)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32719)
        ds.SetProjection(srs.ExportToWkt())
        ds.SetGeoTransform((X0, px, 0, Y0, 0, -px))
        ds.GetRasterBand(1).SetNoDataValue(nodata)
        ds.GetRasterBand(1).WriteArray(z)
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

    def correr(self, t, cota, poligono=CUADRADO, px=1.0, relleno=3, corte=2):
        return self.raster(
            'platform_polygon', INPUT_DEM=self.dem(t, px=px),
            INPUT_POLYGON=self.capa(poligono), PLATFORM_ELEVATION=cota,
            FILL_SLOPE=relleno, CUT_SLOPE=corte)

    def test_taludes(self):
        x = np.arange(NX) + 0.5       # centros de píxel; borde en 100 y 140
        d = np.maximum(np.maximum(100 - x, x - 140), 0)
        casos = (('relleno en plano', 100.0 + 0 * d, 105.0),
                 ('corte en valle', 100 + 0.3 * d, 98.0),
                 ('relleno en loma', 100 - 0.2 * d, 102.0))
        for nombre, perfil, cota in casos:
            with self.subTest(caso=nombre):
                z = self.correr(np.repeat(perfil[None, :], NY, axis=0), cota)
                esperado = np.where(
                    cota >= perfil, np.maximum(perfil, cota - d / 3),
                    np.minimum(perfil, cota + d / 2))
                esperado[d == 0] = cota
                self.comparar(z[100], esperado)

    def test_volumen_no_depende_del_pixel(self):
        # Prisma + taludes en los lados + cuartos de cono en las esquinas
        teorico = 5 * 1600 + 160 * 15 * 5 / 2 + math.pi * 15 ** 2 * 5 / 3
        for px in (1.0, 0.5):
            with self.subTest(px=px):
                n = int(1 / px)
                t = np.full((NY * n, NX * n), 100.0)
                volumen = (self.correr(t, 105.0, px=px) - t).sum() * px * px
                self.assertAlmostEqual(volumen / teorico, 1, delta=0.002)

    def test_talud_vertical(self):
        # Borde sobre centros de píxel: la distancia al borde es cero
        borde = 'POLYGON(({}, {}, {}, {}, {}))'.format(
            punto(100.5, 80.5), punto(140.5, 80.5), punto(140.5, 120.5),
            punto(100.5, 120.5), punto(100.5, 80.5))
        z = self.correr(plano(), 105.0, poligono=borde, relleno=0, corte=0)
        self.assertTrue(np.isin(z, (100.0, 105.0)).all())
        self.assertAlmostEqual((z == 105).sum() / 1600, 1, delta=0.06)

    def test_poligono_con_hueco(self):
        hueco = CUADRADO[:-1] + ', ({}, {}, {}, {}, {}))'.format(
            punto(110, 90), punto(130, 90), punto(130, 110), punto(110, 110),
            punto(110, 90))
        z = self.correr(plano(), 102.0, poligono=hueco)
        self.assertAlmostEqual(z[100, 111], 102 - 1.5 / 3, places=3)
        self.assertAlmostEqual(z[100, 120], 100, places=3)


class LineasMultiparte(Base):

    def linea(self, *partes):
        return 'MULTILINESTRING({})'.format(', '.join(
            '({}, {})'.format(punto(a, 100.5), punto(b, 100.5))
            for a, b in partes))

    def test_partes_separadas_no_modifican_el_hueco(self):
        z = self.raster(
            'channel', INPUT_DEM=self.dem(plano()),
            INPUT_LINE=self.capa(self.linea((50, 100), (200, 250))),
            BOTTOM_WIDTH=4, CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, 96, 100, 94])
        self.assertAlmostEqual(z[100, 150], 100, places=3)
        self.assertAlmostEqual(z[100, 75], 96 - 0.02 * 25.5, places=3)
        # La distancia continúa en 50 m al empezar la segunda parte
        self.assertAlmostEqual(z[100, 225], 96 - 0.02 * 75.5, places=3)
        self.assertTrue(any('separated' in a for a in self.fb.avisos))

    def test_partes_contiguas_equivalen_a_una_linea(self):
        z = self.canal(plano(), eje=self.linea((50, 120), (120, 250)))
        self.comparar(z, self.canal(plano()))
        self.assertEqual(self.fb.avisos, [])


class ExtremosRectos(Base):

    HERRAMIENTAS = {
        'channel': dict(
            BOTTOM_WIDTH=4, CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, 95, 200, 95]),
        'channel_slope': dict(
            BOTTOM_WIDTH=4, CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            LONGITUDINAL_SLOPE=0.02),
        'fill_high_ground': dict(
            CREST_WIDTH=4, FILL_SLOPE_LEFT=2, FILL_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, 105, 200, 105]),
        'cut_fill_along_line': dict(
            LINE_WIDTH=4, CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
            FILL_SLOPE_LEFT=2, FILL_SLOPE_RIGHT=2,
            PROFILE_TABLE=[0, 95, 200, 105]),
    }

    def par(self, nombre, eje):
        """Resultado con extremos redondeados y con extremos rectos."""
        k = dict(self.HERRAMIENTAS[nombre], INPUT_DEM=self.dem(plano()),
                 INPUT_LINE=self.capa(eje))
        return (self.raster(nombre, salida='redondo', **k),
                self.raster(nombre, salida='recto', FLAT_ENDS=True, **k))

    def test_solo_cambia_fuera_de_los_extremos(self):
        for nombre in self.HERRAMIENTAS:
            with self.subTest(herramienta=nombre):
                redondo, recto = self.par(nombre, EJE)
                self.comparar(recto[:, 50:250], redondo[:, 50:250])
                self.comparar(recto[:, :50], 100)
                self.comparar(recto[:, 250:], 100)
                self.assertGreater(np.abs(redondo[:, 250:] - 100).max(), 1)

    def test_vertices_intermedios_y_lineas_cerradas(self):
        a, b, c = punto(100, 50), punto(200, 50), punto(200, 150)
        redondo, recto = self.par(
            'channel', 'LINESTRING({}, {}, {})'.format(a, b, c))
        # La esquina exterior del quiebre se mantiene
        self.assertLess(recto[47, 202], 100)
        self.comparar(recto[:150, 100:], redondo[:150, 100:])
        self.comparar(recto[150:, 180:], 100)
        redondo, recto = self.par(
            'channel', 'LINESTRING({0}, {1}, {2}, {0})'.format(a, b, c))
        self.comparar(recto, redondo)


class CapasDelProyecto(Base):

    def test_corren_en_el_hilo_principal(self):
        # Agregan capas al proyecto: en otro hilo pueden cerrar QGIS
        registro = QgsApplication.processingRegistry()
        for nombre in ('terrain_visualization', 'load_toy_data'):
            alg = registro.algorithmById(PROVEEDOR.id() + ':' + nombre)
            self.assertTrue(alg.flags() & alg.FlagNoThreading, nombre)

    def visualizar(self, **parametros):
        """Devuelve las capas creadas, por tipo."""
        QgsProject.instance().removeAllMapLayers()
        r = self.algoritmo(
            'terrain_visualization',
            INPUT_DEM=self.dem(por_filas(100 + D_EJE)), **parametros)
        self.assertEqual(r['OUTPUT_COUNT'], 3)
        capas = {c.name().split()[-1]: c
                 for c in QgsProject.instance().mapLayers().values()}
        self.assertEqual(set(capas), {'Color', 'Hillshade', 'Contours'})
        self.assertTrue(all(c.isValid() for c in capas.values()))
        return capas

    def colores(self, capa):
        funcion = capa.renderer().shader().rasterShaderFunction()
        return [i.color.name() for i in funcion.colorRampItemList()]

    def extremos(self, paleta):
        rampa = QgsStyle.defaultStyle().colorRamp(paleta)
        return [rampa.color(0).name(), rampa.color(1).name()]

    def test_visualizacion_por_defecto(self):
        capas = self.visualizar()
        self.assertAlmostEqual(capas['Hillshade'].opacity(), 0.67)
        curvas = capas['Contours'].renderer()
        self.assertEqual(curvas.contourInterval(), 10)
        self.assertEqual(curvas.contourIndexInterval(), 50)
        c = self.colores(capas['Color'])
        self.assertEqual([c[0], c[-1]], self.extremos('Turbo'))

    def test_visualizacion_personalizada(self):
        alg = QgsApplication.processingRegistry().algorithmById(
            PROVEEDOR.id() + ':terrain_visualization')
        paletas = alg.parameterDefinition('COLOR_RAMP').options()
        self.assertEqual(paletas[:2], ['Turbo', 'Viridis'])
        self.assertIn('Greys', paletas)
        self.assertEqual(len(paletas), len(set(paletas)))
        capas = self.visualizar(
            COLOR_RAMP=paletas.index('Greys'), HILLSHADE_TRANSPARENCY=60,
            CONTOUR_INTERVAL=2.5, INDEX_INTERVAL=10)
        self.assertAlmostEqual(capas['Hillshade'].opacity(), 0.40)
        curvas = capas['Contours'].renderer()
        self.assertEqual(curvas.contourInterval(), 2.5)
        self.assertEqual(curvas.contourIndexInterval(), 10)
        c = self.colores(capas['Color'])
        self.assertEqual([c[0], c[-1]], self.extremos('Greys'))
        self.assertEqual(self.fb.avisos, [])
        self.visualizar(CONTOUR_INTERVAL=20, INDEX_INTERVAL=50)
        self.assertEqual(len(self.fb.avisos), 1)


class Salida(Base):

    def test_dem_de_enteros_conserva_decimales(self):
        t = plano()
        dem = self.dem(t, tipo=gdal.GDT_Int16)
        k = dict(INPUT_DEM=dem, INPUT_LINE=self.capa(EJE), BOTTOM_WIDTH=4,
                 CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
                 PROFILE_TABLE=[0, 95.4, 200, 95.4])
        z = self.raster('channel', **k)
        self.assertAlmostEqual(z[100, 150], 95.4, places=3)
        self.raster('channel', salida='parche', PATCH_ONLY=True, **k)
        unido = self.raster(
            'burn_modifications', salida='unido', INPUT_DEM=dem,
            INPUT_PATCHES=[os.path.join(self.dir, 'parche.tif')])
        self.comparar(unido, z)

    def test_piramides_y_estadisticas(self):
        for externas in (False, True):
            with self.subTest(externas=externas):
                t = por_filas(100 + 0.1 * D_EJE)
                dem = self.dem(t, nombre='dem%d' % externas)
                ds = gdal.Open(
                    dem, gdal.GA_ReadOnly if externas else gdal.GA_Update)
                ds.BuildOverviews('AVERAGE', [2, 4])
                ds.GetRasterBand(1).ComputeStatistics(False)
                ds = None
                self.assertEqual(os.path.isfile(dem + '.ovr'), externas)
                k = dict(INPUT_LINE=self.capa(EJE), BOTTOM_WIDTH=12,
                         CUT_SLOPE_LEFT=2, CUT_SLOPE_RIGHT=2,
                         PROFILE_TABLE=[0, 90, 200, 90])
                salida = 's%d' % externas
                self.raster('channel', INPUT_DEM=dem, salida=salida, **k)
                self.raster('channel', INPUT_DEM=dem, salida='p' + salida,
                            PATCH_ONLY=True, **k)
                self.raster(
                    'burn_modifications', salida='u' + salida, INPUT_DEM=dem,
                    INPUT_PATCHES=[os.path.join(self.dir, 'p%s.tif' % salida)])
                for nombre in (salida, 'u' + salida):
                    ds = gdal.Open(os.path.join(self.dir, nombre + '.tif'))
                    banda = ds.GetRasterBand(1)
                    self.assertNotIn('STATISTICS_MAXIMUM', banda.GetMetadata())
                    z = banda.ReadAsArray()
                    self.assertEqual(banda.GetOverviewCount(), 2)
                    for i, f in enumerate((2, 4)):
                        media = z.reshape(NY // f, f, NX // f, f).mean((1, 3))
                        self.comparar(
                            banda.GetOverview(i).ReadAsArray(), media)
                    banda = ds = None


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
