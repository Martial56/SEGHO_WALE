from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.core.exceptions import PermissionDenied
from django.contrib import messages
from django.db import transaction
from django.db.models import Q, F, Sum, Count
from django.utils import timezone
from django.core.paginator import Paginator
import datetime

from .models import (
    StockPharmacie, MouvementPharmacie, LotPharmacie,
    DispensationOrdonnance, LigneDispensation, PHARMACIES_WALE, PHARMACIE_CENTRE_CODE,
    VentePharmacie, LigneVente,
    InventairePharmacie, LigneInventairePharmacie, SortieLot,
)
from .lots import (
    decrementer_lots, incrementer_lot, patient_de_ordonnance,
    restituer_sorties, sortir_et_tracer,
)
from stock.models import Produit, DemandePharmacie, LigneDemande, UniteMesure
from consultations.models import Ordonnance

PHARMACIES_DICT = dict(PHARMACIES_WALE)

# Ces trois vérifications s'appuient sur les permissions Django standard
# (voir pharmacie.models.PharmaciePermissions) : assignables directement à un
# utilisateur via l'onglet « Permissions de l'utilisateur » de l'admin, ou à
# un groupe si on préfère grouper — User.has_perm() couvre les deux et
# autorise déjà automatiquement le superuser.


def can_view_rapport_financier(user):
    return user.has_perm('pharmacie.voir_rapport_financier_pharmacie')


def can_valider_vente(user):
    return user.has_perm('pharmacie.valider_vente_pharmacie')


def can_manage_pharmacie(user):
    return user.has_perm('pharmacie.gerer_stock_pharmacie')


def _stock_entierement_perime(produit, pharmacie):
    """True si le produit est suivi par lots DANS CETTE PHARMACIE mais
    qu'aucun n'est à la fois en stock et non périmé — sert à bloquer une
    vente/dispensation sur un stock 100% périmé au lieu de se fier au seul
    badge visuel informatif. Un produit non suivi par lots (aucun
    LotPharmacie — ex. stock initial importé sans détail de lot, ou retour
    manuel) n'est jamais bloqué ici.

    Regarde bien les lots de la pharmacie (LotPharmacie), pas ceux du stock
    central (stock.LotProduit) : un lot central peut périmer après avoir été
    entièrement expédié vers les pharmacies (faux blocage), ou le central
    peut recevoir un lot frais du même produit pendant qu'un vieux lot
    périmé est encore en rayon ici (vente autorisée à tort)."""
    lots = list(LotPharmacie.objects.filter(produit=produit, pharmacie=pharmacie))
    if not lots:
        return False
    return not any(l.quantite_actuelle > 0 and not l.est_perime for l in lots)


def _decrementer_lots_pharmacie(produit, pharmacie, qte):
    """Décompte FEFO sans traçabilité patient — réservé aux sorties qui ne
    vont à personne (écart d'inventaire). Les sorties vers un patient passent
    par `lots.sortir_et_tracer`. Voir `pharmacie/lots.py`."""
    decrementer_lots(produit, pharmacie, qte)


def _incrementer_lot_pharmacie(produit, pharmacie, qte, numero_lot, date_peremption=None):
    """Voir `lots.incrementer_lot`."""
    incrementer_lot(produit, pharmacie, qte, numero_lot, date_peremption)


def _lignes_ordonnances_payees(pharmacie, date_debut, date_fin):
    """Lignes de facture issues d'une ordonnance dispensée par cette
    pharmacie et réglées dans la période, attribuées au jour où la facture a
    été intégralement payée (date du dernier paiement enregistré dessus).

    `pharmacie_dispenser` exige que la facture soit déjà au statut « payée »
    avant toute dispensation — jamais de paiement partiel à proratiser ici."""
    from django.db.models import Max

    from facturation.models import LigneFacture

    ordonnances_ids = DispensationOrdonnance.objects.filter(
        pharmacie=pharmacie
    ).values_list('ordonnance_id', flat=True)

    return LigneFacture.objects.filter(
        ligne_ordonnance__ordonnance_id__in=ordonnances_ids,
        facture__statut='payee',
    ).select_related('facture', 'produit').annotate(
        date_reglement=Max('facture__paiements__date_paiement')
    ).filter(date_reglement__date__range=(date_debut, date_fin))


def _recette_ordonnances(pharmacie, date_debut, date_fin):
    """Total payé des lignes de facture issues d'une ordonnance dispensée par
    cette pharmacie dans la période (voir `_lignes_ordonnances_payees`).

    Sans ce calcul, la « Recette » ne comptait que les ventes au comptoir :
    la part prescrite sur ordonnance, pourtant bien réglée en caisse,
    disparaissait des rapports financiers de la pharmacie."""
    from decimal import Decimal
    lignes = _lignes_ordonnances_payees(pharmacie, date_debut, date_fin)
    return sum((l.montant_ligne for l in lignes), Decimal('0'))


def _centre_de_pharmacie(pharmacie):
    """Centre (app centres) dont dépend cette pharmacie, ou None si la
    pharmacie n'est rattachée à aucun centre connu."""
    from centres.models import Centre
    centre_code = PHARMACIE_CENTRE_CODE.get(pharmacie)
    return Centre.objects.filter(code=centre_code).first() if centre_code else None


def peut_acceder_pharmacie(request, pharmacie):
    """Un utilisateur ne peut accéder qu'à la pharmacie de son centre
    actuellement ACTIF (le superuser voit tout).

    On se base sur `request.centre` (centre_actif — voir core.middleware) et
    non sur l'ensemble des centres autorisés (UserProfile.peut_acceder) : un
    membre de plusieurs centres (ex. médecin intervenant dans les deux) doit
    changer son centre actif (centres.views.changer_centre) pour basculer
    d'une pharmacie à l'autre, exactement comme pour les autres données
    cloisonnées par centre (voir centres.models.CentreManager)."""
    if request.user.is_superuser:
        return True
    centre = _centre_de_pharmacie(pharmacie)
    if centre is None:
        # Rattachement centre introuvable (code Centre renommé/supprimé) :
        # on refuse plutôt que d'ouvrir l'accès en grand — le cloisonnement
        # par site est une protection de sécurité, pas un simple confort.
        return False
    return getattr(request, 'centre', None) == centre


def get_pharmacie_or_404(request, pharmacie):
    if pharmacie not in PHARMACIES_DICT:
        from django.http import Http404
        raise Http404
    if not peut_acceder_pharmacie(request, pharmacie):
        raise PermissionDenied("Vous n'avez pas accès à cette pharmacie.")
    return pharmacie


def _ordonnances_du_centre(pharmacie):
    """Ordonnances dont le patient dépend du centre de cette pharmacie —
    évite qu'une ordonnance prescrite dans un centre n'apparaisse dans la
    liste à dispenser d'une pharmacie d'un autre centre."""
    from consultations.models import Ordonnance
    centre = _centre_de_pharmacie(pharmacie)
    if centre is None:
        # Même logique de repli fermé que peut_acceder_pharmacie ci-dessus.
        return Ordonnance.objects.none()
    return Ordonnance.objects.filter(
        Q(consultation__patient__centre=centre) | Q(patient__centre=centre)
    )


@login_required(login_url='login')
def pharmacie_accueil(request):
    pharmacies_data = []
    for code, label in PHARMACIES_WALE:
        ruptures = StockPharmacie.objects.filter(pharmacie=code, quantite__lte=0).count()
        alertes  = StockPharmacie.objects.filter(
            pharmacie=code, quantite__gt=0, quantite__lte=F('produit__stock_alerte')
        ).count()
        total   = StockPharmacie.objects.filter(pharmacie=code).count()
        attente = _ordonnances_du_centre(code).filter(statut__in=Ordonnance.STATUTS_A_SERVIR).count()
        pharmacies_data.append({
            'code':        code,
            'label':       label,
            'total':       total,
            'ruptures':    ruptures,
            'alertes':     alertes,
            'attente':     attente,
            'accessible':  peut_acceder_pharmacie(request, code),
        })
    return render(request, 'pharmacie/accueil.html', {
        'pharmacies_data': pharmacies_data,
    })


@login_required(login_url='login')
def pharmacie_dashboard(request, pharmacie):
    import calendar
    from decimal import Decimal
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    stock_items = StockPharmacie.objects.filter(pharmacie=pharmacie).select_related('produit')

    from django.db.models import Sum, Count

    stock_stats = stock_items.aggregate(
        total_refs=Count('id'),
        ruptures=Count('id', filter=Q(quantite__lte=0)),
        alertes=Count('id', filter=Q(quantite__gt=0, quantite__lte=F('produit__stock_alerte'))),
    )
    stats = stock_stats

    valeur_stock = stock_items.aggregate(
        v=Sum(F('quantite') * F('produit__prix_achat'))
    )['v'] or 0

    seuil_peremption = today + datetime.timedelta(days=90)
    peremptions_proches = LotPharmacie.objects.filter(
        pharmacie=pharmacie, quantite_actuelle__gt=0,
        date_peremption__isnull=False, date_peremption__lte=seuil_peremption,
    ).count()

    month_start = today.replace(day=1)
    ca_data = VentePharmacie.objects.filter(
        pharmacie=pharmacie, date_vente__date__gte=month_start,
    ).aggregate(ca=Sum('montant_net'), nb=Count('id'))
    ca_comptoir_mois = ca_data['ca'] or 0
    nb_ventes_mois = ca_data['nb'] or 0
    ca_ordonnances_mois = _recette_ordonnances(pharmacie, month_start, today)
    ca_mois = ca_comptoir_mois + ca_ordonnances_mois

    ventes_par_mode = list(VentePharmacie.objects.filter(
        pharmacie=pharmacie, date_vente__date__gte=month_start,
    ).values('mode_paiement').annotate(total=Sum('montant_net'), nb=Count('id')).order_by('-total'))

    top_produits = list(LigneVente.objects.filter(
        vente__pharmacie=pharmacie, vente__date_vente__date__gte=month_start,
    ).values('produit__nom', 'produit__code').annotate(
        qte=Sum('quantite'), ca=Sum('montant')
    ).order_by('-qte')[:5])

    ordonnances_attente = _ordonnances_du_centre(pharmacie).filter(
        statut__in=Ordonnance.STATUTS_A_SERVIR
    ).select_related('consultation__patient', 'consultation__medecin').order_by('-date_emission')[:8]

    derniers_mvts = MouvementPharmacie.objects.filter(
        pharmacie=pharmacie
    ).select_related('produit').order_by('-date')[:8]

    stock_critique = stock_items.filter(
        quantite__lte=F('produit__stock_alerte')
    ).order_by('quantite')[:8]

    demandes_en_attente = DemandePharmacie.objects.filter(
        pharmacie=pharmacie, statut='en_attente'
    ).count()

    # Évolution du CA sur les 6 derniers mois (comptoir + ordonnances), pour
    # situer le mois en cours plutôt que de le montrer seul et hors contexte.
    MOIS_ABBR = ['', 'Jan', 'Fév', 'Mar', 'Avr', 'Mai', 'Juin',
                 'Juil', 'Août', 'Sep', 'Oct', 'Nov', 'Déc']
    mois_labels, serie_comptoir, serie_ordonnances = [], [], []
    for i in range(5, -1, -1):
        y, m = today.year, today.month - i
        while m <= 0:
            m += 12
            y -= 1
        debut_mois = datetime.date(y, m, 1)
        fin_mois = datetime.date(y, m, calendar.monthrange(y, m)[1])
        if fin_mois > today:
            fin_mois = today
        comptoir = VentePharmacie.objects.filter(
            pharmacie=pharmacie, date_vente__date__gte=debut_mois, date_vente__date__lte=fin_mois,
        ).aggregate(ca=Sum('montant_net'))['ca'] or Decimal('0')
        ordonnances = _recette_ordonnances(pharmacie, debut_mois, fin_mois)
        mois_labels.append(f"{MOIS_ABBR[m]} {y}")
        serie_comptoir.append(float(comptoir))
        serie_ordonnances.append(float(ordonnances))

    chart_evolution_ca = {'labels': mois_labels, 'comptoir': serie_comptoir, 'ordonnances': serie_ordonnances}
    chart_top_produits = {
        'labels': [p['produit__nom'] for p in top_produits],
        'data':   [float(p['qte'] or 0) for p in top_produits],
    }
    chart_ventes_mode = {
        'labels': [(vm['mode_paiement'] or 'Non spécifié').capitalize() for vm in ventes_par_mode],
        'data':   [float(vm['total'] or 0) for vm in ventes_par_mode],
    }

    return render(request, 'pharmacie/dashboard.html', {
        'pharmacie':           pharmacie,
        'label':               label,
        'stats':               stats,
        'can_view_finances':   can_view_rapport_financier(request.user),
        'ca_mois':             ca_mois,
        'ca_comptoir_mois':    ca_comptoir_mois,
        'ca_ordonnances_mois': ca_ordonnances_mois,
        'nb_ventes_mois':      nb_ventes_mois,
        'ventes_par_mode':     ventes_par_mode,
        'top_produits':        top_produits,
        'ordonnances_attente': ordonnances_attente,
        'derniers_mvts':       derniers_mvts,
        'stock_critique':      stock_critique,
        'demandes_en_attente': demandes_en_attente,
        'valeur_stock':        valeur_stock,
        'peremptions_proches': peremptions_proches,
        'chart_evolution_ca':  chart_evolution_ca,
        'chart_top_produits':  chart_top_produits,
        'chart_ventes_mode':   chart_ventes_mode,
        'today':               today,
    })


