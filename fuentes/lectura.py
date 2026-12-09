"""Lectura acotada de los valores originales de XLSX, sin ejecutar sus fórmulas."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from zipfile import ZipFile
import re
import xml.etree.ElementTree as ET

from django.core.exceptions import ValidationError
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_datetime
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
DECORACION_FORMATO = re.compile(r'"[^"]*"|\[[^\]]*\]|[\\_*].')


def _estilos_fecha(archivo):
    if "xl/styles.xml" not in archivo.namelist():
        return set()
    estilos = ET.fromstring(archivo.read("xl/styles.xml"))
    formatos = {str(numero): formato for numero, formato in BUILTIN_FORMATS.items()}
    formatos.update({x.get("numFmtId"): x.get("formatCode", "")
                     for x in estilos.findall("m:numFmts/m:numFmt", NS)})
    indices = set()
    for indice, estilo in enumerate(estilos.findall("m:cellXfs/m:xf", NS)):
        numero = estilo.get("numFmtId", "0")
        formato = formatos.get(numero, "")
        seccion = DECORACION_FORMATO.sub("", formato).split(";", 1)[0].lower()
        if is_datetime(seccion) in {"date", "datetime"}:
            indices.add(str(indice))
    return indices


def _fecha_celda(celda, texto, estilos_fecha, epoca):
    tipo = celda.get("t", "n")
    try:
        if tipo == "d":
            fecha = datetime.fromisoformat(texto)
        elif tipo == "n" and celda.get("s") in estilos_fecha:
            serial = Decimal(texto)
            if not serial.is_finite() or not 0 <= serial < (datetime.max - epoca).days + 1:
                return None
            dia = int(serial)
            # En el calendario 1900, el día cero y el falso 29 de febrero no son fechas.
            if epoca == WINDOWS_EPOCH and dia in (0, 60):
                return None
            fecha = from_excel(dia, epoca) if dia else epoca
        else:
            return None
    except (InvalidOperation, ValueError, OverflowError):
        return None
    return f"{fecha.day:02d}/{fecha.month:02d}/{fecha.year:04d}"


def leer_libro(path, *, leer_fechas=True):
    with ZipFile(path) as archivo:
        if sum(i.file_size for i in archivo.infolist()) > 70_000_000 or len(archivo.infolist()) > 2500:
            raise ValidationError("El Excel supera el límite técnico de lectura.")
        cadenas = []
        if "xl/sharedStrings.xml" in archivo.namelist():
            cadenas = ["".join(si.itertext()) for si in ET.fromstring(archivo.read("xl/sharedStrings.xml")).findall("m:si", NS)]
        relaciones = {r.get("Id"): r.get("Target") for r in ET.fromstring(archivo.read("xl/_rels/workbook.xml.rels"))}
        libro = ET.fromstring(archivo.read("xl/workbook.xml"))
        propiedades = libro.find("m:workbookPr", NS)
        epoca = MAC_EPOCH if propiedades is not None and propiedades.get("date1904") in {"1", "true"} else WINDOWS_EPOCH
        estilos_fecha = _estilos_fecha(archivo) if leer_fechas else set()
        resultado = []
        total = 0
        for hoja in libro.findall("m:sheets/m:sheet", NS):
            destino = relaciones[hoja.get(REL)]
            destino = destino.lstrip("/") if destino.startswith("/") else "xl/" + destino
            if ".." in PurePosixPath(destino).parts:
                raise ValidationError("Relación de hoja inválida.")
            celdas, formulas, fechas = {}, {}, {}
            for celda in ET.fromstring(archivo.read(destino)).findall(".//m:sheetData/m:row/m:c", NS):
                valor = celda.find("m:v", NS)
                texto = valor.text if valor is not None else ""
                if celda.get("t") == "s" and texto:
                    texto = cadenas[int(texto)]
                elif celda.get("t") == "inlineStr":
                    texto = "".join(celda.find("m:is", NS).itertext())
                if texto:
                    referencia = celda.get("r")
                    celdas[referencia] = texto
                    if leer_fechas:
                        fecha = _fecha_celda(celda, texto, estilos_fecha, epoca)
                        if fecha:
                            fechas[referencia] = fecha
                    total += 1
                    if total > 250_000:
                        raise ValidationError("El Excel supera el máximo de celdas con información.")
                formula = celda.find("m:f", NS)
                if formula is not None and formula.text:
                    formulas[celda.get("r")] = formula.text
            datos = {"nombre": hoja.get("name"), "celdas": celdas, "formulas": formulas}
            if fechas:
                datos["fechas"] = fechas
            resultado.append(datos)
        return resultado


def compras_historicas(libro, *, normalizar_fechas=True):
    for hoja in libro:
        celdas = hoja["celdas"]
        fechas = hoja.get("fechas", {}) if normalizar_fechas else {}
        encabezados = [a for a, v in celdas.items() if "ORDEN DE COMPRA (si aplica)" in v]
        if not encabezados:
            continue
        direccion = encabezados[0]
        columna = re.match(r"[A-Z]+", direccion)[0]
        inicio = int(re.search(r"\d+", direccion)[0])
        desplazamiento = 1 if columna == "D" else 0
        for direccion, numero in celdas.items():
            if not re.fullmatch(columna + r"\d+", direccion):
                continue
            fila = int(re.search(r"\d+", direccion)[0])
            if fila <= inicio or numero.strip().upper() in {"N/A", "NA", "NO APLICA", ""}:
                continue
            def dato(col):
                return celdas.get(f"{chr(ord(col) + desplazamiento)}{fila}", "")
            fecha_comite = fechas.get(f"{chr(ord('B') + desplazamiento)}{fila}", dato("B"))
            yield {"hoja": hoja["nombre"], "fila": fila, "orden_original": numero.strip(), "fecha_comite": fecha_comite,
                   "proveedor_original": dato("F"), "objeto": dato("G"), "valor_original": dato("H"),
                   "seguimientos": [dato(c) for c in "LMNO"]}


def elegibles_historicos(libro):
    for hoja in libro:
        celdas = hoja["celdas"]
        for direccion, valor in celdas.items():
            if not re.fullmatch(r"E\d+", direccion) or valor.strip().upper() != "CRITERIOS ADM":
                continue
            fila = int(direccion[1:])
            proveedor = celdas.get(f"D{fila}", "").strip()
            if proveedor:
                yield {"hoja": hoja["nombre"], "fila": fila, "proveedor": proveedor,
                       "area_original": celdas.get(f"C{fila}", ""), "objeto": celdas.get(f"B{fila}", ""),
                       "puntaje_original": celdas.get(f"J{fila}", ""), "puesto_original": celdas.get(f"K{fila}", ""),
                       "observaciones": celdas.get(f"M{fila}", "")}
