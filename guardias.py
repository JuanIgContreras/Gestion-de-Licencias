"""Guardias de enero: quién trabaja cada semana y la LAO que le corresponde al
resto de los días hábiles del mes.
"""
from datetime import date, timedelta

from extensions import db
from models import Agente, Guardia, LimiteCategoria, Solicitud
from motor_licencias import (
    cargar_feriados, dias_vigentes, ejercicio_vigente, es_dia_habil, _crear_solicitud,
    _obtener_o_crear_saldo,
)

PARTICULAS = {'De', 'Del', 'La', 'Las', 'Los', 'Y'}


def marca_automatica(anio: int) -> str:
    """Identifica las licencias que cargó esta pantalla, para poder rehacerlas."""
    return f'Guardias de enero {anio}'


def dias_habiles(anio: int, feriados=None) -> list:
    if feriados is None:
        feriados = cargar_feriados()
    dias = (date(anio, 1, 1) + timedelta(days=i) for i in range(31))
    return [d for d in dias if es_dia_habil(d, feriados)]


def semanas_de_enero(anio: int, feriados=None) -> list:
    """Días hábiles de enero agrupados por semana calendario."""
    semanas = {}
    for dia in dias_habiles(anio, feriados):
        semanas.setdefault(dia.isocalendar()[1] if dia.day > 3 else 0, []).append(dia)
    return list(semanas.values())


def guardias_del_anio(anio: int) -> dict:
    """{id_agente: {fechas de guardia}}"""
    resultado = {}
    for g in Guardia.query.filter(Guardia.fecha >= date(anio, 1, 1), Guardia.fecha <= date(anio, 1, 31)):
        resultado.setdefault(g.id_agente, set()).add(g.fecha)
    return resultado


def tramos(libres: set, habiles: list) -> list:
    """Rangos (inicio, fin) de días libres seguidos; un fin de semana o feriado no
    corta el tramo, un día trabajado sí."""
    resultado, actual = [], []
    for dia in habiles:
        if dia in libres:
            actual.append(dia)
        elif actual:
            resultado.append((actual[0], actual[-1]))
            actual = []
    if actual:
        resultado.append((actual[0], actual[-1]))
    return resultado


def texto_tramos(rangos: list) -> str:
    partes = [str(i.day) if i == f else f'{i.day} al {f.day}' for i, f in rangos]
    if not partes:
        return ''
    return ', '.join(partes[:-1]) + ' y ' + partes[-1] if len(partes) > 1 else partes[0]


def nombre_legible(nombre_completo: str) -> str:
    palabras = nombre_completo.strip().title().split()
    return ' '.join(p.lower() if p in PARTICULAS else p for p in palabras)


def iniciales(nombre_completo: str) -> str:
    apellido, _, nombre = nombre_completo.partition(',')
    return ((nombre.strip()[:1] or apellido.strip()[1:2]) + apellido.strip()[:1]).upper()


def limite_de_goce(anio: int):
    """La fecha límite de LAO que cargó el admin para ese año, o None."""
    limite = LimiteCategoria.query.filter_by(categoria='LAO').first()
    if limite and limite.fecha_limite.year == anio:
        return limite.fecha_limite
    return None


def cupo_lao(agente, anio: int, total_habiles: int) -> int:
    if ejercicio_vigente() == anio:
        return _obtener_o_crear_saldo(agente.id, 'LAO').dias_asignados
    return total_habiles


def tablero(anio: int) -> dict:
    """Todo lo que muestra la pantalla: columnas por semana, quién está de
    vacaciones todo el mes y el resumen de cada agente."""
    feriados = cargar_feriados()
    habiles = dias_habiles(anio, feriados)
    semanas = semanas_de_enero(anio, feriados)
    guardias = guardias_del_anio(anio)
    agentes = Agente.query.filter_by(esta_activo=True).order_by(Agente.nombre_completo).all()

    fichas = {}
    for agente in agentes:
        trabaja = guardias.get(agente.id, set()) & set(habiles)
        libres = set(habiles) - trabaja
        cupo = cupo_lao(agente, anio, len(habiles))
        fichas[agente.id] = {
            'id': agente.id,
            'nombre': nombre_legible(agente.nombre_completo),
            'iniciales': iniciales(agente.nombre_completo),
            'cargo': agente.cargo,
            'turno': agente.turno,
            'situacion': agente.situacion,
            'guardia': trabaja,
            'dias_guardia': len(trabaja),
            'texto_guardia': texto_tramos(tramos(trabaja, habiles)),
            'texto_lao': texto_tramos(tramos(libres, habiles)),
            'quedan': max(0, cupo - len(libres)),
        }

    columnas = []
    for numero, dias in enumerate(semanas, start=1):
        en_semana = []
        for ficha in fichas.values():
            propios = [d for d in dias if d in ficha['guardia']]
            if propios:
                en_semana.append(dict(ficha, dias_en_semana=len(propios), completa=len(propios) == len(dias),
                                      texto_dias=texto_tramos(tramos(set(propios), dias))))
        # primero quienes tienen cargo (los jefes), después el resto por nombre
        en_semana.sort(key=lambda f: (not f['cargo'], f['nombre']))
        columnas.append({'numero': numero, 'dias': dias, 'agentes': en_semana})

    return {
        'columnas': columnas,
        'habiles': habiles,
        'fichas': fichas,
        'sin_guardia': [f for f in fichas.values() if not f['guardia'] and not f['situacion']],
        'otra_situacion': [f for f in fichas.values() if f['situacion']],
        'de_guardia': sum(1 for f in fichas.values() if f['guardia']),
    }


