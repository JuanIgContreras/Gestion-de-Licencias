"""Cierre de ejercicio, reporte anual, días pedidos para el año siguiente y
habilitación de Invierno. En los tests el ejercicio vigente es el año que viene
(ver conftest.base_limpia)."""
import datetime as dt
import io
import os

import pandas as pd
import pytest

import app as app_mod
import cierre
import motor_licencias as motor
from conftest import login_como
from extensions import db
from models import Agente, Ejercicio, Feriado, LimiteCategoria, SaldoLicencia, Solicitud

VIGENTE = dt.date.today().year + 1
SIGUIENTE = VIGENTE + 1


@pytest.fixture
def es_31_de_diciembre(monkeypatch):
    monkeypatch.setattr(app_mod, 'fecha_de_hoy', lambda: dt.date(VIGENTE, 12, 31))


def lunes_de_enero():
    fecha = dt.date(SIGUIENTE, 1, 4)
    while fecha.weekday() != 0:
        fecha += dt.timedelta(days=1)
    return fecha


def lao_nueva(app):
    """Cupo de LAO del año siguiente: días hábiles de enero."""
    with app.app_context():
        return motor.dias_habiles_enero(SIGUIENTE)


def _saldo(app, id_agente, categoria):
    with app.app_context():
        s = SaldoLicencia.query.filter_by(id_agente=id_agente, categoria=categoria).first()
        return (s.dias_asignados, s.dias_usados, s.dias_pendientes)


def _poner_saldo(app, id_agente, categoria, **valores):
    with app.app_context():
        s = SaldoLicencia.query.filter_by(id_agente=id_agente, categoria=categoria).first()
        for clave, valor in valores.items():
            setattr(s, clave, valor)
        db.session.commit()


def _pedir(client, agente_id, categoria, inicio, fin=None):
    login_como(client, agente_id, 'agente_test')
    return client.post('/nueva-solicitud', data={
        'tipo_licencia': categoria, 'fecha_inicio': inicio.isoformat(),
        'fecha_fin': (fin or inicio).isoformat(),
    }, follow_redirects=True)


def _ultima(app, id_agente):
    with app.app_context():
        s = Solicitud.query.filter_by(id_agente=id_agente).order_by(Solicitud.id.desc()).first()
        return (s.id, s.dias_solicitados, s.dias_proximo, s.estado) if s else None


def _aprobar(client, admin_id, sol_id):
    login_como(client, admin_id, 'admin_test')
    return client.post(f'/aprobar_solicitud/{sol_id}', data={}, follow_redirects=True)


def _cerrar(client, admin_id):
    login_como(client, admin_id, 'admin_test')
    return client.post('/admin/cerrar-ejercicio', data={})


def _vigente(app):
    with app.app_context():
        return app_mod.ejercicio_vigente()


# --- CIERRE ---

def test_no_se_puede_cerrar_antes_del_ultimo_dia_habil(app, client, admin_id, agente_id, monkeypatch):
    with app.app_context():
        vispera = motor.ultimo_dia_habil(VIGENTE) - dt.timedelta(days=1)
    monkeypatch.setattr(app_mod, 'fecha_de_hoy', lambda: vispera)
    _poner_saldo(app, agente_id, 'LAO', dias_usados=5)
    login_como(client, admin_id, 'admin_test')
    r = client.post('/admin/cerrar-ejercicio', data={}, follow_redirects=True)
    assert 'desde el último día hábil' in r.get_data(as_text=True)
    assert _saldo(app, agente_id, 'LAO')[1] == 5
    assert _vigente(app) == VIGENTE


def test_cierre_renueva_lao_y_estudio_y_deja_invierno_y_compensatorios_en_cero(
        app, client, admin_id, crear_agente, es_31_de_diciembre):
    ag = crear_agente('e', examen_estudio_habilitado=True,
                      saldos={'LAO': 22, 'INVIERNO': 9, 'COMPENSATORIO': 3, 'EXAMEN_ESTUDIO': 20})
    for categoria in ('LAO', 'INVIERNO', 'COMPENSATORIO', 'EXAMEN_ESTUDIO'):
        _poner_saldo(app, ag, categoria, dias_usados=1)
    with app.app_context():
        db.session.add(LimiteCategoria(categoria='INVIERNO', fecha_limite=dt.date(VIGENTE, 9, 30)))
        db.session.commit()

    r = _cerrar(client, admin_id)
    assert r.status_code == 302 and f'reporte_anual={VIGENTE}' in r.location

    assert _saldo(app, ag, 'LAO') == (lao_nueva(app), 0, 0)
    assert _saldo(app, ag, 'EXAMEN_ESTUDIO') == (20, 0, 0)
    assert _saldo(app, ag, 'INVIERNO') == (0, 0, 0)
    assert _saldo(app, ag, 'COMPENSATORIO') == (0, 0, 0)
    assert _vigente(app) == SIGUIENTE
    with app.app_context():
        assert LimiteCategoria.query.filter_by(categoria='INVIERNO').first() is None
        assert db.session.get(Ejercicio, VIGENTE).cerrado_por == 'admin_test'


