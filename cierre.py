"""Cierre de ejercicio: reporte anual, copia permanente de la base y reinicio de
saldos para el año nuevo.

Reglas: LAO pasa a los días hábiles de enero del año nuevo, a tomar hasta el 30/06.
Al 31/12 se pierden todos los días no usados; LAO y Examen/Estudio se
renuevan con el mismo cupo; Invierno y Compensatorios quedan en 0 hasta que el
admin los asigne; los días ya pedidos para el año nuevo se descuentan de él.
"""
import io
import os
import sqlite3
from datetime import date, datetime

import pandas as pd

from extensions import db
from models import (
    CATEGORIAS, CATEGORIAS_SIN_CUPO_AL_CIERRE, Agente, Ejercicio, LimiteCategoria,
    SaldoLicencia, Solicitud,
)
from motor_licencias import (
    cargar_feriados, dias_habiles_enero, dias_proximo_ejercicio, dias_vigentes, _obtener_o_crear_saldo,
)


def ruta_reporte(carpeta: str, anio: int) -> str:
    return os.path.join(carpeta, f'reporte_anual_{int(anio)}.xlsx')


def anios_con_reporte(carpeta: str) -> list:
    if not os.path.isdir(carpeta):
        return []
    anios = []
    for nombre in os.listdir(carpeta):
        if nombre.startswith('reporte_anual_') and nombre.endswith('.xlsx'):
            texto = nombre[len('reporte_anual_'):-len('.xlsx')]
            if texto.isdigit():
                anios.append(int(texto))
    return sorted(anios, reverse=True)


def generar_reporte_anual(anio: int) -> bytes:
    """Excel con los saldos finales (antes de reiniciar), las licencias del año y
    un resumen por categoría. Hay que llamarlo ANTES de aplicar_cierre()."""
    agentes = Agente.query.order_by(Agente.nombre_completo).all()
    saldos = {(s.id_agente, s.categoria): s for s in SaldoLicencia.query.all()}

    filas_saldos = []
    totales = {c: {'Asignados': 0, 'Usados': 0, 'Perdidos': 0} for c in CATEGORIAS}
    for agente in agentes:
        fila = {
            'Agente': agente.nombre_completo,
            'Usuario': agente.usuario,
            'Estado': 'Activo' if agente.esta_activo else 'Inactivo',
        }
        for codigo, meta in CATEGORIAS.items():
            s = saldos.get((agente.id, codigo))
            asignados = s.dias_asignados if s else 0
            usados = s.dias_usados if s else 0
            perdidos = s.dias_disponibles if s else 0
            fila[f'{meta["label"]} - Asignados'] = asignados
            fila[f'{meta["label"]} - Usados'] = usados
            fila[f'{meta["label"]} - Perdidos'] = perdidos
            totales[codigo]['Asignados'] += asignados
            totales[codigo]['Usados'] += usados
            totales[codigo]['Perdidos'] += perdidos
        filas_saldos.append(fila)

    solicitudes = (
        Solicitud.query
        .filter(Solicitud.fecha_inicio <= date(anio, 12, 31), Solicitud.fecha_fin >= date(anio, 1, 1))
        .order_by(Solicitud.fecha_inicio)
        .all()
    )
    nombres = {a.id: a.nombre_completo for a in agentes}
    filas_licencias = [{
        'Agente': nombres.get(s.id_agente, ''),
        'Categoría': CATEGORIAS.get(s.tipo_licencia, {}).get('label', s.tipo_licencia),
        'Desde': s.fecha_inicio.strftime('%d/%m/%Y'),
        'Hasta': s.fecha_fin.strftime('%d/%m/%Y'),
        'Días hábiles': s.dias_solicitados,
        f'Días que cuentan en {anio}': dias_vigentes(s),
        'Estado': s.estado,
        'Carga de oficio': 'Sí' if s.es_oficio else '',
        'Comentario del admin': s.comentario_admin or '',
    } for s in solicitudes]

    resumen = [{'Categoría': CATEGORIAS[c]['label'], **valores} for c, valores in totales.items()]

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        pd.DataFrame(filas_saldos).to_excel(writer, index=False, sheet_name='Saldos al cierre')
        pd.DataFrame(filas_licencias, columns=[
            'Agente', 'Categoría', 'Desde', 'Hasta', 'Días hábiles', f'Días que cuentan en {anio}',
            'Estado', 'Carga de oficio', 'Comentario del admin',
        ]).to_excel(writer, index=False, sheet_name=f'Licencias {anio}')
        pd.DataFrame(resumen).to_excel(writer, index=False, sheet_name='Resumen')
    return buffer.getvalue()