def lao_automaticas(anio: int) -> list:
    return Solicitud.query.filter(
        Solicitud.es_oficio.is_(True),
        Solicitud.constancia_aviso == marca_automatica(anio),
        Solicitud.estado.in_(('Pendiente', 'Aprobada')),
    ).all()


def planificar(anio: int) -> list:
    """Qué se cargaría como LAO a cada agente activo, sin escribir nada. Los días
    ya cubiertos por otra licencia no se repiten; lo cargado antes por esta
    pantalla se considera devuelto, porque se va a rehacer."""
    feriados = cargar_feriados()
    habiles = dias_habiles(anio, feriados)
    guardias = guardias_del_anio(anio)
    automaticas = {s.id for s in lao_automaticas(anio)}
    devueltos = {}
    for s in lao_automaticas(anio):
        devueltos[s.id_agente] = devueltos.get(s.id_agente, 0) + dias_vigentes(s)

    plan = []
    for agente in Agente.query.filter_by(esta_activo=True).order_by(Agente.nombre_completo):
        otras = Solicitud.query.filter(
            Solicitud.id_agente == agente.id,
            Solicitud.estado.in_(('Pendiente', 'Aprobada')),
            Solicitud.fecha_inicio <= date(anio, 1, 31),
            Solicitud.fecha_fin >= date(anio, 1, 1),
        ).all()
        cubiertos = {d for s in otras if s.id not in automaticas for d in habiles
                     if s.fecha_inicio <= d <= s.fecha_fin}
        trabaja = guardias.get(agente.id, set())
        libres = set() if agente.situacion else set(habiles) - trabaja - cubiertos
        if ejercicio_vigente() == anio:
            saldo = _obtener_o_crear_saldo(agente.id, 'LAO')
            disponibles = saldo.dias_disponibles + devueltos.get(agente.id, 0)
        else:
            disponibles = len(habiles)  # antes del cierre: el cupo que van a tener

        avisos = []
        if agente.situacion:
            avisos.append(f'no se carga: {agente.situacion}')
        if cubiertos & trabaja:
            avisos.append('tiene una licencia cargada en días de guardia')
        if cubiertos:
            avisos.append(f'{len(cubiertos)} día(s) ya cargados por otra solicitud')
        problema = None
        if len(libres) > disponibles:
            problema = f'Licencia anual insuficiente: tiene {disponibles}, necesita {len(libres)}'
        rangos = tramos(libres, habiles)
        plan.append({
            'agente': agente,
            'nombre': nombre_legible(agente.nombre_completo),
            'rangos': rangos,
            'texto': texto_tramos(rangos),
            'dias': len(libres),
            'quedan': max(0, disponibles - len(libres)),
            'aviso': '; '.join(avisos),
            'problema': problema,
        })
    return plan


def cargar_lao(anio: int) -> tuple:
    """Rehace la LAO de enero según las guardias (sin commit). Devuelve
    (licencias creadas, [agentes que no se pudieron cargar])."""
    plan = planificar(anio)

    for s in lao_automaticas(anio):
        saldo = _obtener_o_crear_saldo(s.id_agente, 'LAO')
        if s.estado == 'Aprobada':
            saldo.dias_usados = max(0, saldo.dias_usados - dias_vigentes(s))
        else:
            saldo.dias_pendientes = max(0, saldo.dias_pendientes - dias_vigentes(s))
        db.session.delete(s)
    db.session.flush()

    creadas, problemas = 0, []
    for fila in plan:
        if fila['problema']:
            problemas.append(f'{fila["nombre"]} ({fila["problema"]})')
            continue
        for inicio, fin in fila['rangos']:
            _, error = _crear_solicitud(
                fila['agente'], 'LAO', inicio, fin, comentario=None, es_oficio=True,
                constancia_aviso=marca_automatica(anio), comentario_admin='Vacaciones de enero',
            )
            if error:
                raise ValueError(f'{fila["nombre"]}: {error}')
            creadas += 1
    return creadas, problemas