def test_el_reporte_anual_conserva_los_saldos_previos_al_reinicio(
        app, client, admin_id, agente_id, proximo_dia_habil, es_31_de_diciembre):
    lunes = proximo_dia_habil(14)
    _pedir(client, agente_id, 'LAO', lunes)
    _aprobar(client, admin_id, _ultima(app, agente_id)[0])
    _cerrar(client, admin_id)

    r = client.get(f'/admin/reporte-anual/{VIGENTE}')
    assert r.status_code == 200
    hojas = pd.read_excel(io.BytesIO(r.data), sheet_name=None)
    assert list(hojas) == ['Saldos al cierre', f'Licencias {VIGENTE}', 'Resumen']
    fila = hojas['Saldos al cierre'].set_index('Agente').loc['agente_test']
    assert fila['Licencia Anual Ordinaria - Usados'] == 1
    assert fila['Licencia Anual Ordinaria - Perdidos'] == 21
    assert fila['Licencia de Invierno (Feria) - Asignados'] == 10
    # la licencia de prueba cae en el año calendario actual, anterior al vigente de test
    with app.app_context():
        carpeta = app_mod._carpeta_reportes_anuales()
    assert os.path.exists(os.path.join(carpeta, f'database-antes-del-cierre-{VIGENTE}.db'))
    panel = client.get('/admin').get_data(as_text=True)
    assert f'/admin/reporte-anual/{VIGENTE}' in panel


def test_si_falla_el_reporte_no_se_modifica_nada(app, client, admin_id, agente_id, es_31_de_diciembre, monkeypatch):
    def falla(anio):
        raise OSError('disco lleno')
    monkeypatch.setattr(cierre, 'generar_reporte_anual', falla)
    _poner_saldo(app, agente_id, 'LAO', dias_usados=7)
    login_como(client, admin_id, 'admin_test')
    r = client.post('/admin/cerrar-ejercicio', data={}, follow_redirects=True)
    assert 'No se cerró el ejercicio' in r.get_data(as_text=True)
    assert _saldo(app, agente_id, 'LAO')[1] == 7
    assert _vigente(app) == VIGENTE


def test_no_se_puede_cerrar_dos_veces(app, client, admin_id, agente_id, es_31_de_diciembre):
    _cerrar(client, admin_id)
    _poner_saldo(app, agente_id, 'LAO', dias_usados=3)
    _cerrar(client, admin_id)
    assert _saldo(app, agente_id, 'LAO')[1] == 3
    assert _vigente(app) == SIGUIENTE


# --- DÍAS PEDIDOS PARA EL AÑO SIGUIENTE ---

def test_dias_de_enero_no_tocan_el_saldo_actual_y_se_descuentan_al_cerrar(
        app, client, admin_id, agente_id, es_31_de_diciembre):
    lunes = lunes_de_enero()
    _pedir(client, agente_id, 'LAO', lunes, lunes + dt.timedelta(days=4))
    sol_id, dias, proximos, _ = _ultima(app, agente_id)
    assert (dias, proximos) == (5, 5)
    assert _saldo(app, agente_id, 'LAO') == (22, 0, 0)

    _aprobar(client, admin_id, sol_id)
    assert _saldo(app, agente_id, 'LAO') == (22, 0, 0)

    _cerrar(client, admin_id)
    assert _saldo(app, agente_id, 'LAO') == (lao_nueva(app), 5, 0)
    assert _ultima(app, agente_id)[2] == 0


