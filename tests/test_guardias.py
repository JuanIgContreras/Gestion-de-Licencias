"""Guardias de enero: armado, publicación y carga automática de la LAO. El
ejercicio vigente en los tests es el año que viene (ver conftest)."""
import datetime as dt

import pytest

import app as app_mod
import guardias
from conftest import login_como
from extensions import db
from models import Agente, Guardia, GuardiaPublicada, RegistroActividad, SaldoLicencia, Solicitud

ANIO = dt.date.today().year + 1


def _semanas(app):
    with app.app_context():
        return guardias.semanas_de_enero(ANIO)


def _habiles(app):
    with app.app_context():
        return guardias.dias_habiles(ANIO)


def _agregar(client, admin_id, agente_id, dias):
    login_como(client, admin_id, 'admin_test')
    return client.post(f'/admin/guardias/{ANIO}/agregar', data={
        'id_agente': str(agente_id), 'dias': [d.isoformat() for d in dias]}, follow_redirects=True)


def _cargar(client, admin_id):
    login_como(client, admin_id, 'admin_test')
    return client.post(f'/admin/guardias/{ANIO}/cargar-lao', data={}, follow_redirects=True)


def _lao(app, id_agente):
    with app.app_context():
        s = SaldoLicencia.query.filter_by(id_agente=id_agente, categoria='LAO').first()
        return (s.dias_asignados, s.dias_usados, s.dias_pendientes)


def _solicitudes(app, id_agente):
    with app.app_context():
        return [(s.fecha_inicio, s.fecha_fin, s.dias_solicitados, s.estado)
                for s in Solicitud.query.filter_by(id_agente=id_agente).order_by(Solicitud.fecha_inicio)]


@pytest.fixture
def cerrado(app, monkeypatch, client, admin_id, agente_id):
    """Deja el ejercicio anterior cerrado, con ANIO como vigente y su cupo de LAO."""
    monkeypatch.setattr(app_mod, 'fecha_de_hoy', lambda: dt.date(ANIO - 1, 12, 31))
    with app.app_context():
        from models import Ejercicio
        db.session.query(Ejercicio).delete()
        db.session.add(Ejercicio(anio=ANIO - 1))
        db.session.commit()
    login_como(client, admin_id, 'admin_test')
    client.post('/admin/cerrar-ejercicio', data={})


def test_texto_y_tramos_no_se_cortan_por_el_fin_de_semana():
    lunes = dt.date(2027, 1, 4)
    habiles = [lunes + dt.timedelta(days=i) for i in (0, 1, 2, 3, 4, 7, 8, 9)]
    libres = {habiles[0], habiles[1], habiles[2], habiles[5], habiles[6]}
    assert guardias.texto_tramos(guardias.tramos(libres, habiles)) == '4 al 6 y 11 al 12'
    assert guardias.texto_tramos(guardias.tramos({habiles[4], habiles[5]}, habiles)) == '8 al 11'


def test_agregar_quitar_y_aviso_de_mas_de_cinco_dias(app, client, admin_id, agente_id):
    semanas = _semanas(app)
    r = _agregar(client, admin_id, agente_id, semanas[0])
    assert f'con {len(semanas[0])} día(s) de guardia' in r.get_data(as_text=True)
    r = _agregar(client, admin_id, agente_id, semanas[1])
    assert 'más de 5' in r.get_data(as_text=True)

    client.post(f'/admin/guardias/{ANIO}/quitar', data={'id_agente': str(agente_id), 'semana': '1'})
    with app.app_context():
        assert {g.fecha for g in Guardia.query.filter_by(id_agente=agente_id)} == set(semanas[1])
        assert RegistroActividad.query.filter_by(tipo='guardia').count() == 3


def test_no_se_agregan_fines_de_semana_ni_dias_fuera_de_enero(app, client, admin_id, agente_id):
    sabado = _semanas(app)[1][0] + dt.timedelta(days=5)
    _agregar(client, admin_id, agente_id, [sabado, dt.date(ANIO, 2, 2)])
    with app.app_context():
        assert Guardia.query.count() == 0


def test_el_agente_ve_las_guardias_solo_cuando_se_publican_y_sin_saldos_ajenos(
        app, client, admin_id, agente_id, crear_agente):
    otro = crear_agente('otro', nombre_completo='PEREZ, ANA')
    _agregar(client, admin_id, otro, _semanas(app)[0])

    login_como(client, agente_id, 'agente_test')
    html = client.get(f'/guardias?anio={ANIO}').get_data(as_text=True)
    assert 'Todavía no se publicaron' in html and 'Perez, Ana' not in html
    assert f'/guardias?anio' not in client.get('/dashboard').get_data(as_text=True)

    login_como(client, admin_id, 'admin_test')
    client.post(f'/admin/guardias/{ANIO}/publicar', data={})

    login_como(client, agente_id, 'agente_test')
    html = client.get(f'/guardias?anio={ANIO}&previa=1').get_data(as_text=True)
    assert 'Perez, Ana' in html and 'Estás de vacaciones todo enero' in html
    assert 'le quedan' not in html and 'Vista previa' not in html and '+ Agregar' not in html


def test_un_agente_comun_no_puede_modificar_ni_publicar(app, client, agente_id):
    login_como(client, agente_id, 'agente_test')
    dia = _semanas(app)[0][0]
    client.post(f'/admin/guardias/{ANIO}/agregar', data={'id_agente': str(agente_id), 'dias': dia.isoformat()})
    client.post(f'/admin/guardias/{ANIO}/publicar', data={})
    client.post(f'/admin/guardias/{ANIO}/cargar-lao', data={})
    with app.app_context():
        assert Guardia.query.count() == 0 and GuardiaPublicada.query.count() == 0
        assert Solicitud.query.count() == 0


