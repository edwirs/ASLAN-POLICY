"""Correo de cotización al cliente.

Arma el correo a partir de una plantilla (Configuraciones › Plantillas de correo): reemplaza las variables
({cliente}, {placa}…) y los bloques ({datos_vehiculo}, {comparativo}, {promocion}, {firma}) por HTML apto para
correo (tablas con estilos en línea: Gmail y Outlook ignoran las hojas de estilo), genera el PDF del comparativo con
el mismo diseño de «Imprimir» y lo envía por la cuenta SMTP de la plantilla, dejando el registro y el evento en el
historial del vehículo.
"""
import io
import os
import re
import smtplib
import socket
from datetime import date, timedelta
from email.mime.image import MIMEImage
from html import escape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.message import SafeMIMEMultipart
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags

from core.policies.models import CorreoAdjunto, CorreoEnviado, Cotizacion, FirmaCorreo, PlantillaCorreo, ValorExterno
from core.policies.services.bots.base import normalizar_texto
from core.policies.services import horario_habil
from core.policies.services.comparativo import construir, dinero, inicio_vigencia, poliza_actual, primeras_aseguradoras, soat
from core.policies.services.polizas import registrar_evento

# (nombre, qué es) — se muestran como botones en el editor de la plantilla.
VARIABLES = (
    ('cliente', 'Nombre del cliente'),
    ('cliente_mayusculas', 'Nombre del cliente en MAYÚSCULAS'),
    ('placa', 'Placa'),
    ('vehiculo', 'Marca y referencia'),
    ('modelo', 'Modelo (año)'),
    ('vigencia', 'Vigencia de la póliza (p. ej. 2026-2027)'),
    ('tramite', '«renovación» si el vehículo ya tiene póliza con nosotros; «emisión» si es una solicitud nueva'),
    ('correo_cliente', 'Correo del cliente'),
    ('empresa', 'Nombre de la empresa'),
    ('asesor', 'Nombre de quien envía'),
    ('correo_asesor', 'Correo de quien envía'),
    ('fecha', 'Fecha de hoy'),
)
BLOQUES = (
    ('datos_vehiculo', 'Datos del vehículo', 'fa-solid fa-car'),
    ('comparativo', 'Comparativo de valores', 'fa-solid fa-table-list'),
    ('promocion', 'Promoción', 'fa-solid fa-bullhorn'),
    ('firma', 'Firma de quien envía', 'fa-solid fa-signature'),
)
# En «Para» y «CC» solo se aceptan correos o estas variables.
VARIABLES_CORREO = ('correo_cliente', 'correo_asesor')

# Las tablas van compactas y centradas (el texto sí ocupa todo el ancho del correo).
ANCHO_TABLAS = 600
ANCHO_PROMOCION = 540  # la imagen de la promoción, centrada sobre el texto (las tablas miden 600; en el celular se achica)
ANCHO_FIRMA = 380      # la firma, más angosta que las tablas (600) para que no domine el correo
# Colores del comparativo (comparativo.css), para que el correo se vea como el «Ranking de valores».
TEXTO = '#0f172a'
GRIS = '#64748b'
BORDE = '#e2e8f0'
BORDE_FUERTE = '#cbd5e1'
SUPERFICIE = '#f8fafc'
ACENTO = '#0891b2'
VERDE = '#15803d'
VERDE_SUAVE = '#ecf8f0'
DORADO = '#d97706'
AMBAR = '#f59e0b'          # la segunda opción más económica (como en el «Ranking de valores»)
AMBAR_TEXTO = '#b45309'
AMBAR_SUAVE = '#fef6e4'
ROJO_TEXTO = '#b91c1c'      # aseguradoras sin condiciones (no cotizaron), de últimas en el comparativo
ROJO_SUAVE = '#fdecec'
NARANJA = '#f26a21'
FUENTE = 'Arial, Helvetica, sans-serif'


class CorreoError(Exception):
    """Error con un mensaje que se le puede mostrar al asesor tal cual."""


# ---------------------------------------------------------------------------------------------------------------
# Limpieza del cuerpo (lo que sale del editor de la plantilla)
# ---------------------------------------------------------------------------------------------------------------
_ETIQUETAS = {'p', 'br', 'div', 'span', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'a', 'h2', 'h3', 'h4', 'font', 'hr'}
_VACIAS = {'br', 'hr'}
_ESTILOS = {'color', 'background-color', 'text-align', 'font-weight', 'font-style', 'text-decoration', 'font-size'}


