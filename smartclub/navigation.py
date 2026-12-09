"""
Revenir sur la page d'ou l'on vient apres une action.

Supprimer un membre en page 3 d'une liste filtree renvoyait en page 1, sans
les filtres : l'equipe devait tout refaire pour retrouver ou elle en etait.

La regle est volontairement etroite : on ne revient sur l'adresse d'origine
que si c'est *la meme page* que celle prevue (meme chemin), et on n'en garde
que les parametres (page, recherche, filtres, tri). Une action lancee depuis
une autre page - une fiche detail, par exemple, qui n'existe peut-etre plus -
retombe sur la destination prevue, comme avant.
"""

from urllib.parse import urlsplit

from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


def adresse_de_retour(request, viewname, *args, **kwargs):
    """L'adresse de ``viewname``, avec les parametres de la page d'origine."""
    cible = reverse(viewname, args=args, kwargs=kwargs)

    origine = (
        request.POST.get("next")
        or request.GET.get("next")
        or request.META.get("HTTP_REFERER")
        or ""
    )
    if not origine or not url_has_allowed_host_and_scheme(
        origine,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return cible

    morceaux = urlsplit(origine)
    if morceaux.path != cible or not morceaux.query:
        return cible
    return f"{cible}?{morceaux.query}"


def rester_sur_la_page(request, viewname, *args, **kwargs):
    """``redirect(viewname)``, sans perdre la page ni les filtres en cours."""
    return redirect(adresse_de_retour(request, viewname, *args, **kwargs))