@login_required(login_url='login')
def pharmacie_stock(request, pharmacie):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    qs          = StockPharmacie.objects.filter(pharmacie=pharmacie).select_related('produit', 'produit__categorie')
    q           = request.GET.get('q', '').strip()
    statut      = request.GET.get('statut', '')
    type_filtre = request.GET.get('type', '')

    if q:
        qs = qs.filter(Q(produit__nom__icontains=q) | Q(produit__code__icontains=q))
    if statut == 'rupture':
        qs = qs.filter(quantite__lte=0)
    elif statut == 'alerte':
        qs = qs.filter(quantite__gt=0, quantite__lte=F('produit__stock_alerte'))
    elif statut == 'ok':
        qs = qs.filter(quantite__gt=F('produit__stock_alerte'))
    if type_filtre:
        qs = qs.filter(produit__type=type_filtre)

    qs = qs.order_by('produit__type', 'produit__nom')
    paginator = Paginator(qs, 30)
    page_obj  = paginator.get_page(request.GET.get('page'))

    lots_par_produit = {}
    for lot in LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=[it.produit_id for it in page_obj], quantite_actuelle__gt=0
    ):
        lots_par_produit.setdefault(lot.produit_id, []).append(lot)
    for item in page_obj:
        item.lots_disponibles = lots_par_produit.get(item.produit_id, [])

    stats = StockPharmacie.objects.filter(pharmacie=pharmacie).aggregate(
        total=Count('id'),
        ruptures=Count('id', filter=Q(quantite__lte=0)),
        alertes=Count('id', filter=Q(quantite__gt=0, quantite__lte=F('produit__stock_alerte'))),
    )

    return render(request, 'pharmacie/stock.html', {
        'pharmacie': pharmacie, 'label': label,
        'page_obj':  page_obj, 'stats': stats,
        'q': q, 'statut': statut, 'type_filtre': type_filtre,
        'can_manage': can_manage_pharmacie(request.user),
    })


def _type_produit_import(val):
    """Devine le type de produit (medicament/consommable/equipement) à partir
    d'une valeur de fichier importé — accepte la valeur brute ('medicament')
    ou le libellé affiché ('Médicament', 'Consommable médical'...)."""
    v = (val or '').strip().lower()
    if v in ('medicament', 'consommable', 'equipement'):
        return v
    if 'consommable' in v:
        return 'consommable'
    if 'quipement' in v or 'materiel' in v or 'matériel' in v:
        return 'equipement'
    return 'medicament'


@login_required(login_url='login')
def pharmacie_import_stock_initial(request, pharmacie):
    """Import en masse du stock de départ d'une pharmacie (ouverture, ou
    rattrapage d'un stock jamais saisi) — fichier CSV/XLSX/JSON. Une ligne
    dont le produit existe déjà dans le catalogue (par code, ou par nom si
    le fichier vient d'une autre nomenclature) alimente juste son stock ;
    une ligne dont le produit n'existe pas encore CRÉE ce produit dans le
    catalogue (en conservant son code d'origine s'il est libre) puis lui
    donne son stock initial — pour ne pas obliger l'utilisateur à créer
    chaque produit un par un avant de pouvoir importer. Chaque ligne
    importée est tracée comme un mouvement « Stock initial », jamais une
    écriture directe sur StockPharmacie, pour rester cohérent avec le reste
    du module (dotations, ventes...) qui passe toujours par un
    MouvementPharmacie."""
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied

    if request.method == 'POST':
        from services.views import _parse_upload, _s
        upload = request.FILES.get('fichier')
        if not upload:
            messages.error(request, 'Aucun fichier sélectionné.')
            return redirect('pharmacie_import_stock_initial', pharmacie=pharmacie)

        data, err = _parse_upload(upload)
        if err:
            messages.error(request, err)
            return redirect('pharmacie_import_stock_initial', pharmacie=pharmacie)

        importes, crees, ignores, erreurs = 0, 0, 0, []
        with transaction.atomic():
            for i, row in enumerate(data, start=2):  # ligne 1 = en-têtes
                code = _s(row.get('code') or row.get('Code') or row.get('code_produit'))
                nom  = _s(row.get('nom_produit') or row.get('nom') or row.get('Nom') or row.get('Nom produit'))
                qte_brute = row.get('quantite') if row.get('quantite') is not None else row.get('Quantité')
                if not code and not nom:
                    continue
                try:
                    quantite = float(str(qte_brute).replace(',', '.').strip())
                except (TypeError, ValueError):
                    erreurs.append(f"Ligne {i} : quantité invalide pour « {code or nom} ».")
                    continue
                if quantite <= 0:
                    ignores += 1
                    continue

                # Le code du fichier importé peut venir d'une nomenclature
                # externe (ancien registre papier, etc.) qui ne correspond
                # pas au code auto-généré par l'application : on retombe
                # alors sur une recherche par nom exact (insensible à la
                # casse) pour retrouver le produit du catalogue.
                produit = Produit.objects.filter(code=code).first() if code else None
                if not produit and nom:
                    candidats = list(Produit.objects.filter(nom__iexact=nom)[:2])
                    if len(candidats) == 1:
                        produit = candidats[0]
                    elif len(candidats) > 1:
                        erreurs.append(f"Ligne {i} : plusieurs produits s'appellent « {nom} », impossible de choisir — utilisez le code.")
                        continue

                if not produit:
                    # Produit inconnu du catalogue : import initial, donc on
                    # le crée plutôt que de rejeter la ligne — l'utilisateur
                    # ne doit pas avoir à créer chaque produit un par un
                    # avant de pouvoir importer son stock de départ.
                    if not nom:
                        erreurs.append(f"Ligne {i} : nom du produit manquant pour créer « {code} ».")
                        continue
                    type_brut  = _s(row.get('type') or row.get('Type'))
                    unite_brut = _s(row.get('unite') or row.get('Unité') or row.get('unite_mesure'))
                    unite_obj = UniteMesure.objects.filter(nom__iexact=unite_brut).first() if unite_brut else None
                    produit = Produit(
                        code=code or '',  # vide -> code auto-généré par Produit.save()
                        nom=nom,
                        type=_type_produit_import(type_brut),
                        unite_mesure=unite_obj,
                    )
                    produit.save()
                    crees += 1

                sp, _created = StockPharmacie.objects.select_for_update().get_or_create(
                    pharmacie=pharmacie, produit=produit, defaults={'quantite': 0}
                )
                avant = float(sp.quantite)
                apres = avant + quantite
                MouvementPharmacie.objects.create(
                    pharmacie=pharmacie, produit=produit,
                    type='initial', quantite=quantite,
                    stock_avant=avant, stock_apres=apres,
                    reference=upload.name,
                    notes='Import du stock initial',
                    cree_par=request.user,
                )
                sp.quantite = apres
                sp.save(update_fields=['quantite'])
                _incrementer_lot_pharmacie(produit, pharmacie, quantite, numero_lot='STOCK-INITIAL')
                importes += 1

        if importes:
            messages.success(request, f'{importes} produit(s) importé(s) dans le stock initial de {label}.')
        if crees:
            messages.info(request, f'{crees} nouveau(x) produit(s) créé(s) dans le catalogue au passage.')
        if ignores:
            messages.warning(request, f'{ignores} ligne(s) ignorée(s) (quantité nulle ou vide).')
        for e in erreurs[:10]:
            messages.error(request, e)
        return redirect('pharmacie_stock', pharmacie=pharmacie)

    return render(request, 'pharmacie/import_stock_initial.html', {
        'pharmacie': pharmacie, 'label': label,
    })


@login_required(login_url='login')
def pharmacie_import_stock_initial_modele(request, pharmacie):
    """Modèle Excel téléchargeable pour l'import du stock initial — colonnes
    dans l'ordre attendu, plus un rappel des codes produits existants."""
    get_pharmacie_or_404(request, pharmacie)
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied

    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from django.http import HttpResponse

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Stock initial'
    # Mêmes colonnes que le tableau "Produits en stock" (pharmacie/stock.html) :
    # Code, Nom produit, Type, Qté en stock, Unité, N° Lot(s) — pré-rempli
    # avec le catalogue actif pour qu'il ne reste plus qu'à saisir les
    # quantités.
    ws.append(['code', 'nom_produit', 'type', 'quantite', 'unite', 'numero_lot'])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='2E7D32')
    ws.column_dimensions['A'].width = 20
    ws.column_dimensions['B'].width = 40
    ws.column_dimensions['C'].width = 20
    ws.column_dimensions['D'].width = 14
    ws.column_dimensions['E'].width = 16
    ws.column_dimensions['F'].width = 24
    ws.freeze_panes = 'A2'

    produits = (Produit.objects.filter(actif=True)
                .select_related('unite_mesure')
                .prefetch_related('lots')
                .order_by('type', 'nom'))
    for produit in produits:
        lots = ', '.join(l.numero_lot for l in produit.lots.all())
        ws.append([
            produit.code, produit.nom, produit.get_type_display(),
            0, produit.unite_mesure.nom if produit.unite_mesure else '', lots,
        ])

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="modele_stock_initial.xlsx"'
    wb.save(response)
    return response