def test_licencia_que_cruza_el_anio_se_reparte(app, client, admin_id, agente_id, es_31_de_diciembre):
    inicio = dt.date(VIGENTE, 12, 28)
    while inicio.weekday() >= 5:
        inicio -= dt.timedelta(days=1)
    fin = dt.date(SIGUIENTE, 1, 8)
    habiles = lambda a, b: sum((a + dt.timedelta(days=i)).weekday() < 5 for i in range((b - a).days + 1))
    en_diciembre = habiles(inicio, dt.date(VIGENTE, 12, 31))
    en_enero = habiles(dt.date(SIGUIENTE, 1, 1), fin)

    _pedir(client, agente_id, 'LAO', inicio, fin)
    sol_id, dias, proximos, _ = _ultima(app, agente_id)
    assert (dias, proximos) == (en_diciembre + en_enero, en_enero)
    assert _saldo(app, agente_id, 'LAO') == (22, 0, en_diciembre)

    _aprobar(client, admin_id, sol_id)
    assert _saldo(app, agente_id, 'LAO') == (22, en_diciembre, 0)

    _cerrar(client, admin_id)
    assert _saldo(app, agente_id, 'LAO') == (lao_nueva(app), en_enero, 0)


def test_sin_saldo_este_anio_igual_puede_pedir_enero_pero_no_mas_que_los_habiles_de_enero(
        app, client, crear_agente):
    ag = crear_agente('corto', saldos={'LAO': 3})
    _poner_saldo(app, ag, 'LAO', dias_usados=3)
    cupo = lao_nueva(app)
    lunes = lunes_de_enero()

    _pedir(client, ag, 'LAO', lunes, lunes + dt.timedelta(days=4))  # 5 días: entran aunque hoy tenga 0
    assert _ultima(app, ag)[1:3] == (5, 5)

    fin_largo = lunes + dt.timedelta(days=60)  # muchos más de los hábiles de enero
    r = _pedir(client, ag, 'LAO', lunes + dt.timedelta(days=7), fin_largo)
    assert f'para {SIGUIENTE}. Disponibles: {cupo - 5}.' in r.get_data(as_text=True)
    with app.app_context():
        assert Solicitud.query.filter_by(id_agente=ag).count() == 1


@pytest.mark.parametrize('categoria', ['INVIERNO', 'COMPENSATORIO'])
def test_invierno_y_compensatorios_no_se_piden_para_el_anio_siguiente(app, client, agente_id, categoria):
    r = _pedir(client, agente_id, categoria, lunes_de_enero())
    assert 'todavía no están asignados' in r.get_data(as_text=True)
    assert _ultima(app, agente_id) is None


def test_rechazar_o_cancelar_una_de_enero_no_mueve_los_saldos_actuales(app, client, admin_id, agente_id):
    _poner_saldo(app, agente_id, 'LAO', dias_pendientes=4)  # reservas de otras solicitudes del año
    lunes = lunes_de_enero()
    _pedir(client, agente_id, 'LAO', lunes)
    login_como(client, admin_id, 'admin_test')
    client.post(f'/rechazar_solicitud/{_ultima(app, agente_id)[0]}', data={})
    assert _saldo(app, agente_id, 'LAO')[2] == 4

    _pedir(client, agente_id, 'LAO', lunes + dt.timedelta(days=1))
    client.post(f'/eliminar_solicitud/{_ultima(app, agente_id)[0]}', data={})
    assert _saldo(app, agente_id, 'LAO')[2] == 4


def test_pendientes_de_enero_no_bloquean_el_cierre_y_pasan_como_pendientes(
        app, client, admin_id, agente_id, es_31_de_diciembre):
    _pedir(client, agente_id, 'LAO', lunes_de_enero())
    _cerrar(client, admin_id)
    assert _vigente(app) == SIGUIENTE
    assert _saldo(app, agente_id, 'LAO') == (lao_nueva(app), 0, 1)


def test_editar_una_solicitud_de_enero_a_este_anio_mueve_la_reserva(app, client, agente_id, proximo_dia_habil):
    _pedir(client, agente_id, 'LAO', lunes_de_enero())
    sol_id = _ultima(app, agente_id)[0]
    lunes = proximo_dia_habil(14)
    client.post('/editar-solicitud-modal', data={
        'id_solicitud': sol_id, 'tipo_licencia': 'LAO',
        'fecha_inicio': lunes.isoformat(), 'fecha_fin': lunes.isoformat(),
    })
    assert _ultima(app, agente_id)[2] == 0
    assert _saldo(app, agente_id, 'LAO')[2] == 1


def test_feriado_en_enero_descuenta_de_los_dias_del_anio_siguiente(app, client, admin_id, agente_id):
    lunes = lunes_de_enero()
    _pedir(client, agente_id, 'LAO', lunes, lunes + dt.timedelta(days=4))
    _aprobar(client, admin_id, _ultima(app, agente_id)[0])
    _poner_saldo(app, agente_id, 'LAO', dias_usados=6)  # usados de este año, no deben cambiar

    client.post('/admin/feriados/agregar', data={
        'fecha': (lunes + dt.timedelta(days=2)).isoformat(), 'descripcion': 'Asueto', 'tipo': 'Asueto'})

    assert _ultima(app, agente_id)[1:3] == (4, 4)
    assert _saldo(app, agente_id, 'LAO')[1] == 6