def guardar_archivos_de_cierre(anio: int, carpeta: str, db_path: str) -> str:
    """Guarda en `carpeta` el reporte anual y una copia permanente de la base
    (no entra en la rotación de los backups diarios). Si algo falla, lanza la
    excepción y el cierre no debe continuar. Devuelve la ruta del reporte."""
    os.makedirs(carpeta, exist_ok=True)

    ruta = ruta_reporte(carpeta, anio)
    contenido = generar_reporte_anual(anio)
    with open(ruta, 'wb') as f:
        f.write(contenido)

    origen = sqlite3.connect(db_path)
    copia = sqlite3.connect(os.path.join(carpeta, f'database-antes-del-cierre-{anio}.db'))
    try:
        origen.backup(copia)
    finally:
        copia.close()
        origen.close()

    return ruta


def aplicar_cierre(anio: int, cerrado_por: str) -> int:
    """Reinicia los saldos para el año siguiente a `anio` (sin hacer commit).
    Devuelve cuántos días ya pedidos para el año nuevo se le descontaron."""
    lao = dias_habiles_enero(anio + 1)
    for agente in Agente.query.all():
        _obtener_o_crear_saldo(agente.id, 'LAO')
    desactivados = {a.id for a in Agente.query.filter_by(esta_activo=False)}
    for saldo in SaldoLicencia.query.all():
        saldo.dias_usados = 0
        saldo.dias_pendientes = 0
        if saldo.id_agente in desactivados:  # sin cupo en ninguna categoría
            saldo.dias_asignados = 0
        elif saldo.categoria == 'LAO':
            saldo.dias_asignados = lao  # las excepciones las define el admin después
        elif saldo.categoria in CATEGORIAS_SIN_CUPO_AL_CIERRE:
            saldo.dias_asignados = 0

    # Invierno: el admin define de nuevo días y plazo. El resto de los plazos
    # solo se borran si ya vencieron con el año que se cierra.
    for limite in LimiteCategoria.query.all():
        if limite.categoria in ('INVIERNO', 'LAO') or limite.fecha_limite <= date(anio, 12, 31):
            db.session.delete(limite)
    db.session.flush()
    db.session.add(LimiteCategoria(categoria='LAO', fecha_limite=date(anio + 1, 6, 30)))

    ejercicio = db.session.get(Ejercicio, anio)
    if not ejercicio:
        ejercicio = Ejercicio(anio=anio)
        db.session.add(ejercicio)
    ejercicio.cerrado_en = datetime.now()
    ejercicio.cerrado_por = cerrado_por
    if not db.session.get(Ejercicio, anio + 1):
        db.session.add(Ejercicio(anio=anio + 1))
    db.session.flush()  # desde acá ejercicio_vigente() ya es anio + 1

    feriados = cargar_feriados()
    movidos_total = 0
    for s in Solicitud.query.filter(Solicitud.dias_proximo > 0).all():
        quedan = dias_proximo_ejercicio(s.fecha_inicio, s.fecha_fin, feriados)
        movidos = max(0, s.dias_proximo - quedan)
        if s.estado in ('Pendiente', 'Aprobada'):
            saldo = _obtener_o_crear_saldo(s.id_agente, s.tipo_licencia)
            if s.estado == 'Aprobada':
                saldo.dias_usados += movidos
            else:
                saldo.dias_pendientes += movidos
            movidos_total += movidos
        s.dias_proximo = quedan
    return movidos_total