@login_required(login_url='login')
def pharmacie_ordonnances(request, pharmacie):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    today = timezone.now().date()
    date_str = request.GET.get('date', str(today))
    try:
        selected_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
    except Exception:
        selected_date = today

    statut_filtre = request.GET.get('statut', '')
    q             = request.GET.get('q', '').strip()

    qs = _ordonnances_du_centre(pharmacie).filter(
        date_emission__date=selected_date
    ).select_related(
        'consultation__patient', 'consultation__medecin', 'patient', 'medecin', 'dispensation'
    ).prefetch_related('lignes__produit').order_by('-date_emission')

    # « En attente » (?statut=emise) : tout ce qui reste à servir, y compris
    # l'ordonnance déjà facturée — c'est précisément celle que le patient
    # vient retirer après la caisse.
    if statut_filtre == 'emise':
        qs = qs.filter(statut__in=Ordonnance.STATUTS_A_SERVIR)
    elif statut_filtre:
        qs = qs.filter(statut=statut_filtre)
    if q:
        qs = qs.filter(
            Q(consultation__patient__nom__icontains=q) |
            Q(consultation__patient__prenoms__icontains=q) |
            Q(numero__icontains=q)
        )

    paginator = Paginator(qs, 25)
    page_obj  = paginator.get_page(request.GET.get('page'))
    _poser_etat_de_facturation(page_obj.object_list)

    ords_jour = _ordonnances_du_centre(pharmacie).filter(date_emission__date=selected_date)
    stats = ords_jour.aggregate(
        total=Count('id'),
        en_attente=Count('id', filter=Q(statut__in=Ordonnance.STATUTS_A_SERVIR)),
        servies=Count('id', filter=Q(dispensation__pharmacie=pharmacie)),
    )

    lignes_pharmacie = LigneDispensation.objects.filter(
        dispensation__ordonnance__date_emission__date=selected_date,
        dispensation__pharmacie=pharmacie,
    ).select_related('produit')

    meds_servis = list(
        lignes_pharmacie.filter(quantite_dispensee__gt=0)
        .values('produit__nom', 'medicament_libre')
        .annotate(qte_totale=Sum('quantite_dispensee'), nb_ordonnances=Count('dispensation', distinct=True))
        .order_by('-qte_totale')
    )
    meds_ailleurs = list(
        lignes_pharmacie.filter(achete_ailleurs=True)
        .values('produit__nom', 'medicament_libre')
        .annotate(nb_ordonnances=Count('dispensation', distinct=True))
        .order_by('-nb_ordonnances')
    )
    stats['nb_meds_servis']   = sum(m['nb_ordonnances'] for m in meds_servis)
    stats['nb_meds_ailleurs'] = sum(m['nb_ordonnances'] for m in meds_ailleurs)

    return render(request, 'pharmacie/ordonnance/ordonnance_jour.html', {
        'pharmacie':      pharmacie, 'label': label,
        'page_obj':       page_obj,
        'statut_filtre':  statut_filtre,
        'q':              q,
        'stats':          stats,
        'selected_date':  selected_date,
        'today':          today,
        'meds_servis':    meds_servis,
        'meds_ailleurs':  meds_ailleurs,
    })


def _poser_etat_de_facturation(ordonnances):
    """Dit, pour chaque ordonnance affichée, ce qui sera réellement servi.

    La liste montrait les lignes prescrites, toutes. Le pharmacien y lisait
    trois médicaments, cliquait « Servir », et n'en trouvait que deux — celui
    que le patient avait fait retirer à la caisse ayant disparu en chemin, sans
    que rien ne l'annonce. Et depuis que la dispensation exige une facture
    réglée, le bouton pouvait rebondir sans qu'on sache pourquoi avant d'avoir
    cliqué.

    On pose donc sur chaque ordonnance son état (`servable`, `motif_blocage`)
    et sur chacune de ses lignes le drapeau `non_payee`. Deux requêtes pour
    toute la page, quel que soit le nombre d'ordonnances.
    """
    from facturation.models import Facture, LigneFacture

    ordonnances = list(ordonnances)
    if not ordonnances:
        return

    factures = {}
    for facture in (Facture.all_objects
                    .filter(ordonnance__in=ordonnances)
                    .exclude(statut='annulee').order_by('pk')):
        factures[facture.ordonnance_id] = facture

    payees = set(
        LigneFacture.objects
        .filter(facture__in=factures.values(), ligne_ordonnance__isnull=False)
        .values_list('ligne_ordonnance_id', flat=True))

    for ordonnance in ordonnances:
        facture = factures.get(ordonnance.pk)
        ordonnance.facture = facture
        if facture is None:
            ordonnance.servable = False
            ordonnance.motif_blocage = 'À facturer'
        elif facture.statut != 'payee':
            ordonnance.servable = False
            ordonnance.motif_blocage = 'Facture non réglée'
        else:
            ordonnance.servable = True
            ordonnance.motif_blocage = ''
        # Sans facture, aucune ligne n'est « non payée » : elles sont toutes
        # simplement en attente de passage à la caisse. Les barrer toutes
        # ferait croire à un refus qui n'a pas eu lieu.
        for ligne in ordonnance.lignes.all():
            ligne.non_payee = facture is not None and ligne.pk not in payees


def _facture_de_l_ordonnance(ordonnance):
    """La facture qui couvre cette ordonnance, ou None.

    Une ordonnance ne porte qu'une facture — la caisse refuse d'en créer une
    seconde. Le patient qui revient plus tard pour ce qu'il avait écarté passe
    par la caisse de la pharmacie, et c'est une vente au comptoir, sans rapport
    avec cette ordonnance.
    """
    from facturation.models import Facture

    return (Facture.all_objects.filter(ordonnance=ordonnance)
            .exclude(statut='annulee')
            .order_by('-pk').first())


@login_required(login_url='login')
def pharmacie_dispenser(request, pharmacie, pk):
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    ordonnance = get_object_or_404(_ordonnances_du_centre(pharmacie), pk=pk)

    if hasattr(ordonnance, 'dispensation'):
        messages.info(request, 'Cette ordonnance a déjà été dispensée.')
        return redirect('pharmacie_ordonnances', pharmacie=pharmacie)

    # On sert ce qui a été payé, plus ce qui a été prescrit.
    #
    # L'écran partait de `ordonnance.lignes` et ne regardait jamais la facture.
    # Le patient qui disait à la caisse avoir déjà tel médicament le voyait
    # retirer de sa facture — puis proposé ici quand même, et servi sans avoir
    # été payé. Dans l'autre sens, un produit ajouté au comptoir n'apparaissait
    # pas, alors qu'il avait été réglé.
    #
    # La facture tranche les deux cas d'un coup : ses lignes sont exactement ce
    # qui a été encaissé.
    facture = _facture_de_l_ordonnance(ordonnance)
    if facture is None:
        messages.error(request, "Cette ordonnance n'a pas encore été facturée : "
                                "passez par la caisse avant de servir.")
        return redirect('pharmacie_ordonnances', pharmacie=pharmacie)
    if facture.statut != 'payee':
        messages.error(request, f"La facture {facture.numero} n'est pas réglée : "
                                "rien ne peut être servi tant qu'elle ne l'est pas.")
        return redirect('pharmacie_ordonnances', pharmacie=pharmacie)

    lignes = facture.lignes.select_related(
        'produit', 'ligne_ordonnance').filter(produit__isnull=False)

    lignes_enrichies = []
    for ligne in lignes:
        produit = ligne.produit
        nom_med = produit.nom
        quantite = int(ligne.quantite)
        stock_item = StockPharmacie.objects.filter(
            pharmacie=pharmacie, produit=produit).first()

        stock_dispo = float(stock_item.quantite) if stock_item else 0
        lignes_enrichies.append({
            'ligne':       ligne,
            'quantite':    quantite,
            'posologie':   (ligne.ligne_ordonnance.posologie
                            if ligne.ligne_ordonnance else ''),
            'nom_med':     nom_med,
            'produit':     produit,
            'stock_item':  stock_item,
            'stock_dispo': stock_dispo,
            'suffisant':   bool(stock_item and stock_dispo >= quantite),
            'qte_defaut':  min(quantite, stock_dispo) if stock_item else 0,
            'manque':      max(0, quantite - stock_dispo),
        })

    nb_complets     = sum(1 for l in lignes_enrichies if l['suffisant'])
    nb_partiels     = sum(1 for l in lignes_enrichies if not l['suffisant'] and l['produit'] and l['stock_dispo'] > 0)
    nb_rupture      = sum(1 for l in lignes_enrichies if l['produit'] and l['stock_dispo'] == 0)
    nb_non_trouves  = sum(1 for l in lignes_enrichies if not l['produit'])
    total_lignes    = len(lignes_enrichies)

    for item in lignes_enrichies:
        item['substituts'] = []
        if not item['suffisant'] and item['produit'] and item['produit'].dci:
            subs = StockPharmacie.objects.filter(
                pharmacie=pharmacie, quantite__gt=0,
                produit__dci__iexact=item['produit'].dci,
            ).exclude(produit=item['produit']).select_related('produit')[:3]
            item['substituts'] = list(subs)

    patient_obj = patient_de_ordonnance(ordonnance)
    historique_patient = []
    if patient_obj:
        historique_patient = list(
            DispensationOrdonnance.objects.filter(
                Q(ordonnance__consultation__patient=patient_obj)
                | Q(ordonnance__patient=patient_obj),
                pharmacie=pharmacie,
            ).exclude(ordonnance=ordonnance).distinct().select_related(
                'ordonnance'
            ).prefetch_related('lignes__produit').order_by('-date')[:5]
        )

    if request.method == 'POST':
        # Ceinture et bretelles : la dispensation écrit ses mouvements sous le
        # numéro de facture, celui-là même qu'utiliserait une sortie au
        # paiement. Si quoi que ce soit a déjà fait bouger le stock sous cette
        # référence, on ne le fait pas une seconde fois.
        from pharmacie.sorties import deja_traitee

        if deja_traitee(facture, pharmacie):
            messages.info(request, f'Les produits de la facture {facture.numero} '
                                   'sont déjà sortis du stock.')
            return redirect('pharmacie_ordonnances', pharmacie=pharmacie)

        alertes_peremption = []
        with transaction.atomic():
            dispensation = DispensationOrdonnance.objects.create(
                pharmacie=pharmacie, ordonnance=ordonnance,
                notes=request.POST.get('notes', '').strip(),
                dispense_par=request.user,
            )
            statut_global = 'complete'
            for item in lignes_enrichies:
                ligne = item['ligne']
                ailleurs = request.POST.get(f'ailleurs_{ligne.pk}') == 'on'
                try:
                    qte = int(request.POST.get(f'qte_{ligne.pk}', 0) or 0)
                except ValueError:
                    qte = 0
                qte = 0 if ailleurs else max(0, min(qte, item['quantite']))

                if qte > 0 and item['produit'] and _stock_entierement_perime(item['produit'], pharmacie):
                    # Le stock affiché n'est en réalité couvert par aucun lot
                    # non périmé : on refuse de le dispenser malgré la saisie.
                    alertes_peremption.append(item['produit'].nom)
                    qte = 0

                if qte < item['quantite']:
                    statut_global = 'partielle'

                ligne_disp = LigneDispensation.objects.create(
                    dispensation=dispensation,
                    produit=item['produit'],
                    medicament_libre=item['nom_med'],
                    quantite_prescrite=item['quantite'],
                    quantite_dispensee=qte,
                    achete_ailleurs=ailleurs,
                )
                if item['stock_item'] and qte > 0:
                    # Verrouille la ligne de stock pour toute la durée de la
                    # transaction : sérialise les dispensations/ventes
                    # concurrentes sur le même produit (évite qu'une écriture
                    # en écrase une autre après une lecture obsolète).
                    sp = StockPharmacie.objects.select_for_update().get(pk=item['stock_item'].pk)

                    avant = float(sp.quantite)
                    apres = max(0, avant - qte)
                    MouvementPharmacie.objects.create(
                        pharmacie=pharmacie, produit=sp.produit,
                        type='dispensation', quantite=qte,
                        stock_avant=avant, stock_apres=apres,
                        reference=facture.numero,
                        cree_par=request.user,
                    )
                    sp.quantite = apres
                    sp.save(update_fields=['quantite'])
                    sortir_et_tracer(
                        sp.produit, pharmacie, qte, origine='dispensation',
                        reference=facture.numero, patient=patient_obj,
                        ligne_dispensation=ligne_disp, user=request.user,
                    )

            dispensation.statut = statut_global
            dispensation.save(update_fields=['statut'])
            ordonnance.statut = 'delivree' if statut_global == 'complete' else 'partielle'
            ordonnance.save(update_fields=['statut'])

        if alertes_peremption:
            messages.warning(
                request,
                'Non dispensé (stock périmé) : ' + ', '.join(alertes_peremption)
            )
        messages.success(request, f'Ordonnance {ordonnance.numero} dispensée ({statut_global}).')
        return redirect('pharmacie_ordonnances', pharmacie=pharmacie)

    return render(request, 'pharmacie/dispenser.html', {
        'pharmacie':        pharmacie, 'label': label,
        'ordonnance':       ordonnance,
        'lignes_enrichies': lignes_enrichies,
        'nb_complets':    nb_complets,
        'nb_partiels':    nb_partiels,
        'nb_rupture':     nb_rupture,
        'nb_non_trouves': nb_non_trouves,
        'total_lignes':   total_lignes,
        'historique_patient': historique_patient,
    })


