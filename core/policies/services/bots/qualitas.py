"""Bot de cotización para el portal web de Qualitas Colombia.

IMPORTANTE — igual que con el bot de Seguros del Estado: se escribió a partir
de la descripción paso a paso del usuario, sin haber inspeccionado el HTML
real del portal (no se puede iniciar sesión con credenciales reales para
inspeccionar). Selectores por texto visible, con más de un patrón de
respaldo donde el tipo de control (combo/checkbox/autocompletar) no se
conocía con certeza. Es muy probable que la primera corrida real necesite
ajustes puntuales — correr con el comando de gestión, revisar el
diagnóstico (screenshot + textos) que se guarda en media/bot_debug/, y
ajustar solo el paso que falle en vez de reescribir todo.
"""
import logging
import os
import re
import time
from datetime import datetime
from urllib.parse import urlparse

from django.conf import settings
from django.db import connection
from django.utils import timezone
from django_tenants.utils import schema_context
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# Este bot usa page.expect_popup() para capturar la ventana nueva que abre
# "Cotizar". Eso dispara internamente un loop de asyncio en el mismo hilo
# (aun usando la API "sync" de Playwright), y Django detecta ese loop y
# bloquea cualquier llamada al ORM después con SynchronousOnlyOperation. No
# hay concurrencia real que cuidar aquí (es un comando de gestión de un solo
# hilo), así que se usa la vía oficial de Django para este caso exacto.
os.environ.setdefault('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')

from core.policies.services.credenciales import lista
from core.policies.services.bots.base import (
    PASO_LOGIN,
    BotAutenticacionError,
    BotCancelado,
    BotDatosError,
    BotNoCotizableError,
    BotPortalError,
    BotTimeout,
    RegistroErrorMixin,
    _accent_insensitive_pattern,
    _limpiar_alerta,
    buscar_y_seleccionar_autocompletar,
    check_option,
    click_by_text,
    click_resilient,
    close_icon_popup,
    close_known_modals,
    esperar_algun_visible,
    exigir_clave_al_dia,
    normalizar_texto,
    parse_money,
    remove_stray_backdrops,
    select_generic,
    wait_visible,
)

logger = logging.getLogger(__name__)

# IDs de modales informativos vistos en corridas reales (el portal mantiene
# varios montados a la vez, en distintos momentos, así que se cierran por ID
# conocido en vez de "el primer modal visible" — que agarraba el equivocado).
MODALES_HOME = ('modalBonos',)
# Uso en «Origen y uso». Si la búsqueda del vehículo responde «Placa o código FASECOLDA no encontrado para este uso»
# (modal #modalError01) es una camioneta: se vuelve a «Origen y uso» (Editar) y se elige «Pick ups personales».
USO_PARTICULAR = 'Particular'
USO_PICKUP = 'Pick ups personales'
AVISO_NO_ENCONTRADO_USO = 'no encontrado para este uso'
# «0041-- (1) Qualitas esta muy feliz de ya contar con este vehiculo asegurado.»: ya tiene póliza con Qualitas.
AVISO_YA_ASEGURADO = 'ya contar con este vehiculo asegurado'
# «Editar» del paso «1. Origen y uso» en el panel de pasos de la izquierda: el contenedor más interno que tiene ese
# título y un «Editar», sin el título del paso siguiente.
XPATH_EDITAR_ORIGEN = ("xpath=//*[contains(normalize-space(.), 'Origen y uso') and not(contains(normalize-space(.), "
                       "'Datos del veh')) and .//*[normalize-space(text())='Editar']]")
# modalBannerDepartamentos: imagen promocional (2026-11) con data-backdrop="static" que tapaba «Origen y uso».
MODALES_COTIZADOR = ('modalAvisoBonos', 'modalAcomCercano', 'modalBannerDepartamentos')


GENERO_LABEL = {'male': 'Masculino', 'female': 'Femenino'}


