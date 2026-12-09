"""Regresiones con información ficticia, únicamente en la base aislada de pruebas."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile
from xml.sax.saxutils import escape

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.utils.datetime import MAC_EPOCH

from areas.models import Area
from bitacora.models import RegistroBitacora
from compras.models import ContadorOrdenCompra, OrdenCompra, VersionCriterios
from compras.tests_numeracion_ordenes import DatosNumeracion
from cuentas.models import Rol, Usuario
from cuentas.tests.utilidades import crear_usuario
from fuentes.lectura import compras_historicas, leer_libro
from fuentes.models import CompraHistorica, ElegibleHistorico, FormatoInstitucional, SerieArea
from fuentes.servicios import cargar, preparar
from proveedores.models import Peso, Proveedor, Requisito, VersionMatriz


def libro(path, nombre, celdas):
    xmlns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rows = {}
    import re
    for address, text in celdas.items():
        row = int(re.search(r'\d+', address)[0])
        rows.setdefault(row, []).append(f'<c r="{address}" t="inlineStr"><is><t>{escape(str(text))}</t></is></c>')
    with ZipFile(path, 'w') as z:
        z.writestr('xl/workbook.xml', f'<workbook xmlns="{xmlns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="{nombre}" sheetId="1" r:id="r1"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
        content = ''.join(f'<row r="{row}">{"".join(values)}</row>' for row, values in sorted(rows.items()))
        z.writestr('xl/worksheets/sheet1.xml', f'<worksheet xmlns="{xmlns}"><sheetData>{content}</sheetData></worksheet>')


class CargaInstitucionalTests(TestCase):
    def setUp(self):
        self.temporal = TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.raiz = Path(self.temporal.name)
        self.privados = self.raiz / 'privados'
        self.entorno = override_settings(MEDIA_ROOT=self.privados)
        self.entorno.enable()
        self.addCleanup(self.entorno.disable)
        self.actor = Usuario.objects.create_user(correo='carga@ejemplo.test', nombre='Responsable ficticio', rol=Rol.ADMINISTRADOR, debe_cambiar_clave=False)
        for code in ['11', '21', '28']:
            libro(self.raiz / f'FR-GDS-{code} ejemplo.xlsx', 'Formato', {'A1': f'Formato ficticio {code}'})
        cells = {f'{c}1': f'Categoría ficticia {c}' for c in 'BCDEFGHIJKL'}
        for n in range(1, 27):
            cells[f'A{n+1}'] = f'Requisito ficticio {n}'
            for c in 'BCDEFGHIJKL':
                cells[f'{c}{n+1}'] = '1'
        libro(self.raiz / 'FR-GDS-14 ejemplo.xlsx', 'M_pesos', cells)
        libro(self.raiz / 'FR-GDS-20 ejemplo.xlsx', 'Elegibles', {'A1': 'Formato ficticio 20', 'F6': '.3', 'G6': '.2', 'H6': '.2', 'I6': '.3', 'E9': 'CRITERIOS ADM', 'D9': '<script>Proveedor ficticio</script>', 'C9': 'Área ficticia', 'J9': '80', 'K9': 'PUESTO 2'})
        libro(self.raiz / 'FR-GDS-27 ejemplo.xlsx', 'Histórico', {'A1': 'Formato ficticio 27', 'C5': 'No. ORDEN DE COMPRA (si aplica)', 'C6': 'TEC-40', 'F6': 'Proveedor ficticio sin identificación', 'G6': 'Objeto ficticio', 'H6': '100', 'L6': 'Entrega indicada en el archivo'})
        self.corte = {'series': [{'code': 'TEC', 'last': 40, 'digits': 2, 'name': 'Área ficticia TEC', 'note': 'Corte ficticio', 'source': {'sheet': 'Histórico', 'cell': 'C6', 'raw': 'TEC-40'}}]}
        self.fuentes = preparar(self.raiz, self.corte)
        self.archivo_corte = self.raiz / 'corte.json'
        self.archivo_corte.write_text(json.dumps(self.corte), encoding='utf-8')

    def cargar(self):
        return cargar(self.fuentes, self.corte, actor=self.actor, motivo='Carga ficticia en base de pruebas aislada')

    def verificar(self, **opciones):
        argumentos = {'corte': self.archivo_corte, 'actor_id': self.actor.pk,
                      'motivo': 'Verificación ficticia en base de pruebas aislada', **opciones}
        call_command('cargar_institucionales', str(self.raiz), verificar=True, stdout=StringIO(), **argumentos)

    def test_verificar_carga_valida_no_conserva_filas_ni_crea_archivos(self):
        modelos = (FormatoInstitucional, CompraHistorica, ElegibleHistorico, Area, SerieArea,
                   ContadorOrdenCompra, Requisito, Peso, RegistroBitacora, VersionCriterios, VersionMatriz)
        conteos = {modelo: modelo.objects.count() for modelo in modelos}
        self.verificar()
        for modelo, cantidad in conteos.items():
            with self.subTest(modelo=modelo.__name__):
                self.assertEqual(modelo.objects.count(), cantidad)
        self.assertFalse(self.privados.exists())

    def test_verificar_rechaza_matriz_fr14_sin_requisito(self):
        hoja = self.fuentes['14']['hojas'][0]
        celdas = {**hoja['celdas']}
        del celdas['A2']
        libro(self.fuentes['14']['path'], hoja['nombre'], celdas)
        with self.assertRaisesMessage(CommandError, 'Falta el requisito 1'):
            self.verificar()
        self.assertFalse(FormatoInstitucional.objects.exists())
        self.assertFalse(self.privados.exists())

    def test_verificar_rechaza_criterios_fr20_que_no_suman_cien(self):
        hoja = self.fuentes['20']['hojas'][0]
        libro(self.fuentes['20']['path'], hoja['nombre'], {**hoja['celdas'], 'F6': '.2'})
        with self.assertRaisesMessage(CommandError, 'no suman 100 %'):
            self.verificar()
        self.assertFalse(Requisito.objects.exists())
        self.assertFalse(self.privados.exists())

    def test_verificar_exige_actor_administrativo_activo_y_motivo(self):
        proveedor = crear_usuario(Rol.PROVEEDOR)
        administradora_inactiva = crear_usuario(Rol.ADMINISTRADOR, activo=False)
        with self.assertRaisesMessage(CommandError, 'Solo administración'):
            self.verificar(actor_id=proveedor.pk)
        with self.assertRaisesMessage(CommandError, 'Solo administración'):
            self.verificar(actor_id=administradora_inactiva.pk)
        with self.assertRaisesMessage(CommandError, 'El motivo es obligatorio'):
            self.verificar(motivo='  ')
        self.assertFalse(self.privados.exists())

    def test_verificar_rechaza_serie_ya_vinculada_a_otra_area(self):
        self.cargar()
        Area.objects.filter(codigo_area='TEC').update(codigo_area='OTR', nombre='Otra área ficticia')
        with self.assertRaisesMessage(CommandError, 'La serie ya pertenece a otra área'):
            self.verificar()
        self.assertFalse(Area.objects.filter(codigo_area='TEC').exists())
        self.assertEqual(SerieArea.objects.get().area.codigo_area, 'OTR')

    def test_verificar_no_restaura_copia_perdida_y_cargar_si_la_restaura(self):
        self.cargar()
        fuente = FormatoInstitucional.objects.get(codigo='FR-GDS-11')
        archivo = fuente.archivo.name
        destino = self.privados / archivo
        destino.unlink()
        archivos_antes = set(destino.parent.iterdir())

        self.verificar()
        fuente.refresh_from_db()
        self.assertEqual(fuente.archivo.name, archivo)
        self.assertEqual(set(destino.parent.iterdir()), archivos_antes)

        resultado = self.cargar()
        self.assertEqual(resultado['formatos_nuevos'], 0)
        fuente.refresh_from_db()
        copia_restaurada = self.privados / fuente.archivo.name
        self.assertEqual(copia_restaurada.read_bytes(), self.fuentes['11']['bytes'])
        self.assertEqual(set(destino.parent.iterdir()), archivos_antes | {copia_restaurada})

    def test_carga_datos_reales_del_archivo_sin_crear_aprobaciones_ni_nits(self):
        resultado = self.cargar()
        self.assertEqual(resultado['formatos_nuevos'], 6)
        self.assertEqual(CompraHistorica.objects.get().orden_original, 'TEC-40')
        self.assertEqual(ElegibleHistorico.objects.count(), 1)
        self.assertEqual(Requisito.objects.count(), 26)
        self.assertEqual(Peso.objects.count(), 286)
        self.assertEqual(Proveedor.objects.count(), 0)
        self.assertEqual(OrdenCompra.objects.count(), 0)
        self.assertEqual(SerieArea.objects.get().ultimo_historico, 40)
        self.assertEqual(ContadorOrdenCompra.objects.get(pk=SerieArea.objects.get().clave_contador).ultimo, 40)

    def test_repetir_carga_no_duplica_fuentes_historico_ni_bitacora(self):
        self.cargar()
        antes = RegistroBitacora.objects.count()
        resultado = self.cargar()
        self.assertEqual(resultado['formatos_nuevos'], 0)
        self.assertEqual(FormatoInstitucional.objects.count(), 6)
        self.assertEqual(CompraHistorica.objects.count(), 1)
        self.assertEqual(RegistroBitacora.objects.count(), antes)

    def test_error_revierte_la_carga_y_conserva_solo_los_archivos_previos(self):
        original = self.fuentes['11']
        existente = self.privados / 'formatos_institucionales' / f"{original['sha']}.xlsx"
        existente.parent.mkdir(parents=True)
        existente.write_bytes(original['bytes'])
        with patch('fuentes.servicios._matriz', side_effect=ValidationError('Fallo ficticio')):
            with self.assertRaises(ValidationError):
                self.cargar()
        self.assertFalse(FormatoInstitucional.objects.exists())
        self.assertFalse(Area.objects.exists())
        self.assertFalse(CompraHistorica.objects.exists())
        self.assertEqual(list(existente.parent.iterdir()), [existente])
        self.assertEqual(existente.read_bytes(), original['bytes'])

    def test_error_en_segunda_copia_limpia_archivos_nuevos_y_conserva_los_cargados(self):
        self.cargar()
        directorio_copias = self.privados / 'formatos_institucionales'
        archivos_antes = {ruta: ruta.read_bytes() for ruta in directorio_copias.iterdir()}
        huellas_antes = set(FormatoInstitucional.objects.values_list('sha256', flat=True))
        for numero in ('11', '21'):
            libro(self.fuentes[numero]['path'], 'Formato', {'A1': f'Nueva versión ficticia {numero}'})
        self.fuentes = preparar(self.raiz, self.corte)

        abrir = Path.open
        intentos = []

        @contextmanager
        def abrir_copia_parcial(ruta, mode, *args, **kwargs):
            with abrir(ruta, mode, *args, **kwargs) as archivo:
                def escribir_parcial(datos):
                    archivo.write(datos[:8])
                    raise OSError('Fallo ficticio durante la segunda copia')

                destino = Mock(wraps=archivo)
                destino.write.side_effect = escribir_parcial
                yield destino

        def abrir_copia(ruta, mode='r', *args, **kwargs):
            if mode == 'xb':
                intentos.append(ruta)
                if len(intentos) == 2:
                    return abrir_copia_parcial(ruta, mode, *args, **kwargs)
            return abrir(ruta, mode, *args, **kwargs)

        with patch.object(Path, 'open', abrir_copia):
            with self.assertRaisesMessage(OSError, 'Fallo ficticio durante la segunda copia'):
                self.cargar()

        self.assertEqual(len(intentos), 2)
        self.assertEqual({ruta: ruta.read_bytes() for ruta in directorio_copias.iterdir()}, archivos_antes)
        self.assertEqual(set(FormatoInstitucional.objects.values_list('sha256', flat=True)), huellas_antes)

    def test_corte_sin_celda_correspondiente_es_rechazado(self):
        corte = deepcopy(self.corte)
        corte['series'][0]['last'] = 100
        with self.assertRaises(ValidationError):
            preparar(self.raiz, corte)

    def test_fuentes_descargas_y_busquedas_exigen_rol_administrativo(self):
        self.cargar()
        fuente = FormatoInstitucional.objects.first()
        for name, args in [('inicio', []), ('historico', []), ('elegibles', []), ('consecutivos', []), ('detalle', [fuente.pk]), ('descargar', [fuente.pk])]:
            self.assertEqual(self.client.get(reverse('fuentes:' + name, args=args)).status_code, 302)
        proveedor = crear_usuario(Rol.PROVEEDOR, debe_cambiar_clave=False)
        self.client.force_login(proveedor)
        self.assertEqual(self.client.get(reverse('fuentes:descargar', args=[fuente.pk])).status_code, 403)

    def test_paginas_principales_y_enlaces_operativos_responden(self):
        self.cargar()
        self.client.force_login(self.actor)
        for name in ['inicio', 'historico', 'elegibles', 'consecutivos']:
            with self.subTest(name=name):
                respuesta = self.client.get(reverse('fuentes:' + name))
                self.assertEqual(respuesta.status_code, 200)
        self.assertContains(self.client.get(reverse('fuentes:consecutivos')), 'TEC-41')
        self.assertContains(self.client.get(reverse('fuentes:historico') + '?q=TEC-40'), 'Objeto ficticio')

    def test_valores_de_excel_se_escapan_en_html_y_descarga_conserva_huella(self):
        self.cargar()
        self.client.force_login(self.actor)
        respuesta = self.client.get(reverse('fuentes:elegibles'))
        self.assertNotContains(respuesta, '<script>Proveedor ficticio</script>')
        self.assertContains(respuesta, '&lt;script&gt;Proveedor ficticio&lt;/script&gt;')
        fuente = FormatoInstitucional.objects.get(codigo='FR-GDS-20')
        respuesta = self.client.get(reverse('fuentes:descargar', args=[fuente.pk]))
        contenido = b''.join(respuesta.streaming_content)
        self.assertEqual(sha256(contenido).hexdigest(), fuente.sha256)
        self.assertIn('no-store', respuesta['Cache-Control'])
        self.assertContains(self.client.get(reverse('fuentes:detalle', args=[fuente.pk])), 'Celda de origen')

    def test_corte_no_retrocede_ni_disminuye_un_contador_avanzado(self):
        self.cargar()
        serie = SerieArea.objects.get()
        contador = ContadorOrdenCompra.objects.get(pk=serie.clave_contador)
        contador.ultimo = 45
        contador.save()
        self.cargar()
        contador.refresh_from_db()
        self.assertEqual(contador.ultimo, 45)
        serie.ultimo_historico = 39
        with self.assertRaises(ValidationError):
            serie.save()

    def test_completar_ficha_solo_precarga_nombre_no_crea_ni_verifica_proveedor(self):
        self.client.force_login(self.actor)
        respuesta = self.client.get(reverse('proveedores:nuevo'), {'nombre': 'Nombre ficticio del archivo'})
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context['formulario'].initial['razon_social'], 'Nombre ficticio del archivo')
        self.assertFalse(Proveedor.objects.exists())

    def test_lee_encabezado_desplazado_sin_confundir_columna_fecha(self):
        hoja = [{'nombre': 'Prueba', 'celdas': {'C96': 'No. ORDEN DE COMPRA (si aplica)', 'C97': 'TEC-40', 'D97': 'N/A', 'F97': 'Proveedor ficticio'}}]
        filas = list(compras_historicas(hoja))
        self.assertEqual(filas[0]['fila'], 97)
        self.assertEqual(filas[0]['orden_original'], 'TEC-40')

    def _fr27_con_fechas(self, *, calendario_1904=False):
        ruta = self.raiz / 'FR-GDS-27 ejemplo.xlsx'
        libro = Workbook(iso_dates=True)
        if calendario_1904:
            libro.epoch = MAC_EPOCH
        hoja = libro.active
        hoja.title = 'Histórico'
        hoja['C5'] = 'No. ORDEN DE COMPRA (si aplica)'
        datos = ((45197, 'DD/MM/YYYY'), (45197, 'General'), ('Fecha por confirmar', 'DD/MM/YYYY'),
                 (None, 'DD/MM/YYYY'), (datetime(2026, 12, 4, 10, 30), 'General'),
                 (2.5, '[h]:mm:ss'), (6_700_502, 'DD/MM/YYYY'), (60, 'dd/mm/yyyy'),
                 (0, 'dd/mm/yyyy'), (45197, '0 "días"'))
        for fila, (valor, formato) in enumerate(datos, 6):
            hoja[f'C{fila}'] = f'TEC-{fila + 34}'
            hoja[f'B{fila}'] = valor
            hoja[f'B{fila}'].number_format = formato
        farmacia = libro.create_sheet('Farmacia')
        farmacia['D5'] = hoja['C5'].value
        farmacia['D6'] = 'FAR-1'
        farmacia['B6'] = datetime(2020, 1, 1)
        farmacia['C6'] = datetime(2026, 9, 24)
        libro.save(ruta)
        return ruta

    def test_fechas_historicas_solo_con_tipo_o_estilo_de_calendario(self):
        hojas = leer_libro(self._fr27_con_fechas())
        self.assertEqual(hojas[0]['celdas']['B6'], '45197')
        self.assertEqual(hojas[0]['celdas']['B10'], '2026-12-04T10:30:00')
        fechas = [fila['fecha_comite'] for fila in compras_historicas(hojas)]
        self.assertEqual(fechas, ['28/09/2023', '45197', 'Fecha por confirmar', '', '04/12/2026',
                                  '2.5', '6700502', '60', '0', '45197', '24/09/2026'])

        hojas = leer_libro(self._fr27_con_fechas(calendario_1904=True))
        self.assertEqual(hojas[0]['fechas']['B6'], '29/09/2027')
        self.assertEqual(hojas[0]['fechas']['B14'], '01/01/1904')

    def test_repetir_original_normaliza_fechas_previas_sin_duplicar(self):
        ruta = self._fr27_con_fechas()
        self.fuentes = preparar(self.raiz, self.corte)
        anterior = deepcopy(self.fuentes)
        anterior['27']['hojas'] = leer_libro(ruta, leer_fechas=False)
        cargar(anterior, self.corte, actor=self.actor, motivo='Carga ficticia con lector anterior')
        fuente = FormatoInstitucional.objects.get(codigo='FR-GDS-27')
        orden = CompraHistorica.objects.get(fuente=fuente, orden_original='TEC-40')
        self.assertEqual(orden.fecha_comite, '45197')
        CompraHistorica.objects.filter(fuente=fuente, orden_original='FAR-1').update(fecha_comite='')
        CompraHistorica.objects.filter(fuente=fuente, orden_original='TEC-44').update(fecha_comite='Fecha manual')
        conteo = CompraHistorica.objects.count()
        medios = sorted(self.privados.rglob('*.xlsx'))

        self.verificar()
        orden.refresh_from_db()
        self.assertEqual(orden.fecha_comite, '45197')
        self.assertEqual(self.cargar()['compras_historicas_fechas_actualizadas'], 2)
        fuente.refresh_from_db()
        orden.refresh_from_db()
        self.assertEqual(orden.fecha_comite, '28/09/2023')
        self.assertEqual(fuente.contenido[0]['celdas']['B6'], '45197')
        self.assertTrue(CompraHistorica.objects.filter(fuente=fuente, orden_original='FAR-1', fecha_comite='24/09/2026').exists())
        self.assertTrue(CompraHistorica.objects.filter(fuente=fuente, orden_original='TEC-44', fecha_comite='Fecha manual').exists())
        self.assertEqual(CompraHistorica.objects.count(), conteo)
        self.assertEqual(sorted(self.privados.rglob('*.xlsx')), medios)
        self.assertEqual(self.cargar()['compras_historicas_fechas_actualizadas'], 0)
        self.assertEqual(RegistroBitacora.objects.filter(accion='fuente.fechas_comite_normalizadas').count(), 1)

        self.client.force_login(self.actor)
        respuesta = self.client.get(reverse('fuentes:historico'), {'q': 'TEC-40'})
        self.assertContains(respuesta, 'Fecha del comité')
        self.assertContains(respuesta, '28/09/2023')
        self.assertNotContains(respuesta, '45197')

    def test_reglas_del_archivo_reemplazan_defectos_sin_simular_aprobacion(self):
        self.cargar()
        from fuentes.servicios import reglas_desde_formulas
        from parametros.catalogo import REGLAS_FR14, REGLAS_ELEGIBLES
        from parametros.servicios import obtener
        fr14 = FormatoInstitucional.objects.get(codigo='FR-GDS-14')
        fr14.contenido.append({'nombre': 'Evaluacion', 'celdas': {}, 'formulas': {'J13': 'IF(I13<50%,1,IF(I13<90%,3,5))', 'F13': 'IF(D13="SI",E13,0)', 'G13': 'IF(D13="N/A",0,E13)'}})
        fr20 = FormatoInstitucional.objects.get(codigo='FR-GDS-20')
        fr20.contenido[0]['formulas'] = {'H9': 'F9*$F$6/5%'}
        reglas_desde_formulas(fr14, fr20, actor=self.actor, motivo='Reglas ficticias para comprobar reconocimiento de fórmulas')
        self.assertEqual(json.loads(obtener(REGLAS_FR14))['umbral3'], '50')
        self.assertEqual(json.loads(obtener(REGLAS_FR14))['umbral5'], '90')
        self.assertEqual(json.loads(obtener(REGLAS_ELEGIBLES))['metodo'], 'escalado')
        self.assertTrue(json.loads(obtener(REGLAS_FR14))['pendiente'])
        antes = RegistroBitacora.objects.count()
        reglas_desde_formulas(fr14, fr20, actor=self.actor, motivo='Repetición ficticia')
        self.assertEqual(antes, RegistroBitacora.objects.count())


class NumeracionInstitucionalTests(DatosNumeracion, TestCase):
    def setUp(self):
        super().setUp()
        self.fuente = FormatoInstitucional.objects.create(codigo='FR-GDS-27', titulo='Fuente ficticia', nombre_original='ficticio.xlsx', sha256='f'*64, archivo='ficticio.xlsx')
        self.serie = SerieArea.objects.create(area=self.uno.cotizacion.area, fuente=self.fuente, codigo='TEC', ultimo_historico=40, longitud=2, celda_origen='Hoja!C6', referencia_original='TEC-40')

    def test_emite_desde_corte_del_area_y_anular_no_reutiliza(self):
        uno = self.emitir(actor=self.dev)
        self.assertEqual(uno.consecutivo, 'TEC-41')
        self.assertEqual(uno.serie_consecutivo, self.serie.clave_contador)
        from compras.numeracion_ordenes import anular_orden
        anular_orden(uno, actor=self.dev, motivo='Anulación ficticia de prueba')
        self.assertEqual(self.emitir(self.dos).consecutivo, 'TEC-42')

    def test_farmacia_sin_prefijo_y_serie_deshabilitada(self):
        self.serie.sin_prefijo = True
        # La identidad se fija antes de emitir; se prepara una serie ficticia independiente para este caso.
        SerieArea.objects.filter(pk=self.serie.pk).update(sin_prefijo=True)
        self.assertEqual(self.emitir().consecutivo, '41')
        self.serie.refresh_from_db()
        self.serie.habilitada = False
        self.serie.save()
        with self.assertRaises(ValidationError):
            self.emitir(self.dos)
        self.assertEqual(ContadorOrdenCompra.objects.get(pk=self.serie.clave_contador).ultimo, 41)

    def test_contador_de_otra_area_no_altera_el_numero(self):
        otra = Area.objects.create(nombre='Otra área ficticia', codigo_area='OTRA')
        serie = SerieArea.objects.create(area=otra, fuente=self.fuente, codigo='OTRA', ultimo_historico=900, celda_origen='Hoja!C7', referencia_original='OTRA-900')
        ContadorOrdenCompra.objects.create(clave=serie.clave_contador, ultimo=900)
        self.assertEqual(self.emitir().consecutivo, 'TEC-41')