@login_required(login_url='login')
def pharmacie_demande(request, pharmacie):
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label    = PHARMACIES_DICT[pharmacie]
    from .models import StockPharmacie
    from stock.models import CategorieStock
    produits = Produit.objects.filter(actif=True).select_related('categorie').order_by('type', 'nom')
    categories = CategorieStock.objects.filter(actif=True).order_by('nom')
    # Récupérer le stock de cette pharmacie pour chaque produit
    stock_pharmacie = {sp.produit_id: sp for sp in StockPharmacie.objects.filter(pharmacie=pharmacie)}
    produits_data = []
    for p in produits:
        sp = stock_pharmacie.get(p.pk)
        produits_data.append({
            'produit': p,
            'stock_pharmacie': float(sp.quantite) if sp else 0,
            'en_rupture': (sp.quantite <= 0) if sp else True,
            'en_alerte': (sp and 0 < sp.quantite <= p.stock_alerte),
        })
    errors   = {}

    if request.method == 'POST':
        notes   = request.POST.get('notes', '').strip()
        demande = DemandePharmacie.objects.create(
            pharmacie=pharmacie, notes=notes, cree_par=request.user,
        )
        nb = 0
        for p in produits:
            val = request.POST.get(f'qte_{p.pk}', '').strip()
            if val:
                try:
                    qte = float(val)
                    if qte > 0:
                        LigneDemande.objects.create(demande=demande, produit=p, quantite_demandee=qte)
                        nb += 1
                except ValueError:
                    pass
        if nb > 0:
            messages.success(request, f'Demande {demande.numero} envoyée au stock central ({nb} produit{"s" if nb > 1 else ""}).')
            return redirect('pharmacie_dashboard', pharmacie=pharmacie)
        demande.delete()
        errors['lignes'] = 'Ajoutez au moins un produit avec une quantité.'

    return render(request, 'pharmacie/demande.html', {
        'pharmacie': pharmacie, 'label': label,
        'produits': produits_data, 'categories': categories, 'errors': errors,
    })


@login_required(login_url='login')
def pharmacie_journal(request, pharmacie):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    qs    = MouvementPharmacie.objects.filter(pharmacie=pharmacie).select_related('produit').order_by('-date')
    paginator = Paginator(qs, 30)
    page_obj  = paginator.get_page(request.GET.get('page'))
    return render(request, 'pharmacie/journal.html', {
        'pharmacie': pharmacie, 'label': label, 'page_obj': page_obj,
    })


@login_required(login_url='login')
def pharmacie_livraisons(request, pharmacie):
    """Liste des livraisons en attente de confirmation par la pharmacie."""
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    en_attente  = DemandePharmacie.objects.filter(pharmacie=pharmacie, statut='en_livraison').order_by('-date_traitement')
    historique  = DemandePharmacie.objects.filter(pharmacie=pharmacie, statut__in=['approuvee', 'partielle']).order_by('-date_traitement')[:10]

    return render(request, 'pharmacie/livraisons.html', {
        'pharmacie':    pharmacie,
        'label':        label,
        'en_attente':   en_attente,
        'historique':   historique,
    })


def _repartir_reception_lots(produit, pharmacie, demande, qte_recue):
    """Retrouve, pour cette ligne de dotation, les lots centraux exacts
    utilisés (tracés dans MouvementStock lors de dotation_valider, en FEFO —
    voir stock/views.py:dotation_valider) et les reflète dans LotPharmacie au
    prorata de ce qui est réellement reçu. Une réception partielle ne couvre
    alors que le début de la liste, dans le même ordre FEFO que l'expédition.
    Sans ce rattachement, la pharmacie recevrait une quantité sans savoir de
    quel lot/péremption elle provient."""
    from stock.models import MouvementStock
    mouvements = MouvementStock.objects.filter(
        produit=produit, reference=demande.numero, type='livraison',
    ).select_related('lot').order_by('pk')
    restante = qte_recue
    for mvt in mouvements:
        if restante <= 0:
            break
        pris = min(float(mvt.quantite), restante)
        if mvt.lot_id:
            _incrementer_lot_pharmacie(
                produit, pharmacie, pris,
                numero_lot=mvt.lot.numero_lot, date_peremption=mvt.lot.date_peremption,
            )
        else:
            _incrementer_lot_pharmacie(produit, pharmacie, pris, numero_lot=f'SANS-LOT-{demande.numero}')
        restante -= pris


@login_required(login_url='login')
def pharmacie_confirmer_livraison(request, pharmacie, pk):
    """La pharmacie confirme la réception d'une livraison → met à jour son stock."""
    from django.views.decorators.http import require_POST as _rp
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label   = PHARMACIES_DICT[pharmacie]
    demande = get_object_or_404(DemandePharmacie, pk=pk, pharmacie=pharmacie)

    if demande.statut != 'en_livraison':
        messages.info(request, 'Cette livraison a déjà été traitée.')
        return redirect('pharmacie_livraisons', pharmacie=pharmacie)

    lignes = demande.lignes.select_related('produit').all()

    if request.method == 'POST':
        with transaction.atomic():
            # Reverrouille et revérifie le statut à l'intérieur de la
            # transaction : bloque une double soumission concurrente (double
            # clic, deux onglets) qui aurait passé le contrôle initial avant
            # que la première requête n'ait committé son changement de statut.
            demande_verrou = DemandePharmacie.objects.select_for_update().get(pk=demande.pk)
            if demande_verrou.statut != 'en_livraison':
                messages.info(request, 'Cette livraison a déjà été traitée.')
                return redirect('pharmacie_livraisons', pharmacie=pharmacie)

            tout_recu = True
            for ligne in lignes:
                if not ligne.produit or ligne.quantite_approuvee <= 0:
                    continue
                try:
                    qte_recue = float(request.POST.get(f'recu_{ligne.pk}', ligne.quantite_approuvee) or ligne.quantite_approuvee)
                except ValueError:
                    qte_recue = float(ligne.quantite_approuvee)
                qte_recue = max(0, min(qte_recue, float(ligne.quantite_approuvee)))

                if qte_recue < float(ligne.quantite_approuvee):
                    tout_recu = False

                if qte_recue > 0:
                    # Mettre à jour ou créer le StockPharmacie
                    sp, _ = StockPharmacie.objects.select_for_update().get_or_create(
                        pharmacie=pharmacie, produit=ligne.produit,
                        defaults={'quantite': 0}
                    )
                    avant = float(sp.quantite)
                    apres = avant + qte_recue
                    MouvementPharmacie.objects.create(
                        pharmacie=pharmacie, produit=ligne.produit,
                        type='entree', quantite=qte_recue,
                        stock_avant=avant, stock_apres=apres,
                        reference=demande.numero,
                        notes=f'Livraison dotation {demande.numero}',
                        cree_par=request.user,
                    )
                    sp.quantite = apres
                    sp.save(update_fields=['quantite'])
                    _repartir_reception_lots(ligne.produit, pharmacie, demande, qte_recue)

            demande_verrou.statut = 'approuvee' if tout_recu else 'partielle'
            demande_verrou.save(update_fields=['statut'])
        messages.success(request, f'Livraison {demande.numero} confirmée — stock mis à jour.')
        return redirect('pharmacie_livraisons', pharmacie=pharmacie)

    # Enrichir les lignes pour affichage
    lignes_enrichies = []
    for ligne in lignes:
        if not ligne.produit:
            continue
        sp = StockPharmacie.objects.filter(pharmacie=pharmacie, produit=ligne.produit).first()
        lignes_enrichies.append({
            'ligne':       ligne,
            'produit':     ligne.produit,
            'stock_actuel': float(sp.quantite) if sp else 0,
        })

    return render(request, 'pharmacie/confirmer_livraison.html', {
        'pharmacie':        pharmacie,
        'label':            label,
        'demande':          demande,
        'lignes_enrichies': lignes_enrichies,
    })


