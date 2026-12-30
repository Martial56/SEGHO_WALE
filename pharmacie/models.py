from django.db import models, transaction
from django.contrib.auth.models import User
from django.utils import timezone


def _numero_auto(model, prefixe, field='numero'):
    """
    Génère un numéro séquentiel PREFIXAAAANNNN pour `model` (champ `field`).
    select_for_update() sur la dernière ligne du préfixe sérialise les créations
    concurrentes (utile en production PostgreSQL ; sans effet mais sans risque
    sur SQLite, qui sérialise déjà les écritures au niveau de la connexion) —
    même helper que celui déjà utilisé dans achats/models.py.
    """
    annee = timezone.now().year
    prefixe_annee = f'{prefixe}{annee}'
    with transaction.atomic():
        dernier = model.objects.select_for_update().filter(
            **{f'{field}__startswith': prefixe_annee}
        ).order_by(f'-{field}').first()
        seq = (int(getattr(dernier, field)[-4:]) + 1) if dernier else 1
        return f'{prefixe_annee}{seq:04d}'


# ── Ce qui vivait ici ─────────────────────────────────────────────────────
# `CategorieMedicament`, `Medicament`, `LotMedicament`, `CommandePharmacies` et
# un `MouvementStock` homonyme de celui de l'app `stock` formaient la chaîne
# d'origine (9 mai 2026),
# écrite quand le déploiement n'avait qu'une pharmacie : un seul `stock_actuel`
# par médicament, sans notion de centre. La réécriture du 30 mai lui a substitué
# `stock.Produit` (le catalogue et la réserve centrale) et `StockPharmacie` (une
# quantité par pharmacie), mais l'ancienne est restée branchée quatre mois sur
# les ordonnances, avec des prix qui avaient divergé — 50 F le paracétamol côté
# prescription, 25 F côté comptoir. Ses tables sont vides et ses lecteurs sont
# passés à la nouvelle : elle est supprimée par les migrations 0011 à 0013.
#
# `CommandePharmacies` portait 24 en-têtes de commande fournisseur sans aucune
# ligne de détail, qu'aucun écran n'ouvrait — le module `achats` fait ce travail
# depuis. Ses 24 lignes ont été exportées avant suppression.

# ── Module Pharmacie Walé ─────────────────────────────────────────────────

PHARMACIES_WALE = [
    ('wale_toumbokro',    'Walé Toumbokro'),
    ('wale_yamoussoukro', 'Walé Yamoussoukro'),
]

# Rattache chaque pharmacie au centre (app centres) dont elle dépend, pour
# cloisonner l'accès et les ordonnances par centre — voir pharmacie/views.py.
PHARMACIE_CENTRE_CODE = {
    'wale_toumbokro':    'TOUMBOKRO',
    'wale_yamoussoukro': 'WALE',
}


class StockPharmacie(models.Model):
    """Stock disponible dans chaque pharmacie (alimenté par les dotations)."""
    pharmacie   = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    produit     = models.ForeignKey('stock.Produit', on_delete=models.CASCADE, related_name='stocks_pharmacie')
    quantite    = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    date_maj    = models.DateTimeField(auto_now=True)

    def __str__(self): return f"{self.get_pharmacie_display()} — {self.produit.nom} ({self.quantite})"
    class Meta:
        verbose_name = "Stock pharmacie"
        unique_together = ('pharmacie', 'produit')
        ordering = ['pharmacie', 'produit__nom']


class LotPharmacie(models.Model):
    """Lot physiquement présent dans une pharmacie — contrepartie, côté
    pharmacie, de stock.LotProduit (le lot du stock central).

    Sans ce suivi, StockPharmacie.quantite n'est qu'un total par produit sans
    aucune notion de lot : le contrôle de péremption au comptoir ne pouvait
    regarder que les lots du stock central, pas ce qui est réellement sur
    l'étagère de CETTE pharmacie — un lot central peut périmer après avoir
    été entièrement expédié (faux blocage), ou au contraire le central peut
    recevoir un lot frais pendant qu'un vieux lot périmé traîne encore en
    rayon (vente autorisée à tort). `numero_lot` conserve son identité même
    si le lot central correspondant change par la suite.
    """
    pharmacie         = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    produit           = models.ForeignKey('stock.Produit', on_delete=models.CASCADE, related_name='lots_pharmacie')
    numero_lot        = models.CharField(max_length=50)
    date_peremption   = models.DateField(null=True, blank=True)
    quantite_actuelle = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    date_reception    = models.DateField(default=timezone.now)

    @property
    def est_perime(self):
        return bool(self.date_peremption and self.date_peremption < timezone.now().date())

    @property
    def jours_restants(self):
        if not self.date_peremption:
            return None
        return (self.date_peremption - timezone.now().date()).days

    def __str__(self): return f"{self.produit.nom} — Lot {self.numero_lot} ({self.get_pharmacie_display()})"

    class Meta:
        verbose_name = "Lot (pharmacie)"
        verbose_name_plural = "Lots (pharmacie)"
        unique_together = ('pharmacie', 'produit', 'numero_lot')
        ordering = ['date_peremption']


