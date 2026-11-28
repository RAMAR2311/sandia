"""Decoradores de control de acceso por rol.

Uso (el orden importa: ``login_required`` va primero, es decir, por encima):

    @bp.route("/usuarios")
    @login_required
    @admin_required
    def usuarios(): ...

Todos responden ``403`` cuando el rol del usuario no corresponde. El rol
``admin`` tiene acceso a todo, por lo que está incluido en cada decorador.
"""

from functools import wraps

from flask import abort
from flask_login import current_user


def rol_requerido(*roles, permiso: str = None):
    """Fábrica de decoradores: permite el acceso si el usuario es admin,
    si tiene el permiso explícito activado, o si su rol está en los roles indicados."""

    def decorador(funcion):
        @wraps(funcion)
        def envoltura(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(403)
            if current_user.es_admin:
                return funcion(*args, **kwargs)
            if permiso and hasattr(current_user, "tiene_permiso") and current_user.tiene_permiso(permiso):
                return funcion(*args, **kwargs)
            if current_user.rol in roles:
                return funcion(*args, **kwargs)
            abort(403)

        return envoltura

    return decorador


admin_required = rol_requerido("admin")
veterinario_required = rol_requerido("admin", "veterinario", permiso="historias")
clinico_required = rol_requerido("admin", "veterinario", "auxiliar", permiso="historias")
spa_required = rol_requerido("admin", "groomer", "auxiliar", "recepcion", "veterinario", permiso="spa")
caja_required = rol_requerido("admin", "cajero", "auxiliar", "recepcion", "veterinario", permiso="pos")
recepcion_required = rol_requerido("admin", "recepcion", "auxiliar", "veterinario", permiso="agenda")
agenda_spa_required = rol_requerido("admin", "recepcion", "groomer", "auxiliar", "veterinario", permiso="spa")