@login_required(login_url='login')
def pharmacie_caisse(request, pharmacie):
    from decimal import Decimal
    from django.db.models import Sum, Count
    if not can_valider_vente(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    stats_jour = VentePharmacie.objects.filter(
        pharmacie=pharmacie, date_vente__date=today, statut='payee'
    ).aggregate(nb=Count('id'), total=Sum('montant_net'))
    if not stats_jour['nb']:
        stats_jour['nb'] = 0
    if not stats_jour['total']:
        stats_jour['total'] = Decimal('0')

    type_filtre = request.GET.get('type', '')
    q = request.GET.get('q', '').strip()

    qs = StockPharmacie.objects.filter(
        pharmacie=pharmacie, quantite__gt=0
    ).select_related('produit', 'produit__categorie').prefetch_related('produit__lots').order_by('produit__type', 'produit__nom')

    if type_filtre:
        qs = qs.filter(produit__type=type_filtre)
    if q:
        qs = qs.filter(Q(produit__nom__icontains=q) | Q(produit__code__icontains=q))

    # L'argent d'une vente entre dans la pochette d'une caissière : comme pour
    # la facturation, pas d'encaissement hors session (comptabilite.caisse).
    from comptabilite.caisse import message_sans_session, session_pour_encaisser
    from facturation.views import operateurs_mobile_money
    session_caisse = session_pour_encaisser(request.user)

    # Choisir sa caisse avant de remplir un panier, pas au moment de valider.
    # La page d'ouverture renvoie ici une fois la caisse ouverte (`next`), et
    # envoie d'abord clôturer une session de la veille restée ouverte. Sans le
    # droit d'encaisser, cette page serait refusée : la caisse s'affiche alors
    # en consultation, avec son message et sans validation possible.
    from comptabilite.caisse import peut_encaisser
    if request.method == 'GET' and session_caisse is None and peut_encaisser(request.user):
        from urllib.parse import urlencode
        from django.urls import reverse
        return redirect(reverse('comptabilite:ouvrir') + '?' + urlencode({'next': request.get_full_path()}))

    if request.method == 'POST' and session_caisse is None:
        messages.error(request, "Vente non enregistrée — " + message_sans_session(request.user))
    elif request.method == 'POST':
        mode_paiement = request.POST.get('mode_paiement', 'especes')
        if mode_paiement not in dict(VentePharmacie.MODES_PAIEMENT):
            mode_paiement = 'especes'
        # Mobile Money : opérateur exigé, n° de transaction facultatif et
        # jamais deux fois — la même règle que l'encaissement des factures.
        operateur, transaction_mm, erreur_mm = None, '', ''
        if mode_paiement == 'mobile_money':
            from facturation.views import _operateur_mobile_money
            operateur, transaction_mm, erreur_mm = _operateur_mobile_money(request.POST)
        notes = request.POST.get('notes', '').strip()
        try:
            remise = Decimal(str(request.POST.get('remise', '0') or '0'))
        except Exception:
            remise = Decimal('0')

        all_stock = StockPharmacie.objects.filter(
            pharmacie=pharmacie, quantite__gt=0
        ).select_related('produit')

        lignes_data = []
        for sp in all_stock:
            val = request.POST.get(f'qte_{sp.produit.pk}', '').strip()
            if val:
                try:
                    qte = Decimal(str(val))
                    if qte > 0:
                        lignes_data.append((sp, qte))
                except Exception:
                    pass

        if erreur_mm:
            messages.error(request, 'Vente non enregistrée — ' + erreur_mm)
        elif not lignes_data:
            messages.error(request, 'Saisissez au moins une quantité.')
        else:
            erreurs = []
            with transaction.atomic():
                # Verrouille toutes les lignes de stock concernées pour la
                # durée de la transaction : relit une valeur fraîche (sérialise
                # les ventes/dispensations concurrentes sur le même produit)
                # et valide qu'il n'y a pas de survente avant d'écrire quoi que
                # ce soit.
                sp_ids = [sp.pk for sp, _ in lignes_data]
                sp_locked = {
                    sp.pk: sp for sp in
                    StockPharmacie.objects.select_for_update().filter(pk__in=sp_ids)
                }
                lignes_validees = []
                for sp, qte in lignes_data:
                    sp_frais = sp_locked[sp.pk]
                    if qte > sp_frais.quantite:
                        erreurs.append(
                            f'{sp_frais.produit.nom} : quantité demandée ({qte}) '
                            f'supérieure au stock disponible ({sp_frais.quantite}).'
                        )
                        continue
                    if _stock_entierement_perime(sp_frais.produit, pharmacie):
                        erreurs.append(f'{sp_frais.produit.nom} : stock restant entièrement périmé.')
                        continue
                    lignes_validees.append((sp_frais, qte))

                if not (erreurs or not lignes_validees):
                    montant_total = sum(sp.produit.prix_vente * qte for sp, qte in lignes_validees)
                    vente = VentePharmacie.objects.create(
                        pharmacie=pharmacie,
                        mode_paiement=mode_paiement,
                        montant_total=montant_total,
                        remise=remise,
                        notes=notes,
                        cree_par=request.user,
                        session=session_caisse,
                        operateur=operateur,
                        reference=transaction_mm,
                    )
                    mouvements = []
                    for sp, qte in lignes_validees:
                        avant = float(sp.quantite)
                        apres = max(0.0, avant - float(qte))
                        # Une ligne à la fois (et non bulk_create) : la trace
                        # des lots s'y rattache, il lui faut sa clé.
                        ligne_vente = LigneVente.objects.create(
                            vente=vente, produit=sp.produit,
                            quantite=qte, prix_unitaire=sp.produit.prix_vente,
                        )
                        mouvements.append(MouvementPharmacie(
                            pharmacie=pharmacie, produit=sp.produit,
                            type='vente', quantite=qte,
                            stock_avant=avant, stock_apres=apres,
                            reference=vente.numero, cree_par=request.user,
                        ))
                        sp.quantite = Decimal(str(apres))
                        sortir_et_tracer(
                            sp.produit, pharmacie, qte, origine='vente',
                            reference=vente.numero, patient=vente.patient,
                            ligne_vente=ligne_vente, user=request.user,
                        )

                    MouvementPharmacie.objects.bulk_create(mouvements)
                    StockPharmacie.objects.bulk_update(
                        [sp for sp, _ in lignes_validees], ['quantite']
                    )

            if erreurs:
                for err in erreurs:
                    messages.error(request, err)
            elif not lignes_validees:
                messages.error(request, 'Aucune ligne valide à encaisser.')
            else:
                messages.success(request, f'Vente {vente.numero} enregistrée — {vente.montant_net} F CFA.')
                return redirect('pharmacie_ticket', pharmacie=pharmacie, pk=vente.pk)

    # Tous les lots de CETTE pharmacie avec du stock restant, du plus proche
    # au plus lointain (LotPharmacie.Meta.ordering = ['date_peremption']).
    stock_items = list(qs)
    lots_par_produit = {}
    for lot in LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=[it.produit_id for it in stock_items], quantite_actuelle__gt=0
    ):
        lots_par_produit.setdefault(lot.produit_id, []).append(lot)
    for item in stock_items:
        item.lots_disponibles = lots_par_produit.get(item.produit_id, [])

    return render(request, 'pharmacie/caisse.html', {
        'pharmacie': pharmacie, 'label': label,
        'stock_items': stock_items,
        'session_caisse': session_caisse,
        'operateurs_mobile': operateurs_mobile_money(),
        'saisie': request.POST if request.method == 'POST' else {},
        'message_sans_session': None if session_caisse else message_sans_session(request.user),
        'stats_jour': stats_jour,
        'type_filtre': type_filtre, 'q': q,
        'today': today,
    })


@login_required(login_url='login')
def pharmacie_ticket(request, pharmacie, pk):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    vente = get_object_or_404(VentePharmacie, pk=pk, pharmacie=pharmacie)
    return render(request, 'pharmacie/ticket.html', {
        'pharmacie': pharmacie, 'label': label,
        'vente': vente,
        'can_annuler': can_valider_vente(request.user),
    })


