"""Écrans de trésorerie (lot 7) : position, comptes, remises en banque,
relevés, rapprochement ; et le refus d'un assureur. Les règles vivent dans
comptabilite/tresorerie.py et comptabilite/assurances.py."""
from datetime import date
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import assurances as tiers
from . import ecritures as moteur
from . import tresorerie as regles
from .models import Compte, CompteTresorerie, Ecriture, LigneEcriture, LigneReleve, RemiseBanque


def _exiger(user, perm):
    if not user.has_perm(perm):
        raise PermissionDenied


def _date(valeur, defaut=None):
    try:
        return date.fromisoformat(valeur)
    except (TypeError, ValueError):
        return defaut


def _montant(valeur):
    try:
        return Decimal(str(valeur or '').replace(' ', '').replace(',', '.'))
    except InvalidOperation:
        return None


@login_required(login_url='login')
def tresorerie(request):
    """Où est l'argent : solde de chaque compte de trésorerie."""
    _exiger(request.user, 'comptabilite.view_comptetresorerie')
    fin = _date(request.GET.get('date'), timezone.localdate())
    lignes = regles.position(fin)
    return render(request, 'comptabilite/tresorerie.html', {
        'fin': fin, 'lignes': lignes, 'total': sum((l['solde'] for l in lignes), Decimal('0')),
        'comptes': CompteTresorerie.objects.filter(actif=True).select_related('compte'),
    })


