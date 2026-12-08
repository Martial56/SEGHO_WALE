"""Écrans « Documents des ventes » du module Comptabilité, et sa page d'accueil."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.views import log_event

from . import ventes
from .models import JourneeCaisse, SessionCaissiere
from .vues_compta import _date, _exiger

PERM = 'comptabilite.view_ecriture'
PERM_COMPTABILISER = 'comptabilite.passer_ecritures'


@login_required(login_url='login')
def accueil(request):
    """Entrée du module Comptabilité (carte du tableau de bord) : le premier
    écran que l'utilisateur a le droit d'ouvrir."""
    for perm, route in ((PERM, 'comptabilite:documents_ventes'),
                        ('facturation.view_facture', 'comptabilite:gratuites'),
                        ('comptabilite.superviser_caisse', 'comptabilite:gratuites'),
                        ('comptabilite.view_comptetresorerie', 'comptabilite:tresorerie'),
                        ('comptabilite.view_bonsortie', 'comptabilite:bons_sortie'),
                        ('comptabilite.view_compte', 'comptabilite:plan_comptable')):
        if request.user.has_perm(perm):
            return redirect(route)
    raise PermissionDenied


@login_required(login_url='login')
def documents_ventes(request):
    from facturation.models import Caisse

    _exiger(request.user, PERM)
    aujourdhui = timezone.localdate()
    debut = _date(request.GET.get('debut'), aujourdhui.replace(day=1))
    fin = _date(request.GET.get('fin'), aujourdhui)
    caisses = list(Caisse.objects.order_by('nom'))
    caisse = next((c for c in caisses if str(c.pk) == request.GET.get('caisse')), None)
    statut = request.GET.get('statut', '')
    docs = ventes.documents(debut, fin, caisse, statut if statut in ventes.STATUTS else None)
    return render(request, 'comptabilite/documents_ventes.html', {
        'documents': docs, 'debut': debut, 'fin': fin, 'caisses': caisses, 'caisse': caisse,
        'statut': statut, 'statuts': ventes.STATUTS,
        'peut_comptabiliser': request.user.has_perm(PERM_COMPTABILISER),
    })


@login_required(login_url='login')
def document_vente(request, pk):
    _exiger(request.user, PERM)
    session = get_object_or_404(SessionCaissiere.objects.select_related('journee__caisse', 'caissiere'),
                                pk=pk, statut__in=['cloturee', 'validee'])
    doc = ventes.document(session)
    return render(request, 'comptabilite/document_vente.html', {
        'doc': doc, 'retour': request.GET.get('retour', ''),
        'peut_comptabiliser': request.user.has_perm(PERM_COMPTABILISER),
        'autres_sessions': list(session.journee.sessions.exclude(pk=session.pk).order_by('numero')
                                .values_list('numero', flat=True)),
    })


@login_required(login_url='login')
@require_POST
def comptabiliser(request):
    """Le comptable comptabilise les documents cochés : chacun emporte toute
    sa journée de caisse (une seule écriture de ventes par caisse et par jour)."""
    from .ecritures import ErreurCompta, comptabiliser_journee

    _exiger(request.user, PERM)
    _exiger(request.user, PERM_COMPTABILISER)
    suite = request.POST.get('next') or ''
    if not url_has_allowed_host_and_scheme(suite, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        suite = reverse('comptabilite:documents_ventes')
    ids = [i for i in request.POST.getlist('sessions') if i.isdigit()]
    journees = list(JourneeCaisse.objects.filter(sessions__pk__in=ids).distinct()
                    .select_related('caisse').order_by('date_journee', 'caisse__nom'))
    if not journees:
        messages.warning(request, "Cochez au moins un document à comptabiliser.")
        return redirect(suite)
    for journee in journees:
        try:
            ecritures = comptabiliser_journee(journee, request.user)
        except ErreurCompta as e:
            messages.error(request, f"{journee} : {e}")
            continue
        log_event(journee, request.user, 'Ventes de la journée comptabilisées.', type='statut',
                  module='comptabilite')
        numeros = ', '.join(journee.sessions.order_by('numero').values_list('numero', flat=True))
        messages.success(request, f"{journee} comptabilisée ({numeros}) : "
                                  f"{len(ecritures)} écriture{'s' if len(ecritures) > 1 else ''} validée"
                                  f"{'s' if len(ecritures) > 1 else ''}.")
    return redirect(suite)