@login_required(login_url='login')
@require_POST
def pharmacie_annuler_vente(request, pharmacie, pk):
    """Annule une vente enregistrée par erreur : restitue le stock vendu et
    marque la vente comme annulée, sans supprimer aucune trace (contrairement
    à un simple retour, ceci referme réellement la transaction d'origine)."""
    from decimal import Decimal
    if not can_valider_vente(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    vente = get_object_or_404(VentePharmacie, pk=pk, pharmacie=pharmacie)

    if vente.statut != 'payee':
        messages.info(request, 'Cette vente est déjà annulée.')
        return redirect('pharmacie_ticket', pharmacie=pharmacie, pk=vente.pk)

    # Une fois la session clôturée, sa pochette est comptée et remise : rendre
    # l'argent maintenant fausserait un point de caisse déjà arrêté.
    if vente.session_id and not vente.session.est_ouverte:
        messages.error(request, f'La session de caisse {vente.session.numero} qui a encaissé cette vente '
                                'est clôturée : la vente ne peut plus être annulée.')
        return redirect('pharmacie_ticket', pharmacie=pharmacie, pk=vente.pk)

    with transaction.atomic():
        vente_verrou = VentePharmacie.objects.select_for_update().get(pk=vente.pk)
        if vente_verrou.statut != 'payee':
            messages.info(request, 'Cette vente est déjà annulée.')
            return redirect('pharmacie_ticket', pharmacie=pharmacie, pk=vente.pk)

        lignes = list(vente_verrou.lignes.select_related('produit'))
        sp_par_produit = {
            sp.produit_id: sp for sp in
            StockPharmacie.objects.select_for_update().filter(
                pharmacie=pharmacie, produit_id__in=[l.produit_id for l in lignes],
            )
        }
        mouvements = []
        sp_a_maj = []
        for ligne in lignes:
            sp = sp_par_produit.get(ligne.produit_id)
            if not sp:
                continue
            avant = float(sp.quantite)
            apres = avant + float(ligne.quantite)
            mouvements.append(MouvementPharmacie(
                pharmacie=pharmacie, produit=ligne.produit,
                type='ajustement', quantite=ligne.quantite,
                stock_avant=avant, stock_apres=apres,
                reference=vente_verrou.numero,
                notes=f'Annulation de la vente {vente_verrou.numero}',
                cree_par=request.user,
            ))
            sp.quantite = Decimal(str(apres))
            sp_a_maj.append(sp)
            sorties = list(ligne.lots.select_related('produit'))
            if sorties:
                # Les boîtes rendues retrouvent leur lot d'origine.
                restituer_sorties(sorties)
            else:
                # Vente antérieure à la traçabilité : on ne sait pas de quel
                # lot elle venait, elle revient sur un lot générique.
                _incrementer_lot_pharmacie(
                    ligne.produit, pharmacie, ligne.quantite,
                    numero_lot=f'ANNULATION-{vente_verrou.numero}',
                )

        if mouvements:
            MouvementPharmacie.objects.bulk_create(mouvements)
            StockPharmacie.objects.bulk_update(sp_a_maj, ['quantite'])

        vente_verrou.statut = 'annulee'
        vente_verrou.save(update_fields=['statut'])

    messages.success(request, f'Vente {vente.numero} annulée — stock restitué.')
    return redirect('pharmacie_ticket', pharmacie=pharmacie, pk=vente.pk)


@login_required(login_url='login')
def pharmacie_recette(request, pharmacie):
    from decimal import Decimal
    from django.db.models import Sum, Count
    from datetime import datetime
    if not can_view_rapport_financier(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    date_str = request.GET.get('date', str(today))
    try:
        selected_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except Exception:
        selected_date = today

    ventes = VentePharmacie.objects.filter(
        pharmacie=pharmacie, date_vente__date=selected_date
    ).prefetch_related('lignes__produit').order_by('-date_vente')

    payees = ventes.filter(statut='payee')
    stats = payees.aggregate(
        total=Sum('montant_net'),
        nb=Count('id'),
        especes=Sum('montant_net', filter=Q(mode_paiement='especes')),
        mobile=Sum('montant_net', filter=Q(mode_paiement='mobile_money')),
        assurance=Sum('montant_net', filter=Q(mode_paiement='assurance')),
    )
    for k in ['total', 'especes', 'mobile', 'assurance']:
        if stats[k] is None:
            stats[k] = Decimal('0')
    if stats['nb'] is None:
        stats['nb'] = 0

    stats['comptoir'] = stats['total']
    stats['ordonnances'] = _recette_ordonnances(pharmacie, selected_date, selected_date)
    stats['total'] = stats['comptoir'] + stats['ordonnances']

    return render(request, 'pharmacie/recette.html', {
        'pharmacie': pharmacie, 'label': label,
        'ventes': ventes, 'stats': stats,
        'selected_date': selected_date, 'today': today,
    })


@login_required(login_url='login')
def pharmacie_rapport_journalier(request, pharmacie):
    if not can_view_rapport_financier(request.user):
        raise PermissionDenied
    from decimal import Decimal
    from django.db.models import Sum, Count
    from datetime import datetime
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    date_str = request.GET.get('date', str(today))
    try:
        selected_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except Exception:
        selected_date = today

    ventes = VentePharmacie.objects.filter(
        pharmacie=pharmacie, date_vente__date=selected_date
    ).prefetch_related(
        'lignes__produit', 'lignes__produit__categorie'
    ).select_related('patient', 'cree_par').order_by('date_vente')

    payees = ventes.filter(statut='payee')
    stats = payees.aggregate(
        total=Sum('montant_net'),
        nb=Count('id'),
        especes=Sum('montant_net', filter=Q(mode_paiement='especes')),
        mobile=Sum('montant_net', filter=Q(mode_paiement='mobile_money')),
        assurance=Sum('montant_net', filter=Q(mode_paiement='assurance')),
    )
    for k in ['total', 'especes', 'mobile', 'assurance']:
        if stats[k] is None:
            stats[k] = Decimal('0')
    if stats['nb'] is None:
        stats['nb'] = 0

    recap_produits = {}
    for vente in payees:
        for ligne in vente.lignes.all():
            pid = ligne.produit_id
            if pid not in recap_produits:
                recap_produits[pid] = {
                    'produit': ligne.produit,
                    'qte_totale': Decimal('0'),
                    'montant_total': Decimal('0'),
                }
            recap_produits[pid]['qte_totale']   += ligne.quantite
            recap_produits[pid]['montant_total'] += ligne.montant

    lignes_ord = list(_lignes_ordonnances_payees(pharmacie, selected_date, selected_date))
    for ligne in lignes_ord:
        pid = ligne.produit_id
        if pid not in recap_produits:
            recap_produits[pid] = {
                'produit': ligne.produit,
                'qte_totale': Decimal('0'),
                'montant_total': Decimal('0'),
            }
        recap_produits[pid]['qte_totale']    += ligne.quantite
        recap_produits[pid]['montant_total'] += ligne.montant_ligne

    recap_list = sorted(recap_produits.values(), key=lambda x: x['montant_total'], reverse=True)

    stats['comptoir'] = stats['total']
    stats['ordonnances'] = sum((l.montant_ligne for l in lignes_ord), Decimal('0'))
    stats['total'] = stats['comptoir'] + stats['ordonnances']

    return render(request, 'pharmacie/rapport_journalier.html', {
        'pharmacie':     pharmacie,
        'label':         label,
        'ventes':        ventes,
        'stats':         stats,
        'recap_list':    recap_list,
        'selected_date': selected_date,
        'today':         today,
        'generated_at':  timezone.now(),
        'generated_by':  request.user,
    })


@login_required(login_url='login')
def pharmacie_fiche_dispensation(request, pharmacie, pk):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    dispensation = get_object_or_404(DispensationOrdonnance, pk=pk, pharmacie=pharmacie)
    return render(request, 'pharmacie/fiche_dispensation.html', {
        'pharmacie': pharmacie, 'label': label,
        'dispensation': dispensation,
        'ordonnance': dispensation.ordonnance,
        'now': timezone.now(),
    })


@login_required(login_url='login')
def pharmacie_alertes_reappro(request, pharmacie):
    from decimal import Decimal
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    ruptures = StockPharmacie.objects.filter(
        pharmacie=pharmacie, quantite__lte=0
    ).select_related('produit').order_by('produit__nom')

    alertes = StockPharmacie.objects.filter(
        pharmacie=pharmacie, quantite__gt=0,
        quantite__lte=F('produit__stock_alerte')
    ).select_related('produit').order_by('quantite')

    if request.method == 'POST':
        notes = request.POST.get('notes', 'Demande générée depuis alertes réapprovisionnement')
        produit_ids = request.POST.getlist('produits')
        if produit_ids:
            produits_par_id = Produit.objects.in_bulk(
                [int(pid) for pid in produit_ids if pid.isdigit()]
            )
            lignes = []
            for pid in produit_ids:
                produit = produits_par_id.get(int(pid)) if pid.isdigit() else None
                if not produit:
                    continue
                qte_str = request.POST.get(f'qte_{pid}', '1')
                try:
                    qte = Decimal(str(qte_str or '1'))
                except Exception:
                    continue
                if qte > 0:
                    lignes.append(LigneDemande(produit=produit, quantite_demandee=qte))

            if lignes:
                with transaction.atomic():
                    demande = DemandePharmacie.objects.create(
                        pharmacie=pharmacie, notes=notes, cree_par=request.user,
                    )
                    for ligne in lignes:
                        ligne.demande = demande
                    LigneDemande.objects.bulk_create(lignes)
                messages.success(request, f'Demande {demande.numero} créée ({len(lignes)} produit{"s" if len(lignes) > 1 else ""}).')
                return redirect('pharmacie_dashboard', pharmacie=pharmacie)
        messages.error(request, 'Sélectionnez au moins un produit.')

    return render(request, 'pharmacie/alertes_reappro.html', {
        'pharmacie': pharmacie, 'label': label,
        'ruptures': ruptures, 'alertes': alertes,
    })


@login_required(login_url='login')
def pharmacie_peremptions(request, pharmacie):
    from datetime import timedelta
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    produits_ids = StockPharmacie.objects.filter(
        pharmacie=pharmacie, quantite__gt=0
    ).values_list('produit_id', flat=True)

    q = request.GET.get('q', '').strip()
    produit_id = request.GET.get('produit_id', '').strip()

    lots = LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=produits_ids,
        date_peremption__lte=today + timedelta(days=90),
        quantite_actuelle__gt=0,
    ).select_related('produit').order_by('date_peremption')

    produits = LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=produits_ids,
        quantite_actuelle__gt=0
    ).select_related('produit').order_by('produit__nom').values_list('produit_id', 'produit__nom').distinct()

    if produit_id:
        try:
            lots = lots.filter(produit_id=int(produit_id))
        except ValueError:
            pass
    elif q:
        lots = lots.filter(produit__nom__icontains=q)

    lots_enrichis = []
    for lot in lots:
        jours = (lot.date_peremption - today).days
        niveau = 'perime' if jours < 0 else 'critique' if jours <= 30 else 'alerte' if jours <= 60 else 'attention'
        lots_enrichis.append({'lot': lot, 'jours': jours, 'niveau': niveau})

    return render(request, 'pharmacie/peremptions.html', {
        'pharmacie': pharmacie, 'label': label,
        'lots_enrichis': lots_enrichis, 'today': today,
        'produits': produits, 'q': q, 'produit_id': produit_id,
    })


_RAPPEL_ENTETES = [
    'Date', 'Patient', 'Code patient', 'Téléphone', 'Téléphone 2', 'Produit',
    'N° lot', 'Péremption', 'Quantité', 'Origine', 'Référence', 'Statut',
]


@login_required(login_url='login')
def pharmacie_rappel_lot(request, pharmacie):
    """Rappel de lot : quels patients ont reçu tel lot.

    On tape un numéro de lot (ou une partie), on obtient la liste des
    patients servis, avec leurs téléphones pour les rappeler, et ce qu'il
    reste du lot en rayon à retirer. Réservé à qui gère la pharmacie : la
    page liste des patients et leurs numéros.

    La trace n'existe que depuis la mise en place de `SortieLot` : les
    sorties antérieures, et celles qu'aucun lot ne couvrait, sont signalées
    à part plutôt que passées sous silence.
    """
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    q = request.GET.get('lot', '').strip()
    produit_id = request.GET.get('produit_id', '').strip()
    try:
        produit_id = int(produit_id) if produit_id else None
    except ValueError:
        produit_id = None

    sorties = []
    lots_en_rayon = []
    nb_sans_lot = 0
    qte_sans_lot = 0
    if q:
        qs = (SortieLot.objects
              .filter(pharmacie=pharmacie, numero_lot__icontains=q)
              .select_related('produit', 'patient'))
        rayon = (LotPharmacie.objects
                 .filter(pharmacie=pharmacie, numero_lot__icontains=q,
                         quantite_actuelle__gt=0)
                 .select_related('produit'))
        if produit_id:
            qs = qs.filter(produit_id=produit_id)
            rayon = rayon.filter(produit_id=produit_id)
        sorties = list(qs.order_by('-date'))
        lots_en_rayon = list(rayon.order_by('produit__nom', 'numero_lot'))

        # Les mêmes produits sont-ils aussi sortis sans lot connu ? Ces
        # patients-là pourraient être concernés : on le dit.
        produits_concernes = ({s.produit_id for s in sorties}
                              | {l.produit_id for l in lots_en_rayon})
        if produits_concernes:
            sans_lot = SortieLot.objects.filter(
                pharmacie=pharmacie, produit_id__in=produits_concernes,
                numero_lot='', annulee=False,
            ).aggregate(nb=Count('id'), qte=Sum('quantite'))
            nb_sans_lot = sans_lot['nb'] or 0
            qte_sans_lot = sans_lot['qte'] or 0

    actives = [s for s in sorties if not s.annulee]
    patients_ids = {s.patient_id for s in actives if s.patient_id}
    stats = {
        'patients':    len(patients_ids),
        'qte_sortie':  sum(s.quantite for s in actives),
        'sans_patient': sum(1 for s in actives if not s.patient_id),
        'qte_rayon':   sum(l.quantite_actuelle for l in lots_en_rayon),
    }

    if q and request.GET.get('export') == 'xlsx':
        from services.views import _export_file
        rows = []
        for s in sorties:
            p = s.patient
            rows.append([
                timezone.localtime(s.date).strftime('%d/%m/%Y %H:%M'),
                f'{p.nom} {p.prenoms}' if p else 'Non identifié',
                p.code_patient if p else '',
                p.telephone if p else '',
                p.telephone2 if p else '',
                s.produit.nom,
                s.numero_lot,
                s.date_peremption.strftime('%d/%m/%Y') if s.date_peremption else '',
                float(s.quantite),
                s.get_origine_display(),
                s.reference,
                'Rendu (annulé)' if s.annulee else 'Remis au patient',
            ])
        return _export_file('xlsx', f'rappel_lot_{q}', _RAPPEL_ENTETES, rows,
                            None, borders=True)

    # Numéros de lot connus de cette pharmacie, pour l'aide à la saisie.
    numeros_connus = sorted(
        set(SortieLot.objects.filter(pharmacie=pharmacie).exclude(numero_lot='')
            .values_list('numero_lot', flat=True).distinct()[:500])
        | set(LotPharmacie.objects.filter(pharmacie=pharmacie)
              .values_list('numero_lot', flat=True).distinct()[:500])
    )
    produits = (Produit.objects
                .filter(Q(sorties_lot__pharmacie=pharmacie)
                        | Q(lots_pharmacie__pharmacie=pharmacie))
                .distinct().order_by('nom').values_list('pk', 'nom'))

    return render(request, 'pharmacie/rappel_lot.html', {
        'pharmacie': pharmacie, 'label': label,
        'q': q, 'produit_id': produit_id,
        'sorties': sorties, 'lots_en_rayon': lots_en_rayon,
        'stats': stats, 'nb_sans_lot': nb_sans_lot, 'qte_sans_lot': qte_sans_lot,
        'numeros_connus': numeros_connus, 'produits': produits,
        'today': timezone.now().date(),
    })


