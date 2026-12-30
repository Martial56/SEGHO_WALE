"""Lots de pharmacie : décompte FEFO et traçabilité lot → patient.

Ce module rassemble ce qui touche aux lots en rayon, pour que toutes les
portes de sortie (dispensation, vente au comptoir, facture payée en caisse)
décomptent et tracent de la même façon. Il ne dépend pas des vues : la
facturation l'appelle sans importer `pharmacie.views`.

Le principe de la traçabilité tient en une règle : **chaque fois qu'un lot
perd des unités au profit d'un patient, une `SortieLot` le dit**. Le choix du
lot ne change pas (FEFO, automatique) ; on se contente de ne plus oublier
lequel a été pris.
"""

from decimal import Decimal

from django.utils import timezone

from .models import LotPharmacie, SortieLot


def decrementer_lots(produit, pharmacie, qte):
    """Décrémente les lots d'une pharmacie en FEFO et dit lesquels.

    Lots non périmés les plus proches de la péremption d'abord, repli sur les
    lots périmés si les valides ne couvrent pas toute la quantité — même
    logique que la dotation côté stock central. À appeler dans une
    transaction, après verrouillage de la ligne StockPharmacie.

    Renvoie `(pris, reste)` : la liste des `(lot, quantité prise)` et la
    quantité qu'aucun lot ne couvrait (stock initial importé sans lot, par
    exemple). Les appelants qui ne tracent rien peuvent l'ignorer.
    """
    qte_restante = float(qte)
    today = timezone.now().date()
    lots = list(
        LotPharmacie.objects.select_for_update()
        .filter(produit=produit, pharmacie=pharmacie, quantite_actuelle__gt=0)
        .order_by('date_peremption')
    )
    valides = [l for l in lots if not l.date_peremption or l.date_peremption >= today]
    perimes = [l for l in lots if l.date_peremption and l.date_peremption < today]
    pris_par_lot = []
    for lot in valides + perimes:
        if qte_restante <= 0:
            break
        pris = min(float(lot.quantite_actuelle), qte_restante)
        lot.quantite_actuelle = max(0, float(lot.quantite_actuelle) - pris)
        lot.save(update_fields=['quantite_actuelle'])
        qte_restante -= pris
        pris_par_lot.append((lot, pris))
    return pris_par_lot, max(0.0, qte_restante)


def incrementer_lot(produit, pharmacie, qte, numero_lot, date_peremption=None):
    """Crée ou incrémente un lot de pharmacie. Utilisé pour les mouvements
    sans lot d'origine précis (retour, annulation sans trace, excédent
    d'inventaire) — `numero_lot` identifie alors un lot « générique » sans
    date de péremption connue, jamais bloqué par `_stock_entierement_perime`,
    plutôt que de laisser le total StockPharmacie se désynchroniser de la
    somme des lots."""
    lot, created = LotPharmacie.objects.select_for_update().get_or_create(
        pharmacie=pharmacie, produit=produit, numero_lot=numero_lot,
        defaults={'quantite_actuelle': qte, 'date_peremption': date_peremption},
    )
    if not created:
        lot.quantite_actuelle = float(lot.quantite_actuelle) + float(qte)
        lot.save(update_fields=['quantite_actuelle'])
    return lot


def sortir_et_tracer(produit, pharmacie, qte, *, origine, reference='',
                     patient=None, ligne_dispensation=None, ligne_vente=None,
                     user=None):
    """Décompte `qte` en FEFO et enregistre une `SortieLot` par lot touché.

    La part qu'aucun lot ne couvrait est tracée elle aussi, sans lot : le
    rappel affichera alors « lot inconnu » plutôt que de laisser croire que
    la liste des patients est complète.
    """
    pris, reste = decrementer_lots(produit, pharmacie, qte)
    commun = dict(
        pharmacie=pharmacie, produit=produit, origine=origine,
        reference=reference or '', patient=patient,
        ligne_dispensation=ligne_dispensation, ligne_vente=ligne_vente,
        cree_par=user,
    )
    sorties = [
        SortieLot(lot=lot, numero_lot=lot.numero_lot,
                  date_peremption=lot.date_peremption,
                  quantite=Decimal(str(q)), **commun)
        for lot, q in pris
    ]
    if reste > 0:
        sorties.append(SortieLot(lot=None, numero_lot='', date_peremption=None,
                                 quantite=Decimal(str(reste)), **commun))
    SortieLot.objects.bulk_create(sorties)
    return sorties


def restituer_sorties(sorties):
    """Remet en rayon, sur leur lot d'origine, des sorties annulées.

    Ce qui sortait sans lot revient sans lot, comme c'était parti : aucun lot
    n'avait été décompté, aucun n'est crédité. Si le lot d'origine a disparu
    entre-temps, il est recréé sous le même numéro et la même péremption —
    la boîte rendue n'a pas changé de lot. Chaque sortie est marquée
    `annulee` : la trace reste, le rappel l'affichera comme rendue.
    """
    maintenant = timezone.now()
    for s in sorties:
        if s.annulee:
            continue
        if s.numero_lot:
            if s.lot_id and LotPharmacie.objects.filter(pk=s.lot_id).exists():
                lot = LotPharmacie.objects.select_for_update().get(pk=s.lot_id)
                lot.quantite_actuelle = float(lot.quantite_actuelle) + float(s.quantite)
                lot.save(update_fields=['quantite_actuelle'])
            else:
                lot = incrementer_lot(s.produit, s.pharmacie, s.quantite,
                                      numero_lot=s.numero_lot,
                                      date_peremption=s.date_peremption)
                s.lot = lot
        s.annulee = True
        s.date_annulation = maintenant
        s.save(update_fields=['annulee', 'date_annulation', 'lot'])


def patient_de_ordonnance(ordonnance):
    """Le patient d'une ordonnance, qu'elle vienne d'une consultation ou
    d'une saisie directe (`Ordonnance.patient`)."""
    if ordonnance is None:
        return None
    if ordonnance.patient_id:
        return ordonnance.patient
    consultation = getattr(ordonnance, 'consultation', None)
    return getattr(consultation, 'patient', None) if consultation else None