class CompteTresorerieForm(forms.ModelForm):
    class Meta:
        model = CompteTresorerie
        fields = ['libelle', 'type', 'compte', 'etablissement', 'numero', 'solde_initial', 'date_solde_initial', 'actif']
        widgets = {'date_solde_initial': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['compte'].queryset = Compte.objects.imputables().filter(numero__startswith='5')
        self.fields['compte'].help_text = "Compte de classe 5 (créez un sous-compte 5211, 5212… par banque si besoin)."
        for nom, champ in self.fields.items():
            if not isinstance(champ.widget, forms.CheckboxInput):
                champ.widget.attrs.setdefault('class', 'cpt-input')


@login_required(login_url='login')
def comptes_tresorerie(request, pk=None):
    _exiger(request.user, 'comptabilite.view_comptetresorerie')
    objet = get_object_or_404(CompteTresorerie, pk=pk) if pk else None
    form = CompteTresorerieForm(request.POST or None, instance=objet)
    if request.method == 'POST':
        _exiger(request.user, 'comptabilite.change_comptetresorerie' if objet else 'comptabilite.add_comptetresorerie')
        if form.is_valid():
            ct = form.save()
            messages.success(request, f"Compte de trésorerie « {ct} » enregistré.")
            return redirect('comptabilite:comptes_tresorerie')
    return render(request, 'comptabilite/comptes_tresorerie.html', {
        'form': form, 'objet': objet, 'comptes': CompteTresorerie.objects.select_related('compte'),
        'peut_modifier': request.user.has_perm('comptabilite.change_comptetresorerie'),
    })


@login_required(login_url='login')
def remises(request):
    """Espèces des caisses remises en banque ou à une autre caisse (petite
    caisse…), en deux temps comme Sage :

    1. « Sélection des règlements à remettre » : destination, date de
       remise, caisse (ou toutes), période ; OK affiche la liste ;
    2. « Règlements à remettre en banque » : une ligne par caisse et par
       jour, toutes pointées ; on dépointe ce qui ne part pas et on remet.
       Une remise par caisse.
    """
    from facturation.models import Caisse
    _exiger(request.user, 'comptabilite.view_remisebanque')
    aujourdhui = timezone.localdate()
    donnees = request.POST if request.method == 'POST' else request.GET
    caisses = list(Caisse.objects.filter(actif=True).order_by('nom'))
    caisse = next((c for c in caisses if str(c.pk) == donnees.get('caisse')), None)
    du = _date(donnees.get('du'), aujourdhui.replace(day=1))
    au = _date(donnees.get('au'), aujourdhui)
    jour = _date(donnees.get('date'), aujourdhui)
    ct = CompteTresorerie.objects.filter(pk=donnees.get('compte_tresorerie')).first()
    reference = donnees.get('reference', '').strip()
    selection = [caisse] if caisse else caisses

    if request.method == 'POST':
        _exiger(request.user, 'comptabilite.add_remisebanque')
        pointees = set(request.POST.getlist('ligne'))
        lignes = [l for l in regles.reglements_a_remettre(selection, du, au) if l['cle'] in pointees]
        if ct is None:
            messages.error(request, "Choisissez « Remis à » (la banque ou la caisse qui reçoit), puis OK.")
        elif not lignes:
            messages.error(request, "Pointez au moins un règlement à remettre.")
        else:
            par_caisse = {}
            for l in lignes:
                par_caisse.setdefault(l['caisse'], []).extend(l['paiements'])
            faites = []
            for c, paiements in par_caisse.items():
                try:
                    faites.append(regles.creer_remise(c, ct, None, jour, request.user, reference,
                                                      paiements=paiements))
                except (regles.ErreurTresorerie, moteur.ErreurCompta) as e:
                    messages.error(request, f"{c} : {e}")
            for remise in faites:
                total = f'{remise.montant:,.0f}'.replace(',', ' ')
                messages.success(request, f"Remise {remise.numero} enregistrée : {remise.caisse}, {total} F "
                                          f"remis à {ct.libelle} ; ses deux écritures sont passées dans les journaux.")
            if faites:
                return redirect('comptabilite:remises')

    # OK de la sélection (ou retour d'un refus) : la fenêtre des règlements
    # à remettre s'ouvre, toutes les lignes pointées.
    lignes = None
    if request.method == 'POST' or donnees.get('afficher'):
        if du > au:
            messages.error(request, "La période des règlements est inversée.")
        else:
            lignes = regles.reglements_a_remettre(selection, du, au)
            pointees = set(request.POST.getlist('ligne')) if request.method == 'POST' else None
            for l in lignes:
                l['pointee'] = pointees is None or l['cle'] in pointees

    soldes = {}
    for c in caisses:
        try:
            soldes[c.pk] = regles.disponible_sans_generer(c, aujourdhui)
        except moteur.ErreurCompta:
            soldes[c.pk] = None
    # Toutes les caisses, tous centres : l'assistant comptable remet sans changer de centre.
    liste = list(RemiseBanque.all_objects.select_related('caisse', 'compte_tresorerie')
                 .prefetch_related('paiements')[:200])
    origines = {e.origine: e for e in Ecriture.all_objects.select_related('journal').filter(
        origine__in=[f'remise_{c}:{r.pk}' for r in liste for c in ('sortie', 'entree')])}
    for r in liste:
        r.ecriture_sortie = origines.get(f'remise_sortie:{r.pk}')
        r.ecriture_entree = origines.get(f'remise_entree:{r.pk}')
    return render(request, 'comptabilite/remises.html', {
        'remises': liste,
        'caisses': [(c, soldes[c.pk]) for c in caisses], 'caisse': caisse, 'du': du, 'au': au,
        'jour': jour, 'ct': ct, 'reference': reference, 'lignes': lignes,
        'total_a_remettre': sum((l['montant'] for l in lignes or []), Decimal('0')),
        'comptes': (CompteTresorerie.objects.filter(actif=True, type__in=['banque', 'caisse'])
                    .select_related('compte').order_by('type', 'libelle')),
        'transit': moteur.compte('virement_interne'),
    })


@login_required(login_url='login')
def rapprochement(request, pk):
    """Relevé et écritures d'un compte de trésorerie, côte à côte, à pointer."""
    _exiger(request.user, 'comptabilite.view_lignereleve')
    ct = get_object_or_404(CompteTresorerie.objects.select_related('compte'), pk=pk)
    fin = _date(request.GET.get('date') or request.POST.get('date'), timezone.localdate())
    if request.method == 'POST':
        _exiger(request.user, 'comptabilite.change_lignereleve')
        action = request.POST.get('action')
        try:
            if action == 'importer':
                _exiger(request.user, 'comptabilite.add_lignereleve')
                fichier = request.FILES.get('fichier')
                if not fichier:
                    raise regles.ErreurTresorerie("Choisissez le fichier du relevé (CSV).")
                crees, ignorees = regles.importer_releve(ct, fichier.read(), request.user,
                                                         request.POST.get('format', 'montant'))
                messages.success(request, f"{crees} ligne(s) de relevé importée(s).")
                if ignorees:
                    messages.warning(request, f"Lignes ignorées (en-tête ou illisibles) : "
                                              f"{', '.join(str(n) for n in ignorees[:15])}.")
            elif action == 'ajouter':
                _exiger(request.user, 'comptabilite.add_lignereleve')
                jour, montant = _date(request.POST.get('ligne_date')), _montant(request.POST.get('ligne_montant'))
                libelle = request.POST.get('ligne_libelle', '').strip()
                if jour is None or not montant or not libelle:
                    raise regles.ErreurTresorerie("Date, libellé et montant (non nul) sont obligatoires.")
                LigneReleve.objects.create(compte_tresorerie=ct, date=jour, libelle=libelle[:255], montant=montant,
                                           reference=request.POST.get('ligne_reference', '')[:100],
                                           cree_par=request.user)
                messages.success(request, "Ligne de relevé ajoutée.")
            elif action == 'auto':
                n = regles.rapprochement_automatique(ct)
                messages.success(request, f"{n} ligne(s) rapprochée(s) automatiquement.")
            elif action == 'pointer':
                releve = get_object_or_404(LigneReleve, pk=request.POST.get('releve'), compte_tresorerie=ct)
                ligne = get_object_or_404(LigneEcriture, pk=request.POST.get('ecriture'))
                regles.rapprocher(releve, ligne)
                messages.success(request, "Lignes rapprochées.")
            elif action == 'defaire':
                regles.defaire(get_object_or_404(LigneReleve, pk=request.POST.get('releve'), compte_tresorerie=ct))
                messages.success(request, "Rapprochement défait.")
            elif action == 'comptabiliser':
                _exiger(request.user, 'comptabilite.add_ecriture')
                releve = get_object_or_404(LigneReleve, pk=request.POST.get('releve'), compte_tresorerie=ct)
                contrepartie = get_object_or_404(Compte, pk=request.POST.get('contrepartie'))
                regles.comptabiliser_ligne_releve(releve, contrepartie, request.user)
                messages.success(request, "Opération passée en écriture (brouillon) et rapprochée.")
        except (regles.ErreurTresorerie, moteur.ErreurCompta) as e:
            messages.error(request, str(e))
        return redirect(f"{request.path}?date={fin.isoformat()}")

    etat = regles.etat_rapprochement(ct, fin)
    try:
        frais = moteur.compte('frais_bancaires').pk
    except moteur.ErreurCompta:
        frais = None
    return render(request, 'comptabilite/rapprochement.html', {
        'ct': ct, 'fin': fin, 'etat': etat,
        'rapprochees': ct.releve.filter(ligne_ecriture__isnull=False, date__lte=fin)
                       .select_related('ligne_ecriture__ecriture').order_by('-date')[:100],
        'comptes': Compte.objects.imputables().exclude(pk=ct.compte_id), 'frais': frais,
        'peut_modifier': request.user.has_perm('comptabilite.change_lignereleve'),
    })


@login_required(login_url='login')
def rejet_assurance(request, pk):
    """Refus par l'assureur de tout ou partie de sa part sur une facture."""
    from facturation.models import Facture
    _exiger(request.user, 'comptabilite.add_rejetassurance')
    facture = get_object_or_404(Facture.objects.select_related('patient', 'assurance'), pk=pk)
    if not facture.assurance_id:
        messages.error(request, "Cette facture n'a pas de part assurance.")
        return redirect('facturation:detail', pk=facture.pk)
    if request.method == 'POST':
        try:
            rejet = tiers.rejeter(facture, _montant(request.POST.get('montant')) or Decimal('0'),
                                  request.POST.get('decision'), request.POST.get('motif', ''),
                                  _date(request.POST.get('date'), timezone.localdate()), request.user)
        except tiers.ErreurAssurance as e:
            messages.error(request, str(e))
        else:
            try:
                moteur.ecriture_rejet(rejet)
            except moteur.ErreurCompta as e:
                messages.warning(request, f"Refus enregistré, écriture non préparée : {e}")
            messages.success(request, f"Refus {rejet.numero} enregistré ({rejet.get_decision_display().lower()}).")
            return redirect('comptabilite:creances_assureur', pk=facture.assurance_id)
    return render(request, 'comptabilite/rejet_form.html', {
        'facture': facture, 'aujourdhui': timezone.localdate(),
        'rejets': facture.rejets_assurance.order_by('-date'),
    })