class MouvementPharmacie(models.Model):
    """Traçabilité des mouvements internes à chaque pharmacie."""
    TYPE_CHOICES = [
        ('initial',     'Stock initial'),
        ('entree',      'Entrée (dotation)'),
        ('dispensation','Dispensation ordonnance'),
        ('vente',       'Vente caisse'),
        # La facturation est une seconde porte de sortie, distincte du comptoir :
        # les deux se lisent séparément dans le journal de la pharmacie.
        ('facture',     'Facture encaissée'),
        ('retour',      'Retour produit'),
        ('ajustement',  'Ajustement'),
    ]
    pharmacie   = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    produit     = models.ForeignKey('stock.Produit', on_delete=models.CASCADE, related_name='mouvements_pharmacie')
    type        = models.CharField(max_length=20, choices=TYPE_CHOICES)
    quantite    = models.DecimalField(max_digits=12, decimal_places=2)
    stock_avant = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    stock_apres = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    date        = models.DateTimeField(auto_now_add=True)
    reference   = models.CharField(max_length=100, blank=True)
    notes       = models.TextField(blank=True)
    cree_par    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='mouvements_pharmacie')

    def __str__(self): return f"{self.get_pharmacie_display()} — {self.produit.nom} ({self.get_type_display()})"
    class Meta:
        verbose_name = "Mouvement pharmacie"
        ordering = ['-date']
        indexes = [
            models.Index(fields=['pharmacie', '-date']),
        ]


class DispensationOrdonnance(models.Model):
    """Lien entre une ordonnance et sa dispensation dans une pharmacie."""
    STATUT_CHOICES = [
        ('complete',  'Complète'),
        ('partielle', 'Partielle'),
    ]
    pharmacie    = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    ordonnance   = models.OneToOneField('consultations.Ordonnance', on_delete=models.CASCADE, related_name='dispensation')
    statut       = models.CharField(max_length=20, choices=STATUT_CHOICES, default='complete')
    date         = models.DateTimeField(auto_now_add=True)
    notes        = models.TextField(blank=True)
    dispense_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='dispensations')

    def __str__(self): return f"Dispensation {self.ordonnance.numero} — {self.get_pharmacie_display()}"
    class Meta:
        verbose_name = "Dispensation ordonnance"
        ordering = ['-date']
        indexes = [
            models.Index(fields=['pharmacie', '-date']),
        ]


class LigneDispensation(models.Model):
    """Détail des produits dispensés pour une ordonnance."""
    dispensation       = models.ForeignKey(DispensationOrdonnance, on_delete=models.CASCADE, related_name='lignes')
    produit            = models.ForeignKey('stock.Produit', on_delete=models.PROTECT, null=True, blank=True)
    medicament_libre   = models.CharField(max_length=200, blank=True)
    quantite_prescrite = models.IntegerField(default=1)
    quantite_dispensee = models.IntegerField(default=0)
    achete_ailleurs    = models.BooleanField(default=False, help_text="Le patient a obtenu ce médicament dans une autre pharmacie")
    notes              = models.CharField(max_length=200, blank=True)

    def __str__(self): return f"{self.produit or self.medicament_libre} × {self.quantite_dispensee}"
    class Meta:
        verbose_name = "Ligne de dispensation"


