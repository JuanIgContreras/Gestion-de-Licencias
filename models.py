"""Modelos de la base de datos y las constantes de categorías de licencia.

Extraído de app.py para poder importar los modelos (en tests, en scripts de
mantenimiento) sin necesidad de levantar toda la aplicación Flask.
"""
from datetime import datetime

from extensions import db

# --- CATEGORÍAS DE LICENCIA ---
# El sistema gestiona exclusivamente licencias por días completos, agrupadas
# en estas 4 categorías fijas. "Permisos" (franquicias horarias) ya no existe.
CATEGORIAS = {
    'LAO':            {'label': 'Licencia Anual Ordinaria (LAO)', 'cupo_default': 22},
    'INVIERNO':       {'label': 'Licencia de Invierno (Feria)',   'cupo_default': 0},
    'COMPENSATORIO':  {'label': 'Compensatorios',                 'cupo_default': 0},
    'EXAMEN_ESTUDIO': {'label': 'Examen / Estudio',               'cupo_default': 20},
}


TURNOS = ('Mañana', 'Tarde')


class Agente(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    usuario = db.Column(db.String(80), unique=True, nullable=False)
    clave_hash = db.Column(db.String(120), nullable=False)
    nombre_completo = db.Column(db.String(200), nullable=False)
    es_admin = db.Column(db.Boolean, default=False, nullable=False)
    esta_activo = db.Column(db.Boolean, default=True, nullable=False)
    # Examen/Estudio es la única categoría que no está disponible para todos:
    # el admin tiene que habilitarla agente por agente.
    examen_estudio_habilitado = db.Column(db.Boolean, default=False, nullable=False)
    ultimo_login = db.Column(db.DateTime, nullable=True)
    cargo = db.Column(db.String(100), nullable=True)  # ej. "Jefa de Personal"
    turno = db.Column(db.String(10), nullable=True)  # uno de TURNOS
    # Ej. "Licencia por maternidad": queda fuera de las guardias y de las vacaciones.
    situacion = db.Column(db.String(100), nullable=True)
    # Orden en que este administrador ve las secciones del panel (claves separadas por coma).
    orden_panel = db.Column(db.String(200), nullable=True)
    solicitudes = db.relationship('Solicitud', backref='agente', lazy=True, cascade="all, delete-orphan")

    def __repr__(self):
        return f'<Agente {self.usuario}>'


# Al cerrar el ejercicio estas categorías quedan en 0 hasta que el admin las asigne.
CATEGORIAS_SIN_CUPO_AL_CIERRE = ('INVIERNO', 'COMPENSATORIO')
# En estas categorías la fecha límite es hasta cuándo se pueden TOMAR los días
# (en el resto es hasta cuándo se pueden pedir).
CATEGORIAS_LIMITE_DE_GOCE = ('LAO',)


class Ejercicio(db.Model):
    """Un año de licencias. El vigente es el que todavía no tiene cerrado_en."""
    anio = db.Column(db.Integer, primary_key=True)
    cerrado_en = db.Column(db.DateTime, nullable=True)
    cerrado_por = db.Column(db.String(200), nullable=True)


SECCIONES_PANEL = ('agentes', 'licencias', 'feriados', 'veda', 'plazos', 'novedades')


class SaldoLicencia(db.Model):
    """Saldo de una categoría de licencia para un agente.

    Reemplaza a las columnas fijas dias_enero/dias_julio/dias_compensatorios_*
    que tenía Agente: una fila por agente+categoría, con la mecánica
    disponibles = asignados - (usados + pendientes).
    """
    id_agente = db.Column(db.Integer, db.ForeignKey('agente.id', ondelete='CASCADE'), primary_key=True)
    categoria = db.Column(db.String(20), primary_key=True)
    dias_asignados = db.Column(db.Integer, nullable=False, default=0)
    dias_usados = db.Column(db.Integer, nullable=False, default=0)
    dias_pendientes = db.Column(db.Integer, nullable=False, default=0)

    agente = db.relationship('Agente', backref=db.backref('saldos', cascade='all, delete-orphan'))

    @property
    def dias_disponibles(self):
        return max(0, self.dias_asignados - (self.dias_usados + self.dias_pendientes))

    def __repr__(self):
        return f'<SaldoLicencia agente={self.id_agente} {self.categoria}>'


class Feriado(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.Date, unique=True, nullable=False)
    descripcion = db.Column(db.String(150), nullable=False)
    tipo = db.Column(db.String(20), default='Nacional')  # Nacional / Provincial / Municipal / Asueto

    def __repr__(self):
        return f'<Feriado {self.fecha} {self.descripcion}>'


class PeriodoVeda(db.Model):
    """Rango de fechas donde los agentes no pueden cargar solicitudes propias
    (ej. liquidación de sueldos). Solo el admin puede registrar de oficio."""
    id = db.Column(db.Integer, primary_key=True)
    fecha_inicio = db.Column(db.Date, nullable=False)
    fecha_fin = db.Column(db.Date, nullable=False)
    motivo = db.Column(db.String(200), nullable=False)

    def __repr__(self):
        return f'<PeriodoVeda {self.fecha_inicio} - {self.fecha_fin}>'


class LimiteCategoria(db.Model):
    """Fecha límite de vigencia opcional para una categoría (ej. Invierno
    vence el 30/09). Pasada esa fecha: el agente ya no puede cargar ni editar
    solicitudes de esa categoría, y sus días disponibles se muestran en 0 —
    sin tocar asignados/usados, así que una prórroga (mover la fecha) hace
    que todo vuelva a la normalidad solo. Ausencia de fila = sin límite. El
    admin sigue pudiendo cargar de oficio en esa categoría después del
    vencimiento."""
    categoria = db.Column(db.String(20), primary_key=True)
    fecha_limite = db.Column(db.Date, nullable=False)

    def __repr__(self):
        return f'<LimiteCategoria {self.categoria} hasta {self.fecha_limite}>'


class Solicitud(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tipo_licencia = db.Column(db.String(50), nullable=False)  # código de CATEGORIAS
    fecha_inicio = db.Column(db.Date, nullable=False)
    fecha_fin = db.Column(db.Date, nullable=True)
    dias_solicitados = db.Column(db.Integer, nullable=False)  # días hábiles del rango
    estado = db.Column(db.String(20), nullable=False, default='Pendiente')
    comentario_agente = db.Column(db.Text, nullable=True)
    comentario_admin = db.Column(db.Text, nullable=True)
    id_agente = db.Column(db.Integer, db.ForeignKey('agente.id', ondelete='CASCADE'), nullable=False)
    # Carga de oficio: válvula de escape del admin para cargar fuera de término
    es_oficio = db.Column(db.Boolean, default=False, nullable=False)
    constancia_aviso = db.Column(db.Text, nullable=True)
    creado_en = db.Column(db.DateTime, nullable=True)
    # False apenas el admin aprueba/rechaza (o carga de oficio): le muestra al
    # agente un aviso de "novedad" en su próxima visita al dashboard, que se
    # marca como visto automáticamente al mostrarlo una vez.
    notificado = db.Column(db.Boolean, default=True, nullable=False)
    # Cuántos de los días pedidos caen en el año siguiente al ejercicio vigente:
    # todavía no se descuentan de ningún saldo, pasan al año nuevo en el cierre.
    dias_proximo = db.Column(db.Integer, default=0, nullable=False)

    def __repr__(self):
        return f'<Solicitud {self.id} - {self.tipo_licencia}>'


class Novedad(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    titulo = db.Column(db.String(100), nullable=False)
    mensaje = db.Column(db.Text, nullable=False)
    fecha_publicacion = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def __repr__(self):
        return f'<Novedad {self.titulo}>'


# Tipos de actividad que registra la bitácora (clave -> etiqueta para el filtro).
TIPOS_ACTIVIDAD = {
    'solicitud': 'Solicitudes',
    'agente': 'Agentes',
    'calendario': 'Feriados y veda',
    'plazos': 'Plazos y cierre de ejercicio',
    'novedad': 'Novedades',
    'ingreso': 'Ingresos al sistema',
    'uso': 'Actividad de los agentes',
    'descarga': 'Descargas de reportes',
    'guardia': 'Guardias de enero',
    'rechazo': 'Intentos rechazados',
}


class RegistroActividad(db.Model):
    """Bitácora de actividad: solo se agrega, la aplicación no tiene ninguna
    ruta para editar ni borrar registros. No lleva clave foránea a Agente a
    propósito: así los registros sobreviven aunque se elimine al agente, y el
    nombre de quien actuó queda guardado tal como era en ese momento."""
    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)
    id_actor = db.Column(db.Integer, nullable=True, index=True)
    actor = db.Column(db.String(200), nullable=False)
    ip = db.Column(db.String(45), nullable=True)
    tipo = db.Column(db.String(20), nullable=False, index=True)
    detalle = db.Column(db.String(500), nullable=False)

    def __repr__(self):
        return f'<RegistroActividad {self.id} {self.tipo}>'


class Guardia(db.Model):
    """Un día de enero que un agente trabaja."""
    id_agente = db.Column(db.Integer, db.ForeignKey('agente.id', ondelete='CASCADE'), primary_key=True)
    fecha = db.Column(db.Date, primary_key=True)
    agente = db.relationship('Agente', backref=db.backref('guardias', cascade='all, delete-orphan'))


class GuardiaPublicada(db.Model):
    """Los agentes ven las guardias de un año recién cuando el admin las publica."""
    anio = db.Column(db.Integer, primary_key=True)
    publicada_en = db.Column(db.DateTime, nullable=False, default=datetime.now)