class _Limpiador(HTMLParser):
    """Deja solo formato básico (negrita, listas, colores, alineación, enlaces). Descarta scripts, estilos, imágenes
    pegadas y cualquier atributo que no sea de formato."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.salida, self.abiertas, self.ignorar = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head', 'title'):
            self.ignorar += 1
            return
        if self.ignorar or tag not in _ETIQUETAS:
            return
        atributos = []
        for nombre, valor in attrs:
            valor = valor or ''
            if nombre == 'style':
                limpio = _estilo_permitido(valor)
                if limpio:
                    atributos.append(f'style="{escape(limpio)}"')
            elif nombre == 'href' and tag == 'a' and re.match(r'^(https?:|mailto:)', valor.strip(), re.I):
                atributos.append(f'href="{escape(valor.strip())}"')
            elif nombre == 'color' and tag == 'font' and re.match(r'^#?[\w]+$', valor):
                atributos.append(f'color="{escape(valor)}"')
        self.salida.append(f'<{tag}{"".join(" " + a for a in atributos)}>')
        if tag not in _VACIAS:
            self.abiertas.append(tag)

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head', 'title'):
            self.ignorar = max(0, self.ignorar - 1)
            return
        if self.ignorar or tag not in _ETIQUETAS or tag in _VACIAS or tag not in self.abiertas:
            return
        while self.abiertas:
            abierta = self.abiertas.pop()
            self.salida.append(f'</{abierta}>')
            if abierta == tag:
                break

    def handle_data(self, data):
        if not self.ignorar:
            self.salida.append(escape(data, quote=False))

    def resultado(self):
        self.close()
        return ''.join(self.salida) + ''.join(f'</{t}>' for t in reversed(self.abiertas))


def _estilo_permitido(estilo):
    partes = []
    for declaracion in estilo.split(';'):
        propiedad, _, valor = declaracion.partition(':')
        propiedad, valor = propiedad.strip().lower(), valor.strip()
        if propiedad in _ESTILOS and valor and not re.search(r'url\(|expression|[<>"]', valor, re.I):
            partes.append(f'{propiedad}: {valor}')
    return '; '.join(partes)


def limpiar_cuerpo(html):
    limpiador = _Limpiador()
    limpiador.feed(html or '')
    return limpiador.resultado().strip()


# ---------------------------------------------------------------------------------------------------------------
# Imágenes (firmas y promociones): siempre PNG. Outlook no muestra WebP y una foto enorme hace pesado el correo.
# ---------------------------------------------------------------------------------------------------------------
ANCHO_MAXIMO_IMAGEN = 1400


def normalizar_imagen(archivo, nombre='imagen'):
    """Convierte la imagen subida a PNG de máximo ANCHO_MAXIMO_IMAGEN px. Lanza ValidationError si no es una imagen."""
    from PIL import Image, UnidentifiedImageError
    try:
        imagen = Image.open(archivo)
        imagen.load()
    except (UnidentifiedImageError, OSError):
        raise ValidationError('El archivo no es una imagen válida (use PNG, JPG o WebP).')
    if imagen.mode not in ('RGB', 'RGBA'):
        imagen = imagen.convert('RGBA')
    if imagen.width > ANCHO_MAXIMO_IMAGEN:
        alto = round(imagen.height * ANCHO_MAXIMO_IMAGEN / imagen.width)
        imagen = imagen.resize((ANCHO_MAXIMO_IMAGEN, alto), Image.LANCZOS)
    salida = io.BytesIO()
    imagen.save(salida, format='PNG', optimize=True)
    return ContentFile(salida.getvalue(), name=f'{nombre}.png')


# ---------------------------------------------------------------------------------------------------------------
# Datos del correo
# ---------------------------------------------------------------------------------------------------------------
def _empresa():
    from core.policies.views.comparativo.views import datos_empresa  # import local: la vista importa servicios
    return datos_empresa() or {}


def _poliza_actual(vehiculo):
    """La póliza más reciente del vehículo (vigente o la última que tuvo)."""
    return poliza_actual(vehiculo)


def _zona(municipio):
    if municipio is None:
        return ''
    nombre = re.sub(r'\bd\.\s*c\.?', 'D.C.', municipio.nombre, flags=re.I)
    departamento = getattr(municipio, 'departamento', None)
    if departamento is None or normalizar_texto(departamento.nombre)[:5] == normalizar_texto(municipio.nombre)[:5]:
        return nombre
    return f'{nombre}, {departamento.nombre}'


def _nombre_usuario(usuario):
    return (getattr(usuario, 'names', '') or '').strip() or getattr(usuario, 'username', '')


def valores(vehiculo, usuario):
    """Valor de cada variable para este vehículo y quien envía."""
    tomador = vehiculo.tomador
    inicio = inicio_vigencia(vehiculo)
    # La vigencia va desde el inicio de la nueva póliza (día siguiente al fin de la actual, o la fecha de la solicitud nueva).
    base = inicio['fecha'] if inicio['fecha'] and inicio['fecha'] >= timezone.localdate() else timezone.localdate()
    nombre = (tomador.names or '').strip()
    return {
        'cliente': nombre,
        'cliente_mayusculas': nombre.upper(),
        'placa': vehiculo.placa,
        'vehiculo': ' '.join(x for x in (vehiculo.marca, vehiculo.referencia) if x),
        'modelo': str(vehiculo.modelo or ''),
        'vigencia': f'{base.year}-{base.year + 1}',
        'tramite': inicio['tramite'],
        'correo_cliente': ', '.join(c.strip() for c in (tomador.email, tomador.email_secundario) if c and c.strip()),
        'empresa': _empresa().get('nombre', ''),
        'asesor': _nombre_usuario(usuario),
        'correo_asesor': (getattr(usuario, 'email', '') or '').strip(),
        'fecha': timezone.localdate().strftime('%d/%m/%Y'),
    }


def reemplazar(texto, datos, html=True):
    """Cambia {variable} por su valor (escapado si es HTML). Lo que no es una variable conocida queda igual."""
    def cambio(m):
        if m.group(1) not in datos:
            return m.group(0)
        valor = datos[m.group(1)]
        return escape(valor) if html else valor
    return re.sub(r'\{(\w+)\}', cambio, texto or '')


def destinatarios(texto, datos):
    """«{correo_cliente}, otro@x.com» -> lista de correos válidos (sin repetidos). Lanza CorreoError si alguno no sirve."""
    correos = []
    for parte in re.split(r'[,;\s]+', reemplazar(texto, datos, html=False)):
        parte = parte.strip()
        if not parte:
            continue
        try:
            validate_email(parte)
        except ValidationError:
            raise CorreoError(f'«{parte}» no es un correo válido.')
        if parte.lower() not in [c.lower() for c in correos]:
            correos.append(parte)
    return correos


# ---------------------------------------------------------------------------------------------------------------
# Bloques
# ---------------------------------------------------------------------------------------------------------------
def _tarjeta(eyebrow, titulo, contenido, subtitulo=''):
    """Marco de tarjeta como las del comparativo: borde suave, esquinas redondeadas y encabezado con «eyebrow»."""
    sub = (f'<div style="font-family:{FUENTE};font-size:11px;line-height:1.45;color:{GRIS};margin-top:3px;">{subtitulo}</div>') if subtitulo else ''
    titulo = (f'<div style="font-family:{FUENTE};font-size:14px;font-weight:bold;color:{TEXTO};margin-top:1px;">{titulo}</div>') if titulo else ''
    return (
        f'<table role="presentation" align="center" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;'
        f'width:100%;max-width:{ANCHO_TABLAS}px;margin:0 auto;border:1px solid {BORDE};border-radius:12px;background:#ffffff;">'
        f'<tr><td style="padding:10px 12px 8px;border-bottom:1px solid {BORDE};">'
        f'<div style="font-family:{FUENTE};font-size:9px;font-weight:bold;letter-spacing:1.1px;text-transform:uppercase;color:{ACENTO};">{eyebrow}</div>'
        f'{titulo}{sub}</td></tr>'
        f'<tr><td style="padding:0;">{contenido}</td></tr></table>'
    )


def _dato(etiqueta, valor, borde='', color=None):
    """`color`: tono de la etiqueta y el valor (por defecto gris y texto normal)."""
    return (f'<td valign="top" width="33%" style="padding:6px 12px;font-family:{FUENTE};{borde}">'
            f'<div style="font-size:9px;font-weight:bold;letter-spacing:.7px;text-transform:uppercase;color:{color or GRIS};">{escape(etiqueta)}</div>'
            f'<div style="font-size:12px;font-weight:bold;color:{color or TEXTO};margin-top:1px;">{escape(valor)}</div></td>')


COLORES = {'Inicio vigencia póliza': ACENTO, 'Aseguradora actual': ACENTO}  # datos de la tarjeta del vehículo con color propio


def bloque_datos_vehiculo(vehiculo, actual=None):
    """`actual`: aseguradora con la que el vehículo está asegurado hoy (`construir` ya decidió entre el aviso más reciente de
    un portal y la póliza registrada). Las fechas y la prima solo se muestran si la póliza registrada es de esa aseguradora."""
    poliza = _poliza_actual(vehiculo)
    if actual and poliza and poliza.aseguradora.name != actual:
        poliza = None  # el portal avisó después que el vehículo está con otra aseguradora: esa póliza ya no es la actual
    hoy = timezone.localdate()
    pares = [
        ('Placa', vehiculo.placa),
        ('Modelo', str(vehiculo.modelo or '')),
        ('Código Fasecolda', vehiculo.codigo_fasecolda or ''),
        ('Tomador', (vehiculo.tomador.names or '').upper()),
        ('Zona de circulación', _zona(vehiculo.zona_circulacion)),
        ('Valor asegurado', dinero(vehiculo.valor_comercial) if vehiculo.valor_comercial else ''),
    ]
    if poliza:
        dias = (poliza.fecha_renovacion - hoy).days
        pares += [
            ('Fecha de vigencia', poliza.fecha_renovacion.strftime('%d/%m/%Y')),
            ('Días de vigencia', f'{dias} días' if dias >= 0 else 'Vencida'),
            ('Valor prima actual', dinero(poliza.prima_total) if poliza.prima_total else ''),
        ]
    datos_soat = soat(vehiculo, hoy)
    if datos_soat:
        pares += [('Valor SOAT', datos_soat['valor_fmt']), ('Días de vigencia SOAT', datos_soat['dias_texto']),
                  ('Fecha fin SOAT', datos_soat['vence_fmt'])]
    inicio = inicio_vigencia(vehiculo, poliza, hoy)
    # Fila propia al final y en azul, como «Vehículo» (ver COLORES): el inicio de vigencia y al frente la aseguradora actual
    # (la de la póliza registrada o la que avisó el portal, p. ej. HDI: «cuenta con una póliza en proceso o vigente»).
    ultimos = [('Inicio vigencia póliza', inicio['fecha_fmt']),
               ('Aseguradora actual', poliza.aseguradora.name if poliza else (actual or ''))]
    pares = [(t, v) for t, v in pares if v]
    ultimos = [(t, v) for t, v in ultimos if v]
    grupos = [pares[i:i + 3] for i in range(0, len(pares), 3)] + ([ultimos] if ultimos else [])
    filas = []
    for i, grupo in enumerate(grupos):
        borde = f'border-top:1px solid {BORDE};' if i else ''  # en las celdas: no todos los clientes pintan bordes de <tr>
        celdas = ''.join(_dato(t, v, borde, COLORES.get(t)) for t, v in grupo) + f'<td width="33%" style="{borde}"></td>' * (3 - len(grupo))
        filas.append(f'<tr>{celdas}</tr>')
    rejilla = ''.join(filas)
    contenido = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;">'
                 f'{rejilla}</table>')
    titulo = escape(' '.join(x for x in (vehiculo.marca, vehiculo.referencia) if x) or vehiculo.placa)
    return _tarjeta('Vehículo', titulo, contenido)


def _posicion(numero, mejor, segunda=False):
    fondo, color, borde = (DORADO, '#ffffff', DORADO) if mejor else (AMBAR, '#ffffff', AMBAR) if segunda else (SUPERFICIE, GRIS, BORDE)
    return (f'<span style="display:inline-block;width:20px;height:20px;line-height:20px;border-radius:10px;text-align:center;'
            f'font-family:{FUENTE};font-size:10px;font-weight:bold;background:{fondo};color:{color};border:1px solid {borde};">'
            f'{"★" if mejor else numero}</span>')


def _barra(porcentaje, mejor, segunda=False):
    color = VERDE if mejor else AMBAR if segunda else ACENTO
    return (f'<div style="width:100%;max-width:80px;height:3px;background:{BORDE};border-radius:3px;margin:3px 0 0 auto;font-size:0;line-height:0;">'
            f'<div style="width:{porcentaje}%;height:3px;background:{color};border-radius:3px;font-size:0;line-height:0;"></div></div>')


def bloque_comparativo(vehiculo, plantilla, filas=None, sin_condiciones=None):
    """Ranking de valores (la aseguradora actual del vehículo va en la tarjeta de datos del vehículo, no aquí). Al final,
    en rojo claro, las aseguradoras sin condiciones (`construir()['sin_condiciones']`)."""
    if filas is None or sin_condiciones is None:
        resultado = construir(vehiculo)
        filas = resultado['filas'] if filas is None else filas
        sin_condiciones = resultado['sin_condiciones'] if sin_condiciones is None else sin_condiciones
    if not filas and not sin_condiciones:
        return (f'<p style="font-family:{FUENTE};font-size:13px;color:{GRIS};margin:0;">'
                f'Todavía no hay valores de aseguradoras para este vehículo.</p>')
    asegurados = dict(Cotizacion.objects.filter(pk__in=[f['cotizacion_id'] for f in filas if f['cotizacion_id']])
                      .values_list('pk', 'valor_asegurado'))
    comercial = vehiculo.valor_comercial
    th = (f'style="background:{SUPERFICIE};font-family:{FUENTE};font-size:9px;font-weight:bold;text-transform:uppercase;'
          f'letter-spacing:.5px;color:{GRIS};padding:6px 8px;border-bottom:2px solid {BORDE_FUERTE};"')
    cuerpo = []
    ultima = len(filas) + len(sin_condiciones) - 1
    for i, f in enumerate(filas):
        mejor = f['posicion'] == 1
        segunda = f['posicion'] == 2
        fondo = VERDE_SUAVE if mejor else AMBAR_SUAVE if segunda else '#ffffff'
        borde = '' if i == ultima else f'border-bottom:1px solid {BORDE};'
        td = f'font-family:{FUENTE};padding:6px 8px;background:{fondo};{borde}vertical-align:middle;'
        asegurado = asegurados.get(f['cotizacion_id']) or comercial
        diferencia = (f'<span style="color:{VERDE};font-weight:bold;">—</span>' if mejor else
                      f'+{f["diferencia_fmt"]}')
        cuerpo.append(
            f'<tr><td align="center" width="32" style="{td}">{_posicion(f["posicion"], mejor, segunda)}</td>'
            f'<td style="{td}"><span style="font-size:12px;font-weight:bold;color:{TEXTO};">{escape(f["aseguradora"])}</span></td>'
            f'<td align="right" style="{td}white-space:nowrap;"><span style="font-size:13px;font-weight:bold;color:{VERDE if mejor else AMBAR_TEXTO if segunda else TEXTO};">'
            f'{f["valor_fmt"]}</span>{_barra(f["barra"], mejor, segunda)}</td>'
            f'<td align="right" class="solo-ancho" style="{td}font-size:12px;color:{TEXTO};white-space:nowrap;">{diferencia}</td>'
            f'<td align="right" class="solo-ancho" style="{td}font-size:12px;color:{TEXTO};white-space:nowrap;">{dinero(asegurado) if asegurado else "—"}</td></tr>')
    for i, s in enumerate(sin_condiciones, start=len(filas)):
        borde = '' if i == ultima else f'border-bottom:1px solid {BORDE};'
        td = f'font-family:{FUENTE};padding:6px 8px;background:{ROJO_SUAVE};{borde}vertical-align:middle;'
        cuerpo.append(
            f'<tr><td align="center" width="32" style="{td}"><span style="display:inline-block;width:20px;height:20px;line-height:20px;'
            f'border-radius:10px;text-align:center;font-family:{FUENTE};font-size:11px;font-weight:bold;background:#ffffff;'
            f'color:{ROJO_TEXTO};border:1px solid #f5c2c2;">&times;</span></td>'
            f'<td style="{td}"><span style="font-size:12px;font-weight:bold;color:{TEXTO};">{escape(s["aseguradora"])}</span></td>'
            f'<td align="right" colspan="3" style="{td}font-size:12px;font-weight:bold;color:{ROJO_TEXTO};">{escape(s["motivo"])}</td></tr>')
    dias = plantilla.vigencia_cotizacion_dias if plantilla else 15
    tabla = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:0;width:100%;">'
        f'<tr><td {th} align="center">#</td><td {th}>Aseguradora</td><td {th} align="right">Valor prima</td>'
        f'<td {th} align="right" class="solo-ancho">Diferencia</td><td {th} align="right" class="solo-ancho">Valor asegurado</td></tr>'
        f'{"".join(cuerpo)}</table>'
    )
    subtitulo = (f'<span style="display:inline-block;background:#e6f6fa;color:{ACENTO};font-weight:bold;padding:1px 7px;border-radius:8px;'
                 f'white-space:nowrap;font-size:10px;">Cotizaciones con vigencia de {dias} días</span>')
    return (_tarjeta('Comparativo de seguros', '', tabla, subtitulo) +
            f'<p style="font-family:{FUENTE};font-size:10px;color:{GRIS};max-width:{ANCHO_TABLAS}px;margin:5px auto 0;text-align:center;">Valores en pesos colombianos (COP). '
            f'El detalle de coberturas, deducibles y asistencias de cada aseguradora va en el PDF adjunto.</p>')


def _imagen(src, alto_texto, ancho=600):
    return (f'<img src="{src}" alt="{escape(alto_texto)}" width="{ancho}" style="display:block;width:100%;max-width:{ancho}px;'
            f'height:auto;border:0;">')


def promocion_visible(plantilla, filas):
    """Siempre, nunca, si la aseguradora elegida está en el comparativo o, con `promocion_solo_mejores`, si es una de las
    dos mejores opciones: los puestos 1 y 2 del ranking tal como se ven (cada plan es un puesto: si AXA Colpatria VIP y
    Plus son 1 y 2, Seguros del Estado en el 3 ya no cuenta)."""
    if not plantilla or not plantilla.promocion_activa or not (plantilla.promocion_texto or plantilla.promocion_imagen):
        return False
    if plantilla.promocion_aseguradora_id is None:
        return True
    candidatas = [f for f in filas if f['posicion'] <= MAS_BARATAS] if plantilla.promocion_solo_mejores else filas
    return plantilla.promocion_aseguradora_id in {f['aseguradora_id'] for f in candidatas}


def bloque_promocion(plantilla, filas, src):
    if not promocion_visible(plantilla, filas):
        return ''
    # Imagen arriba y el texto debajo, los dos centrados (tabla con align: Outlook ignora margin:auto).
    partes = []
    if plantilla.promocion_imagen and src:
        partes.append(f'<tr><td align="center" style="padding:0 0 6px;"><img src="{src}" alt="{escape(plantilla.promocion_texto or "Promoción")}" '
                      f'width="{ANCHO_PROMOCION}" style="display:block;margin:0 auto;width:{ANCHO_PROMOCION}px;max-width:100%;height:auto;border:0;"></td></tr>')
    if plantilla.promocion_texto:
        partes.append(f'<tr><td align="center" style="font-family:{FUENTE};font-size:14px;font-weight:bold;color:{TEXTO};text-align:center;">'
                      f'{escape(plantilla.promocion_texto)}</td></tr>')
    return (f'<table role="presentation" align="center" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;width:100%;">{"".join(partes)}</table>')


def bloque_firma(usuario, src):
    if src:
        return _imagen(src, f'Firma de {_nombre_usuario(usuario)}', ANCHO_FIRMA)
    empresa = _empresa()
    lineas = [f'<b style="color:{TEXTO};font-size:15px;">{escape(_nombre_usuario(usuario))}</b>']
    for dato in (empresa.get('nombre'), getattr(usuario, 'email', ''), ' · '.join(empresa.get('telefonos', [])), empresa.get('sitio_texto')):
        if dato:
            lineas.append(escape(dato))
    return (f'<p style="font-family:{FUENTE};font-size:13px;color:{TEXTO};margin:0;border-left:3px solid {NARANJA};'
            f'padding-left:10px;">{"<br>".join(lineas)}</p>')


def firma_de(usuario):
    return FirmaCorreo.objects.filter(usuario=usuario).first() if getattr(usuario, 'pk', None) else None


# ---------------------------------------------------------------------------------------------------------------
# Armar
# ---------------------------------------------------------------------------------------------------------------
def _poner_bloques(html, bloques):
    """Un bloque solo en su párrafo reemplaza el párrafo completo (una tabla no puede ir dentro de un <p>)."""
    for nombre, contenido in bloques.items():
        envoltura = f'<div style="margin:0 0 16px;">{contenido}</div>' if contenido else ''
        html = re.sub(r'<(p|div)\b[^>]*>\s*(?:<br\s*/?>\s*)*\{' + nombre + r'\}\s*(?:<br\s*/?>\s*)*</\1>', lambda m: envoltura, html)
        html = html.replace('{' + nombre + '}', contenido)
    return html


def _estilo_parrafos(html):
    return re.sub(r'<p(?: style="([^"]*)")?>',
                  lambda m: f'<p style="margin:0 0 12px;{(m.group(1) + ";") if m.group(1) else ""}">', html)


def plantilla_para(vehiculo, plantilla_id=None):
    """La plantilla pedida (si está activa) o la predeterminada de autos."""
    activas = PlantillaCorreo.objects.filter(is_active=True, tipo_seguro='autos').select_related('cuenta', 'promocion_aseguradora')
    if plantilla_id:
        elegida = activas.filter(pk=plantilla_id).first()
        if elegida:
            return elegida
    return activas.order_by('-predeterminada', 'nombre').first()


# Al cliente se le adjuntan las cotizaciones (PDF de la aseguradora) de los primeros del ranking.
MAS_BARATAS = 2
PDF_MAXIMO_MB = 10


def nombre_pdf_cotizacion(placa, aseguradora):
    """Nombre del PDF de la cotización de una aseguradora: «CTZ» fijo + placa + aseguradora (CTZ KHD711 HDI.pdf)."""
    return f'CTZ {(placa or "").strip().upper()} {aseguradora}.pdf'


def cotizaciones_a_adjuntar(filas, placa, actual=None):
    """Los MAS_BARATAS primeros del ranking y su PDF. Los valores manuales (cotizados por el asesor o por un externo)
    llevan el PDF que sube el asesor; los de bot, el que el bot descargó del portal (o el que suba el asesor si no pudo).
    `tipo` + `ref_id` identifican de dónde es el PDF: 'manual' = ValorExterno, 'bot' = Cotizacion.
    `actual`: aseguradora actual del vehículo. Si tiene valor (p. ej. la renovación registrada a mano) y no quedó entre las
    primeras, se agrega al final con `renovacion=True`: su PDF es opcional, no se guarda en el sistema y solo se adjunta
    si el asesor lo elige al enviar (ver `programar`, `renovacion_pdf`)."""
    primeras = primeras_aseguradoras(filas, MAS_BARATAS)
    renovacion = None
    if actual and actual not in {f['aseguradora_nombre'] for f in primeras}:
        # Sin valor en el comparativo (p. ej. el portal no la cotizó porque ya tiene la póliza): igual se puede adjuntar.
        renovacion = next((f for f in filas if f['aseguradora_nombre'] == actual), None) or {
            'posicion': '', 'aseguradora_nombre': actual, 'valor_fmt': 'sin valor en el comparativo', 'origen': 'renovacion'}
        primeras = primeras + [renovacion]
    manuales = {v.pk: v.documento for v in ValorExterno.objects.filter(pk__in=[f['valor_externo_id'] for f in primeras if f.get('valor_externo_id')])}
    portal = {c.pk: c.pdf for c in Cotizacion.objects.filter(pk__in=[f['cotizacion_id'] for f in primeras if f.get('cotizacion_id')])}
    resultado = []
    for fila in primeras:
        manual = fila.get('origen') == 'manual'
        ref_id = fila.get('valor_externo_id') if manual else fila.get('cotizacion_id')
        documento = None if fila is renovacion else (manuales if manual else portal).get(ref_id)
        resultado.append({
            'posicion': fila['posicion'],
            'aseguradora': fila['aseguradora_nombre'],
            'valor_fmt': fila['valor_fmt'],
            'manual': manual,
            'tipo': 'manual' if manual else 'bot',
            'ref_id': ref_id,
            'valor_externo_id': fila.get('valor_externo_id'),
            'tiene_pdf': bool(documento),
            'archivo': nombre_pdf_cotizacion(placa, fila['aseguradora_nombre']),
            'documento': documento or None,
            'renovacion': fila is renovacion,
        })
    return resultado


def leer_pdf_subido(archivo):
    """Valida que el archivo subido sea un PDF de tamaño razonable. Lanza CorreoError si no."""
    if archivo is None:
        raise CorreoError('Seleccione el PDF de la cotización.')
    if archivo.size > PDF_MAXIMO_MB * 1024 * 1024:
        raise CorreoError(f'El PDF pesa más de {PDF_MAXIMO_MB} MB: comprímalo o pida uno más liviano.')
    inicio = archivo.read(5)
    archivo.seek(0)
    if inicio != b'%PDF-':
        raise CorreoError('El archivo no es un PDF.')
    return archivo


def armar(plantilla, vehiculo, usuario, para_envio=False):
    """Correo listo para revisar o enviar:
    {'de', 'para', 'cc', 'asunto', 'html', 'texto', 'imagenes': [(cid, ruta, nombre)], 'avisos': [...], 'adjunto'}.
    Con `para_envio` las imágenes van incrustadas (cid:); si no, con su URL para la vista previa."""
    datos = valores(vehiculo, usuario)
    resultado = construir(vehiculo)
    filas, actual = resultado['filas'], resultado['actual']
    imagenes = []

    def fuente(campo_imagen, cid):
        if not campo_imagen:
            return None
        if para_envio:
            imagenes.append((cid, campo_imagen.path, f'{cid}.png'))
            return f'cid:{cid}'
        return campo_imagen.url

    firma = firma_de(usuario)
    bloques = {
        'datos_vehiculo': bloque_datos_vehiculo(vehiculo, actual),
        'comparativo': bloque_comparativo(vehiculo, plantilla, filas, resultado['sin_condiciones']),
        'promocion': bloque_promocion(plantilla, filas, fuente(plantilla.promocion_imagen, 'promocion') if promocion_visible(plantilla, filas) else None),
        'firma': bloque_firma(usuario, fuente(firma.imagen if firma else None, 'firma')),
    }
    cuerpo = _estilo_parrafos(reemplazar(plantilla.cuerpo, datos))
    cuerpo = _poner_bloques(cuerpo, bloques)
    html = render_to_string('plantilla_correo/correo.html', {'cuerpo': cuerpo, 'fuente': FUENTE, 'color': TEXTO})

    avisos = []
    cuenta = plantilla.cuenta
    if cuenta is None:
        avisos.append('La plantilla no tiene cuenta de envío: configúrela en Configuraciones › Plantillas de correo.')
    elif not cuenta.is_active:
        avisos.append(f'La cuenta de envío «{cuenta.nombre}» está inactiva.')
    elif not cuenta.clave:
        avisos.append(f'La cuenta «{cuenta.nombre}» no tiene contraseña registrada.')
    if not datos['correo_cliente'] and '{correo_cliente}' in plantilla.para:
        avisos.append('El cliente no tiene correo registrado: escríbalo en «Para».')
    if not filas:
        avisos.append('El comparativo todavía no tiene valores de aseguradoras.')
    anteriores = list(dict.fromkeys(f['aseguradora'] for f in filas if f['anterior']))
    if anteriores:
        avisos.append(f'Hay valores de una cotización anterior ({", ".join(anteriores)}): confirme que sigan vigentes antes de enviar.')
    cotizaciones = cotizaciones_a_adjuntar(filas, vehiculo.placa, actual)
    faltan = [c['aseguradora'] for c in cotizaciones if not c['tiene_pdf'] and not c['renovacion']]
    if faltan:
        avisos.append(f'Falta adjuntar el PDF de la cotización de {" y ".join(faltan)} (está entre las {MAS_BARATAS} más baratas).')
    if firma is None and '{firma}' in plantilla.cuerpo:
        avisos.append('No ha subido su firma: el correo lleva una firma de texto (súbala en Configuraciones › Plantillas de correo).')

    def lista(texto):
        try:
            return destinatarios(texto, datos)
        except CorreoError as e:
            avisos.append(str(e))
            return []

    return {
        'de': cuenta.remitente if cuenta else '',
        'para': lista(plantilla.para),
        'cc': lista(plantilla.cc),
        'asunto': reemplazar(plantilla.asunto, datos, html=False),
        'html': html,
        'texto': _texto_plano(cuerpo),
        'imagenes': imagenes,
        'avisos': avisos,
        'adjunto': f'Comparativo {vehiculo.placa}.pdf' if plantilla.adjuntar_pdf else '',
        'cotizaciones': cotizaciones,
        'actual': actual,  # aseguradora actual del vehículo (nombre) y si la indicó el asesor
        'actual_manual': resultado.get('actual_manual', False),
        'actual_portal': resultado.get('actual_portal'),  # la avisó su portal: no se puede cambiar
    }


def _texto_plano(html):
    html = re.sub(r'<br\s*/?>', '\n', html)
    html = re.sub(r'</(p|div|tr|h\d|li)>', '\n', html)
    html = re.sub(r'</td>', '  ', html)
    texto = strip_tags(html)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(linea.strip() for linea in texto.splitlines())).strip()


# ---------------------------------------------------------------------------------------------------------------
# PDF del comparativo (el mismo diseño de «Imprimir», generado por Chromium en el servidor)
# ---------------------------------------------------------------------------------------------------------------
_ORIGEN_PDF = 'http://comparativo.pdf'


def _archivo_local(ruta):
    """Ruta en disco de un /static/… o /media/… (None si no existe o se sale de la carpeta)."""
    if ruta.startswith(settings.STATIC_URL):
        relativa = ruta[len(settings.STATIC_URL):]
        encontrado = finders.find(relativa)
        if encontrado:
            return encontrado if isinstance(encontrado, str) else encontrado[0]
        base = settings.STATIC_ROOT
    elif ruta.startswith(settings.MEDIA_URL):
        relativa, base = ruta[len(settings.MEDIA_URL):], settings.MEDIA_ROOT
    else:
        return None
    if not base:
        return None
    completa = os.path.realpath(os.path.join(base, relativa))
    if completa.startswith(os.path.realpath(base) + os.sep) and os.path.isfile(completa):
        return completa
    return None


def html_a_pdf(html):
    from playwright.sync_api import sync_playwright

    def servir(route):
        url = route.request.url
        if url.startswith(_ORIGEN_PDF):
            ruta = unquote(urlsplit(url).path)
            if ruta in ('', '/'):
                return route.fulfill(body=html, content_type='text/html; charset=utf-8')
            archivo = _archivo_local(ruta)
            return route.fulfill(path=archivo) if archivo else route.abort()
        if 'fonts.googleapis.com' in url or 'fonts.gstatic.com' in url:
            return route.continue_()
        return route.abort()

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        try:
            pagina = navegador.new_page()
            pagina.route('**/*', servir)
            try:
                pagina.goto(_ORIGEN_PDF + '/', wait_until='networkidle', timeout=30000)
            except Exception:
                pagina.wait_for_load_state('load')  # sin internet las fuentes no cargan: se usa la del sistema
            return pagina.pdf(print_background=True, prefer_css_page_size=True)
        finally:
            navegador.close()


def pdf_comparativo(request, vehiculo, solo_diferencias=False):
    from core.policies.views.comparativo.views import ComparativoImprimirView  # import local: evita ciclo
    vista = ComparativoImprimirView()
    vista.setup(request, pk=vehiculo.pk)
    contexto = vista.get_context_data(pk=vehiculo.pk)
    contexto.update({'solo_diferencias': solo_diferencias, 'para_pdf': True})
    return html_a_pdf(render_to_string(vista.template_name, contexto, request=request))


# ---------------------------------------------------------------------------------------------------------------
# Envío
# ---------------------------------------------------------------------------------------------------------------
class _CorreoConImagenes(EmailMultiAlternatives):
    """Correo HTML con imágenes incrustadas (multipart/related): el cliente ve la firma y la promoción sin tener que
    pulsar «mostrar imágenes»."""

    def __init__(self, *args, imagenes=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.imagenes = list(imagenes)

    def _create_alternatives(self, msg):
        msg = super()._create_alternatives(msg)
        if not self.imagenes:
            return msg
        relacionado = SafeMIMEMultipart(_subtype='related', encoding=self.encoding)
        relacionado.attach(msg)
        for cid, ruta, nombre in self.imagenes:
            with open(ruta, 'rb') as archivo:
                imagen = MIMEImage(archivo.read())
            imagen.add_header('Content-ID', f'<{cid}>')
            imagen.add_header('Content-Disposition', 'inline', filename=nombre)
            relacionado.attach(imagen)
        return relacionado


def conexion(cuenta):
    return get_connection(
        'django.core.mail.backends.smtp.EmailBackend', host=cuenta.servidor, port=cuenta.puerto,
        username=cuenta.usuario or cuenta.correo, password=cuenta.clave,
        use_tls=cuenta.seguridad == 'tls', use_ssl=cuenta.seguridad == 'ssl', timeout=30, fail_silently=False)


def explicar_error_smtp(error, cuenta):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return ('El servidor de correo rechazó el usuario o la contraseña. En Google Workspace se usa una «contraseña de '
                'aplicación» (Cuenta de Google › Seguridad › Verificación en dos pasos › Contraseñas de aplicaciones), '
                'no la contraseña normal.')
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return 'El servidor de correo rechazó los destinatarios: revise los correos de «Para» y «CC».'
    if isinstance(error, smtplib.SMTPSenderRefused):
        return f'El servidor no deja enviar como {cuenta.correo}: revise que el usuario sea el dueño de ese correo.'
    if isinstance(error, (socket.timeout, TimeoutError)):
        return f'El servidor de correo {cuenta.servidor}:{cuenta.puerto} no respondió a tiempo.'
    if isinstance(error, (socket.gaierror, ConnectionError, OSError)) and not isinstance(error, smtplib.SMTPException):
        return f'No se pudo conectar con {cuenta.servidor}:{cuenta.puerto}. Revise el servidor, el puerto y la seguridad.'
    return f'El servidor de correo respondió con un error: {error}'


def probar_cuenta(cuenta):
    """Abre y cierra la conexión con el servidor (inicia sesión sin enviar nada). Guarda y devuelve (ok, mensaje)."""
    try:
        conn = conexion(cuenta)
        conn.open()
        conn.close()
        ok, mensaje = True, 'Conexión correcta: el servidor aceptó el usuario y la contraseña.'
    except Exception as e:
        ok, mensaje = False, explicar_error_smtp(e, cuenta)
    if cuenta.pk:
        cuenta.probada_en, cuenta.prueba_ok, cuenta.prueba_mensaje = timezone.now(), ok, mensaje[:300]
        cuenta.save(update_fields=['probada_en', 'prueba_ok', 'prueba_mensaje'])
    return ok, mensaje


# Fallas pasajeras del servidor de correo: el envío programado se reintenta hasta INTENTOS_MAXIMOS veces.
INTENTOS_MAXIMOS = 3
MINUTOS_REINTENTO = 5
# Los PDF de un correo que no salió se guardan estos días (para «Reintentar» desde el Seguimiento de correos) y después
# se borran: llevan datos personales.
DIAS_ADJUNTOS_ERROR = 3
# Los de un correo enviado se guardan estos días para «Reenviar» (el cliente no lo encuentra) y después se borran.
DIAS_ADJUNTOS_ENVIADO = 30
# Máximo de correos por cotización (vehículo): cuentan los enviados y los pendientes de envío; los cancelados y los que
# fallaron no (pero reintentar uno que falló sí pide cupo, porque saldría).
MAX_ENVIOS_POR_COTIZACION = 5
ESTADOS_QUE_CUENTAN = ('programado', 'enviando', 'enviado')


def _falla_pasajera(error):
    if isinstance(error, (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused)):
        return False
    return isinstance(error, (socket.timeout, TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected,
                              smtplib.SMTPConnectError, OSError))


def envios_de(vehiculo_id):
    """Cuántos correos de la cotización cuentan para el límite (enviados y pendientes de envío)."""
    return CorreoEnviado.objects.filter(vehiculo_id=vehiculo_id, estado__in=ESTADOS_QUE_CUENTAN).count()


def _exigir_cupo(vehiculo_id):
    """Lanza CorreoError si la cotización ya llegó al límite. Llamar dentro de transaction.atomic(): bloquea el vehículo
    para que dos envíos a la vez no pasen los dos el límite."""
    modelo = CorreoEnviado._meta.get_field('vehiculo').related_model
    list(modelo.objects.select_for_update().filter(pk=vehiculo_id).values_list('pk', flat=True))
    if envios_de(vehiculo_id) >= MAX_ENVIOS_POR_COTIZACION:
        raise CorreoError(f'Esta cotización ya tiene {MAX_ENVIOS_POR_COTIZACION} correos enviados o pendientes de envío, '
                          'que es el máximo. Revise en Cotizador › Seguimiento de correos si alguno sobra y cancélelo.')


def programar(plantilla, vehiculo, usuario, para, cc, asunto, pdf=None, renovacion_pdf=None):
    """Deja el correo en la cola tal como el asesor lo revisó (asunto, cuerpo y PDF) y, si es horario hábil, lo envía
    en el acto. Fuera del horario queda «programado» para la siguiente hora hábil. `para` y `cc` son textos con correos
    separados por coma. Devuelve el CorreoEnviado; lanza CorreoError si no se pudo (y deja el intento registrado).
    `renovacion_pdf`: bytes del PDF de la renovación de la aseguradora actual, elegido al enviar. No se guarda con el
    valor: solo va en la cola de este correo, que borra sus adjuntos al salir (o al fallar o cancelarse)."""
    cuenta = plantilla.cuenta
    if cuenta is None or not cuenta.is_active:
        raise CorreoError('La plantilla no tiene una cuenta de envío activa.')
    if not cuenta.clave:
        raise CorreoError(f'La cuenta «{cuenta.nombre}» no tiene contraseña registrada.')
    datos = valores(vehiculo, usuario)
    lista_para, lista_cc = destinatarios(para, datos), destinatarios(cc, datos)
    if not lista_para:
        raise CorreoError('Escriba al menos un correo en «Para».')
    asunto = (asunto or '').strip()
    if not asunto:
        raise CorreoError('Escriba el asunto.')

    correo = armar(plantilla, vehiculo, usuario, para_envio=True)
    adjuntos = []  # (nombre, bytes)
    if pdf:
        adjuntos.append((correo['adjunto'] or f'Comparativo {vehiculo.placa}.pdf', pdf))
    # PDF de las cotizaciones de las 2 más baratas (del portal, descargado por el bot, o subido por el asesor).
    del_portal = []
    for cotizacion in correo['cotizaciones']:
        if cotizacion['documento']:
            with cotizacion['documento'].open('rb') as archivo:
                adjuntos.append((cotizacion['archivo'], archivo.read()))
            if cotizacion['tipo'] == 'bot':
                del_portal.append(cotizacion['ref_id'])
        elif cotizacion['renovacion'] and renovacion_pdf:
            adjuntos.append((cotizacion['archivo'], renovacion_pdf))

    with transaction.atomic():
        _exigir_cupo(vehiculo.pk)
        registro = CorreoEnviado.objects.create(
            vehiculo=vehiculo, plantilla=plantilla, cuenta=cuenta, remitente=cuenta.remitente[:200],
            para=', '.join(lista_para)[:500], cc=', '.join(lista_cc)[:500], asunto=asunto[:300],
            adjunto=', '.join(nombre for nombre, _ in adjuntos)[:150], enviado_por=usuario, estado='programado',
            html=correo['html'], texto=correo['texto'], imagenes=[list(i) for i in correo['imagenes']],
            cotizaciones_portal=del_portal, programado_para=horario_habil.siguiente_hora_habil())
    for orden, (nombre, contenido) in enumerate(adjuntos):
        adjunto = CorreoAdjunto(correo=registro, nombre=nombre[:150], orden=orden)
        adjunto.archivo.save('adjunto.pdf', ContentFile(contenido), save=True)

    if horario_habil.en_horario():
        enviar_registro(registro)
    else:
        registrar_evento(vehiculo, 'correo', '', f'Cotización programada para {registro.para}'[:200],
                         f'Sale el {horario_habil.texto_fecha(registro.programado_para)} (fuera del horario hábil)', usuario)
    return registro


def _lista(texto):
    """«a@x.com, b@y.com» (ya validados al programar) -> lista."""
    return [c.strip() for c in (texto or '').split(',') if c.strip()]


def _borrar_adjuntos(registro):
    """Los PDF de la cola llevan datos personales: los de un correo cancelado se borran en el acto; los de uno con error se
    guardan DIAS_ADJUNTOS_ERROR días (para reintentarlo) y los de uno enviado DIAS_ADJUNTOS_ENVIADO días (para reenviarlo).
    Ver `borrar_adjuntos_vencidos`."""
    for adjunto in registro.adjuntos.all():
        adjunto.archivo.delete(save=False)
    registro.adjuntos.all().delete()


def enviar_registro(registro, automatico=False):
    """Envía un correo «programado» de la cola. Lo toma con una actualización atómica (si otro proceso ya lo tomó, no
    hace nada y devuelve False). Desde la pantalla (`automatico=False`) una falla lanza CorreoError; desde el comando
    programado, una falla pasajera se reintenta unos minutos después y una definitiva queda en «No se pudo enviar»."""
    from django.db.models import F

    tomado = CorreoEnviado.objects.filter(pk=registro.pk, estado='programado').update(estado='enviando', intentos=F('intentos') + 1)
    if not tomado:
        return False
    registro.refresh_from_db()
    cuenta = registro.cuenta
    try:
        if cuenta is None or not cuenta.is_active or not cuenta.clave:
            raise CorreoError('La cuenta de envío ya no está activa o no tiene contraseña registrada.')
        imagenes = [(cid, ruta, nombre) for cid, ruta, nombre in registro.imagenes if os.path.isfile(ruta)]
        mensaje = _CorreoConImagenes(subject=registro.asunto, body=registro.texto, from_email=registro.remitente,
                                     to=_lista(registro.para), cc=_lista(registro.cc),
                                     connection=conexion(cuenta), imagenes=imagenes)
        mensaje.attach_alternative(registro.html, 'text/html')
        for adjunto in registro.adjuntos.all():
            with adjunto.archivo.open('rb') as archivo:
                mensaje.attach(adjunto.nombre, archivo.read(), 'application/pdf')
        mensaje.send()
    except Exception as e:
        explicacion = str(e) if isinstance(e, CorreoError) else explicar_error_smtp(e, cuenta)
        registro.error = (f'{explicacion}\n\n{e}' if not isinstance(e, CorreoError) else explicacion)[:2000]
        if automatico and _falla_pasajera(e) and registro.intentos < INTENTOS_MAXIMOS:
            registro.estado = 'programado'
            registro.programado_para = horario_habil.siguiente_hora_habil(timezone.now() + timedelta(minutes=MINUTOS_REINTENTO))
            registro.save(update_fields=['estado', 'error', 'programado_para'])
            return False
        registro.estado = 'error'
        registro.save(update_fields=['estado', 'error'])
        if automatico:
            registrar_evento(registro.vehiculo, 'correo', '', f'No se pudo enviar el correo programado a {registro.para}'[:200],
                             explicacion[:300], registro.enviado_por)
            return False
        raise CorreoError(explicacion)

    registro.estado, registro.enviado_en, registro.error = 'enviado', timezone.now(), ''
    registro.save(update_fields=['estado', 'enviado_en', 'error'])
    if registro.cotizaciones_portal:  # enviados al cliente: la limpieza de los 10 días ya no los borra
        Cotizacion.objects.filter(pk__in=registro.cotizaciones_portal).update(pdf_enviado_en=registro.enviado_en)
    registrar_evento(registro.vehiculo, 'correo', '', f'Cotización enviada a {registro.para}'[:200],
                     f'Desde {cuenta.correo}' + (f' · CC {registro.cc}' if registro.cc else '')
                     + (' · envío programado' if automatico else ''), registro.enviado_por)
    return True


def cancelar(registro, usuario):
    """Cancela un correo que sigue programado. Devuelve False si ya salió o lo está enviando."""
    if not CorreoEnviado.objects.filter(pk=registro.pk, estado='programado').update(estado='cancelado'):
        return False
    _borrar_adjuntos(registro)
    registrar_evento(registro.vehiculo, 'correo', f'Programado para {registro.para}'[:200], 'Cancelado',
                     'Correo programado cancelado antes de salir', usuario)
    return True


def _exigir(registro, estados, mensaje):
    if registro.estado not in estados:
        raise CorreoError(mensaje)


NO_PENDIENTE = 'Ese correo ya no está pendiente de envío (ya salió, se está enviando o se canceló).'


def enviar_ahora(registro, usuario):
    """Envía ya un correo pendiente, sin esperar la hora hábil. Lanza CorreoError si no se pudo."""
    _exigir(registro, ('programado',), NO_PENDIENTE)
    fuera = not horario_habil.en_horario()
    if not enviar_registro(registro):
        raise CorreoError(NO_PENDIENTE)
    if fuera:
        registrar_evento(registro.vehiculo, 'correo', '', f'Enviado fuera del horario hábil a {registro.para}'[:200],
                         '«Enviar ahora» desde el Seguimiento de correos', usuario)
    return registro


def corregir_destinatarios(registro, para, cc, usuario):
    """Corrige «Para» y «CC» de un correo pendiente o con error (antes de reintentarlo)."""
    _exigir(registro, ('programado', 'error'), 'Solo se pueden corregir los destinatarios de un correo pendiente o con error.')
    lista_para, lista_cc = destinatarios(para, {}), destinatarios(cc, {})
    if not lista_para:
        raise CorreoError('Escriba al menos un correo en «Para».')
    nuevo_para, nuevo_cc = ', '.join(lista_para)[:500], ', '.join(lista_cc)[:500]
    if (nuevo_para, nuevo_cc) == (registro.para, registro.cc):
        return registro
    if not CorreoEnviado.objects.filter(pk=registro.pk, estado=registro.estado).update(para=nuevo_para, cc=nuevo_cc):
        raise CorreoError(NO_PENDIENTE)
    registrar_evento(registro.vehiculo, 'correo', f'Para {registro.para}' + (f' · CC {registro.cc}' if registro.cc else ''),
                     f'Para {nuevo_para}' + (f' · CC {nuevo_cc}' if nuevo_cc else ''), 'Destinatarios del correo corregidos', usuario)
    registro.refresh_from_db()
    return registro


def reprogramar(registro, momento, usuario):
    """Cambia la hora de salida de un correo pendiente. Si `momento` cae fuera del horario hábil, pasa a la siguiente hora
    hábil. Devuelve el registro; lanza CorreoError si la fecha no sirve."""
    _exigir(registro, ('programado',), NO_PENDIENTE)
    ahora = timezone.now()
    if momento <= ahora:
        raise CorreoError('Elija una fecha y hora que aún no hayan pasado.')
    if momento > ahora + timedelta(days=60):
        raise CorreoError('Se puede reprogramar hasta 60 días adelante.')
    cuando = horario_habil.siguiente_hora_habil(momento)
    anterior = registro.programado_para
    if not CorreoEnviado.objects.filter(pk=registro.pk, estado='programado').update(programado_para=cuando):
        raise CorreoError(NO_PENDIENTE)
    registrar_evento(registro.vehiculo, 'correo', f'Salía el {horario_habil.texto_fecha(anterior)}' if anterior else '',
                     f'Sale el {horario_habil.texto_fecha(cuando)}'[:200], f'Correo a {registro.para} reprogramado'[:300], usuario)
    registro.refresh_from_db()
    return registro


def reintentar(registro, usuario):
    """Vuelve a enviar un correo que no salió, igual (mismo cuerpo y adjuntos). En horario hábil sale en el acto (lanza
    CorreoError si vuelve a fallar); fuera de él queda pendiente para la siguiente hora hábil."""
    _exigir(registro, ('error',), 'Solo se puede reintentar un correo que no salió.')
    if registro.adjunto and not registro.adjuntos.exists():
        raise CorreoError(f'Los adjuntos de este correo ya se borraron (se guardan {DIAS_ADJUNTOS_ERROR} días después de '
                          'fallar). Ármelo de nuevo desde el comparativo del vehículo.')
    cuando = horario_habil.siguiente_hora_habil()
    with transaction.atomic():
        _exigir_cupo(registro.vehiculo_id)
        if not CorreoEnviado.objects.filter(pk=registro.pk, estado='error').update(estado='programado', programado_para=cuando,
                                                                                 intentos=0, error=''):
            raise CorreoError('Ese correo ya no está con error (alguien lo reintentó o canceló).')
    registro.refresh_from_db()
    if horario_habil.en_horario():
        enviar_registro(registro)
    else:
        registrar_evento(registro.vehiculo, 'correo', 'No se pudo enviar', f'Reintento programado para {registro.para}'[:200],
                         f'Sale el {horario_habil.texto_fecha(cuando)} (fuera del horario hábil)', usuario)
    return registro


def puede_reenviarse(registro):
    """Un correo enviado se puede reenviar igual mientras se guarden sus adjuntos (DIAS_ADJUNTOS_ENVIADO días)."""
    if registro.estado != 'enviado' or not registro.enviado_en:
        return False
    if registro.enviado_en < timezone.now() - timedelta(days=DIAS_ADJUNTOS_ENVIADO):
        return False
    return not registro.adjunto or registro.adjuntos.exists()


def reenviar(registro, para, cc, usuario):
    """Reenvía un correo ya enviado (el cliente no lo encuentra): crea un envío NUEVO con el mismo asunto, cuerpo y
    adjuntos, a `para`/`cc` (los mismos u otros). Pasa por la cola: en horario hábil sale en el acto (lanza CorreoError si
    falla); fuera de él queda pendiente. El original no cambia. Devuelve el registro nuevo."""
    _exigir(registro, ('enviado',), 'Solo se puede reenviar un correo que ya salió.')
    if not puede_reenviarse(registro):
        raise CorreoError(f'Los adjuntos de este correo ya se borraron (se guardan {DIAS_ADJUNTOS_ENVIADO} días después de '
                          'enviarlo). Ármelo de nuevo desde el comparativo del vehículo.')
    cuenta = registro.cuenta
    if cuenta is None or not cuenta.is_active or not cuenta.clave:
        raise CorreoError('La cuenta desde la que salió este correo ya no está activa o no tiene contraseña registrada.')
    lista_para, lista_cc = destinatarios(para, {}), destinatarios(cc, {})
    if not lista_para:
        raise CorreoError('Escriba al menos un correo en «Para».')
    with transaction.atomic():
        _exigir_cupo(registro.vehiculo_id)
        nuevo = CorreoEnviado.objects.create(
            vehiculo=registro.vehiculo, plantilla=registro.plantilla, cuenta=cuenta, remitente=registro.remitente,
            para=', '.join(lista_para)[:500], cc=', '.join(lista_cc)[:500], asunto=registro.asunto, adjunto=registro.adjunto,
            enviado_por=usuario, estado='programado', html=registro.html, texto=registro.texto, imagenes=registro.imagenes,
            cotizaciones_portal=registro.cotizaciones_portal, programado_para=horario_habil.siguiente_hora_habil())
    for original in registro.adjuntos.all():
        with original.archivo.open('rb') as archivo:
            contenido = archivo.read()
        copia = CorreoAdjunto(correo=nuevo, nombre=original.nombre, orden=original.orden)
        copia.archivo.save('adjunto.pdf', ContentFile(contenido), save=True)
    registrar_evento(registro.vehiculo, 'correo', f'Enviado el {horario_habil.texto_fecha(registro.enviado_en)}'[:200],
                     f'Reenvío a {nuevo.para}'[:200], 'Reenvío del mismo correo desde el Seguimiento de correos', usuario)
    if horario_habil.en_horario():
        enviar_registro(nuevo)
    return nuevo


def borrar_adjuntos_vencidos():
    """Borra los PDF de los correos con error que llevan más de DIAS_ADJUNTOS_ERROR días sin reintentarse y los de los
    enviados hace más de DIAS_ADJUNTOS_ENVIADO días."""
    ahora = timezone.now()
    vencidos = (CorreoEnviado.objects.filter(estado='error', programado_para__lt=ahora - timedelta(days=DIAS_ADJUNTOS_ERROR))
                | CorreoEnviado.objects.filter(estado='enviado', enviado_en__lt=ahora - timedelta(days=DIAS_ADJUNTOS_ENVIADO)))
    for registro in vencidos.filter(adjuntos__isnull=False).distinct():
        _borrar_adjuntos(registro)


def enviar_pendientes(limite=10):
    """Envía los correos programados cuya hora ya llegó (solo dentro del horario hábil), de a `limite` por llamada para
    no saturar el servidor de correo a las 8:00 a. m. Devuelve (enviados, fallidos)."""
    # Un envío que quedó «enviando» (el proceso se cayó a mitad) no se reintenta solo: pudo haber salido y se
    # duplicaría. Queda como error para que el asesor revise y, si hace falta, lo vuelva a enviar.
    for colgado in CorreoEnviado.objects.filter(estado='enviando', programado_para__lt=timezone.now() - timedelta(minutes=15)):
        colgado.estado = 'error'
        colgado.error = 'El envío se interrumpió y no se sabe si salió: revise con el cliente antes de volver a enviarlo.'
        colgado.save(update_fields=['estado', 'error'])
    borrar_adjuntos_vencidos()
    if not horario_habil.en_horario():
        return 0, 0
    enviados = fallidos = 0
    pendientes = (CorreoEnviado.objects.filter(estado='programado', programado_para__lte=timezone.now())
                  .select_related('vehiculo', 'cuenta', 'enviado_por').order_by('programado_para', 'id')[:limite])
    for registro in pendientes:
        if enviar_registro(registro, automatico=True):
            enviados += 1
        else:
            fallidos += 1
    return enviados, fallidos