class VentePharmacie(models.Model):
    MODES_PAIEMENT = [
        ('especes',      'Espèces'),
        ('mobile_money', 'Mobile Money'),
        ('assurance',    'Assurance'),
    ]
    STATUTS = [
        ('payee',   'Payée'),
        ('annulee', 'Annulée'),
    ]
    pharmacie     = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    numero        = models.CharField(max_length=20, unique=True, editable=False)
    patient       = models.ForeignKey('patients.Patient', on_delete=models.SET_NULL, null=True, blank=True, related_name='ventes_pharmacie')
    ordonnance    = models.ForeignKey('consultations.Ordonnance', on_delete=models.SET_NULL, null=True, blank=True, related_name='ventes_pharmacie')
    date_vente    = models.DateTimeField(auto_now_add=True)
    mode_paiement = models.CharField(max_length=20, choices=MODES_PAIEMENT, default='especes')
    montant_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    remise        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    montant_net   = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    statut        = models.CharField(max_length=20, choices=STATUTS, default='payee')
    notes         = models.TextField(blank=True)
    cree_par      = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ventes_pharmacie')
    # Session de la caissière qui a encaissé la vente : l'argent entre dans sa
    # pochette et doit figurer dans son point de caisse (comptabilite.caisse.
    # resume_session). PROTECT : une session ne disparaît pas sous ses ventes.
    session       = models.ForeignKey('comptabilite.SessionCaissiere', on_delete=models.PROTECT,
                                      null=True, blank=True, related_name='ventes_pharmacie')
    # Mobile Money : l'opérateur (Wave, Orange Money, MoMo…) dit sur quel
    # compte marchand l'argent est arrivé, comme pour Paiement.operateur ; le
    # n° de transaction (facultatif) empêche de compter deux fois le même.
    operateur     = models.ForeignKey('comptabilite.CompteTresorerie', on_delete=models.PROTECT,
                                      null=True, blank=True, related_name='ventes_pharmacie',
                                      verbose_name="Opérateur Mobile Money",
                                      limit_choices_to={'type': 'mobile_money'})
    reference     = models.CharField("N° de transaction", max_length=100, blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            self.numero = _numero_auto(VentePharmacie, 'VNT')
        # Une remise ne peut ni être négative ni dépasser le montant total —
        # sinon montant_net devient négatif et fausse tous les rapports
        # financiers qui en font la somme.
        self.remise = max(0, min(self.remise, self.montant_total))
        self.montant_net = self.montant_total - self.remise
        super().save(*args, **kwargs)

    def __str__(self): return f"Vente {self.numero}"
    class Meta:
        verbose_name = "Vente pharmacie"
        ordering = ['-date_vente']
        indexes = [
            models.Index(fields=['pharmacie', 'date_vente']),
        ]


class LigneVente(models.Model):
    vente         = models.ForeignKey(VentePharmacie, on_delete=models.CASCADE, related_name='lignes')
    produit       = models.ForeignKey('stock.Produit', on_delete=models.PROTECT)
    quantite      = models.DecimalField(max_digits=10, decimal_places=2)
    prix_unitaire = models.DecimalField(max_digits=12, decimal_places=2)
    montant       = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    def save(self, *args, **kwargs):
        self.montant = self.quantite * self.prix_unitaire
        super().save(*args, **kwargs)

    def __str__(self): return f"{self.produit.nom} x {self.quantite}"
    class Meta:
        verbose_name = "Ligne de vente"


class SortieLot(models.Model):
    """Quel lot est parti, chez qui : la trace qui permet un rappel de lot.

    Le stock savait déjà *décompter* le bon lot (FEFO), mais l'information
    s'arrêtait là : la ligne remise au patient ne disait que « Paracétamol × 2 ».
    Quand un fabricant rappelle un lot, il fallait alors prévenir tous les
    patients servis de ce produit, ou aucun.

    Une ligne par lot touché : deux boîtes prises sur deux lots font deux
    lignes. `numero_lot` et `date_peremption` sont recopiés du lot au moment
    de la sortie, pour que la trace survive à la disparition ou à la
    correction du lot. Une quantité qu'aucun lot ne couvrait est tracée elle
    aussi, avec `lot` vide et `numero_lot` vide : mieux vaut savoir qu'on ne
    sait pas que de croire la liste complète.

    Une annulation (vente, facture) ne supprime rien : elle marque la ligne
    `annulee` et remet la quantité sur le lot d'origine.
    """
    ORIGINES = [
        ('dispensation', 'Dispensation d\'ordonnance'),
        ('vente',        'Vente au comptoir'),
        ('facture',      'Facture payée en caisse'),
    ]
    pharmacie          = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    produit            = models.ForeignKey('stock.Produit', on_delete=models.PROTECT, related_name='sorties_lot')
    lot                = models.ForeignKey(LotPharmacie, on_delete=models.SET_NULL, null=True, blank=True, related_name='sorties')
    numero_lot         = models.CharField(max_length=50, blank=True, db_index=True)
    date_peremption    = models.DateField(null=True, blank=True)
    quantite           = models.DecimalField(max_digits=12, decimal_places=2)
    origine            = models.CharField(max_length=20, choices=ORIGINES)
    reference          = models.CharField(max_length=30, blank=True, help_text="N° de facture ou de vente")
    patient            = models.ForeignKey('patients.Patient', on_delete=models.SET_NULL, null=True, blank=True, related_name='sorties_lot')
    ligne_dispensation = models.ForeignKey(LigneDispensation, on_delete=models.CASCADE, null=True, blank=True, related_name='lots')
    ligne_vente        = models.ForeignKey(LigneVente, on_delete=models.CASCADE, null=True, blank=True, related_name='lots')
    date               = models.DateTimeField(default=timezone.now)
    annulee            = models.BooleanField(default=False)
    date_annulation    = models.DateTimeField(null=True, blank=True)
    cree_par           = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='sorties_lot')

    @property
    def lot_inconnu(self):
        return not self.numero_lot

    def __str__(self):
        return f"{self.produit.nom} — lot {self.numero_lot or '?'} × {self.quantite}"

    class Meta:
        verbose_name = "Sortie de lot"
        verbose_name_plural = "Sorties de lots"
        ordering = ['-date']
        indexes = [
            models.Index(fields=['pharmacie', 'produit']),
            models.Index(fields=['reference']),
        ]


