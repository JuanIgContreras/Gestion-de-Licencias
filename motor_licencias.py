"""Motor de días hábiles administrativos y helpers de negocio del sistema de
licencias: cómputo de días hábiles, corte horario de antelación, recálculo
por feriados retroactivos, mecánica de saldos y sanitización de HTML.

Extraído de app.py para poder testear esta lógica de forma aislada, sin
levantar rutas HTTP ni una sesión de Flask.
"""
from datetime import date, datetime, time, timedelta

import bleach

from extensions import db
from models import (
    CATEGORIAS, CATEGORIAS_SIN_CUPO_AL_CIERRE, Ejercicio, Feriado, LimiteCategoria, SaldoLicencia,
    Solicitud,
)

CUTOFF_HORA = time(20, 0)

# Etiquetas permitidas en el mensaje de una Novedad (editor de texto enriquecido
# del panel de admin). Sin atributos: evita que se cuele un onerror=/href=
# javascript: aunque el admin pegue HTML desde otro lado.
NOVEDAD_TAGS_PERMITIDAS = ['b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'br', 'p', 'div', 'span']


def _sanitizar_mensaje(html: str) -> str:
    return bleach.clean(html or '', tags=NOVEDAD_TAGS_PERMITIDAS, attributes={}, strip=True)


# --- MOTOR DE DÍAS HÁBILES ADMINISTRATIVOS ---
def cargar_feriados() -> set:
    """Devuelve el set de fechas feriado cargadas (nacionales, provinciales,
    municipales y asuetos: todos se tratan igual a los fines del cómputo)."""
    return {f.fecha for f in Feriado.query.all()}


def es_dia_habil(fecha: date, feriados: set) -> bool:
    return fecha.weekday() < 5 and fecha not in feriados


def contar_dias_habiles(fecha_inicio: date, fecha_fin: date, feriados: set) -> int:
    dias = 0
    actual = fecha_inicio
    while actual <= fecha_fin:
        if es_dia_habil(actual, feriados):
            dias += 1
        actual += timedelta(days=1)
    return dias


def fecha_fin_para_n_dias_habiles(fecha_inicio: date, n: int, feriados: set) -> date:
    """Dado un fecha_inicio y una cantidad objetivo de días hábiles, devuelve
    la fecha en la que se completan. Usada para recalcular una licencia
    cuando se declara un feriado retroactivo dentro de su rango."""
    if n <= 0:
        return fecha_inicio - timedelta(days=1)
    contados = 0
    actual = fecha_inicio
    while True:
        if es_dia_habil(actual, feriados):
            contados += 1
            if contados == n:
                return actual
        actual += timedelta(days=1)


def dia_habil_anterior(fecha: date, feriados: set) -> date:
    d = fecha - timedelta(days=1)
    while not es_dia_habil(d, feriados):
        d -= timedelta(days=1)
    return d


def calcular_cutoff(fecha_inicio: date, feriados: set) -> datetime:
    """Corte de carga: CUTOFF_HORA del último día hábil administrativo previo a
    fecha_inicio."""
    return datetime.combine(dia_habil_anterior(fecha_inicio, feriados), CUTOFF_HORA)


# --- EJERCICIO (AÑO DE LICENCIAS) ---
def fecha_de_hoy() -> date:
    return date.today()


def ejercicio_vigente() -> int:
    abierto = (Ejercicio.query.filter(Ejercicio.cerrado_en.is_(None))
               .order_by(Ejercicio.anio.desc()).first())
    return abierto.anio if abierto else fecha_de_hoy().year


def esta_en_ejercicio_cerrado(fecha: date) -> bool:
    ultimo = (Ejercicio.query.filter(Ejercicio.cerrado_en.isnot(None))
              .order_by(Ejercicio.anio.desc()).first())
    return ultimo is not None and fecha.year <= ultimo.anio


def dias_proximo_ejercicio(fecha_inicio: date, fecha_fin: date, feriados: set) -> int:
    """Días hábiles del rango que caen después del ejercicio vigente."""
    primero = date(ejercicio_vigente() + 1, 1, 1)
    if fecha_fin < primero:
        return 0
    return contar_dias_habiles(max(fecha_inicio, primero), fecha_fin, feriados)


def dias_vigentes(solicitud) -> int:
    """Días de la solicitud que cuentan en los saldos del ejercicio vigente."""
    return max(0, solicitud.dias_solicitados - (solicitud.dias_proximo or 0))


def dias_habiles_enero(anio: int, feriados=None) -> int:
    """El cupo anual de LAO es la cantidad de días hábiles de enero de ese año."""
    if feriados is None:
        feriados = cargar_feriados()
    return contar_dias_habiles(date(anio, 1, 1), date(anio, 1, 31), feriados)


def ultimo_dia_habil(anio: int, feriados=None) -> date:
    """El último día hábil del año: desde ahí se puede cerrar el ejercicio."""
    if feriados is None:
        feriados = cargar_feriados()
    dia = date(anio, 12, 31)
    while not es_dia_habil(dia, feriados):
        dia -= timedelta(days=1)
    return dia


def fuera_del_plazo_de_goce(categoria: str, fecha_inicio: date, fecha_fin: date):
    """La fecha límite de una categoría es el último día para TOMARLA. Si el pedido
    se pasa, devuelve esa fecha. Pedidos para años posteriores al del límite no
    cuentan."""
    limite = _limite_categoria(categoria)
    if limite and fecha_inicio.year <= limite.year and fecha_fin > limite:
        return limite
    return None


def bloquea_pedido(categoria: str) -> bool:
    """Categorías que ya no se ofrecen: venció el plazo y tampoco hay cupo para el
    año que viene. LAO y Examen siguen disponibles para fechas del año siguiente."""
    return categoria in CATEGORIAS_SIN_CUPO_AL_CIERRE and _categoria_vencida(categoria)


def ajustar_lao_por_feriados(dias_antes: int) -> int:
    """Si un feriado cargado, movido o borrado cambió los días hábiles de enero del
    ejercicio en curso, el cupo de LAO de todos cambia en la misma cantidad (así
    se conservan las excepciones). Devuelve la diferencia aplicada."""
    anio = ejercicio_vigente()
    # Solo si el cupo vigente se asignó con un cierre (antes se cargaba a mano).
    if not esta_en_ejercicio_cerrado(date(anio - 1, 12, 31)):
        return 0
    diferencia = dias_habiles_enero(anio) - dias_antes
    if diferencia:
        for saldo in SaldoLicencia.query.filter(SaldoLicencia.categoria == 'LAO', SaldoLicencia.dias_asignados > 0):
            saldo.dias_asignados = max(0, saldo.dias_asignados + diferencia)
    return diferencia


def error_cupo_proximo(id_agente: int, categoria: str, dias: int, excluir_id=None):
    """Controla que los días pedidos para el año siguiente entren en el cupo que
    el agente va a tener ese año. Devuelve el mensaje de error o None."""
    if dias <= 0:
        return None
    anio = ejercicio_vigente() + 1
    etiqueta = CATEGORIAS[categoria]['label']
    if categoria in CATEGORIAS_SIN_CUPO_AL_CIERRE:
        return f'Los días de {etiqueta} de {anio} todavía no están asignados.'

    saldo = SaldoLicencia.query.filter_by(id_agente=id_agente, categoria=categoria).first()
    consulta = db.session.query(db.func.coalesce(db.func.sum(Solicitud.dias_proximo), 0)).filter(
        Solicitud.id_agente == id_agente,
        Solicitud.tipo_licencia == categoria,
        Solicitud.estado.in_(('Pendiente', 'Aprobada')),
    )
    if excluir_id is not None:
        consulta = consulta.filter(Solicitud.id != excluir_id)
    if categoria == 'LAO':
        cupo = dias_habiles_enero(anio)
    else:
        cupo = saldo.dias_asignados if saldo else 0
    disponibles = max(0, cupo - consulta.scalar())
    if dias > disponibles:
        return f'No hay suficientes días de {etiqueta} para {anio}. Disponibles: {disponibles}.'
    return None


def recalcular_por_nuevo_feriado(fecha_feriado: date) -> list:
    """Se llama justo después de agregar un Feriado nuevo. Busca Solicitud
    Aprobada cuyo rango contenga esa fecha, resta 1 día hábil, recalcula
    fecha_fin y devuelve 1 día al saldo del agente. Si el resultado quedaría
    en 0 días hábiles, no se toca automáticamente: se marca para revisión
    manual del admin (no se puede eliminar en silencio una licencia aprobada)."""
    if fecha_feriado.weekday() >= 5 or esta_en_ejercicio_cerrado(fecha_feriado):
        return []

    afectadas = Solicitud.query.filter(
        Solicitud.estado == 'Aprobada',
        Solicitud.fecha_inicio <= fecha_feriado,
        Solicitud.fecha_fin >= fecha_feriado,
    ).all()
    if not afectadas:
        return []

    feriados = cargar_feriados()  # ya incluye el nuevo, se llama post-commit
    resultado = []
    for s in afectadas:
        nuevos_dias = s.dias_solicitados - 1
        # Normaliza categorías legadas ("Vacaciones Enero", etc.) para no
        # acreditar el día devuelto a una categoría fantasma.
        categoria = _normalizar_categoria(s.tipo_licencia)
        if categoria:
            s.tipo_licencia = categoria
        saldo = _obtener_o_crear_saldo(s.id_agente, categoria or s.tipo_licencia)
        if nuevos_dias <= 0:
            s.comentario_admin = (s.comentario_admin or '') + \
                f' [REVISAR: el feriado del {fecha_feriado.strftime("%d/%m/%Y")} deja esta licencia en 0 días hábiles]'
        else:
            s.dias_solicitados = nuevos_dias
            s.fecha_fin = fecha_fin_para_n_dias_habiles(s.fecha_inicio, nuevos_dias, feriados)
            if fecha_feriado.year > ejercicio_vigente():
                s.dias_proximo = max(0, (s.dias_proximo or 0) - 1)
            else:
                saldo.dias_usados = max(0, saldo.dias_usados - 1)
        resultado.append(s)

    db.session.commit()
    return resultado


def _obtener_o_crear_saldo(id_agente: int, categoria: str) -> SaldoLicencia:
    saldo = SaldoLicencia.query.filter_by(id_agente=id_agente, categoria=categoria).first()
    if not saldo:
        # <-- CORREGIDO: los default=0 de la columna solo se aplican recién al
        # hacer flush/INSERT. Si no se inicializan acá, dias_usados/dias_pendientes
        # quedan en None en el objeto Python y cualquier resta/suma posterior
        # (ej. al rectificar una solicitud) tira TypeError antes de llegar a guardarse.
        saldo = SaldoLicencia(id_agente=id_agente, categoria=categoria,
                               dias_asignados=0, dias_usados=0, dias_pendientes=0)
        db.session.add(saldo)
    return saldo


def _normalizar_categoria(tipo_licencia: str):
    """Mapea texto legado del sistema anterior (ej. "Vacaciones Enero") al
    código de categoría correspondiente. Si ya es un código válido lo
    devuelve tal cual; si no se puede identificar, devuelve None."""
    if tipo_licencia in CATEGORIAS:
        return tipo_licencia
    texto = (tipo_licencia or '').lower()
    if 'enero' in texto:
        return 'LAO'
    if 'julio' in texto or 'invierno' in texto:
        return 'INVIERNO'
    if 'compensatorio' in texto:
        return 'COMPENSATORIO'
    if 'examen' in texto or 'estudio' in texto:
        return 'EXAMEN_ESTUDIO'
    return None


def _limite_categoria(categoria: str):
    """Fecha límite de vigencia de una categoría, o None si no tiene."""
    limite = LimiteCategoria.query.filter_by(categoria=categoria).first()
    return limite.fecha_limite if limite else None


def _categoria_vencida(categoria: str) -> bool:
    """True si la categoría tiene una fecha límite y ya pasó."""
    fecha_limite = _limite_categoria(categoria)
    return fecha_limite is not None and date.today() > fecha_limite


def buscar_superposicion(id_agente: int, fecha_inicio: date, fecha_fin: date,
                         feriados: set, excluir_id=None):
    """Busca una solicitud Pendiente o Aprobada del mismo agente que comparta
    al menos un día hábil con el rango dado (las Rechazadas no bloquean).
    Devuelve (solicitud, primer_dia, ultimo_dia) del tramo compartido, o None.
    Se compara por días hábiles y no por fechas crudas: dos rangos que solo
    coinciden en un sábado o un feriado no se pisan en la práctica."""
    candidatas = Solicitud.query.filter(
        Solicitud.id_agente == id_agente,
        Solicitud.estado.in_(('Pendiente', 'Aprobada')),
        Solicitud.fecha_inicio <= fecha_fin,
        Solicitud.fecha_fin >= fecha_inicio,
    )
    if excluir_id is not None:
        candidatas = candidatas.filter(Solicitud.id != excluir_id)
    for s in candidatas.order_by(Solicitud.fecha_inicio).all():
        inicio = max(s.fecha_inicio, fecha_inicio)
        fin = min(s.fecha_fin, fecha_fin)
        if contar_dias_habiles(inicio, fin, feriados) > 0:
            return s, inicio, fin
    return None


def mensaje_superposicion(agente, existente, inicio: date, fin: date, es_oficio: bool = False) -> str:
    tramo = (f'el {inicio.strftime("%d/%m/%Y")}' if inicio == fin
             else f'entre el {inicio.strftime("%d/%m/%Y")} y el {fin.strftime("%d/%m/%Y")}')
    estado = existente.estado.lower()
    if es_oficio:
        return (f'{agente.nombre_completo} ya tiene una solicitud {estado} que abarca {tramo}. '
                f'No se pueden cargar dos licencias para el mismo día: gestioná o eliminá la existente primero.')
    return (f'Ya tenés una solicitud {estado} que abarca {tramo}. '
            f'No se pueden cargar dos licencias para el mismo día.')


def _crear_solicitud(agente, categoria, fecha_inicio, fecha_fin, comentario,
                      es_oficio=False, constancia_aviso=None, comentario_admin=None):
    """Valida y crea una Solicitud. Devuelve (solicitud, error) — si hay
    error, solicitud es None y no se agregó nada a la sesión. No valida el
    corte horario (CUTOFF_HORA) ni la veda administrativa: eso lo resuelve el caller
    (nueva_solicitud lo valida siempre; la carga de oficio del admin lo
    salta a propósito, es la válvula de escape)."""
    if categoria not in CATEGORIAS:
        return None, 'Categoría de licencia inválida.'
    if categoria == 'EXAMEN_ESTUDIO' and not agente.examen_estudio_habilitado:
        return None, f"No tenés habilitada la categoría {CATEGORIAS['EXAMEN_ESTUDIO']['label']}."
    if fecha_fin < fecha_inicio:
        return None, 'La fecha de fin no puede ser anterior a la fecha de inicio.'
    if esta_en_ejercicio_cerrado(fecha_inicio):
        return None, f'El ejercicio {fecha_inicio.year} ya está cerrado: no se pueden cargar licencias con esas fechas.'

    feriados = cargar_feriados()
    dias_habiles = contar_dias_habiles(fecha_inicio, fecha_fin, feriados)
    if dias_habiles <= 0:
        return None, 'El rango elegido no contiene días hábiles administrativos.'

    choque = buscar_superposicion(agente.id, fecha_inicio, fecha_fin, feriados)
    if choque:
        existente, inicio, fin = choque
        return None, mensaje_superposicion(agente, existente, inicio, fin, es_oficio)

    limite = None if es_oficio else fuera_del_plazo_de_goce(categoria, fecha_inicio, fecha_fin)
    if limite:
        return None, (f'{CATEGORIAS[categoria]["label"]} se puede tomar hasta el '
                      f'{limite.strftime("%d/%m/%Y")}.')

    proximos = dias_proximo_ejercicio(fecha_inicio, fecha_fin, feriados)
    vigentes = dias_habiles - proximos
    saldo = _obtener_o_crear_saldo(agente.id, categoria)
    if saldo.dias_disponibles < vigentes:
        return None, (f'No tenés suficientes días disponibles en {CATEGORIAS[categoria]["label"]}. '
                       f'Disponibles: {saldo.dias_disponibles}.')
    error = error_cupo_proximo(agente.id, categoria, proximos)
    if error:
        return None, error

    estado = 'Aprobada' if es_oficio else 'Pendiente'
    solicitud = Solicitud(
        tipo_licencia=categoria,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        dias_solicitados=dias_habiles,
        dias_proximo=proximos,
        comentario_agente=comentario,
        comentario_admin=comentario_admin,
        id_agente=agente.id,
        estado=estado,
        es_oficio=es_oficio,
        constancia_aviso=constancia_aviso,
        creado_en=datetime.now(),
        # Si ya nace Aprobada (carga de oficio), hay una novedad para
        # mostrarle al agente; si nace Pendiente, todavía no hay nada que notificar.
        notificado=not es_oficio,
    )
    db.session.add(solicitud)

    if es_oficio:
        saldo.dias_usados += vigentes
    else:
        saldo.dias_pendientes += vigentes

    return solicitud, None
