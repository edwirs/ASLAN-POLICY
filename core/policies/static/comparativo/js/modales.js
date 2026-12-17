// Modales del comparativo: pregunta «¿desea agregar valores?» y captura de valores de aseguradoras sin bot.
var comparativoModales = {
    pregunta: null,
    valores: null,
    guardarUrl: null,
    comparativoUrl: null,
    actualPortal: '',  // aseguradora con la que su portal avisó que el vehículo ya está asegurado ('' = ninguna)
    actualMarcada: '',  // la que ya marcó un asesor en este vehículo ('' = ninguna)

    init: function () {
        var self = this;
        var $m2 = $('#modalValores');
        if (!$m2.length) {
            return;
        }
        self.valores = new bootstrap.Modal($m2[0]);
        var elPregunta = document.getElementById('modalPregunta');
        self.pregunta = elPregunta ? new bootstrap.Modal(elPregunta) : null;
        self.guardarUrl = $m2.data('guardar-url');
        self.comparativoUrl = $m2.data('comparativo-url');
        self.soatUrl = $('#modalPregunta').data('soat-url');

        // Primero se guarda el SOAT (si cambió) y luego se sigue: al comparativo, o a registrar valores.
        $('#cmpNoAgregar').on('click', function () {
            var $b = $(this).prop('disabled', true);
            self.guardarSoat().done(function () {
                if (self.soloSoat) { location.reload(); } else { location.href = self.comparativoUrl; }
            }).fail(function () { $b.prop('disabled', false); });
        });
        $('#cmpSiAgregar').on('click', function () {
            var $b = $(this).prop('disabled', true);
            self.guardarSoat().done(function () {
                $b.prop('disabled', false);
                // Se espera a que cierre la primera: si se abren a la vez, al cerrarse le quita el desplazamiento a la segunda.
                $('#modalPregunta').one('hidden.bs.modal', function () { self.abrirValores(); });
                self.pregunta.hide();
            }).fail(function () { $b.prop('disabled', false); });
        });
        $('#cmpSoatValor').on('input', function () {
            var digitos = this.value.replace(/\D/g, '');
            this.value = digitos ? digitos.replace(/\B(?=(\d{3})+(?!\d))/g, '.') : '';
        });
        $('#cmpSoatFecha').on('input change', function () { self.pintarDias(); });
        $('#cmpOtra').on('click', function () {
            self.agregarFila(true);
            // La fila nueva queda al final de la lista: se lleva a la vista con el cursor en su valor.
            var $nueva = $('#cmpFilas .cmp-fila').last();
            $nueva[0].scrollIntoView({block: 'nearest'});
            $nueva.find('.cmp-valor').first().trigger('focus');
        });
        $('#cmpFilas').on('click', '.cmp-quitar', function () {
            $(this).closest('.cmp-fila').remove();
            if (!$('#cmpFilas .cmp-fila').length) {
                self.agregarFila(true);
            }
            self.refrescar();
        });
        $('#cmpFilas').on('change', '.cmp-aseguradora', function () { self.refrescar(); });
        // Clic en una pendiente: la pone en una fila vacía (o en una nueva) y lleva el cursor a su valor.
        $('#cmpPendientes').on('click', '.cmp-pend-chip', function () {
            var id = String($(this).data('id'));
            var $vacia = $('#cmpFilas .cmp-aseguradora').filter(function () { return !this.value; }).first();
            if (!$vacia.length) { self.agregarFila(false); $vacia = $('#cmpFilas .cmp-aseguradora').last(); }
            $vacia.val(id);
            self.refrescar();
            $vacia.closest('.cmp-fila').find('.cmp-valor').first().trigger('focus');
        });
        // Miles con punto mientras se escribe: 1234567 → 1.234.567
        $('#cmpFilas').on('input', '.cmp-valor', function () {
            var digitos = this.value.replace(/\D/g, '');
            this.value = digitos ? digitos.replace(/\B(?=(\d{3})+(?!\d))/g, '.') : '';
        });
        // «Sin condiciones» (la aseguradora no cotizó) o «Aseguradora actual» (ya tiene póliza con ella): una u otra, y sin valor.
        $('#cmpFilas').on('change', '.cmp-sin-cond, .cmp-es-actual', function () {
            var $fila = $(this).closest('.cmp-fila');
            if (this.checked) { $fila.find('.cmp-sin-cond, .cmp-es-actual').not(this).prop('checked', false); }
            var sinValor = $fila.find('.cmp-sin-cond, .cmp-es-actual').is(':checked');
            var $valor = $fila.find('.cmp-valor').prop('disabled', sinValor);
            if (sinValor) { $valor.val(''); }
            self.bloquearActual();
        });
        $('#cmpAceptar').on('click', function () { self.guardar($(this)); });
    },

    // Desde el listado: se conoce la solicitud por la fila donde se hizo clic.
    // `faltantes`: [{id, nombre}] de las aseguradoras sin ningún valor para esta placa (ni del bot ni a mano). Si no
    // falta ninguna (o el usuario no puede registrar valores) la pregunta de valores no aparece.
    // `permitidas`: ids de las aseguradoras a las que se les puede registrar valor en esta solicitud (las sin bot y
    // las con bot que no trajeron valor). En la página del comparativo la lista ya viene filtrada (null).
    // Siempre se abre: arriba el SOAT del vehículo; abajo, solo si faltan aseguradoras sin bot, la pregunta de valores.
    // `inicioVigencia` / `inicioAutomatico`: fecha de inicio de la póliza ya escrita y si sale sola (el vehículo ya tiene
    // póliza con nosotros). En una solicitud nueva sin fecha, la modal la pide.
    abrirPregunta: function (id, placa, faltantes, puedeRegistrar, permitidas, soatValor, soatVencimiento, inicioVigencia, inicioAutomatico) {
        this.permitidas = permitidas || null;
        this.soloSoat = false;
        this.establecer(id, placa);
        var preguntar = !!(puedeRegistrar && faltantes && faltantes.length);
        // El SOAT ya registrado (valor y fecha, sin vencer) no se vuelve a pedir: se corrige con «Editar» en el comparativo.
        var hoy = new Date(), hoyTxt = hoy.getFullYear() + '-' + ('0' + (hoy.getMonth() + 1)).slice(-2) + '-' + ('0' + hoy.getDate()).slice(-2);
        var soatListo = !!(soatValor && soatVencimiento && soatVencimiento >= hoyTxt);
        var inicioListo = !!(inicioAutomatico || inicioVigencia);  // ya escrita: se corrige con «Editar» en el comparativo
        if (soatListo && inicioListo && !preguntar) {
            location.href = this.comparativoUrl;
            return;
        }
        $('#cmpSeccionSoat').prop('hidden', soatListo);
        $('#cmpSeccionInicio').prop('hidden', inicioListo);
        $('#cmpSeccionValores').toggleClass('cmp-sin-borde', soatListo && inicioListo);
        this.faltantes = preguntar ? faltantes : [];
        $('#cmpFaltantes').text(preguntar ? 'Sin valor todavía: ' + faltantes.map(function (f) { return f.nombre; }).join(', ') + '.' : '');
        $('#cmpSeccionValores').prop('hidden', !preguntar);
        $('#cmpSiAgregar').prop('hidden', !preguntar);
        $('#cmpNoAgregar span').text('Ver comparativo');
        this.cargarSoat(soatValor, soatVencimiento, inicioVigencia);
        this.pregunta.show();
    },

    // Desde la página del comparativo: el SOAT (y el inicio de vigencia si es solicitud nueva); al guardar se recarga.
    abrirSoat: function (placa, soatValor, soatVencimiento, inicioVigencia, inicioAutomatico) {
        this.soloSoat = true;
        $('#cmpSeccionSoat').prop('hidden', false);
        $('#cmpSeccionInicio').prop('hidden', !!inicioAutomatico);
        $('.cmp-placa').text(placa || '');
        $('#cmpSeccionValores, #cmpSiAgregar').prop('hidden', true);
        $('#cmpNoAgregar span').text('Guardar');
        this.cargarSoat(soatValor, soatVencimiento, inicioVigencia);
        this.pregunta.show();
    },

    cargarSoat: function (valor, vencimiento, inicio) {
        var texto = valor ? String(valor).replace(/\B(?=(\d{3})+(?!\d))/g, '.') : '';
        $('#cmpSoatValor').val(texto);
        $('#cmpSoatFecha').val(vencimiento || '');
        $('#cmpInicioVigencia').val(inicio || '');
        this.soatInicial = texto + '|' + (vencimiento || '') + '|' + (inicio || '');
        this.pintarDias();
    },

    // Días que le quedan al SOAT desde hoy, mientras se escribe la fecha.
    pintarDias: function () {
        var $d = $('#cmpSoatDias'), fecha = $('#cmpSoatFecha').val();
        if (!fecha) { $d.prop('hidden', true); return; }
        var p = fecha.split('-'), hoy = new Date();
        var vence = new Date(+p[0], +p[1] - 1, +p[2]);
        var base = new Date(hoy.getFullYear(), hoy.getMonth(), hoy.getDate());
        var dias = Math.round((vence - base) / 86400000);
        var clase = dias < 0 ? 'vencido' : dias <= 30 ? 'pronto' : 'ok';
        var texto = dias < 0 ? 'SOAT vencido hace ' + (-dias) + (dias === -1 ? ' día' : ' días')
            : dias === 0 ? 'El SOAT vence hoy' : 'Le quedan ' + dias + (dias === 1 ? ' día' : ' días') + ' de vigencia';
        $d.attr('class', 'cmp-soat-dias ' + clase).html('<i class="fa-regular fa-calendar-check"></i> ' + texto).prop('hidden', false);
    },

    guardarSoat: function () {
        var valor = $('#cmpSoatValor').val(), fecha = $('#cmpSoatFecha').val(), inicio = $('#cmpInicioVigencia').val();
        var listo = $.Deferred();
        if (valor + '|' + fecha + '|' + inicio === this.soatInicial || !this.soatUrl) {
            return listo.resolve().promise();
        }
        var datos = {soat_valor: valor.replace(/\D/g, ''), soat_vencimiento: fecha};
        if (!$('#cmpSeccionInicio').prop('hidden')) { datos.inicio_vigencia = inicio; }  // solo si se pidió (solicitud nueva)
        $.ajax({
            url: this.soatUrl, type: 'POST', headers: {'X-CSRFToken': csrftoken}, dataType: 'json',
            data: datos
        }).done(function () { listo.resolve(); }).fail(function (xhr) {
            toastr.error((xhr.responseJSON && xhr.responseJSON.error) || 'No se pudo guardar el SOAT. Intenta nuevamente.');
            listo.reject();
        });
        return listo.promise();
    },

    establecer: function (id, placa) {
        var $m2 = $('#modalValores');
        this.guardarUrl = $m2.data('guardar-url-plantilla') ? $m2.data('guardar-url-plantilla').replace('/0/', '/' + id + '/') : this.guardarUrl;
        this.comparativoUrl = $m2.data('comparativo-url-plantilla') ? $m2.data('comparativo-url-plantilla').replace('/0/', '/' + id + '/') : this.comparativoUrl;
        var $m1 = $('#modalPregunta');
        this.soatUrl = $m1.data('soat-url-plantilla') ? $m1.data('soat-url-plantilla').replace('/0/', '/' + id + '/') : $m1.data('soat-url');
        $('.cmp-placa').text(placa || '');
    },

    // `faltantes`: [{id, nombre}] de las aseguradoras sin ningún valor (sin bot que nadie informó y con bot que falló).
    abrirValores: function () {
        $('#cmpFilas').empty();
        // Un vehículo solo tiene una aseguradora activa: si un portal ya avisó cuál es, no se puede marcar otra.
        $('#cmpActualPortal').prop('hidden', !this.actualPortal && !this.actualMarcada).text(this.actualPortal
            ? 'El portal de ' + this.actualPortal + ' avisó que el vehículo ya está asegurado con ella. Por eso la casilla «Aseguradora actual» está bloqueada.'
            : this.actualMarcada
                ? this.actualMarcada + ' ya está marcada como la aseguradora actual. Para cambiarla, quítala primero con la ✕ que sale junto a su nombre en el comparativo.' : '');
        if ($('#cmpPlantilla').length) {
            this.agregarFila(true);   // ya con la primera pendiente elegida
        }
        this.refrescar();
        this.valores.show();
    },

    agregarFila: function (elegirPendiente) {
        var $fila = $(document.getElementById('cmpPlantilla').content.cloneNode(true));
        var permitidas = this.permitidas;
        if (permitidas) {
            $fila.find('.cmp-aseguradora option').each(function () {
                if (this.value && permitidas.indexOf(parseInt(this.value, 10)) === -1) { $(this).remove(); }
            });
        }
        $('#cmpFilas').append($fila);
        if (elegirPendiente) {
            var siguiente = this.pendientes()[0];
            var $select = $('#cmpFilas .cmp-aseguradora').last();
            if (siguiente && $select.find('option[value="' + siguiente.id + '"]').length) { $select.val(String(siguiente.id)); }
        }
        this.refrescar();
    },

    elegidas: function () {
        return $('#cmpFilas .cmp-aseguradora').map(function () { return this.value; }).get().filter(Boolean);
    },

    // Las que todavía no tienen valor y no están elegidas en ninguna fila.
    pendientes: function () {
        var elegidas = this.elegidas();
        return (this.faltantes || []).filter(function (f) { return elegidas.indexOf(String(f.id)) === -1; });
    },

    // Una aseguradora elegida en una fila no aparece en las listas de las otras; y se actualiza la línea de pendientes.
    // Aseguradora con dos planes (Seguros del Estado: Elite e Integral; AXA Colpatria: Plus y VIP): un valor por plan, cada uno con su nombre; basta con uno.
    pintarPlanes: function ($fila) {
        var planes = String($fila.find('.cmp-aseguradora option:selected').data('planes') || '').split('|').filter(Boolean);
        var dos = planes.length === 2;
        $fila.find('.cmp-plan-1').text(dos ? planes[0] : '').prop('hidden', !dos);
        $fila.find('.cmp-plan-2').text(dos ? planes[1] : '');
        $fila.find('.cmp-valor').first().attr('placeholder', dos ? 'Valor ' + planes[0] : 'Valor final');
        var $segundo = $fila.find('.cmp-valor-2').prop('hidden', !dos);
        $segundo.find('input').attr('placeholder', dos ? 'Valor ' + planes[1] : '');
        if (!dos) { $segundo.find('input').val(''); }
    },

    // Solo una puede ser la aseguradora actual: al marcarla en una fila se bloquea en las demás (y en todas si ya se sabía cuál es).
    bloquearActual: function () {
        var conocida = this.actualPortal || this.actualMarcada;
        var $marcada = $('#cmpFilas .cmp-es-actual:checked').first();
        var nombre = $marcada.closest('.cmp-fila').find('.cmp-aseguradora option:selected').filter(function () { return !!this.value; }).text().split(' (')[0];
        $('#cmpFilas .cmp-es-actual').each(function () {
            var otra = !!$marcada.length && this !== $marcada[0];
            $(this).prop('disabled', !!conocida || otra).closest('.cmp-actual-caja').attr('title',
                conocida ? 'Ya se sabe: la aseguradora actual es ' + conocida
                : otra ? 'Ya marcaste ' + (nombre || 'otra') + ' como la aseguradora actual: solo puede haber una'
                : 'El vehículo ya tiene póliza con esta aseguradora: no se registra valor');
        });
    },

    refrescar: function () {
        var self = this;
        this.bloquearActual();
        $('#cmpFilas .cmp-fila').each(function () { self.pintarPlanes($(this)); });
        var $selects = $('#cmpFilas .cmp-aseguradora');
        $selects.each(function () {
            var propia = this.value;
            var otras = $selects.not(this).map(function () { return this.value; }).get().filter(Boolean);
            $(this).find('option').each(function () {
                var ocultar = !!this.value && this.value !== propia && otras.indexOf(this.value) !== -1;
                this.hidden = ocultar;
                this.disabled = ocultar;
            });
        });
        var $caja = $('#cmpPendientes');
        if (!(this.faltantes || []).length) { $caja.prop('hidden', true); return; }
        var pendientes = this.pendientes();
        if (!pendientes.length) {
            $caja.attr('class', 'cmp-pendientes listo').html('<i class="fa-solid fa-circle-check"></i> Ya están todas las aseguradoras que faltaban.').prop('hidden', false);
            return;
        }
        var chips = pendientes.map(function (f) {
            return '<span class="cmp-pend-chip" role="button" data-id="' + f.id + '"><i class="fa-solid fa-plus"></i> ' + $('<div>').text(f.nombre).html() + '</span>';
        }).join('');
        $caja.attr('class', 'cmp-pendientes').html('<b><i class="fa-solid fa-hourglass-half"></i> Pendientes por agregar valor:</b>' + chips).prop('hidden', false);
    },

    guardar: function ($boton) {
        var self = this, filas = [], error = null, actuales = 0;
        $('#cmpFilas .cmp-fila').each(function (i) {
            var aseguradora = $(this).find('.cmp-aseguradora').val();
            var valor = $(this).find('.cmp-valor').not('.cmp-valor2').val().replace(/\D/g, '');
            var $v2 = $(this).find('.cmp-valor-2:not([hidden]) .cmp-valor2');
            var valor2 = $v2.length ? $v2.val().replace(/\D/g, '') : '';
            var sinCondiciones = $(this).find('.cmp-sin-cond').is(':checked');
            var esActual = $(this).find('.cmp-es-actual').is(':checked');
            if (!aseguradora && !valor && !sinCondiciones && !esActual) {
                return;  // fila vacía: se ignora
            }
            if (!aseguradora) { error = 'Elige la aseguradora de la fila ' + (i + 1); return false; }
            if (esActual) {
                actuales++;
                if (actuales > 1) { error = 'Solo una puede ser la aseguradora actual del vehículo'; return false; }
                filas.push({aseguradora: aseguradora, actual: true});
                return;
            }
            if (sinCondiciones) { filas.push({aseguradora: aseguradora, sin_condiciones: true}); return; }
            // Dos planes (Elite / Integral, Plus / VIP): uno, otro o los dos.
            var malo = function (v) { return v && parseInt(v, 10) <= 0; };
            if ((!valor && !valor2) || malo(valor) || malo(valor2)) {
                error = ($v2.length ? 'Escribe al menos uno de los dos valores, mayor que cero,' : 'Escribe un valor mayor que cero') +
                    ' en la fila ' + (i + 1) + ' (o marca «Sin condiciones»' + (self.actualPortal || self.actualMarcada ? '' : ' o «Aseguradora actual»') + ')';
                return false;
            }
            var fila = {aseguradora: aseguradora};
            if (valor) { fila.valor = valor; }
            if (valor2) { fila.valor_2 = valor2; }
            filas.push(fila);
        });
        if (!error && !filas.length) {
            error = 'Elige una aseguradora e indica su valor, o marca una de sus casillas';
        }
        if (!error) {
            var repetidas = filas.map(function (f) { return f.aseguradora; });
            if (repetidas.some(function (a, i) { return repetidas.indexOf(a) !== i; })) {
                error = 'Hay una aseguradora repetida: registra un solo valor por aseguradora';
            }
        }
        if (error) {
            toastr.error(error);
            return;
        }
        $boton.prop('disabled', true);
        $.ajax({
            url: self.guardarUrl,
            type: 'POST',
            headers: {'X-CSRFToken': csrftoken},
            data: {valores: JSON.stringify(filas)},
            dataType: 'json'
        }).done(function (response) {
            location.href = response.url || self.comparativoUrl;
        }).fail(function (xhr) {
            $boton.prop('disabled', false);
            toastr.error((xhr.responseJSON && xhr.responseJSON.error) || 'No se pudieron guardar los valores. Intenta nuevamente.');
        });
    }
};

$(function () {
    comparativoModales.init();
});