class InventairePharmacie(models.Model):
    STATUTS = [('brouillon', 'Brouillon'), ('valide', 'Validé')]
    pharmacie         = models.CharField(max_length=30, choices=PHARMACIES_WALE)
    numero            = models.CharField(max_length=20, unique=True, editable=False)
    date_inventaire   = models.DateField()
    statut            = models.CharField(max_length=20, choices=STATUTS, default='brouillon')
    notes             = models.TextField(blank=True)
    cree_par          = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='inventaires_pharmacie')
    valide_par        = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='inventaires_pharmacie_valides')
    date_validation   = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            self.numero = _numero_auto(InventairePharmacie, 'INV-PH')
        super().save(*args, **kwargs)

    def __str__(self): return f"Inventaire {self.numero}"
    class Meta:
        verbose_name = "Inventaire pharmacie"
        ordering = ['-date_inventaire']
        indexes = [
            models.Index(fields=['pharmacie', 'statut']),
        ]


class LigneInventairePharmacie(models.Model):
    inventaire      = models.ForeignKey(InventairePharmacie, on_delete=models.CASCADE, related_name='lignes')
    produit         = models.ForeignKey('stock.Produit', on_delete=models.PROTECT)
    stock_theorique = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    stock_reel      = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes           = models.CharField(max_length=200, blank=True)

    @property
    def ecart(self):
        return self.stock_reel - self.stock_theorique

    def __str__(self): return f"{self.produit.nom} — écart {self.ecart}"
    class Meta:
        verbose_name = "Ligne inventaire pharmacie"


class PharmaciePermissions(models.Model):
    """Modèle technique sans table, uniquement porteur de permissions Django
    personnalisées : elles apparaissent dans l'onglet « Permissions de
    l'utilisateur » de la fiche utilisateur de l'admin et peuvent y être
    cochées directement, sans devoir créer au préalable un groupe portant un
    nom précis attendu par le code (voir pharmacie/views.py)."""

    class Meta:
        managed = False
        default_permissions = ()
        permissions = [
            ('gerer_stock_pharmacie', "Peut gérer le stock d'une pharmacie (dispensation, dotation, inventaire, retours, livraisons)"),
            ('valider_vente_pharmacie', 'Peut valider ou annuler une vente en pharmacie'),
            ('voir_rapport_financier_pharmacie', 'Peut voir les rapports financiers de la pharmacie (recettes, chiffre d\'affaires)'),
        ]
