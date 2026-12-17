"""Qué solicitudes puede ver cada usuario.

Con el permiso «Ver las solicitudes de todos los usuarios» (Administrador y los roles que ya existían) se ve todo. Sin él
(p. ej. un rol «Cotizador») solo lo suyo: los vehículos cuyo `responsable` es el usuario. El límite va SIEMPRE en el servidor:
toda vista, herramienta de Aslani, notificación o indicador que lea vehículos, cotizaciones, correos o pólizas pasa por
`limitar`. Esconder un botón no basta: el número de la solicitud se puede cambiar en la dirección.

Una placa o una cédula que ya trabaja otro no se puede registrar ni consultar: se responde `OCUPADA_*`, sin datos del cliente.
El administrador puede pasarla con «Cambiar responsable».
"""
from core.policies.models import Cotizacion, Vehiculo

VER_TODAS = 'policies.view_todas_solicitudes'
CAMBIAR_RESPONSABLE = 'policies.change_responsable'
OCUPADA_PLACA = 'Esta placa ya la está trabajando otro asesor. Habla con el administrador.'
OCUPADA_CLIENTE = 'Este cliente ya lo está trabajando otro asesor. Habla con el administrador.'


def ve_todas(usuario):
    return usuario.has_perm(VER_TODAS)


def limitar(qs, usuario, campo='vehiculo__responsable'):
    """`qs` con solo lo que el usuario puede ver. `campo`: la ruta al responsable («responsable» si `qs` es de Vehiculo)."""
    if ve_todas(usuario):
        return qs
    return qs.filter(**{'responsable' if qs.model is Vehiculo else campo: usuario})


def puede_ver(usuario, vehiculo):
    return ve_todas(usuario) or vehiculo.responsable_id == usuario.pk


def cliente_de_otro(usuario, cliente):
    """True si al cliente ya lo trabaja alguien más y este usuario no: tiene vehículos o cotizaciones y ninguno es suyo."""
    if cliente is None or ve_todas(usuario):
        return False
    vehiculos, cotizaciones = Vehiculo.objects.filter(tomador=cliente), Cotizacion.objects.filter(tomador=cliente)
    if vehiculos.filter(responsable=usuario).exists() or cotizaciones.filter(asesor=usuario).exists():
        return False
    return vehiculos.exists() or cotizaciones.exists()