@login_required(login_url='login')
def pharmacie_retours(request, pharmacie):
    from decimal import Decimal
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    stock_items = StockPharmacie.objects.filter(
        pharmacie=pharmacie
    ).select_related('produit').order_by('produit__nom')

    q = request.GET.get('q', '').strip()
    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()

    historique = MouvementPharmacie.objects.filter(
        pharmacie=pharmacie, type='retour'
    ).select_related('produit', 'cree_par').order_by('-date')

    if q:
        historique = historique.filter(
            Q(produit__nom__icontains=q) |
            Q(reference__icontains=q) |
            Q(notes__icontains=q)
        )

    if start_date:
        try:
            start = datetime.datetime.strptime(start_date, '%Y-%m-%d').date()
            historique = historique.filter(date__date__gte=start)
        except ValueError:
            pass

    if end_date:
        try:
            end = datetime.datetime.strptime(end_date, '%Y-%m-%d').date()
            historique = historique.filter(date__date__lte=end)
        except ValueError:
            pass

    historique = historique[:20]

    if request.method == 'POST':
        try:
            produit_id = int(request.POST.get('produit_id', 0))
            qte = Decimal(str(request.POST.get('quantite', '0') or '0'))
            if qte <= 0: raise ValueError
        except Exception:
            messages.error(request, 'Quantité invalide.')
            return redirect('pharmacie_retours', pharmacie=pharmacie)

        motif = request.POST.get('motif', '').strip()
        with transaction.atomic():
            sp = StockPharmacie.objects.select_for_update().filter(
                pharmacie=pharmacie, produit_id=produit_id
            ).first()
            if not sp:
                messages.error(request, 'Produit introuvable.')
                return redirect('pharmacie_retours', pharmacie=pharmacie)

            avant = float(sp.quantite)
            apres = avant + float(qte)
            MouvementPharmacie.objects.create(
                pharmacie=pharmacie, produit=sp.produit,
                type='retour', quantite=qte,
                stock_avant=avant, stock_apres=apres,
                reference=motif, notes=motif, cree_par=request.user,
            )
            sp.quantite = Decimal(str(apres))
            sp.save(update_fields=['quantite'])
            _incrementer_lot_pharmacie(sp.produit, pharmacie, qte, numero_lot='RETOUR')
        messages.success(request, f'Retour de {qte} {sp.produit.unite_mesure.nom if sp.produit.unite_mesure else ""} de « {sp.produit.nom} » enregistré.')
        return redirect('pharmacie_retours', pharmacie=pharmacie)

    return render(request, 'pharmacie/retours.html', {
        'pharmacie': pharmacie, 'label': label,
        'stock_items': stock_items, 'historique': historique,
    })


@login_required(login_url='login')
def pharmacie_inventaire_list(request, pharmacie):
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    inventaires = InventairePharmacie.objects.filter(
        pharmacie=pharmacie
    ).select_related('cree_par', 'valide_par').order_by('-date_inventaire')
    return render(request, 'pharmacie/inventaire_list.html', {
        'pharmacie': pharmacie, 'label': label, 'inventaires': inventaires,
        'can_manage': can_manage_pharmacie(request.user),
    })


@login_required(login_url='login')
def pharmacie_inventaire_nouveau(request, pharmacie):
    from decimal import Decimal
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]

    stock_items = StockPharmacie.objects.filter(
        pharmacie=pharmacie
    ).select_related('produit').order_by('produit__type', 'produit__nom')

    stock_items = list(stock_items)
    lots_par_produit = {}
    for lot in LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=[sp.produit_id for sp in stock_items], quantite_actuelle__gt=0
    ):
        lots_par_produit.setdefault(lot.produit_id, []).append(lot)
    for sp in stock_items:
        sp.lots_disponibles = lots_par_produit.get(sp.produit_id, [])

    if request.method == 'POST':
        date_str = request.POST.get('date_inventaire', str(timezone.now().date()))
        notes = request.POST.get('notes', '').strip()
        try:
            from datetime import datetime as _dt
            date_inv = _dt.strptime(date_str, '%Y-%m-%d').date()
        except Exception:
            date_inv = timezone.now().date()

        with transaction.atomic():
            inv = InventairePharmacie.objects.create(
                pharmacie=pharmacie, date_inventaire=date_inv,
                notes=notes, cree_par=request.user,
            )
            lignes_inv = []
            for sp in stock_items:
                val = request.POST.get(f'reel_{sp.produit.pk}', '').strip()
                try:
                    reel = Decimal(str(val)) if val != '' else sp.quantite
                except Exception:
                    reel = sp.quantite
                commentaire = request.POST.get(f'commentaire_{sp.produit.pk}', '').strip()
                lignes_inv.append(LigneInventairePharmacie(
                    inventaire=inv, produit=sp.produit,
                    stock_theorique=sp.quantite, stock_reel=reel,
                    notes=commentaire,
                ))
            LigneInventairePharmacie.objects.bulk_create(lignes_inv)
        messages.success(request, f'Inventaire {inv.numero} créé.')
        return redirect('pharmacie_inventaire_detail', pharmacie=pharmacie, pk=inv.pk)

    return render(request, 'pharmacie/inventaire_form.html', {
        'pharmacie': pharmacie, 'label': label,
        'stock_items': stock_items, 'today': timezone.now().date(),
    })


@login_required(login_url='login')
def pharmacie_inventaire_detail(request, pharmacie, pk):
    from decimal import Decimal
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    inv = get_object_or_404(InventairePharmacie, pk=pk, pharmacie=pharmacie)
    lignes = list(inv.lignes.select_related('produit').prefetch_related('produit__lots').order_by('produit__type', 'produit__nom'))

    if request.method == 'POST' and inv.statut == 'brouillon':
        lignes_modifiees = []
        for ligne in lignes:
            val = request.POST.get(f'reel_{ligne.produit.pk}', '').strip()
            if val:
                try:
                    ligne.stock_reel = Decimal(str(val))
                    lignes_modifiees.append(ligne)
                except Exception:
                    pass
        if lignes_modifiees:
            LigneInventairePharmacie.objects.bulk_update(lignes_modifiees, ['stock_reel'])

        if request.POST.get('action') == 'valider':
            with transaction.atomic():
                lignes_ecart = [l for l in lignes if l.ecart != 0]
                # Verrouille et précharge en une fois tout le stock concerné
                # au lieu d'une requête + une écriture par ligne en écart.
                sp_par_produit = {
                    sp.produit_id: sp for sp in
                    StockPharmacie.objects.select_for_update().filter(
                        pharmacie=pharmacie, produit_id__in=[l.produit_id for l in lignes_ecart],
                    )
                }
                mouvements = []
                sp_a_maj = []
                for ligne in lignes_ecart:
                    sp = sp_par_produit.get(ligne.produit_id)
                    if not sp:
                        continue
                    ecart = ligne.stock_reel - ligne.stock_theorique
                    avant = float(sp.quantite)
                    apres = float(ligne.stock_reel)
                    mouvements.append(MouvementPharmacie(
                        pharmacie=pharmacie, produit=ligne.produit,
                        type='ajustement', quantite=ecart,
                        stock_avant=avant, stock_apres=apres,
                        reference=inv.numero,
                        notes=f'Ajustement inventaire {inv.numero}',
                        cree_par=request.user,
                    ))
                    sp.quantite = Decimal(str(apres))
                    sp_a_maj.append(sp)
                    if ecart > 0:
                        _incrementer_lot_pharmacie(
                            ligne.produit, pharmacie, ecart,
                            numero_lot=f'INVENTAIRE-{inv.numero}',
                        )
                    elif ecart < 0:
                        _decrementer_lots_pharmacie(ligne.produit, pharmacie, -ecart)

                if mouvements:
                    MouvementPharmacie.objects.bulk_create(mouvements)
                    StockPharmacie.objects.bulk_update(sp_a_maj, ['quantite'])

                inv.statut = 'valide'
                inv.valide_par = request.user
                inv.date_validation = timezone.now()
                inv.save(update_fields=['statut', 'valide_par', 'date_validation'])
            messages.success(request, f'Inventaire {inv.numero} validé. Stock ajusté.')
            return redirect('pharmacie_inventaire_detail', pharmacie=pharmacie, pk=inv.pk)
        else:
            messages.success(request, 'Quantités enregistrées.')
        lignes = list(inv.lignes.select_related('produit').order_by('produit__type', 'produit__nom'))

    stats = {
        'total': len(lignes),
        'avec_ecart': sum(1 for l in lignes if l.ecart != 0),
        'manquants': sum(1 for l in lignes if l.ecart < 0),
        'excedents': sum(1 for l in lignes if l.ecart > 0),
    }

    lots_par_produit = {}
    for lot in LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=[l.produit_id for l in lignes], quantite_actuelle__gt=0
    ):
        lots_par_produit.setdefault(lot.produit_id, []).append(lot)
    for ligne in lignes:
        ligne.lots_disponibles = lots_par_produit.get(ligne.produit_id, [])

    return render(request, 'pharmacie/inventaire_detail.html', {
        'pharmacie': pharmacie, 'label': label,
        'inv': inv, 'lignes': lignes, 'stats': stats,
    })


@login_required(login_url='login')
@require_POST
def pharmacie_inventaire_supprimer(request, pharmacie, pk):
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    inv = get_object_or_404(InventairePharmacie, pk=pk, pharmacie=pharmacie)
    if inv.statut != 'brouillon':
        messages.error(request, "Seuls les inventaires en brouillon peuvent être supprimés.")
        return redirect('pharmacie_inventaire_list', pharmacie=pharmacie)
    numero = inv.numero
    inv.delete()
    messages.success(request, f"Inventaire {numero} supprimé.")
    return redirect('pharmacie_inventaire_list', pharmacie=pharmacie)


@login_required(login_url='login')
def pharmacie_inventaire_print(request, pharmacie, pk):
    """Compte-rendu imprimable d'un inventaire (en cours ou validé), avec les
    écarts constatés — même gabarit que stock/inventaire/print.html."""
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    inv = get_object_or_404(InventairePharmacie, pk=pk, pharmacie=pharmacie)
    lignes = list(inv.lignes.select_related('produit', 'produit__unite_mesure').order_by('produit__type', 'produit__nom'))
    stats = {
        'total':      len(lignes),
        'excedents':  sum(1 for l in lignes if l.ecart > 0),
        'manquants':  sum(1 for l in lignes if l.ecart < 0),
        'neutres':    sum(1 for l in lignes if l.ecart == 0),
    }
    return render(request, 'pharmacie/inventaire_print.html', {
        'pharmacie': pharmacie, 'label': label,
        'inv': inv, 'lignes': lignes, 'stats': stats,
        'today': timezone.now().date(),
    })


def _attacher_lots_pharmacie(pharmacie, stock_items):
    """Pose `lots_disponibles` sur chaque item, comme pharmacie_inventaire_nouveau.
    Partagé avec la feuille de comptage (écran et Excel) : l'un et l'autre
    montrent le même lot/péremption de référence."""
    lots_par_produit = {}
    for lot in LotPharmacie.objects.filter(
        pharmacie=pharmacie, produit_id__in=[sp.produit_id for sp in stock_items], quantite_actuelle__gt=0
    ).order_by('-date_reception'):
        lots_par_produit.setdefault(lot.produit_id, []).append(lot)
    for sp in stock_items:
        sp.lots_disponibles = lots_par_produit.get(sp.produit_id, [])
    return stock_items


@login_required(login_url='login')
def pharmacie_inventaire_feuille_comptage(request, pharmacie):
    """Feuille de comptage vierge : les produits en stock de cette pharmacie,
    avec leur stock système, à imprimer et remplir à la main (ou en Excel)
    avant de ressaisir les chiffres via 'Nouvel inventaire' ou l'import."""
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    stock_items = list(
        StockPharmacie.objects.filter(pharmacie=pharmacie)
        .select_related('produit', 'produit__unite_mesure').order_by('produit__type', 'produit__nom')
    )
    _attacher_lots_pharmacie(pharmacie, stock_items)
    return render(request, 'pharmacie/inventaire_feuille_comptage.html', {
        'pharmacie': pharmacie, 'label': label,
        'stock_items': stock_items, 'today': timezone.now().date(),
    })