def test_el_dashboard_avisa_los_dias_pedidos_para_el_anio_siguiente(app, client, agente_id):
    lunes = lunes_de_enero()
    r = _pedir(client, agente_id, 'LAO', lunes, lunes + dt.timedelta(days=1))
    assert f'(2 días pedidos para {SIGUIENTE})' in r.get_data(as_text=True)


# --- EJERCICIO CERRADO ---

def test_no_se_modifica_ni_se_carga_en_un_ejercicio_cerrado(
        app, client, admin_id, agente_id, proximo_dia_habil, es_31_de_diciembre):
    lunes = proximo_dia_habil(14)
    _pedir(client, agente_id, 'LAO', lunes)
    sol_id = _ultima(app, agente_id)[0]
    _aprobar(client, admin_id, sol_id)
    _cerrar(client, admin_id)
    _poner_saldo(app, agente_id, 'LAO', dias_usados=2)

    r = client.post(f'/admin/rectificar-solicitud/{sol_id}', data={}, follow_redirects=True)
    assert 'ya está cerrado' in r.get_data(as_text=True)
    assert _ultima(app, agente_id)[3] == 'Aprobada'

    r = client.post('/admin/carga-oficio', data={
        'id_agente': str(agente_id), 'categoria': 'LAO',
        'fecha_inicio': (lunes + dt.timedelta(days=1)).isoformat(),
        'fecha_fin': (lunes + dt.timedelta(days=1)).isoformat(), 'constancia_aviso': 'tarde',
    }, follow_redirects=True)
    assert 'ya está cerrado' in r.get_data(as_text=True)
    assert _saldo(app, agente_id, 'LAO') == (lao_nueva(app), 2, 0)


# --- HABILITAR INVIERNO ---

def test_habilitar_invierno_asigna_a_los_activos_y_define_el_plazo(app, client, admin_id, agente_id, crear_agente):
    inactivo = crear_agente('baja')
    with app.app_context():
        db.session.get(Agente, inactivo).esta_activo = False
        db.session.commit()
    login_como(client, admin_id, 'admin_test')
    limite = dt.date.today() + dt.timedelta(days=90)

    r = client.post('/admin/invierno/habilitar', data={'dias': '9', 'fecha_limite': limite.isoformat()},
                    follow_redirects=True)
    assert 'Invierno habilitado: 9 día(s) para 2 agentes activos' in r.get_data(as_text=True)
    assert _saldo(app, agente_id, 'INVIERNO')[0] == 9
    assert _saldo(app, inactivo, 'INVIERNO')[0] == 0
    with app.app_context():
        assert LimiteCategoria.query.filter_by(categoria='INVIERNO').first().fecha_limite == limite


@pytest.mark.parametrize('datos', [
    {'dias': '9', 'fecha_limite': '2020-01-01'},
    {'dias': '-1', 'fecha_limite': '2099-01-01'},
    {'dias': '', 'fecha_limite': '2099-01-01'},
    {'dias': '9', 'fecha_limite': ''},
])
def test_habilitar_invierno_rechaza_datos_invalidos(app, client, admin_id, agente_id, datos):
    login_como(client, admin_id, 'admin_test')
    client.post('/admin/invierno/habilitar', data=datos)
    assert _saldo(app, agente_id, 'INVIERNO')[0] == 10


def test_un_agente_no_puede_cerrar_habilitar_ni_bajar_reportes(app, client, agente_id, es_31_de_diciembre):
    login_como(client, agente_id, 'agente_test')
    client.post('/admin/cerrar-ejercicio', data={})
    client.post('/admin/invierno/habilitar', data={'dias': '30', 'fecha_limite': '2099-01-01'})
    r = client.get(f'/admin/reporte-anual/{VIGENTE}', follow_redirects=True)
    assert 'No tienes permiso' in r.get_data(as_text=True)
    assert _vigente(app) == VIGENTE
    assert _saldo(app, agente_id, 'INVIERNO')[0] == 10


# --- CUPO DE LAO = DÍAS HÁBILES DE ENERO ---