class QualitasBot(RegistroErrorMixin):
    """Automatiza una cotización de todo riesgo en el portal de Qualitas
    Colombia. Uso: QualitasBot(cotizacion, headless=True).run()"""

    def __init__(self, cotizacion, headless=True):
        self.cotizacion = cotizacion
        self.vehiculo = cotizacion.vehiculo
        self._foto_vehiculo()
        self.tomador = self.vehiculo.tomador
        self.headless = headless
        self.credencial = self._get_credencial()
        # Dentro de sync_playwright Django usa otra conexión (schema public): el
        # bloque de Playwright re-entra a este schema para poder escribir en la BD.
        self.schema_name = connection.schema_name
        self._precargar_relaciones()

    def _get_credencial(self):
        credencial = self.cotizacion.aseguradora.credenciales.filter(is_active=True).order_by('-id').first()
        if credencial is None:
            raise BotAutenticacionError(
                f'No hay una credencial activa configurada para "{self.cotizacion.aseguradora}".',
                accion='Cree o active la credencial de Qualitas en Credenciales de Aseguradora y reenvíe la solicitud.',
            )
        exigir_clave_al_dia(credencial, self.cotizacion.aseguradora)
        return credencial

    def _set_estado(self, estado_bot, mensaje=None):
        self.cotizacion.estado_bot = estado_bot
        if mensaje is not None:
            self.cotizacion.mensaje_bot = mensaje
        self.cotizacion.save(update_fields=['estado_bot', 'mensaje_bot'])

    def _capturar_diagnostico(self, page):
        """Guarda un screenshot y los textos de botones/enlaces visibles al
        momento de una falla. Nunca vuelca el HTML completo ni valores de
        inputs (evita exponer la contraseña ya tecleada en el DOM)."""
        try:
            debug_dir = os.path.join(settings.MEDIA_ROOT, 'bot_debug')
            os.makedirs(debug_dir, exist_ok=True)
            stamp = timezone.now().strftime('%Y%m%d_%H%M%S')
            base = os.path.join(debug_dir, f'qualitas_{self.cotizacion.pk}_{stamp}')

            page.screenshot(path=f'{base}.png', full_page=True)

            textos = page.eval_on_selector_all(
                'button, a, [role="button"], input[type="submit"], input[type="button"], label',
                'els => els.map(e => (e.innerText || e.value || "").trim()).filter(Boolean)'
            )
            with open(f'{base}.txt', 'w', encoding='utf-8') as f:
                f.write(f'URL: {page.url}\n\n')
                f.write('Textos visibles (botones/enlaces/labels):\n')
                for texto in textos:
                    f.write(f'- {texto}\n')

            # Si hay un modal visible bloqueando, se vuelca su estructura
            # (sin valores de inputs) para identificar el botón real de cierre.
            try:
                modal_html = page.locator(
                    '.modal.show:visible, .modal.in:visible, [role="dialog"][aria-modal="true"]:visible'
                ).first.evaluate('el => el.outerHTML.slice(0, 4000)')
                with open(f'{base}_modal.html', 'w', encoding='utf-8') as f:
                    f.write(modal_html)
            except Exception:
                pass

            logger.warning('Diagnóstico del bot guardado en %s.png / %s.txt', base, base)
        except Exception:
            logger.exception('No se pudo capturar el diagnóstico de la página tras la falla')

    def _descargar_cotizacion(self, page):
        """PDF de la cotización: tras «Guardar cambios» se pasa al Resumen con «Siguiente» y al final está «Descargar PDF».
        No se pulsa «Emitir» ni «Enviar»."""
        self._paso('PDF de la cotización')
        try:
            page.locator('button.next:visible', has_text=re.compile(r'Siguiente', re.I)).first.click(timeout=15000)
            boton = page.locator('button:visible, a:visible', has_text=re.compile(r'^\s*Descargar PDF\s*$', re.I)).first
            boton.wait_for(state='visible', timeout=60000)
            boton.scroll_into_view_if_needed()
        except Exception:
            logger.warning('Qualitas: no apareció «Descargar PDF» en el Resumen (cotización #%s).', self.cotizacion.pk, exc_info=True)
            return
        self._descargar_pdf(page, lambda: boton.click(timeout=15000))

    def _cerrar_sesion(self, page):
        """Best-effort: cierra la sesión para no acumular sesiones activas
        entre corridas. Nunca lanza excepción.

        IMPORTANTE — bug real detectado revisando capturas de TODAS las
        corridas de hoy: esto nunca logró cerrar sesión ("No se pudo cerrar
        sesión..." salió en cada log). "Cerrar sesión" vive colapsado dentro
        del menú de cuenta (arriba a la derecha), y hay que abrir ese menú
        primero haciendo clic en el ícono de persona
        (<a class="picture-profile">) — el texto "21301 MAESTRA" y el ícono
        de flecha (<img id="fdown">) NO abren nada, solo el ícono de
        persona (confirmado con una prueba aislada de login+logout). Además
        "Cerrar sesión" no es un <button> (buscarlo con role='button' nunca
        podía encontrarlo).
        """
        try:
            try:
                page.locator('a.picture-profile').first.click(timeout=2000)
            except Exception:
                pass
            for patron in ('Cerrar sesión', 'Salir', 'Logout'):
                try:
                    click_by_text(page, patron, timeout=2000)
                    return
                except PlaywrightTimeoutError:
                    continue
            page.locator('[aria-label*="cerrar" i], [aria-label*="salir" i], [aria-label*="logout" i]').first.click(timeout=2000)
        except Exception:
            logger.warning('No se pudo cerrar sesión explícitamente en el portal de Qualitas (best-effort).')

    def run(self):
        self._set_estado('en_proceso', mensaje=None)
        self.cotizacion.ejecutado_en = timezone.now()
        self.cotizacion.save(update_fields=['ejecutado_en'])

        cotizador_page = None
        try:
            with sync_playwright() as playwright, schema_context(self.schema_name):
                browser = self._lanzar_navegador(playwright, headless=self.headless)
                page = browser.new_page()
                try:
                    self._paso(PASO_LOGIN)
                    self._login(page)
                    self._paso('Ventanas informativas')
                    self._cerrar_popups(page, MODALES_HOME)

                    self._paso('Apertura del cotizador')
                    with page.expect_popup() as popup_info:
                        click_by_text(page, 'Cotizar')
                    cotizador_page = popup_info.value
                    cotizador_page.wait_for_load_state('domcontentloaded')
                    self._cerrar_popups(cotizador_page, MODALES_COTIZADOR)

                    self._exigir_no_asegurado(cotizador_page)  # instala el registro de avisos
                    self._paso('Origen y uso')
                    self._origen_y_uso(cotizador_page)
                    self._paso('Datos del vehículo')
                    self._datos_vehiculo(cotizador_page)
                    self._paso('Datos de cotización')
                    self._datos_cotizacion(cotizador_page)
                    self._paso('Amparos')
                    self._amparos(cotizador_page)
                    self._paso('Importe total')
                    self._guardar_y_capturar_total(cotizador_page)
                    self._paso('Paquetes y formas de pago')
                    self._capturar_resumen(cotizador_page)
                    self._mapear_documentos(cotizador_page)
                    self._descargar_cotizacion(cotizador_page)
                except (BotCancelado, BotTimeout):
                    raise
                except Exception:
                    if cotizador_page is not None:
                        self._exigir_no_asegurado(cotizador_page)  # si se vio el aviso de «ya asegurado», eso explica la falla
                    self._guardar_pantalla(cotizador_page or page)
                    self._capturar_diagnostico(cotizador_page or page)
                    raise
                finally:
                    self._cerrar_sesion(page)
                    browser.close()

            self._set_estado('completado', mensaje=None)

        except BotCancelado:
            self._set_estado('cancelado', mensaje='El asesor canceló tras una alerta de confirmación.')

        except BotTimeout:
            self._set_estado('error', mensaje='Se agotó el tiempo esperando la confirmación del asesor.')

        except Exception as e:
            logger.exception('Error cotizando %s en Qualitas', self.vehiculo.placa)
            self._registrar_error(e)

    # ------------------------------------------------------------------
    # Pasos del flujo
    # ------------------------------------------------------------------

    def _login(self, page):
        """Login con código de intermediario + cuenta + contraseña (no
        email+contraseña como Seguros del Estado).

        Los 3 campos de este formulario no tienen una asociación <label for>
        confiable (get_by_label mezcló valores entre campos en la primera
        corrida real), así que se identifican por posición: los dos primeros
        inputs de texto visibles son código de intermediario y cuenta, y el
        input de contraseña se identifica por su type="password".
        """
        page.goto(self.credencial.portal_url, wait_until='domcontentloaded')
        campos_texto = page.locator(
            'input:not([type="password"]):not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'
        )
        campos_texto.nth(0).wait_for(timeout=15000)

        # fill() asigna el valor de una sola vez sin eventos de tecleo reales;
        # visto en corrida real que esto deja el campo de código con un valor
        # mezclado ("21301-MAESTRA") y el de cuenta vacío — el campo tiene
        # lógica JS (autocompletar/autoformateo) que solo reacciona a tecleo
        # real. Se usa press_sequentially, igual que en el campo de
        # residencia, para evitar la misma clase de falla intermitente.
        campo_codigo = campos_texto.nth(0)
        campo_cuenta = campos_texto.nth(1)
        campo_password = page.locator('input[type="password"]').first

        def escribir_verificado(campo, valor, intentos=3):
            """Teclea y confirma que el valor quedó completo antes de seguir.
            Se vio en corrida real que un solo carácter podía perderse (el
            campo quedó con "2" en vez de "21301"), probablemente por un
            re-render del framework justo al iniciar el tecleo — se reintenta
            limpiando el campo en vez de asumir que un solo intento basta.
            """
            for _ in range(intentos):
                campo.click()
                campo.press('Control+A')
                campo.press('Delete')
                # Reseteo duro adicional: se vio en corrida real que un
                # widget de autocompletar en este campo puede dejar texto
                # residual que Control+A/Delete no siempre limpia del todo
                # entre reintentos, acumulando texto duplicado/mezclado.
                campo.fill('')
                campo.press_sequentially(valor, delay=100)
                page.wait_for_timeout(300)
                if campo.input_value(timeout=2000) == valor:
                    return
            raise RuntimeError(f'No se pudo escribir el valor esperado en el campo de login (quedó: "{campo.input_value()}")')

        escribir_verificado(campo_codigo, self.credencial.codigo_intermediario)
        escribir_verificado(campo_cuenta, self.credencial.cuenta)
        escribir_verificado(campo_password, self.credencial.password)

        click_by_text(page, 'Acceder', role='button')
        wait_visible(page, 'Cotizar')

    def _cerrar_popups(self, page, modal_ids, intentos=1, timeout=8000):
        """Cierra ventanas informativas. Primero intenta por los IDs de
        modal ya vistos en corridas reales (más confiable: esta app puede
        tener varios modales montados a la vez, y "el primer modal visible"
        genérico a veces agarra uno distinto al que realmente bloquea).
        Si no encuentra ninguno de esos IDs, cae al detector genérico.
        Best-effort: si no aparece ninguna ventana, sigue sin fallar.
        """
        if close_known_modals(page, modal_ids, timeout=timeout):
            return
        for _ in range(intentos):
            cerrado = close_icon_popup(page, timeout=timeout)
            if not cerrado:
                break

    def _click_siguiente(self, page, texto_marcador_paso_siguiente, intentos=3):
        """Clic en 'Siguiente' verificando que el wizard realmente avanzó,
        confirmando por un texto propio del CONTENIDO del paso siguiente
        (ej. una etiqueta de campo) — nunca por el nombre del paso en sí
        ("Datos de cotización", etc.), porque ese nombre ya está visible todo
        el tiempo en el menú lateral de pasos, sin importar en cuál paso
        real se esté parado (primera versión de esto tenía ese bug: el clic
        "aprobaba" sin que el wizard avanzara de verdad).

        Visto en corrida real: el clic puede "tomar" sin ningún error de
        Playwright pero el wizard se queda en el mismo paso (validación
        silenciosa, o un backdrop residual interceptando el submit interno
        del formulario) — no basta con asumir que un clic sin excepción
        significa que de verdad avanzó.
        """
        # Importante: el clic se hace UNA sola vez, no dentro del bucle de
        # reintentos. Visto en corrida real (3 veces seguidas) que este
        # paso puede tardar bastante en recalcular antes de habilitar el
        # siguiente paso — reintentar el CLIC mismo (no solo la espera)
        # arriesga disparar cálculos duplicados que nunca terminan de
        # resolver limpio. Se reintenta solo si el clic en sí falla
        # (ej. bloqueado por un backdrop), no si ya se hizo y solo falta
        # esperar más.
        # Un «Siguiente» deshabilitado acepta el clic sin hacer nada: primero se espera a que se habilite.
        self._siguiente_habilitado(page, 30)
        ultimo_error = None
        clic_hecho = False
        for _ in range(intentos):
            remove_stray_backdrops(page)
            try:
                page.locator('#loader').wait_for(timeout=2000, state='hidden')
            except PlaywrightTimeoutError:
                pass
            try:
                click_by_text(page, 'Siguiente', role='button', timeout=45000)
                clic_hecho = True
                break
            except PlaywrightTimeoutError as e:
                ultimo_error = e
        if not clic_hecho:
            raise ultimo_error
        # Una sola espera larga tras el único clic, sin volver a clickear. Mientras tanto se anota todo aviso que
        # aparezca (aunque dure un segundo) y toda respuesta de error del servidor de Qualitas: visto en el VPS
        # (placa JDZ530) que el wizard no avanza sin dejar nada en pantalla y la captura final no lo explica.
        self._esperar_avance(page, texto_marcador_paso_siguiente, timeout=90)

    MODAL_VISIBLE_JS = """() => [...document.querySelectorAll('.modal.show, .modal.in, [role=dialog], [role=alert], .toast, .swal2-popup, .alert')]
        .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
        .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300)).filter(Boolean)"""

    def _esperar_avance(self, page, texto_marcador, timeout=90):
        marcador = page.get_by_text(_accent_insensitive_pattern(texto_marcador)).and_(page.locator(':visible')).first
        avisos, errores = [], []

        def respuesta(r):
            try:
                if r.status >= 400 and r.request.resource_type in ('xhr', 'fetch', 'document'):
                    errores.append(f'{r.status} {urlparse(r.url).path[-80:]}')
            except Exception:
                pass

        page.on('response', respuesta)
        try:
            fin = time.time() + timeout
            while time.time() < fin:
                if marcador.is_visible():
                    return
                try:
                    for texto in page.evaluate(self.MODAL_VISIBLE_JS) or []:
                        if texto not in avisos:
                            avisos.append(texto)
                except Exception:
                    pass
                self._exigir_no_asegurado(page, avisos)
                page.wait_for_timeout(1000)
        finally:
            page.remove_listener('response', respuesta)
        estado = self._estado_siguiente(page)
        botones = '; '.join(('HABILITADO ' if b['habilitado'] else 'DESHABILITADO ') + b['detalle'] for b in estado) or 'ninguno'
        diagnostico = (f'No apareció «{texto_marcador}» en {timeout}s tras «Siguiente». Botones «Siguiente» visibles: '
                       f'{botones}. Avisos que aparecieron: {" ¦ ".join(avisos[:6]) or "ninguno"}. Respuestas con error '
                       f'del portal: {", ".join(dict.fromkeys(errores[:10])) or "ninguna"}.')
        logger.warning('Qualitas: %s', diagnostico)
        raise PlaywrightTimeoutError(diagnostico)

    def _origen_y_uso(self, page):
        """Origen y uso: Livianos -> (despliega más opciones) -> Particular.
        Son tarjetas clicables (no un combo), y un modal informativo puede
        seguir interceptando el clic incluso después de _cerrar_popups (su
        aparición no es 100% predecible en el tiempo) — por eso el clic es
        resiliente y reintenta cerrando modales conocidos si lo bloquean."""
        click_resilient(page, 'Livianos', MODALES_COTIZADOR)
        click_resilient(page, USO_PARTICULAR, MODALES_COTIZADOR)
        self._click_siguiente(page, 'Selecciona o busca los datos del vehículo')

    def _cambiar_uso(self, page, uso):
        """Vuelve a «Origen y uso» con su «Editar» (panel de pasos de la izquierda), elige `uso` y regresa a
        «Datos del vehículo». El resto (Livianos) queda igual."""
        logger.info('Qualitas: el vehículo no aparece como «%s»; se cambia el uso a «%s».', USO_PARTICULAR, uso)
        contenedor = page.locator(XPATH_EDITAR_ORIGEN).last
        editar = contenedor.get_by_text('Editar', exact=True).and_(page.locator(':visible')).first
        if not contenedor.count() or not editar.count():
            editar = page.get_by_text('Editar', exact=True).and_(page.locator(':visible')).first
        editar.click(timeout=10000)
        opcion = page.get_by_text(_accent_insensitive_pattern(uso)).and_(page.locator(':visible')).first
        try:
            opcion.wait_for(timeout=8000)
        except PlaywrightTimeoutError:
            click_resilient(page, 'Livianos', MODALES_COTIZADOR)  # por si «Livianos» quedó plegado
        click_resilient(page, uso, MODALES_COTIZADOR)
        self._click_siguiente(page, 'Selecciona o busca los datos del vehículo')

    def _aviso_no_encontrado(self, page):
        """Si está abierto el aviso «Placa o código FASECOLDA no encontrado para este uso», lo cierra y devuelve True."""
        modal = page.locator('#modalError01')
        try:
            if not (modal.count() and modal.first.is_visible()):
                return False
            if AVISO_NO_ENCONTRADO_USO not in normalizar_texto(modal.first.inner_text(timeout=2000)):
                return False
            salir = modal.first.get_by_role('button', name=re.compile(r'^\s*Salir\s*$', re.I))
            if salir.count():
                salir.first.click(timeout=5000)
            else:
                close_known_modals(page, ('modalError01',), timeout=3000)
            page.wait_for_timeout(800)
            remove_stray_backdrops(page)
            return True
        except Exception:
            logger.warning('Qualitas: no se pudo revisar el aviso de vehículo no encontrado.', exc_info=True)
            return False

    def _exigir_no_asegurado(self, page, textos=None, segundos=0):
        """Visto con RCO063: si Qualitas ya asegura el vehículo, al elegir la residencia («Datos del vehículo») abre «Aviso — 0041-- (1)
        Qualitas esta muy feliz de ya contar con este vehiculo asegurado» (#modalError01) y no deja seguir. El bot
        seguía con la residencia, el aviso le tapaba la lista de ciudades y terminaba en «no respondió a tiempo». Si el
        aviso está abierto, se vio en `textos` o quedó anotado por REGISTRO_AVISOS_JS (aunque un clic lo haya cerrado),
        se termina como «no cotiza»: el comparativo muestra a Qualitas como la aseguradora actual. Espera hasta
        `segundos` a que aparezca."""
        fin = time.time() + segundos
        while True:
            vistos = list(textos or [])
            try:
                vistos += page.evaluate(self.MODAL_VISIBLE_JS) or []
                vistos += page.evaluate(self.REGISTRO_AVISOS_JS) or []
            except Exception:
                pass
            for texto in vistos:
                if AVISO_YA_ASEGURADO in normalizar_texto(texto):
                    raise self._no_cotiza_asegurado(texto)
            if time.time() >= fin:
                return
            page.wait_for_timeout(500)

    # Anota en la página el texto de todo modal que se abra (aunque dure un instante o un clic lo cierre) y devuelve lo
    # anotado. Se instala una vez; las llamadas siguientes solo leen.
    REGISTRO_AVISOS_JS = """() => { if (!window.__aslanAvisos) { window.__aslanAvisos = [];
            setInterval(() => document.querySelectorAll('.modal.show, .modal.in').forEach(m => {
                const t = (m.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300);
                if (t && !window.__aslanAvisos.includes(t) && window.__aslanAvisos.length < 30) window.__aslanAvisos.push(t);
            }), 300); }
        return window.__aslanAvisos; }"""

    @staticmethod
    def _no_cotiza_asegurado(texto):
        aviso = _limpiar_alerta(texto)
        aviso = re.sub(r'^\s*\d+\s*-+\s*(\(\d+\)\s*)?', '', aviso)          # «0041-- (1)»
        aviso = re.sub(r'\s*¡\s*Aseguramos autos.*$', '', aviso, flags=re.I)   # lema final
        return BotNoCotizableError(
            f'Qualitas no cotiza este vehículo porque ya lo tiene asegurado: «{aviso.strip().rstrip(".")}».',
            accion='No hace falta reenviar: el vehículo tiene póliza vigente con Qualitas. Use el valor de la '
                   'renovación que le dé Qualitas (puede registrarlo como valor manual en el comparativo).')

    def _datos_vehiculo(self, page):
        """Búsqueda por placa y captura de los datos que trae el portal.

        El ícono de lupa junto al campo no es un <button> real (un primer
        intento con "el siguiente button en el documento" terminó haciendo
        clic en algo completamente distinto y la búsqueda nunca se disparó,
        dejando Año/Marca/Tipo/Versión vacíos sin que nada fallara). Otros
        campos de búsqueda de este mismo formulario dicen literalmente
        "Enter para buscar", así que se usa ese patrón en vez de adivinar
        un botón.
        """
        if not self._buscar_vehiculo(page):
            # «Placa o código FASECOLDA no encontrado para este uso»: es una camioneta (uso «Pick ups personales»).
            self._cambiar_uso(page, USO_PICKUP)
            if not self._buscar_vehiculo(page):
                raise BotDatosError(
                    'Qualitas no encontró el vehículo ni como «Particular» ni como «Pick ups personales»: «Placa o '
                    'código FASECOLDA no encontrado para este uso».',
                    accion='Revise la placa, el código Fasecolda y el modelo de la solicitud. Si están bien, cotice este '
                           'vehículo directamente en el portal de Qualitas (puede requerir otro tipo de vehículo).',
                )
        self._exigir_no_asegurado(page)

        def leer_select(selector):
            """Texto de la opción seleccionada de un <select>. Se leen por su id
            real: la lectura anterior por etiqueta caía en un respaldo que
            raspaba texto cercano y llegó a guardar el aviso "* La búsqueda
            muestra hasta 15 resultados..." como marca y referencia."""
            try:
                return page.locator(selector).evaluate(
                    "e => e.selectedIndex >= 0 ? e.options[e.selectedIndex].text.trim() : ''") or None
            except Exception:
                return None

        def leer_input(selector):
            try:
                return page.locator(selector).input_value(timeout=5000).strip() or None
            except Exception:
                return None

        anio = leer_select('#selectYear')
        marca = leer_select('#selectBrand')
        tipo = leer_select('#selectType')
        version = leer_select('#selectVersion')
        fasecolda = leer_input('#AMIS')
        chasis = leer_input('#serie')

        if anio:
            self._fijar_modelo(anio)
        self.vehiculo.marca = marca or self.vehiculo.marca
        self.vehiculo.clase = tipo or self.vehiculo.clase
        self.vehiculo.referencia = version or self.vehiculo.referencia
        self.vehiculo.codigo_fasecolda = fasecolda or self.vehiculo.codigo_fasecolda
        if chasis:
            self.vehiculo.chasis = chasis
        self._guardar_vehiculo_cambios()

        # Lugar de residencia = zona de circulación registrada en la solicitud.
        self._elegir_residencia(page)

        self._click_siguiente(page, 'Tipo de vigencia')

    # Estado de los botones «Siguiente» visibles. Qualitas los deshabilita (se ven desteñidos) mientras falte algo.
    ESTADO_SIGUIENTE_JS = """() => [...document.querySelectorAll('button')]
        .filter(b => /siguiente/i.test(b.innerText || '') && b.getBoundingClientRect().width > 0)
        .map(b => { const cs = getComputedStyle(b);
            return {habilitado: !(b.disabled || b.getAttribute('aria-disabled') === 'true' || b.classList.contains('disabled')
                                  || cs.pointerEvents === 'none' || parseFloat(cs.opacity) < 0.9),
                    detalle: `disabled=${b.disabled} aria=${b.getAttribute('aria-disabled')} opacidad=${cs.opacity} clase=${b.className}`.slice(0, 160)}; })"""

    def _estado_siguiente(self, page):
        try:
            return page.evaluate(self.ESTADO_SIGUIENTE_JS) or []
        except Exception:
            return []

    def _siguiente_habilitado(self, page, segundos):
        fin = time.time() + segundos
        while True:
            if any(b['habilitado'] for b in self._estado_siguiente(page)):
                return True
            if time.time() >= fin:
                return False
            page.wait_for_timeout(500)

    def _elegir_residencia(self, page, intentos=3):
        """Visto en el VPS (JDZ530, Bogotá): el campo quedó con «BOGOTA, D.C., BOGOTA, D.C., CM 11001» escrito pero
        Qualitas no lo tomó como elegido y dejó «Siguiente» deshabilitado (desteñido); el clic no hacía nada. A mano
        funciona porque la persona elige la opción y sale del campo. Por eso: elegir, salir del campo (Tab) y
        confirmar que «Siguiente» se habilitó; si no, borrar y volver a elegir."""
        zona = self.vehiculo.zona_circulacion
        etiqueta = 'Lugar de residencia del asegurado'
        for intento in range(1, intentos + 1):
            self._exigir_no_asegurado(page)
            if intento > 1:
                campo = self._campo_por_etiqueta(page, etiqueta)
                if campo is not None:
                    try:
                        campo.fill('')
                    except Exception:
                        pass
                page.wait_for_timeout(1500)
            try:
                buscar_y_seleccionar_autocompletar(
                    page, texto_a_escribir=zona.nombre, opcion_esperada=zona.nombre, campo_label=etiqueta,
                    preferir_texto=zona.departamento.nombre)
            except PlaywrightTimeoutError:
                self._exigir_no_asegurado(page)  # un aviso pudo tapar la lista de ciudades
                raise
            # Salir del campo como lo hace la persona: el clic en la opción quita el foco ANTES de que la elección se
            # registre, así que se vuelve a entrar al campo y se sale con Tab (dispara change/blur con el valor elegido).
            campo = self._campo_por_etiqueta(page, etiqueta)
            try:
                if campo is not None:
                    campo.dispatch_event('change')
                    campo.focus()
                page.keyboard.press('Tab')
            except Exception:
                pass
            # El aviso de «ya asegurado» sale justo al elegir la residencia: se revisa mientras se espera «Siguiente».
            fin = time.time() + 15
            while not self._siguiente_habilitado(page, 1) and time.time() < fin:
                self._exigir_no_asegurado(page)
            self._exigir_no_asegurado(page)
            if self._siguiente_habilitado(page, 0):
                return
            logger.warning('Qualitas: «Siguiente» sigue deshabilitado tras elegir la residencia (intento %s): %s',
                           intento, self._estado_siguiente(page))
        # Se sigue de todos modos (el diagnóstico de _esperar_avance dirá el estado del botón si no avanza).

    @staticmethod
    def _campo_por_etiqueta(page, etiqueta):
        patron = _accent_insensitive_pattern(etiqueta)
        campo = page.get_by_label(patron).or_(page.get_by_placeholder(patron)).first
        try:
            campo.wait_for(timeout=3000)
            return campo
        except PlaywrightTimeoutError:
            pass
        try:
            return page.get_by_text(patron).first.locator('xpath=..').locator('input:not([type="hidden"])').first
        except Exception:
            return None

    def _buscar_vehiculo(self, page):
        """Busca el vehículo por placa (un 0 km, por Fasecolda). Si Qualitas no conoce la placa de un usado y la solicitud
        ya tiene código Fasecolda y modelo, lo busca por el código. True si el portal lo trajo; False si respondió «… no
        encontrado para este uso»."""
        if self._intentar_busqueda(page, por_fasecolda=self.vehiculo.es_cero_km):
            return True
        if self.vehiculo.es_cero_km or not (self.vehiculo.codigo_fasecolda and self._modelo_vigente()):
            return False
        logger.info('Qualitas: no conoce la placa %s; se busca por el código Fasecolda.', self.vehiculo.placa)
        if not self._intentar_busqueda(page, por_fasecolda=True):
            return False
        self._exigir_anio(page)
        return True

    def _exigir_anio(self, page):
        """Buscando un usado por Fasecolda el portal no sabe de qué año es: se elige el de la solicitud y se comprueba que
        quede elegido sin perder el vehículo. Si no, se detiene (otro año es otro precio)."""
        modelo = str(self._modelo_vigente())
        leer = "e => e.selectedIndex >= 0 ? e.options[e.selectedIndex].text.trim() : ''"
        anio = page.locator('#selectYear')
        if anio.evaluate(leer) != modelo:
            try:
                anio.select_option(label=modelo, timeout=5000)
                page.wait_for_timeout(2500)
            except Exception:
                logger.warning('Qualitas: no se pudo elegir el año %s tras buscar por Fasecolda.', modelo)
        elegido = anio.evaluate(leer)
        codigo = re.sub(r'\D', '', page.locator('#AMIS').input_value() or '').lstrip('0')
        esperado = re.sub(r'\D', '', self.vehiculo.codigo_fasecolda).lstrip('0')
        if elegido != modelo or codigo != esperado:
            raise BotDatosError(
                f'Qualitas encontró el código Fasecolda «{self.vehiculo.codigo_fasecolda}», pero no dejó '
                + (f'el modelo {modelo} (quedó «{elegido or "vacío"}»)' if elegido != modelo else f'ese código con el modelo {modelo}')
                + ': no se cotizó para no dar el precio de otro vehículo.',
                accion='Revise el código Fasecolda y el modelo. Si están bien, cotice esta placa a mano en el portal de Qualitas.')

    def _intentar_busqueda(self, page, por_fasecolda):
        campo_placa = page.get_by_label('Búsqueda por placa', exact=False).or_(
            page.get_by_placeholder('Búsqueda por placa', exact=False)
        ).first
        # El tiempo que tarda en volverse visible tras "Origen y uso" varía
        # bastante entre corridas (visto: a veces listo en segundos, a veces
        # sigue oculto pasados 15s) — se le da más margen en vez de asumir
        # que el paso anterior ya dejó todo renderizado.
        campo_placa.wait_for(timeout=30000, state='visible')
        campo_placa.fill(self.placa_portal)
        if por_fasecolda:
            # Un 0 km no está registrado en Qualitas: buscar por placa responde «Placa o código FASECOLDA no
            # encontrado». La placa de 0 km (`PLACA_CERO_KM`) solo se deja escrita (sin Enter) porque el campo es
            # obligatorio, y el vehículo se busca por su código Fasecolda (el año se completa solo).
            campo_placa.press('Tab')
            self._buscar_por_fasecolda(page)
        else:
            campo_placa.press('Enter')

        # "Fasecolda" ya está en pantalla como etiqueta de campo aunque la
        # búsqueda no haya devuelto nada todavía, así que no sirve como señal
        # de éxito. Se espera a que el combo "Año" deje de estar vacío.
        campo_anio = page.get_by_label('Año', exact=False).first
        for _ in range(20):
            try:
                if campo_anio.input_value(timeout=1000):
                    return True
            except Exception:
                pass
            if self._aviso_no_encontrado(page):
                return False
            time.sleep(0.5)
        return not self._aviso_no_encontrado(page)

    def _buscar_por_fasecolda(self, page):
        """Busca el vehículo por código Fasecolda (campo «Código Fasecolda (Enter para buscar)»)."""
        codigo = (self.vehiculo.codigo_fasecolda or '').strip()
        if not codigo:
            raise BotDatosError(
                'Qualitas busca un 0 km por su código Fasecolda y la solicitud no lo tiene.',
                accion='Registre la solicitud con el código Fasecolda del vehículo y reenvíe a Qualitas.',
            )
        campo = page.locator('#AMIS')
        campo.wait_for(timeout=20000, state='visible')
        campo.fill(codigo)
        campo.press('Enter')

    def _datos_cotizacion(self, page):
        """Captura los datos de vigencia/valor asegurado que trae el portal,
        y llena los campos fijos del asesor + datos del asegurado."""

        def leer(campo):
            try:
                return page.get_by_label(campo, exact=False).first.input_value(timeout=5000)
            except Exception:
                return None

        tipo_vigencia = leer('Tipo de vigencia')
        meses = leer('Meses')
        fecha_inicio = leer('Inicio de vigencia')
        fecha_fin = leer('Fin de vigencia')
        tipo_valor_asegurado = leer('Tipo de valor asegurado')
        valor_asegurado = leer('Valor asegurado')
        moneda = leer('Moneda')

        self.cotizacion.tipo_vigencia = tipo_vigencia
        self.cotizacion.meses_vigencia = int(meses) if meses and meses.isdigit() else None
        self.cotizacion.fecha_vigencia_inicio = self._parsear_fecha(fecha_inicio)
        self.cotizacion.fecha_vigencia_fin = self._parsear_fecha(fecha_fin)
        self.cotizacion.tipo_valor_asegurado = tipo_valor_asegurado
        self.cotizacion.valor_asegurado = parse_money(valor_asegurado)
        self.cotizacion.moneda = moneda
        self.cotizacion.save()

        def llenar_lento(label, valor, timeout=20000, escribir_real=False):
            """Como fill(), pero filtrando a campos YA VISIBLES antes de
            tomar ".first". Se vio en corrida real que get_by_label('Correo
            electrónico') resolvía al campo de un modal COMPLETAMENTE
            distinto y oculto (#modalSendPDFEmail, "enviar PDF por correo",
            premontado en el DOM aunque no se esté usando), en vez del campo
            real y visible del paso "Datos de cotización" — mismo patrón de
            duplicados ocultos premontados ya visto con el marcador de avance
            de paso (ver esperar_algun_visible)."""
            patron = _accent_insensitive_pattern(label)
            campo = page.get_by_label(patron, exact=False).and_(page.locator(':visible')).first
            try:
                campo.wait_for(timeout=timeout, state='visible')
            except PlaywrightTimeoutError:
                # Incluso filtrando por visible, no hay ningún <label for>
                # que asocie correctamente con este campo (mismo problema ya
                # visto en login/residencia: el for= de este portal no
                # siempre apunta al id real de su input hermano). Se ubica
                # por el TEXTO visible del label y se sube al padre directo
                # (marcado consistente en todo el portal:
                # <div class="form-group"><input>...<label>texto</label></div>).
                etiqueta = page.get_by_text(patron).and_(page.locator(':visible')).first
                etiqueta.wait_for(timeout=timeout)
                contenedor = etiqueta.locator('xpath=..')
                campo = contenedor.locator('input:not([type="hidden"])').first
                campo.wait_for(timeout=timeout, state='visible')
            campo.scroll_into_view_if_needed(timeout=timeout)
            if escribir_real:
                # Los campos de fecha (datepicker) no registran bien un
                # fill() directo: visto en corrida real que el calendario
                # queda abierto sin confirmar y el campo sigue marcado como
                # inválido ("Ingrese su fecha de nacimiento"). Se teclea de
                # verdad y se cierra el calendario con Escape.
                campo.click()
                campo.press_sequentially(valor, delay=80)
                page.keyboard.press('Escape')
            else:
                campo.fill(valor, timeout=timeout)

        def visible(label, timeout):
            """Si el campo con esa etiqueta aparece (visible) en el paso: Qualitas va quitando campos del formulario."""
            etiqueta = page.get_by_text(_accent_insensitive_pattern(label)).and_(page.locator(':visible')).first
            try:
                etiqueta.wait_for(timeout=timeout)
                return True
            except PlaywrightTimeoutError:
                return False

        # El formulario se arma por partes; «tipo de persona» es lo único que siempre trae (el 2026-11-18 el correo y el
        # teléfono de contacto ya no aparecían). Si en un minuto no llega, se dice qué pasó.
        if not visible('tipo de persona es el asegurado', 60000):
            raise BotPortalError(
                'Qualitas no terminó de cargar «Datos de cotización»: en un minuto no mostró los datos del asegurado.',
                accion='Suele ser lentitud del portal de Qualitas: reenvíe la solicitud. Si se repite con el mismo '
                       'vehículo, avise a soporte (el bot guardó la foto de la pantalla).',
            )

        # Contacto de la empresa (contacto para los portales), nunca el del cliente. Solo si el portal aún lo pide.
        if visible('Correo electrónico', 2000) or visible('Teléfono móvil', 1000):
            datos = self.contacto_portal()
            if not datos['correo'] or not datos['celular']:
                raise BotDatosError('Falta el correo o el celular de contacto de la empresa para Qualitas.',
                                    accion='Complételos en Configuraciones › Aseguradoras › «Contacto para los portales» y reenvíe.')
            if visible('Correo electrónico', 1000):
                llenar_lento('Correo electrónico', datos['correo'])
            if visible('Teléfono móvil', 1000):
                llenar_lento('Teléfono móvil', datos['celular'])

        # El <select id="selectTypePerson"> real solo tiene las opciones
        # "Natural" / "Jurídica" (no "Persona Natural"/"Persona Jurídica" —
        # visto en el volcado del HTML real de este campo).
        es_juridica = (self.tomador.document_type.abbreviation or '').upper() == 'NIT'
        select_generic(page, 'Tipo de persona', 'Jurídica' if es_juridica else 'Natural', timeout=15000)

        llenar_lento('Nombre de asegurado', self.tomador.names)

        # Género y fecha de nacimiento: aparecen (o no) después de elegir el tipo de persona.
        genero_label = GENERO_LABEL.get(self.tomador.gender)
        if genero_label and visible('Género', 4000):
            try:
                select_generic(page, 'Género', genero_label, timeout=5000)
            except Exception:
                pass  # el campo puede no habilitarse en todos los casos (ej. persona jurídica)

        if self.tomador.birthdate and visible('Fecha de nacimiento', 4000):
            llenar_lento('Fecha de nacimiento', self.tomador.birthdate.strftime('%d/%m/%Y'), escribir_real=True)
        else:
            logger.info('Qualitas: «Datos de cotización» no pidió fecha de nacimiento.')

        self._click_siguiente(page, 'Asistencia en viaje')

    def _seleccionar_en_fila(self, page, texto_fila, opcion_texto, timeout=10000):
        """Selecciona una opción en el <select> de la tabla "Amparos base"
        (columnas Amparos | Valor asegurado | Deducibles). El <select> no es
        hermano directo de su etiqueta (viven en celdas distintas de la
        misma fila), así que se ubica el ancestro más cercano que contenga
        AMBOS — la fila — y se busca el <select> ahí, no en todo el
        documento (evita agarrar el de una fila vecina)."""
        patron = _accent_insensitive_pattern(texto_fila)
        etiqueta = page.get_by_text(patron, exact=False).and_(page.locator(':visible')).first
        etiqueta.wait_for(timeout=timeout)
        contenedor = etiqueta.locator('xpath=ancestor::*[.//select][1]')
        select_el = contenedor.locator('select').first
        select_el.wait_for(timeout=timeout)
        # Se eligen las opciones REALES del desplegable, sin asumir mayúsculas:
        # select_option(label="PLUS") falló con "did not find some options".
        opciones = [o.strip() for o in select_el.evaluate("e => [...e.options].map(o => o.text)")]
        objetivo = next((o for o in opciones if normalizar_texto(o) == normalizar_texto(opcion_texto)), None) or \
            next((o for o in opciones if normalizar_texto(opcion_texto) in normalizar_texto(o)), None)
        if objetivo is None:
            raise BotPortalError(
                f'Qualitas no ofrece «{opcion_texto.title()}» en «{texto_fila}» para este vehículo '
                f'(opciones disponibles: {", ".join(o for o in opciones if o) or "ninguna"}).',
                accion='Revise en el portal de Qualitas qué asistencia en viaje permite este vehículo; '
                       'si ya no existe «Plus», avise a soporte para ajustar el paquete fijo.',
            )
        select_el.select_option(label=objetivo, timeout=timeout)

    def _amparos(self, page):
        """Asistencia en viaje = Plus, y los amparos accesorios fijos."""
        self._seleccionar_en_fila(page, 'Asistencia en Viaje', 'PLUS')

        # Amparos accesorios: los que eligió la empresa (Configuraciones › Aseguradoras › Qualitas).
        amparos = lista(self.parametro('amparos_accesorios'))
        for amparo in amparos:
            check_option(page, amparo)

        # Campos que se despliegan al marcar ciertos amparos.
        normalizados = [normalizar_texto(a) for a in amparos]
        if any('transporte' in a for a in normalizados):
            select_generic(page, 'Días', '15')
        if any('vidrios' in a for a in normalizados):
            self._deducible_en_tarjeta(page, 'Rotura de vidrios', '5%')

    def _deducible_en_tarjeta(self, page, titulo_tarjeta, opcion_texto, timeout=10000):
        """Elige un valor en el deducible que se despliega dentro de la tarjeta del amparo accesorio
        `titulo_tarjeta`. No se busca «Deducible» en toda la página: hay más de uno (el de «Llantas
        estalladas», el de «Rotura de vidrios» y la columna «Deducibles» de los amparos base)."""
        etiqueta = page.get_by_text(_accent_insensitive_pattern(titulo_tarjeta), exact=False).and_(page.locator(':visible')).first
        etiqueta.wait_for(timeout=timeout)
        tarjeta = etiqueta.locator('xpath=ancestor::*[.//select][1]')
        selects = tarjeta.locator('select')
        selects.first.wait_for(timeout=timeout)
        ofrecidas = []
        for i in range(selects.count()):
            select_el = selects.nth(i)
            opciones = [o.strip() for o in select_el.evaluate("e => [...e.options].map(o => o.text)")]
            ofrecidas.append(opciones)
            elegido = next((o for o in opciones if normalizar_texto(o) == normalizar_texto(opcion_texto)), None)
            if elegido is not None:
                select_el.select_option(label=elegido, timeout=timeout)
                return
        raise BotPortalError(
            f'Qualitas no ofrece el deducible «{opcion_texto}» en «{titulo_tarjeta}» '
            f'(listas de la tarjeta: {" / ".join(", ".join(o for o in lista if o) for lista in ofrecidas) or "ninguna"}).',
            accion='Revise en el portal de Qualitas qué deducibles permite este vehículo para ese amparo; '
                   'si el valor fijo ya no existe, avise a soporte para ajustarlo.',
        )

    def _guardar_y_capturar_total(self, page):
        click_by_text(page, 'Guardar cambios', role='button')
        wait_visible(page, 'Importe total')

        try:
            importe = page.get_by_label('Importe total', exact=False).first.input_value(timeout=5000)
        except PlaywrightTimeoutError:
            importe = page.locator('text=Importe total').locator('xpath=following::*[1]').first.inner_text(timeout=5000)

        self.cotizacion.prima_total = parse_money(importe)
        self.cotizacion.save(update_fields=['prima_total'])

    def _capturar_resumen(self, page):
        """Extras de la pantalla de Amparos, después de guardar: los paquetes que el portal
        sugiere comparar (con su valor anual). AMPLIA ya incluye los amparos accesorios
        elegidos por el bot (es el importe total); PLUS y BASICA son los paquetes estándar.
        Las demás formas de pago (financiada, semestral…) NO se guardan: tras «Guardar
        cambios» el portal solo actualiza la anual y deja las otras con valores anteriores.
        No es obligatorio: si algo cambia en el portal, la cotización igual queda completada
        con el importe total (se registra el motivo en el log)."""
        try:
            cuerpo = page.evaluate('document.body.innerText') or ''
            self._guardar_volcado(page, cuerpo)

            paquetes = []
            for nombre, valor in re.findall(r'([A-ZÁÉÍÓÚÑ]{3,})\s*\$\s*([\d.,]+)\s*\(anual\)', cuerpo):
                if nombre not in {n for n, _ in paquetes}:
                    paquetes.append((nombre, valor))
            if not paquetes:
                return

            from core.policies.models import CotizacionPlan  # import local: evita ciclo al cargar el módulo

            with schema_context(self.schema_name):
                self.cotizacion.planes.all().delete()
                for nombre, valor in paquetes:
                    etiqueta = nombre.title().replace('Basica', 'Básica')
                    CotizacionPlan.objects.create(cotizacion=self.cotizacion, nombre_plan=etiqueta, prima_total=parse_money(valor))
                self.cotizacion.mensaje_bot = ('Amplia incluye los amparos accesorios elegidos (llaves, transportes, llantas, '
                                               'vidrios con deducible 5%, pequeños accesorios); Plus y Básica son los paquetes '
                                               'estándar del portal. Valores anuales.')
                self.cotizacion.moneda = 'Pesos'
                self.cotizacion.save(update_fields=['mensaje_bot', 'moneda'])
        except Exception:
            logger.warning('Qualitas: no se pudieron capturar los paquetes (la cotización sigue válida).', exc_info=True)

    def _guardar_volcado(self, page, cuerpo):
        """Guarda el texto y una captura de la pantalla de resultado, para poder revisar qué se leyó."""
        try:
            debug_dir = os.path.join(settings.MEDIA_ROOT, 'bot_debug')
            os.makedirs(debug_dir, exist_ok=True)
            base = os.path.join(debug_dir, f'qualitas_resumen_{self.cotizacion.pk}')
            with open(f'{base}.txt', 'w', encoding='utf-8') as f:
                f.write(cuerpo)
            page.screenshot(path=f'{base}.png', full_page=True)
        except Exception:
            logger.warning('Qualitas: no se pudo guardar el volcado de la pantalla de resultado.', exc_info=True)

    @staticmethod
    def _parsear_fecha(texto):
        if not texto:
            return None
        for formato in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y'):
            try:
                return datetime.strptime(texto.strip(), formato).date()
            except (ValueError, AttributeError):
                continue
        return None