_PH_FEUILLE_COMPTAGE_HDR = [
    'Code', 'Désignation', 'Type', 'N° de lot actuel', 'Péremption actuelle',
    'Stock système', 'Unité', 'Stock réel compté', 'Observations',
]
_PH_FEUILLE_COMPTAGE_TYPE_LABEL = {'medicament': 'Médicament', 'consommable': 'Consommable', 'equipement': 'Équipement'}


@login_required(login_url='login')
def pharmacie_inventaire_feuille_comptage_excel(request, pharmacie):
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    from services.views import _export_file
    stock_items = list(
        StockPharmacie.objects.filter(pharmacie=pharmacie)
        .select_related('produit', 'produit__unite_mesure').order_by('produit__type', 'produit__nom')
    )
    _attacher_lots_pharmacie(pharmacie, stock_items)
    rows = [
        [sp.produit.code, sp.produit.nom, _PH_FEUILLE_COMPTAGE_TYPE_LABEL.get(sp.produit.type, sp.produit.type),
         ' / '.join(l.numero_lot for l in sp.lots_disponibles) or '',
         ' / '.join(l.date_peremption.strftime('%d/%m/%Y') for l in sp.lots_disponibles if l.date_peremption) or '',
         float(sp.quantite), sp.produit.unite_mesure.nom if sp.produit.unite_mesure else '', '', '']
        for sp in stock_items
    ]
    return _export_file('xlsx', f'feuille_comptage_pharmacie_{pharmacie}', _PH_FEUILLE_COMPTAGE_HDR, rows, None, borders=True)


@login_required(login_url='login')
@require_POST
def pharmacie_inventaire_import(request, pharmacie):
    """Crée un inventaire de pharmacie à partir d'une feuille de comptage
    réimportée (mêmes colonnes que pharmacie_inventaire_feuille_comptage_excel).
    Comme pharmacie_inventaire_nouveau, chaque produit en stock reçoit une
    ligne — une quantité manquante ou invalide retombe sur le stock système,
    plutôt que d'exclure le produit (ce module n'a pas la notion de produit
    volontairement omis de l'inventaire). « N° de lot actuel » et « Péremption
    actuelle » ne sont que des rappels sur la feuille : LigneInventairePharmacie
    ne porte pas ces champs (contrairement au stock central), ils ne sont donc
    jamais relus ici — une correction de lot se fait depuis le module Stock."""
    if not can_manage_pharmacie(request.user):
        raise PermissionDenied
    get_pharmacie_or_404(request, pharmacie)
    upload = request.FILES.get('fichier')
    if not upload:
        messages.error(request, 'Veuillez sélectionner un fichier.')
        return redirect('pharmacie_inventaire_nouveau', pharmacie=pharmacie)

    from decimal import Decimal
    from services.views import _parse_upload
    data, err = _parse_upload(upload)
    if err:
        messages.error(request, err)
        return redirect('pharmacie_inventaire_nouveau', pharmacie=pharmacie)
    if not data:
        messages.error(request, 'Le fichier ne contient aucune ligne exploitable.')
        return redirect('pharmacie_inventaire_nouveau', pharmacie=pharmacie)

    stock_par_code = {
        sp.produit.code: sp for sp in
        StockPharmacie.objects.filter(pharmacie=pharmacie).select_related('produit')
    }

    inv = InventairePharmacie.objects.create(
        pharmacie=pharmacie, date_inventaire=timezone.now().date(),
        notes=f"Importé depuis le fichier « {upload.name} ».",
        cree_par=request.user,
    )
    nouvelles_lignes = []
    erreurs = []
    for i, row in enumerate(data, start=2):
        code = str(row.get('Code') or '').strip()
        if not code:
            continue
        sp = stock_par_code.get(code)
        if sp is None:
            erreurs.append(f"Ligne {i} : code « {code} » introuvable dans le stock de {PHARMACIES_DICT[pharmacie]} — ignorée.")
            continue
        val = row.get('Stock réel compté')
        val = '' if val is None else str(val).strip()
        try:
            stock_reel = Decimal(str(val).replace(',', '.')) if val else sp.quantite
        except Exception:
            erreurs.append(f"Ligne {i} : quantité « {val} » invalide pour « {code} » — stock système conservé.")
            stock_reel = sp.quantite
        nouvelles_lignes.append(LigneInventairePharmacie(
            inventaire=inv, produit=sp.produit,
            stock_theorique=sp.quantite, stock_reel=stock_reel,
            notes=str(row.get('Observations') or '').strip(),
        ))

    if not nouvelles_lignes:
        inv.delete()
        messages.warning(request, "Aucune ligne exploitable dans le fichier : aucun inventaire n'a été créé.")
        return redirect('pharmacie_inventaire_nouveau', pharmacie=pharmacie)

    LigneInventairePharmacie.objects.bulk_create(nouvelles_lignes)
    messages.success(request, f"Inventaire {inv.numero} créé depuis le fichier importé ({len(nouvelles_lignes)} ligne(s)).")
    for e in erreurs[:10]:
        messages.warning(request, e)
    if len(erreurs) > 10:
        messages.warning(request, f"+ {len(erreurs) - 10} autre(s) ligne(s) ignorée(s).")
    return redirect('pharmacie_inventaire_detail', pharmacie=pharmacie, pk=inv.pk)


@login_required(login_url='login')
def pharmacie_rapport_mensuel(request, pharmacie):
    if not can_view_rapport_financier(request.user):
        raise PermissionDenied
    from decimal import Decimal
    from django.db.models import Sum, Count
    from datetime import date as date_type
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    y, m = today.year, today.month
    mois_list = []
    for _ in range(12):
        mois_list.insert(0, date_type(y, m, 1))
        m -= 1
        if m == 0:
            m = 12
            y -= 1

    borne_debut = mois_list[0]
    from django.db.models.functions import TruncMonth

    ventes_par_mois = {
        row['mois'].strftime('%Y-%m'): row for row in
        VentePharmacie.objects.filter(
            pharmacie=pharmacie, statut='payee', date_vente__date__gte=borne_debut,
        ).annotate(mois=TruncMonth('date_vente')).values('mois').annotate(
            total=Sum('montant_net'), nb=Count('id')
        )
    }
    disp_par_mois = {
        row['mois'].strftime('%Y-%m'): row for row in
        DispensationOrdonnance.objects.filter(
            pharmacie=pharmacie, date__date__gte=borne_debut,
        ).annotate(mois=TruncMonth('date')).values('mois').annotate(nb=Count('id'))
    }

    import calendar

    ventes_mois = []
    disp_mois = []
    for mo in mois_list:
        cle = mo.strftime('%Y-%m')
        agg = ventes_par_mois.get(cle)
        comptoir = float(agg['total'] or 0) if agg else 0.0
        fin_mois = mo.replace(day=calendar.monthrange(mo.year, mo.month)[1])
        ordonnances = float(_recette_ordonnances(pharmacie, mo, fin_mois))
        ventes_mois.append({
            'label': mo.strftime('%b %Y'),
            'comptoir': comptoir,
            'ordonnances': ordonnances,
            'total': comptoir + ordonnances,
            'nb': (agg['nb'] if agg else 0) or 0,
        })
        disp = disp_par_mois.get(cle)
        disp_mois.append({'label': mo.strftime('%b %Y'), 'nb': (disp['nb'] if disp else 0) or 0})

    from .models import LigneVente
    mois_actuel = date_type(today.year, today.month, 1)
    top_produits = LigneVente.objects.filter(
        vente__pharmacie=pharmacie,
        vente__date_vente__year=mois_actuel.year,
        vente__date_vente__month=mois_actuel.month,
        vente__statut='payee',
    ).values('produit__nom').annotate(
        qte=Sum('quantite'), montant=Sum('montant')
    ).order_by('-montant')[:10]

    return render(request, 'pharmacie/rapport_mensuel.html', {
        'pharmacie': pharmacie, 'label': label, 'today': today,
        'ventes_mois': ventes_mois, 'disp_mois': disp_mois,
        'top_produits': top_produits,
        'total_annee': sum(m['total'] for m in ventes_mois),
        'total_comptoir_annee': sum(m['comptoir'] for m in ventes_mois),
        'total_ordonnances_annee': sum(m['ordonnances'] for m in ventes_mois),
        'total_disp': sum(m['nb'] for m in disp_mois),
        'chart_labels': [m['label'] for m in ventes_mois],
        'chart_ventes': [m['total'] for m in ventes_mois],
        'chart_disp':   [m['nb'] for m in disp_mois],
    })


@login_required(login_url='login')
def pharmacie_rapport_dispensation(request, pharmacie):
    if not can_view_rapport_financier(request.user):
        raise PermissionDenied
    from django.db.models import Count
    get_pharmacie_or_404(request, pharmacie)
    label = PHARMACIES_DICT[pharmacie]
    today = timezone.now().date()

    mois_str = request.GET.get('mois', today.strftime('%Y-%m'))
    try:
        annee, mois = int(mois_str[:4]), int(mois_str[5:7])
    except Exception:
        annee, mois = today.year, today.month

    dispensations = DispensationOrdonnance.objects.filter(
        pharmacie=pharmacie, date__year=annee, date__month=mois,
    ).select_related(
        'ordonnance__consultation__patient',
        'ordonnance__consultation__medecin',
        'dispense_par',
    ).prefetch_related('lignes__produit').order_by('-date')

    stats = dispensations.aggregate(
        total=Count('id'),
        completes=Count('id', filter=Q(statut='complete')),
        partielles=Count('id', filter=Q(statut='partielle')),
    )

    return render(request, 'pharmacie/rapport_dispensation.html', {
        'pharmacie': pharmacie, 'label': label,
        'dispensations': dispensations, 'stats': stats,
        'mois_str': mois_str, 'today': today,
    })


@login_required(login_url='login')
def pharmacie_comparaison(request, pharmacie):
    get_pharmacie_or_404(request, pharmacie)
    # Affiche systématiquement le stock des DEUX pharmacies : le contrôle
    # d'accès à une seule (ci-dessus) ne suffit pas, il faut être autorisé à
    # voir l'ensemble — même exigence que les rapports financiers transverses.
    if not request.user.is_superuser and not can_view_rapport_financier(request.user):
        raise PermissionDenied("Vous n'avez pas accès à la comparaison entre pharmacies.")
    label = PHARMACIES_DICT[pharmacie]

    all_produits = Produit.objects.filter(actif=True).order_by('type', 'nom')
    ph1_code = PHARMACIES_WALE[0][0]; ph1_label = PHARMACIES_WALE[0][1]
    ph2_code = PHARMACIES_WALE[1][0]; ph2_label = PHARMACIES_WALE[1][1]

    stocks = {}
    for sp in StockPharmacie.objects.filter(
        pharmacie__in=[ph1_code, ph2_code]
    ).select_related('produit'):
        stocks.setdefault(sp.produit_id, {})[sp.pharmacie] = float(sp.quantite)

    produits_data = []
    for p in all_produits:
        s = stocks.get(p.pk, {})
        q1 = s.get(ph1_code, 0); q2 = s.get(ph2_code, 0)
        if q1 > 0 or q2 > 0:
            produits_data.append({
                'produit': p, 'qte1': q1, 'qte2': q2, 'total': q1 + q2,
            })

    return render(request, 'pharmacie/comparaison.html', {
        'pharmacie': pharmacie, 'label': label,
        'produits_data': produits_data,
        'ph1_code': ph1_code, 'ph1_label': ph1_label,
        'ph2_code': ph2_code, 'ph2_label': ph2_label,
    })