def test_el_cierre_deja_lao_en_los_dias_habiles_de_enero_para_todos_y_fija_el_30_de_junio(
        app, client, admin_id, crear_agente, es_31_de_diciembre):
    con_menos = crear_agente('menos', saldos={'LAO': 19})
    sin_nada = crear_agente('nuevo', saldos={'LAO': 0})
    with app.app_context():
        db.session.add(Feriado(fecha=dt.date(SIGUIENTE, 1, 1), descripcion='Año nuevo'))
        db.session.add(Feriado(fecha=lunes_de_enero(), descripcion='Asueto'))
        db.session.commit()
    esperado = lao_nueva(app)

    _cerrar(client, admin_id)

    assert _saldo(app, con_menos, 'LAO')[0] == esperado
    assert _saldo(app, sin_nada, 'LAO')[0] == esperado
    with app.app_context():
        assert LimiteCategoria.query.filter_by(categoria='LAO').first() is None  # la carga el admin


def test_se_cierra_desde_el_ultimo_dia_habil(app, client, admin_id, monkeypatch):
    with app.app_context():
        habil = motor.ultimo_dia_habil(VIGENTE)
        db.session.add(Feriado(fecha=habil, descripcion='Asueto', tipo='Asueto'))
        db.session.commit()
        apertura = motor.ultimo_dia_habil(VIGENTE)
    assert apertura < habil  # el asueto corre la apertura al hábil anterior
    login_como(client, admin_id, 'admin_test')

    monkeypatch.setattr(app_mod, 'fecha_de_hoy', lambda: apertura - dt.timedelta(days=1))
    client.post('/admin/cerrar-ejercicio')
    with app.app_context():
        assert motor.ejercicio_vigente() == VIGENTE

    monkeypatch.setattr(app_mod, 'fecha_de_hoy', lambda: apertura)
    client.post('/admin/cerrar-ejercicio')
    with app.app_context():
        assert motor.ejercicio_vigente() == SIGUIENTE


def test_el_cierre_respeta_las_fechas_que_cargo_el_admin(app):
    nuevas = {c: dt.date(SIGUIENTE, 6, 15) for c in ('LAO', 'INVIERNO', 'COMPENSATORIO')}
    with app.app_context():
        for categoria, fecha in nuevas.items():
            db.session.add(LimiteCategoria(categoria=categoria, fecha_limite=fecha))
        db.session.add(LimiteCategoria(categoria='EXAMEN_ESTUDIO', fecha_limite=dt.date(VIGENTE, 12, 31)))
        db.session.commit()
        cierre.aplicar_cierre(VIGENTE, 'prueba')
        db.session.commit()
        assert {l.categoria: l.fecha_limite for l in LimiteCategoria.query.all()} == nuevas


def test_lao_se_tiene_que_tomar_antes_del_30_de_junio(app, client, agente_id):
    with app.app_context():
        db.session.add(LimiteCategoria(categoria='LAO', fecha_limite=dt.date(VIGENTE, 6, 30)))
        db.session.commit()
    despues = dt.date(VIGENTE, 7, 1)
    while despues.weekday() >= 5:
        despues += dt.timedelta(days=1)

    r = _pedir(client, agente_id, 'LAO', despues)
    assert f'se puede tomar hasta el 30/06/{VIGENTE}' in r.get_data(as_text=True)
    assert _ultima(app, agente_id) is None
    _pedir(client, agente_id, 'LAO', lunes_de_enero())  # enero del año siguiente no lo alcanza
    assert _ultima(app, agente_id) is not None


@pytest.mark.parametrize('accion', ['agregar', 'eliminar'])
def test_un_asueto_en_enero_cambia_el_cupo_de_lao_de_todos(
        app, client, admin_id, agente_id, crear_agente, es_31_de_diciembre, accion):
    otro = crear_agente('otro')
    _cerrar(client, admin_id)
    _poner_saldo(app, otro, 'LAO', dias_asignados=10)  # excepción definida por el admin
    antes = _saldo(app, agente_id, 'LAO')[0]
    fecha = lunes_de_enero()

    client.post('/admin/feriados/agregar', data={'fecha': fecha.isoformat(), 'descripcion': 'Asueto', 'tipo': 'Asueto'})
    assert _saldo(app, agente_id, 'LAO')[0] == antes - 1
    assert _saldo(app, otro, 'LAO')[0] == 9

    if accion == 'eliminar':
        with app.app_context():
            feriado_id = Feriado.query.filter_by(fecha=fecha).first().id
        client.post(f'/admin/feriados/eliminar/{feriado_id}')
        assert _saldo(app, agente_id, 'LAO')[0] == antes
        assert _saldo(app, otro, 'LAO')[0] == 10