def test_mirar_el_tablero_y_la_vista_previa_no_guarda_nada(app, client, admin_id, agente_id, cerrado):
    login_como(client, admin_id, 'admin_test')
    antes = _lao(app, agente_id)
    html = client.get(f'/guardias?anio={ANIO}&previa=1').get_data(as_text=True)
    assert 'Vista previa de la carga de licencia anual' in html and 'Confirmar y cargar' in html
    assert _lao(app, agente_id) == antes and _solicitudes(app, agente_id) == []


def test_no_se_carga_la_lao_antes_del_cierre(app, client, admin_id, agente_id, monkeypatch):
    monkeypatch.setattr(app_mod, 'ejercicio_vigente', lambda: ANIO - 1)
    r = _cargar(client, admin_id)
    assert 'primero hay que cerrar' in r.get_data(as_text=True)
    assert _solicitudes(app, agente_id) == []


def test_carga_la_lao_de_los_dias_sin_guardia_y_queda_lo_trabajado(app, client, admin_id, agente_id, cerrado):
    habiles, semana = _habiles(app), _semanas(app)[1]
    _agregar(client, admin_id, agente_id, semana)
    _cargar(client, admin_id)

    cargadas = _solicitudes(app, agente_id)
    assert len(cargadas) == 2  # antes y después de la guardia
    assert sum(c[2] for c in cargadas) == len(habiles) - len(semana)
    assert all(c[3] == 'Aprobada' for c in cargadas)
    assert _lao(app, agente_id) == (len(habiles), len(habiles) - len(semana), 0)


def test_volver_a_cargar_reemplaza_lo_anterior(app, client, admin_id, agente_id, cerrado):
    habiles, semanas = _habiles(app), _semanas(app)
    _agregar(client, admin_id, agente_id, semanas[1])
    _cargar(client, admin_id)

    client.post(f'/admin/guardias/{ANIO}/quitar', data={'id_agente': str(agente_id), 'semana': '2'})
    _agregar(client, admin_id, agente_id, semanas[0])
    _cargar(client, admin_id)

    cargadas = _solicitudes(app, agente_id)
    assert cargadas[0][0] == semanas[1][0] and len(cargadas) == 1
    assert _lao(app, agente_id)[1] == len(habiles) - len(semanas[0])


def test_no_repite_dias_ya_cargados_y_saltea_a_quien_no_le_alcanza(
        app, client, admin_id, agente_id, crear_agente, cerrado):
    habiles = _habiles(app)
    client.post('/admin/carga-oficio', data={
        'id_agente': str(agente_id), 'categoria': 'LAO', 'fecha_inicio': habiles[0].isoformat(),
        'fecha_fin': habiles[1].isoformat(), 'constancia_aviso': 'cargada a mano'})
    corto = crear_agente('corto', nombre_completo='CORTO, AGENTE', saldos={'LAO': 3})

    r = _cargar(client, admin_id)
    html = r.get_data(as_text=True)
    assert 'Quedaron sin cargar: Corto, Agente (Licencia anual insuficiente: tiene 3' in html
    assert _solicitudes(app, corto) == []
    assert _lao(app, agente_id)[1] == len(habiles)  # 2 a mano + el resto, sin repetir


def test_el_cargo_se_edita_desde_el_panel_y_se_ve_en_el_tablero(app, client, admin_id, agente_id):
    login_como(client, admin_id, 'admin_test')
    client.post(f'/admin/editar-agente/{agente_id}', data={
        'nombre_completo': 'agente_test', 'usuario': 'agente_test', 'cargo': 'Jefa de Personal'})
    _agregar(client, admin_id, agente_id, _semanas(app)[0])
    assert 'Jefa de Personal' in client.get(f'/guardias?anio={ANIO}').get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Agente, agente_id).cargo == 'Jefa de Personal'


def test_antes_del_cierre_la_vista_previa_usa_el_cupo_nuevo_y_no_el_saldo_actual(app, agente_id, crear_agente):
    crear_agente('gastado', nombre_completo='GASTADO, AGENTE', saldos={'LAO': 0})
    with app.app_context():
        from models import Ejercicio
        db.session.query(Ejercicio).delete()
        db.session.add(Ejercicio(anio=ANIO - 1))
        db.session.commit()
        plan = guardias.planificar(ANIO)
        db.session.rollback()
    assert all(f['problema'] is None for f in plan)
    assert {f['dias'] for f in plan} == {len(_habiles(app))}


def test_quien_tiene_una_situacion_especial_no_cuenta_como_vacaciones_ni_recibe_lao(
        app, client, admin_id, agente_id, crear_agente, cerrado):
    ana = crear_agente('ana', nombre_completo='LOPEZ, ANA')
    login_como(client, admin_id, 'admin_test')
    client.post(f'/admin/editar-agente/{ana}', data={
        'nombre_completo': 'LOPEZ, ANA', 'usuario': 'ana', 'situacion': 'Licencia por maternidad'})

    html = client.get(f'/guardias?anio={ANIO}').get_data(as_text=True)
    assert 'En otra licencia' in html and 'Lopez, Ana · Licencia por maternidad' in html
    r = _agregar(client, admin_id, ana, _semanas(app)[0])
    assert 'no se le puede asignar guardia' in r.get_data(as_text=True)
    _cargar(client, admin_id)
    assert _solicitudes(app, ana) == []
    assert _solicitudes(app, agente_id) != []

    client.post(f'/admin/guardias/{ANIO}/publicar', data={})
    login_como(client, agente_id, 'agente_test')
    html = client.get(f'/guardias?anio={ANIO}').get_data(as_text=True)
    assert 'Lopez, Ana' in html and 'maternidad' not in html  # el motivo no lo ven los compañeros
