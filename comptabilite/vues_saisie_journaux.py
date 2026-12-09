"""Écran « Saisie des journaux » (Sage 100) : la liste journal × mois, puis le
journal d'un mois, où l'on consulte et saisit. Les règles vivent dans
comptabilite/saisie_journaux.py et comptabilite/ecritures.py."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import ecritures as moteur
from . import saisie_journaux as regles
from .models import Compte, Convention, Exercice, Journal, Tiers
from .vues_compta import _date, _exiger, lignes_ecriture, lignes_postees


@login_required(login_url='login')
def saisie_journaux(request):
    _exiger(request.user, 'comptabilite.view_ecriture')
    aujourdhui = timezone.localdate()
    exercice = (Exercice.objects.filter(pk=request.GET.get('exercice')).first()
                if request.GET.get('exercice', '').isdigit() else None) \
        or Exercice.objects.filter(date_debut__lte=aujourdhui, date_fin__gte=aujourdhui).first() \
        or Exercice.objects.order_by('-date_debut').first()
    code = request.GET.get('journal', '')
    mouvementes = request.GET.get('mouvementes') == '1'
    filtre = request.GET.get('etat', '')
    lignes = regles.periodes(exercice, code or None, mouvementes, filtre) if exercice else []
    return render(request, 'comptabilite/saisie_journaux.html', {
        'exercice': exercice, 'exercices': Exercice.objects.order_by('-date_debut'),
        'journaux': Journal.objects.filter(actif=True).order_by('code'), 'code': code,
        'mouvementes': mouvementes, 'lignes': lignes, 'etats': regles.ETATS,
        'filtre': filtre, 'filtres': [(k, v[0]) for k, v in regles.FILTRES.items()],
        'mois_courant': aujourdhui.replace(day=1),
    })


@login_required(login_url='login')
def journal_mois(request, pk, annee, mois):
    """Le journal d'un mois : ses écritures, ses totaux, et la saisie."""
    _exiger(request.user, 'comptabilite.view_ecriture')
    journal = get_object_or_404(Journal, pk=pk)
    try:
        debut = date(annee, mois, 1)
    except ValueError:
        raise Http404
    fin = regles.fin_du_mois(debut)
    exercice = Exercice.objects.filter(date_debut__lte=debut, date_fin__gte=debut).first()
    peut_passer = request.user.has_perm('comptabilite.passer_ecritures')
    aujourdhui = timezone.localdate()
    lignes_saisies, post = [], {}

    if request.method == 'POST':
        _exiger(request.user, 'comptabilite.add_ecriture')
        post = request.POST
        lignes_saisies = lignes_postees(request.POST)
        # Comme Sage, une ligne peut porter son propre libellé (vide = celui de l'écriture).
        for n, ligne in enumerate(lignes_saisies):
            ligne['libelle'] = request.POST.get(f'libelle_{n}', '').strip()
        try:
            # Comme Sage : on tape le jour, le mois est celui du journal.
            numero_jour = request.POST.get('jour', '').strip()
            if numero_jour.isdigit():
                jour = debut.replace(day=int(numero_jour)) if 1 <= int(numero_jour) <= fin.day else None
            else:
                jour = _date(request.POST.get('date'), None)
            if jour is None or not debut <= jour <= fin:
                raise moteur.ErreurCompta(f"La date doit tomber en {debut:%m/%Y}, le mois de ce journal.")
            libelle = request.POST.get('libelle', '').strip()
            if not libelle:
                raise moteur.ErreurCompta("Indiquez le libellé de l'écriture.")
            lignes = lignes_ecriture(lignes_saisies)
            regles.controler_caisses(lignes, jour)     # une caisse ne passe jamais en négatif
            ecriture = moteur.creer_ecriture(journal, jour, libelle, lignes,
                                             piece=request.POST.get('piece', '').strip(), par=request.user,
                                             numero_facture=request.POST.get('numero_facture', '').strip())
            if peut_passer and request.POST.get('action') == 'valider':
                moteur.valider([ecriture], request.user)
        except moteur.ErreurCompta as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"Écriture « {ecriture.libelle} » enregistrée"
                                      + (f" et validée : {ecriture.reference}." if ecriture.statut == 'validee'
                                         else " en brouillon."))
            return redirect(f"{request.path}#e{ecriture.pk}")

    contenu = regles.journal_du_mois(journal, debut)
    saisie_ouverte = (contenu['cloture'] is None and exercice is not None and exercice.statut == 'ouvert'
                      and journal.actif and request.user.has_perm('comptabilite.add_ecriture'))
    precedent, suivant = regles.mois_voisin(debut, -1), regles.mois_voisin(debut, 1)
    compte = contenu['compte']
    caisse = compte is not None and regles.est_caisse(compte)
    # Journal d'une caisse : ce qu'elle contient, pour l'alerte de caisse négative.
    disponible_fin = regles.disponible_caisse(compte, fin) if caisse else None
    comptes = Compte.objects.imputables()
    plan_tiers = Tiers.objects.filter(actif=True).select_related('compte_collectif')
    # Lignes déjà tapées d'une écriture refusée : la saisie les reprend telles quelles.
    encours = [{'jour': post.get('jour', ''), 'facture': post.get('numero_facture', ''),
                'piece': post.get('piece', ''), 'libelle': l['libelle'] or post.get('libelle', ''),
                'compte': l['compte'].split(' ')[0], 'tiers': l['tiers'], 'convention': l['convention'],
                'debit': l['debit'], 'credit': l['credit']}
               for l in lignes_saisies if l['compte'] or l['debit'] or l['credit']]
    return render(request, 'comptabilite/journal_mois.html', {
        'journal': journal, 'mois': debut, 'fin': fin, 'exercice': exercice, **contenu,
        'precedent': precedent, 'suivant': suivant,
        'saisie_ouverte': saisie_ouverte, 'peut_passer': peut_passer,
        'jour_defaut': min(max(aujourdhui, debut), fin).day,
        'comptes': comptes, 'plan_tiers': plan_tiers,
        'conventions': Convention.objects.filter(statut='active'),
        # Pour la saisie au clavier : intitulé d'un numéro de compte, compte collectif d'un tiers.
        'comptes_js': {c.numero: c.intitule for c in comptes} if saisie_ouverte else {},
        'tiers_js': ({t.numero: [t.intitule, t.compte_collectif.numero if t.compte_collectif else '']
                      for t in plan_tiers} if saisie_ouverte else {}),
        'encours': encours,
        'caisse_negative': disponible_fin if caisse and disponible_fin < 0 else None,
        'disponibles': regles.disponibles_du_mois(compte, debut, fin) if caisse and saisie_ouverte else {},
    })
