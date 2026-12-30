from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from facturation.models import Caisse, Facture, Paiement
from patients.models import Patient

from . import caisse as regles
from .models import JourneeCaisse, SessionCaissiere


def _caisse(**champs):
    """Caisse avec son sous-compte 571 désigné, comme le fait l'expert-comptable
    dans les correspondances (le logiciel n'en crée pas)."""
    from .models import Compte, Correspondance
    caisse = Caisse.objects.create(**champs)
    pris = Correspondance.objects.filter(cle__startswith='caisse:').values_list('compte_id', flat=True)
    compte = Compte.objects.imputables().filter(numero__startswith='571').exclude(pk__in=pris).first()
    Correspondance.objects.create(cle=f'caisse:{caisse.code}', libelle=f'Caisse {caisse.nom}', compte=compte)
    return caisse


def _perm(user, app, codename):
    user.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=codename))
    # Le cache des permissions est posé au premier `has_perm` : on repart d'un
    # objet neuf pour qu'il voie la permission ajoutée.
    return User.objects.get(pk=user.pk)


def _caissiere(nom):
    user = User.objects.create_user(nom, password='x', first_name=nom.capitalize())
    user = _perm(user, 'facturation', 'can_encaisser')
    return _perm(user, 'facturation', 'add_facture')


def _superviseur(nom='chef'):
    user = User.objects.create_user(nom, password='x')
    return _perm(user, 'comptabilite', 'superviser_caisse')


def _patient():
    return Patient.objects.create(nom='Kouassi', prenoms='Ama', date_naissance='1990-06-01',
                                  sexe='F', telephone='0700000000')


def _facture(montant=Decimal('5000'), patient=None):
    return Facture.objects.create(patient=patient or _patient(), type_facture='consultation',
                                  statut='emise', montant_total=montant)


def _client(user):
    client = Client()
    client.force_login(user)
    return client


def _annulable(user):
    return _perm(user, 'facturation', 'can_annuler_facture')


def _payer(user, facture, montant, mode='especes', operateur='Wave', transaction=None):
    donnees = {'pay_montant': str(montant), 'pay_mode': mode}
    if mode == 'mobile_money':
        from .models import CompteTresorerie
        donnees['pay_operateur'] = CompteTresorerie.objects.get(libelle=operateur).pk
        donnees['pay_transaction'] = transaction or f'TX-{facture.pk}-{montant}'
    return _client(user).post(reverse('facturation:payer', args=[facture.pk]), donnees)


class TestOuverture(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.mariam = _caissiere('mariam')

    def test_ouvrir_cree_la_journee_et_la_session(self):
        session = regles.ouvrir_session(self.awa, self.caisse, Decimal('20000'))
        self.assertEqual(session.journee.caisse, self.caisse)
        self.assertEqual(session.journee.date_journee, timezone.localdate())
        self.assertEqual(session.fonds_initial, Decimal('20000'))
        self.assertTrue(session.numero.startswith('SES'))

    def test_deux_caissieres_partagent_la_meme_journee(self):
        s1 = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        s2 = regles.ouvrir_session(self.mariam, self.caisse, Decimal('0'))
        self.assertEqual(s1.journee_id, s2.journee_id)
        self.assertEqual(JourneeCaisse.objects.count(), 1)
        self.assertEqual(SessionCaissiere.objects.filter(statut='ouverte').count(), 2)

    def test_une_seule_session_ouverte_par_caissiere(self):
        autre = _caisse(nom='Caisse Pharmacie', code='PHA')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.ouvrir_session(self.awa, autre, Decimal('0'))

    def test_caisse_reservee_a_ses_caissieres(self):
        self.caisse.caissiers.add(self.awa)
        with self.assertRaises(regles.ErreurCaisse):
            regles.ouvrir_session(self.mariam, self.caisse, Decimal('0'))
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))

    def test_caisse_sans_caissiere_designee_ouverte_a_tous(self):
        self.assertIn(self.caisse, regles.caisses_autorisees(self.mariam))

    def test_sans_droit_d_encaisser_pas_de_session(self):
        accueil = User.objects.create_user('accueil', password='x')
        with self.assertRaises(regles.ErreurCaisse):
            regles.ouvrir_session(accueil, self.caisse, Decimal('0'))

    def test_journee_cloturee_refuse_une_nouvelle_session(self):
        session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        regles.cloturer_session(session, self.awa, {}, Decimal('0'))
        regles.cloturer_journee(session.journee, self.awa)
        with self.assertRaises(regles.ErreurCaisse):
            regles.ouvrir_session(self.mariam, self.caisse, Decimal('0'))

    def test_ecran_d_ouverture(self):
        client = _client(self.awa)
        self.assertEqual(client.get(reverse('comptabilite:ouvrir')).status_code, 200)
        reponse = client.post(reverse('comptabilite:ouvrir'),
                              {'caisse': self.caisse.pk, 'fonds_initial': '15000'})
        self.assertEqual(reponse.status_code, 302)
        self.assertEqual(regles.session_ouverte(self.awa).fonds_initial, Decimal('15000'))

    def test_la_connexion_d_une_caissiere_mene_a_l_ouverture(self):
        reponse = Client().post(reverse('login'), {'username': 'awa', 'password': 'x'})
        self.assertIn(reverse('comptabilite:ouvrir'), reponse.url.replace('%2F', '/'))


class TestEncaissement(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.mariam = _caissiere('mariam')

    def test_facturation_impossible_sans_caisse_ouverte(self):
        admin = User.objects.create_superuser('admin_fac', password='x')
        patient = _patient()
        url = reverse('facturation:create') + f'?patient={patient.pk}'
        resp = _client(admin).get(url)
        self.assertTrue(resp['Location'].startswith(reverse('comptabilite:ouvrir')))
        resp = _client(admin).post(url, {'patient_id': patient.pk, 'type_facture': 'consultation',
                                         'ligne_libelle_0': 'Consultation', 'ligne_prix_0': '5000',
                                         'ligne_qte_0': '1', 'pay_montant': '5000', 'pay_mode': 'especes'},
                                   follow=True)
        self.assertFalse(Facture.objects.filter(patient=patient).exists())
        self.assertContains(resp, 'choisissez obligatoirement une caisse')
        self.assertContains(resp, 'extra: "popup titre:Caisse%20obligatoire"')   # fenêtre à l'écran

    def test_le_paiement_porte_la_session_et_la_caisse(self):
        session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        facture = _facture()
        _payer(self.awa, facture, 5000)
        paiement = Paiement.objects.get(facture=facture)
        self.assertEqual(paiement.session, session)
        self.assertEqual(paiement.caisse, self.caisse)
        self.assertEqual(paiement.recu_par, self.awa)

    def test_sans_session_pas_d_encaissement(self):
        facture = _facture()
        _payer(self.awa, facture, 5000)
        self.assertFalse(Paiement.objects.filter(facture=facture).exists())
        facture.refresh_from_db()
        self.assertEqual(facture.statut, 'emise')

    def test_session_de_la_veille_refusee(self):
        session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        JourneeCaisse.objects.filter(pk=session.journee_id).update(
            date_journee=timezone.localdate() - timedelta(days=1))
        facture = _facture()
        _payer(self.awa, facture, 5000)
        self.assertFalse(Paiement.objects.filter(facture=facture).exists())

    def test_deux_caissieres_sur_la_meme_caisse_sont_distinguees(self):
        s_awa = regles.ouvrir_session(self.awa, self.caisse, Decimal('10000'))
        s_mariam = regles.ouvrir_session(self.mariam, self.caisse, Decimal('5000'))
        _payer(self.awa, _facture(Decimal('3000')), 3000)
        _payer(self.awa, _facture(Decimal('2000')), 2000, mode='mobile_money')
        _payer(self.mariam, _facture(Decimal('7000')), 7000)

        r_awa = regles.resume_session(s_awa)
        self.assertEqual(r_awa['especes_encaissees'], Decimal('3000'))
        self.assertEqual(r_awa['autres_modes'], Decimal('2000'))
        self.assertEqual(r_awa['especes_attendues'], Decimal('13000'))
        r_mariam = regles.resume_session(s_mariam)
        self.assertEqual(r_mariam['especes_attendues'], Decimal('12000'))

        journee = regles.resume_journee(s_awa.journee)
        self.assertEqual(len(journee['lignes']), 2)
        self.assertEqual(journee['totaux']['especes'], Decimal('10000'))
        self.assertEqual(journee['totaux']['total_encaisse'], Decimal('12000'))

    def test_le_remboursement_sort_de_la_pochette_de_qui_rembourse(self):
        # Awa encaisse ; Mariam annule et rend l'argent : c'est la pochette de
        # Mariam qui baisse, celle d'Awa garde l'encaissement.
        s_awa = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        s_mariam = regles.ouvrir_session(self.mariam, self.caisse, Decimal('5000'))
        facture = _facture(Decimal('4000'))
        _payer(self.awa, facture, 4000)
        _client(_annulable(self.mariam)).post(
            reverse('facturation:annuler', args=[facture.pk]),
            {'motif_annulation': 'Erreur de prestation'})
        self.assertEqual(regles.resume_session(s_awa)['especes_attendues'], Decimal('4000'))
        r = regles.resume_session(s_mariam)
        self.assertEqual(r['especes_remboursees'], Decimal('4000'))
        self.assertEqual(r['especes_attendues'], Decimal('1000'))

    def test_creation_de_facture_renvoie_la_caissiere_ouvrir_sa_caisse(self):
        reponse = _client(self.awa).get(reverse('facturation:create'))
        self.assertEqual(reponse.status_code, 302)
        self.assertTrue(reponse.url.startswith(reverse('comptabilite:ouvrir')))

    def test_la_fiche_ne_propose_que_la_caisse_de_la_session(self):
        _caisse(nom='Caisse Pharmacie', code='PHA')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        contenu = _client(self.awa).get(
            reverse('facturation:detail', args=[_facture().pk])).content.decode()
        self.assertIn('>CAISSE ACCUEIL</option>', contenu)
        self.assertNotIn('>CAISSE PHARMACIE</option>', contenu)


class TestCloture(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.mariam = _caissiere('mariam')
        self.chef = _superviseur()
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('1000'))
        _payer(self.awa, _facture(Decimal('2500')), 2500)

    def test_billetage(self):
        billetage, total = regles.lire_billetage({'n_b2000': '1', 'n_p500': '3', 'n_b1000': ''})
        self.assertEqual(billetage, {'b2000': 1, 'p500': 3})
        self.assertEqual(total, Decimal('3500'))

    def test_billetage_negatif_refuse(self):
        with self.assertRaises(regles.ErreurCaisse):
            regles.lire_billetage({'n_b2000': '-1'})

    def test_cloture_juste(self):
        regles.cloturer_session(self.session, self.awa, {'b2000': 1, 'p500': 3}, Decimal('3500'))
        self.session.refresh_from_db()
        self.assertEqual(self.session.statut, 'cloturee')
        self.assertEqual(self.session.montant_theorique, Decimal('3500'))
        self.assertEqual(self.session.ecart, Decimal('0'))

    def test_ecart_sans_justification_refuse(self):
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_session(self.session, self.awa, {}, Decimal('3000'))
        regles.cloturer_session(self.session, self.awa, {}, Decimal('3000'),
                                justification='Erreur de monnaie')
        self.assertEqual(self.session.ecart, Decimal('-500'))

    def test_ecran_de_cloture(self):
        client = _client(self.awa)
        self.assertEqual(client.get(reverse('comptabilite:cloturer', args=[self.session.pk])).status_code, 200)
        client.post(reverse('comptabilite:cloturer', args=[self.session.pk]),
                    {'n_b2000': '1', 'n_b1000': '1', 'n_p500': '1'})
        self.session.refresh_from_db()
        self.assertEqual(self.session.statut, 'cloturee')
        self.assertEqual(self.session.billetage, {'b2000': 1, 'b1000': 1, 'p500': 1})
        self.assertEqual(client.get(reverse('comptabilite:imprimer', args=[self.session.pk])).status_code, 200)

    def test_une_collegue_ne_cloture_pas_la_session_d_une_autre(self):
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_session(self.session, self.mariam, {}, Decimal('3500'))

    def test_une_collegue_ne_voit_pas_la_session_d_une_autre(self):
        reponse = _client(self.mariam).get(reverse('comptabilite:session', args=[self.session.pk]))
        self.assertEqual(reponse.status_code, 403)

    def test_cloture_d_office_exige_un_motif(self):
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_session(self.session, self.chef, {}, Decimal('3500'))
        regles.cloturer_session(self.session, self.chef, {}, Decimal('3500'),
                                motif_office='Caissière malade, comptage devant témoin')
        self.assertTrue(self.session.cloture_d_office)

    def test_validation(self):
        regles.cloturer_session(self.session, self.awa, {}, Decimal('3500'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.valider_session(self.session, self.awa)
        regles.valider_session(self.session, self.chef, 'Pochette reçue')
        self.assertEqual(self.session.statut, 'validee')

    def test_paiement_refuse_apres_cloture(self):
        regles.cloturer_session(self.session, self.awa, {}, Decimal('3500'))
        facture = _facture()
        _payer(self.awa, facture, 5000)
        self.assertFalse(Paiement.objects.filter(facture=facture).exists())


class TestJournee(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.mariam = _caissiere('mariam')
        self.koffi = _caissiere('koffi')
        self.chef = _superviseur()
        self.s_awa = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.s_mariam = regles.ouvrir_session(self.mariam, self.caisse, Decimal('0'))
        self.journee = self.s_awa.journee

    def test_refusee_tant_qu_une_session_est_ouverte(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_journee(self.journee, self.awa)

    def test_la_caissiere_presente_peut_cloturer(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        regles.cloturer_journee(self.journee, self.mariam)
        self.assertEqual(self.journee.statut, 'cloturee')

    def test_une_caissiere_absente_ne_peut_pas_cloturer(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_journee(self.journee, self.koffi)

    def test_le_superviseur_cloture_et_rouvre(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        regles.cloturer_journee(self.journee, self.chef)
        with self.assertRaises(regles.ErreurCaisse):
            regles.rouvrir_journee(self.journee, self.awa)
        regles.rouvrir_journee(self.journee, self.chef)
        self.assertEqual(self.journee.statut, 'ouverte')

    def _cloturer_tout(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        regles.cloturer_journee(self.journee, self.mariam)

    def test_le_controleur_valide_le_point_journalier(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        with self.assertRaises(regles.ErreurCaisse):           # journée pas encore clôturée
            regles.valider_journee(self.journee, self.chef)
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        regles.cloturer_journee(self.journee, self.mariam)
        with self.assertRaises(regles.ErreurCaisse):           # une caissière n'est pas contrôleur
            regles.valider_journee(self.journee, self.awa)
        regles.valider_journee(self.journee, self.chef, 'Pochettes reçues')
        self.journee.refresh_from_db()
        self.assertEqual((self.journee.statut, self.journee.validee_par), ('validee', self.chef))
        # D'un seul geste, toutes les sessions de la journée.
        self.assertEqual(set(SessionCaissiere.objects.filter(journee=self.journee)
                             .values_list('statut', flat=True)), {'validee'})
        with self.assertRaises(regles.ErreurCaisse):
            regles.valider_journee(self.journee, self.chef)

    def test_la_cloture_du_superviseur_vaut_validation(self):
        regles.cloturer_session(self.s_awa, self.awa, {}, Decimal('0'))
        regles.cloturer_session(self.s_mariam, self.mariam, {}, Decimal('0'))
        regles.cloturer_journee(self.journee, self.chef, 'RAS')
        self.journee.refresh_from_db()
        self.assertEqual((self.journee.statut, self.journee.validee_par), ('validee', self.chef))
        self.assertEqual(set(SessionCaissiere.objects.filter(journee=self.journee)
                             .values_list('statut', flat=True)), {'validee'})

    def test_affichage_de_la_journee(self):
        from facturation.models import Facture
        _payer(self.awa, _facture(Decimal('3000')), 3000)
        regles.cloturer_session(self.s_awa, self.awa, {'b2000': 1, 'p500': 2}, Decimal('3000'))
        regles.cloturer_session(self.s_mariam, self.mariam, {'p500': 1}, Decimal('500'),
                                justification='Trouvé')
        resume = regles.resume_journee(self.journee)
        self.assertEqual(resume['totaux']['par_nature'],
                         [(dict(Facture.TYPE)['consultation'], Decimal('3000'))])
        self.assertEqual([(b['libelle'], b['par_pochette'], b['nombre'], b['montant']) for b in resume['billetage']],
                         [('Billet de 2 000 F', [1, 0], 1, Decimal('2000')),
                          ('Pièce de 500 F', [2, 1], 3, Decimal('1500'))])
        page = _client(self.chef).get(reverse('comptabilite:journee', args=[self.journee.pk])).content.decode()
        for titre in ('Par mode de paiement', 'Par nature de prestation', 'Comptage des pochettes', 'Par caissière',
                      'Clôturer et valider la journée'):
            self.assertIn(titre, page)
        self.assertLess(page.index('Par mode de paiement'), page.index('Par nature de prestation'))
        self.assertLess(page.index('Par nature de prestation'), page.index('Comptage des pochettes'))
        self.assertLess(page.index('Comptage des pochettes'), page.index('Par caissière'))

    def test_rouvrir_annule_le_controle(self):
        self._cloturer_tout()
        regles.valider_journee(self.journee, self.chef)
        regles.rouvrir_journee(self.journee, self.chef)
        self.journee.refresh_from_db()
        self.assertEqual((self.journee.statut, self.journee.validee_par), ('ouverte', None))

    def test_ecran_de_validation(self):
        self._cloturer_tout()
        client = _client(self.chef)
        self.assertIn('Points journaliers à valider', client.get(reverse('comptabilite:journees')).content.decode())
        self.assertIn('Valider le point journalier',
                      client.get(reverse('comptabilite:journee', args=[self.journee.pk])).content.decode())
        _client(self.awa).post(reverse('comptabilite:journee_valider', args=[self.journee.pk]))
        self.journee.refresh_from_db()
        self.assertEqual(self.journee.statut, 'cloturee')      # refusé à la caissière
        client.post(reverse('comptabilite:journee_valider', args=[self.journee.pk]), {'observation': 'OK'})
        self.journee.refresh_from_db()
        self.assertEqual((self.journee.statut, self.journee.observation_validation), ('validee', 'OK'))

    def test_ecrans(self):
        client = _client(self.chef)
        self.assertEqual(client.get(reverse('comptabilite:journees')).status_code, 200)
        contenu = client.get(reverse('comptabilite:journee', args=[self.journee.pk])).content.decode()
        self.assertIn('Awa', contenu)
        self.assertIn('Mariam', contenu)
        self.assertEqual(_client(User.objects.create_user('medecin', password='x'))
                         .get(reverse('comptabilite:journees')).status_code, 403)


# ─── Lot 2 ─────────────────────────────────────────────────────────────────────

from .models import Avoir, MotifGratuite, MotifSortie, SortieCaisse  # noqa: E402


class TestSorties(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC', seuil_sortie=5000)
        self.awa = _caissiere('awa')
        self.chef = _superviseur()
        self.motif = MotifSortie.objects.get(libelle='Transport / course')
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('2000'))
        _payer(self.awa, _facture(Decimal('20000')), 20000)   # pochette : 22 000

    def test_sous_le_seuil_payee_tout_de_suite(self):
        sortie = regles.creer_sortie(self.session, self.awa, self.motif, 'Course taxi', Decimal('3000'))
        self.assertEqual(sortie.statut, 'payee')
        self.assertTrue(sortie.numero.startswith('SOR'))
        self.assertEqual(regles.resume_session(self.session)['especes_attendues'], Decimal('19000'))

    def test_au_dessus_du_seuil_attend_le_superviseur(self):
        sortie = regles.creer_sortie(self.session, self.awa, self.motif, 'Réparation', Decimal('8000'))
        self.assertEqual(sortie.statut, 'en_attente')
        self.assertEqual(regles.resume_session(self.session)['especes_attendues'], Decimal('22000'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.decider_sortie(sortie, self.awa, True)            # pas superviseur
        regles.decider_sortie(sortie, self.chef, True)
        self.assertEqual(sortie.statut, 'payee')
        self.assertEqual(regles.resume_session(self.session)['especes_attendues'], Decimal('14000'))

    def test_refus_exige_une_raison(self):
        sortie = regles.creer_sortie(self.session, self.awa, self.motif, 'Achat', Decimal('8000'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.decider_sortie(sortie, self.chef, False)
        regles.decider_sortie(sortie, self.chef, False, 'Passer par le bon de commande')
        self.assertEqual(sortie.statut, 'refusee')

    def test_pas_plus_que_la_pochette(self):
        with self.assertRaises(regles.ErreurCaisse):
            regles.creer_sortie(self.session, self.awa, self.motif, 'Trop', Decimal('30000'))

    def test_cloture_bloquee_par_une_demande_en_attente(self):
        sortie = regles.creer_sortie(self.session, self.awa, self.motif, 'Achat', Decimal('8000'))
        with self.assertRaises(regles.ErreurCaisse):
            regles.cloturer_session(self.session, self.awa, {}, Decimal('22000'))
        regles.annuler_demande_sortie(sortie, self.awa)
        regles.cloturer_session(self.session, self.awa, {}, Decimal('22000'))
        self.assertEqual(self.session.ecart, Decimal('0'))

    def test_ecran_de_sortie(self):
        client = _client(self.awa)
        self.assertEqual(client.get(reverse('comptabilite:sortie_creer', args=[self.session.pk])).status_code, 200)
        client.post(reverse('comptabilite:sortie_creer', args=[self.session.pk]),
                    {'motif': self.motif.pk, 'libelle': 'Course', 'montant': '1500'})
        self.assertEqual(SortieCaisse.objects.get().montant, Decimal('1500'))

    def test_le_superviseur_decide_depuis_les_journees(self):
        sortie = regles.creer_sortie(self.session, self.awa, self.motif, 'Achat', Decimal('8000'))
        client = _client(self.chef)
        self.assertIn(sortie.numero, client.get(reverse('comptabilite:journees')).content.decode())
        client.post(reverse('comptabilite:sortie_decider', args=[sortie.pk]), {'decision': 'accepter'})
        sortie.refresh_from_db()
        self.assertEqual(sortie.statut, 'payee')


class TestAvoirs(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _annulable(_caissiere('awa'))

    def _annuler(self, facture, **extra):
        donnees = {'motif_annulation': 'Erreur'}
        donnees.update(extra)
        return _client(self.awa).post(reverse('facturation:annuler', args=[facture.pk]), donnees)

    def test_facture_payee_annulee_donne_un_avoir_rembourse(self):
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        facture = _facture(Decimal('6000'))
        _payer(self.awa, facture, 6000)
        self._annuler(facture)
        avoir = Avoir.objects.get(facture=facture)
        self.assertTrue(avoir.numero.startswith('AV'))
        self.assertEqual(avoir.montant, Decimal('6000'))
        self.assertEqual(avoir.montant_rembourse, Decimal('6000'))
        self.assertEqual(avoir.mode_remboursement, 'especes')
        facture.refresh_from_db()
        self.assertEqual(facture.statut, 'annulee')

    def test_rembourser_en_especes_exige_une_caisse_ouverte(self):
        facture = _facture(Decimal('6000'))
        Facture.objects.filter(pk=facture.pk).update(montant_paye=6000, statut='payee')
        self._annuler(facture)
        facture.refresh_from_db()
        self.assertEqual(facture.statut, 'payee')
        self.assertFalse(Avoir.objects.exists())

    def test_rembourser_autrement_sans_caisse(self):
        facture = _facture(Decimal('6000'))
        Facture.objects.filter(pk=facture.pk).update(montant_paye=6000, statut='payee')
        self._annuler(facture, mode_remboursement='mobile_money', reference_remboursement='MM123')
        avoir = Avoir.objects.get(facture=facture)
        self.assertEqual(avoir.mode_remboursement, 'mobile_money')
        self.assertIsNone(avoir.session)

    def test_facture_impayee_avoir_sans_remboursement(self):
        facture = _facture(Decimal('6000'))
        self._annuler(facture)
        avoir = Avoir.objects.get(facture=facture)
        self.assertEqual(avoir.montant_rembourse, Decimal('0'))
        self.assertEqual(avoir.mode_remboursement, '')

    def test_un_brouillon_s_annule_sans_avoir(self):
        facture = _facture(Decimal('6000'))
        Facture.objects.filter(pk=facture.pk).update(statut='brouillon')
        self._annuler(facture)
        self.assertFalse(Avoir.objects.exists())

    def test_l_avoir_parait_sur_la_fiche(self):
        facture = _facture(Decimal('6000'))
        self._annuler(facture)
        avoir = Avoir.objects.get(facture=facture)
        self.assertIn(avoir.numero, _client(self.awa).get(
            reverse('facturation:detail', args=[facture.pk])).content.decode())


class TestGratuites(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.patient = _patient()
        self.indigent = MotifGratuite.objects.get(libelle='Patient indigent')
        self.personnel = MotifGratuite.objects.get(libelle='Personnel du centre')
        self.personnel.remise_max = 50
        self.personnel.save()

    def _creer(self, remise, motif=None):
        avant = Facture.objects.count()
        donnees = {'type_facture': 'consultation', 'montant_assurance': '0',
                   'ticket_moderateur': '0', 'notes': '',
                   'ligne_libelle_0': 'Consultation', 'ligne_qte_0': '1',
                   'ligne_prix_0': '10000', 'ligne_remise_0': str(remise)}
        if motif:
            donnees['motif_remise'] = str(motif.pk)
        _client(self.awa).post(reverse('facturation:create') + f'?patient={self.patient.pk}', donnees)
        if Facture.objects.count() == avant:
            return None
        return Facture.objects.order_by('-pk').first()

    def test_remise_sans_motif_refusee(self):
        self.assertIsNone(self._creer(20))

    def test_remise_avec_motif_acceptee(self):
        facture = self._creer(100, self.indigent)
        self.assertEqual(facture.motif_remise, self.indigent)
        self.assertEqual(facture.montant_total, Decimal('0'))

    def test_plafond_du_motif(self):
        self.assertIsNone(self._creer(80, self.personnel))
        self.awa = _perm(self.awa, 'comptabilite', 'accorder_remise_hors_plafond')
        self.assertIsNotNone(self._creer(80, self.personnel))

    def test_sans_remise_le_motif_est_efface(self):
        facture = self._creer(0, self.indigent)
        self.assertIsNone(facture.motif_remise)

    def test_etat_des_gratuites(self):
        from .gratuites import etat_gratuites
        facture = self._creer(50, self.indigent)
        Facture.objects.filter(pk=facture.pk).update(statut='emise')
        jour = timezone.localdate()
        etat = etat_gratuites(jour.replace(day=1), jour)
        self.assertEqual(etat['total'], Decimal('5000'))
        self.assertEqual(etat['par_motif'][0]['motif'], 'Patient indigent')
        reponse = _client(_perm(self.awa, 'facturation', 'view_facture')).get(reverse('comptabilite:gratuites'))
        self.assertContains(reponse, 'Patient indigent')

    def test_configuration_des_motifs(self):
        admin = User.objects.create_superuser('admin_cfg', password='x')
        client = _client(admin)
        self.assertEqual(client.get(reverse('comptabilite:motifs', args=['gratuite'])).status_code, 200)
        client.post(reverse('comptabilite:motifs', args=['gratuite']),
                    {'libelle': 'Campagne de vaccination', 'remise_max': '100', 'actif': 'on'})
        self.assertTrue(MotifGratuite.objects.filter(libelle='Campagne de vaccination').exists())
        self.assertEqual(_client(self.awa).get(
            reverse('comptabilite:motifs', args=['sortie'])).status_code, 403)



# ─── Lot 3 : plan comptable et écritures automatiques ─────────────────────────

from datetime import date as _date  # noqa: E402

from facturation.models import LigneFacture  # noqa: E402

from . import ecritures as moteur  # noqa: E402
from .models import Compte, Ecriture, Exercice, Journal  # noqa: E402


def _lignes(ecriture):
    """{numéro de compte: (débit, crédit)} d'une écriture."""
    res = {}
    for l in ecriture.lignes.select_related('compte'):
        d, c = res.get(l.compte.numero, (Decimal('0'), Decimal('0')))
        res[l.compte.numero] = (d + l.debit, c + l.credit)
    return res


class TestPlanComptable(TestCase):

    def test_plan_de_l_expert_seul(self):
        import json
        from pathlib import Path
        chemin = Path(__file__).resolve().parent / 'data' / 'plan_expert.json'
        plan = {n: (i, t) for n, i, t, _ in json.loads(chemin.read_text(encoding='utf-8'))}
        self.assertEqual(len(plan), 1463)
        self.assertEqual({c.numero: (c.intitule, c.totalisation) for c in Compte.objects.all()}, plan)
        self.assertFalse(Compte.objects.filter(a_valider=True).exists())

    def test_correspondances_sur_le_plan_de_l_expert(self):
        attendus = {'nature:pharmacie': '70510001', 'nature:consultation': '70520100', 'patient': '41250000',
                    'tiers_payant': '41250001', 'caisse': '57100004', 'fournisseur': '40110000',
                    'remise': '65820000', 'fonds_dedies': '16510000', 'mode:cheque': '52110002'}
        for cle, numero in attendus.items():
            self.assertEqual(moteur.compte(cle).numero, numero, cle)
        for numero in ('4111', '571', '709', '195'):    # comptes semés au départ, supprimés
            self.assertFalse(Compte.objects.filter(numero=numero).exists(), numero)
        self.assertTrue(Compte.objects.get(numero='701').totalisation)

    def test_caisse_sans_compte_designe(self):
        caisse = Caisse.objects.create(nom='Caisse Urgences', code='URG')
        with self.assertRaises(moteur.ErreurCompta):
            moteur.compte_de_caisse(caisse)
        self.assertFalse(Compte.objects.filter(numero__startswith='571', totalisation=False)
                         .exclude(numero__in=['57100001', '57100002', '57100003', '57100004', '57100005']).exists())
        # Désignation à l'écran des correspondances.
        admin = User.objects.create_superuser('admin_urg', password='x')
        client = _client(admin)
        self.assertContains(client.get(reverse('comptabilite:correspondances')), 'caisse:URG')
        compte = Compte.objects.get(numero='57100003')
        client.post(reverse('comptabilite:correspondances'), {f'caisse_{caisse.pk}': compte.pk})
        self.assertEqual(moteur.compte_de_caisse(caisse), compte)

    def test_ecrans_reserves(self):
        caissiere = _caissiere('awa')
        self.assertEqual(_client(caissiere).get(reverse('comptabilite:ecritures')).status_code, 403)
        admin = User.objects.create_superuser('admin3', password='x')
        client = _client(admin)
        for nom in ('ecritures', 'od_saisie', 'plan_comptable', 'correspondances'):
            self.assertEqual(client.get(reverse(f'comptabilite:{nom}')).status_code, 200, nom)

    def test_ajouter_un_compte(self):
        admin = User.objects.create_superuser('admin3b', password='x')
        _client(admin).post(reverse('comptabilite:plan_comptable'),
                            {'numero': '7066', 'intitule': 'Vaccinations', 'actif': 'on'})
        self.assertTrue(Compte.objects.filter(numero='7066').exists())


class TestEcrituresAutomatiques(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _annulable(_caissiere('awa'))
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.jour = timezone.localdate()

    def _facture_avec_remise(self):
        facture = _facture(Decimal('8000'))
        LigneFacture.objects.create(facture=facture, libelle='Consultation', quantite=1,
                                    prix_unitaire=Decimal('10000'), remise=Decimal('20'))
        return facture

    def test_vente_au_prix_plein_et_remise_a_part(self):
        facture = self._facture_avec_remise()
        ecriture = moteur.ecriture_facture(facture)
        self.assertEqual(ecriture.journal.code, 'VTE')
        self.assertEqual(_lignes(ecriture), {'41250000': (Decimal('8000'), 0), '65820000': (Decimal('2000'), 0),
                                             '70520100': (0, Decimal('10000'))})

    def test_paiement_especes_dans_le_journal_de_la_caisse(self):
        facture = _facture(Decimal('5000'))
        _payer(self.awa, facture, 5000)
        ecriture = moteur.ecriture_paiement(Paiement.objects.get(facture=facture))
        self.assertEqual(ecriture.journal.code, 'CAI AC')
        lignes = _lignes(ecriture)
        self.assertEqual(lignes['41250000'], (0, Decimal('5000')))
        compte_caisse = [n for n in lignes if n.startswith('571')][0]
        self.assertNotEqual(compte_caisse, '57100004')     # sous-compte propre à la caisse
        self.assertEqual(lignes[compte_caisse], (Decimal('5000'), 0))

    def test_paiement_mobile_money(self):
        facture = _facture(Decimal('5000'))
        _payer(self.awa, facture, 5000, mode='mobile_money')
        ecriture = moteur.ecriture_paiement(Paiement.objects.get(facture=facture))
        self.assertEqual(ecriture.journal.code, 'OD')
        # Sur le sous-compte de l'opérateur choisi à l'encaissement.
        self.assertEqual(_lignes(ecriture)['55800002'], (Decimal('5000'), 0))

    def test_avoir_et_remboursement(self):
        facture = _facture(Decimal('5000'))
        _payer(self.awa, facture, 5000)
        _client(self.awa).post(reverse('facturation:annuler', args=[facture.pk]),
                               {'motif_annulation': 'Erreur'})
        resultat = moteur.generer(self.jour, self.jour)
        self.assertEqual(resultat['erreurs'], [])
        avoir = Ecriture.objects.get(origine__startswith='avoir:')
        self.assertEqual(_lignes(avoir)['41250000'], (0, Decimal('5000')))
        remboursement = Ecriture.objects.get(origine__startswith='remboursement:')
        self.assertEqual(remboursement.journal.code, 'CAI AC')
        self.assertEqual(_lignes(remboursement)['41250000'], (Decimal('5000'), 0))

    def test_sortie_et_ecart(self):
        _payer(self.awa, _facture(Decimal('20000')), 20000)
        motif = MotifSortie.objects.get(libelle='Transport / course')
        sortie = regles.creer_sortie(self.session, self.awa, motif, 'Course', Decimal('2000'))
        self.assertEqual(_lignes(moteur.ecriture_sortie(sortie))['61830002'], (Decimal('2000'), 0))
        regles.cloturer_session(self.session, self.awa, {}, Decimal('17500'), justification='Erreur de monnaie')
        ecart = moteur.ecriture_ecart(self.session)
        self.assertEqual(_lignes(ecart)['65150010'], (Decimal('500'), 0))

    def test_generation_sans_doublon_et_equilibree(self):
        _payer(self.awa, self._facture_avec_remise(), 8000)
        self.assertEqual(moteur.generer(self.jour, self.jour)['crees'], 0)    # les ventes de caisse attendent
        regles.cloturer_session(self.session, self.awa, {}, Decimal('8000'))
        regles.cloturer_journee(self.session.journee, self.awa)
        chef = _superviseur()
        with self.assertRaises(moteur.ErreurCompta):                          # point journalier pas validé
            moteur.comptabiliser_journee(self.session.journee, chef)
        regles.valider_journee(self.session.journee, chef)
        self.assertEqual(moteur.generer(self.jour, self.jour)['crees'], 0)    # jamais par la génération
        comptabilisees = moteur.comptabiliser_journee(self.session.journee, chef)
        self.assertEqual([e.statut for e in comptabilisees], ['validee'])      # une écriture pour la journée
        with self.assertRaises(moteur.ErreurCompta):
            moteur.comptabiliser_journee(self.session.journee, chef)
        for e in Ecriture.objects.all():
            debit, credit = e.totaux()
            self.assertEqual(debit, credit)

    def test_une_facture_brouillon_n_est_pas_une_vente(self):
        facture = _facture(Decimal('5000'))
        Facture.objects.filter(pk=facture.pk).update(statut='brouillon')
        moteur.generer(self.jour, self.jour)
        self.assertFalse(Ecriture.objects.filter(origine=f'facture:{facture.pk}').exists())

    def test_la_cloture_de_la_journee_ne_comptabilise_pas_les_ventes(self):
        _payer(self.awa, _facture(Decimal('3000')), 3000)
        regles.cloturer_session(self.session, self.awa, {}, Decimal('2500'), justification='Monnaie')
        _client(self.awa).post(reverse('comptabilite:journee_cloturer', args=[self.session.journee_id]))
        self.assertFalse(Ecriture.objects.exists())

    def test_comptabiliser_passe_aussi_les_ecarts(self):
        _payer(self.awa, _facture(Decimal('3000')), 3000)
        regles.cloturer_session(self.session, self.awa, {}, Decimal('2500'), justification='Monnaie')
        regles.cloturer_journee(self.session.journee, self.awa)
        chef = _superviseur()
        regles.valider_journee(self.session.journee, chef)
        moteur.comptabiliser_journee(self.session.journee, chef)
        self.assertEqual(sorted(Ecriture.objects.filter(statut='validee').values_list('origine', flat=True)),
                         [f'ecart:{self.session.pk}', f'journee:{self.session.journee_id}'])
        self.assertTrue(JourneeCaisse.objects.get(pk=self.session.journee_id).est_comptabilisee)


class TestPassageDesEcritures(TestCase):

    def setUp(self):
        self.comptable = User.objects.create_superuser('comptable', password='x')
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        for montant in (1000, 2000, 3000):
            moteur.ecriture_facture(_facture(Decimal(montant)))

    def test_numerotation_continue_a_la_validation(self):
        self.assertTrue(all(e.numero is None for e in Ecriture.objects.all()))
        moteur.valider(list(Ecriture.objects.all()), self.comptable)
        numeros = sorted(Ecriture.objects.values_list('numero', flat=True))
        self.assertEqual(numeros, [1, 2, 3])
        self.assertTrue(Exercice.objects.filter(libelle=str(timezone.localdate().year)).exists())

    def test_validation_par_l_ecran(self):
        ids = list(Ecriture.objects.values_list('pk', flat=True))
        _client(self.comptable).post(reverse('comptabilite:ecritures'),
                                     {'action': 'valider', 'ecriture': ids})
        self.assertEqual(Ecriture.objects.filter(statut='validee').count(), 3)

    def test_une_ecriture_validee_se_contre_passe_et_ne_se_supprime_pas(self):
        ecriture = Ecriture.objects.first()
        moteur.valider([ecriture], self.comptable)
        with self.assertRaises(moteur.ErreurCompta):
            moteur.supprimer_brouillon(ecriture)
        inverse = moteur.contre_passer(ecriture, self.comptable)
        self.assertEqual(inverse.statut, 'brouillon')
        for numero, (d, c) in _lignes(ecriture).items():
            self.assertEqual(_lignes(inverse)[numero], (c, d))
        with self.assertRaises(moteur.ErreurCompta):
            moteur.contre_passer(ecriture, self.comptable)

    def test_exercice_cloture_refuse_les_ecritures(self):
        Exercice.objects.update(statut='cloture')
        with self.assertRaises(moteur.ErreurCompta):
            moteur.valider(list(Ecriture.objects.all()), self.comptable)

    def test_saisie_d_une_operation_diverse(self):
        client = _client(self.comptable)
        od = Journal.objects.get(code='OD')
        base = {'journal': od.pk, 'date': timezone.localdate().isoformat(), 'libelle': 'Salaires',
                'compte_0': '66110000 APPOINTEMENT SALAIRE', 'debit_0': '150000', 'credit_0': '',
                'compte_1': '52110002', 'debit_1': '', 'credit_1': '150000'}
        client.post(reverse('comptabilite:od_saisie'), base)
        ecriture = Ecriture.objects.get(libelle='Salaires')
        self.assertEqual(_lignes(ecriture), {'66110000': (Decimal('150000'), 0), '52110002': (0, Decimal('150000'))})
        desequilibre = dict(base, libelle='Faux', credit_1='100000')
        client.post(reverse('comptabilite:od_saisie'), desequilibre)
        self.assertFalse(Ecriture.objects.filter(libelle='Faux').exists())



# ─── Lot 4 : états ─────────────────────────────────────────────────────────────

from .etats import ETATS  # noqa: E402


class TestEtats(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.chef = User.objects.create_superuser('chef4', password='x')
        session = regles.ouvrir_session(self.awa, self.caisse, Decimal('1000'))
        _payer(self.awa, _facture(Decimal('3000')), 3000)
        _payer(self.awa, _facture(Decimal('2000')), 2000, mode='mobile_money')
        self.impayee = _facture(Decimal('7000'))
        regles.cloturer_session(session, self.awa, {}, Decimal('3500'), justification='Monnaie')
        regles.cloturer_journee(session.journee, self.chef)
        moteur.comptabiliser_journee(session.journee, self.chef)
        jour = timezone.localdate()
        moteur.generer(jour, jour)
        moteur.valider(list(Ecriture.objects.all()), self.chef)
        self.client_chef = _client(self.chef)

    def _etat(self, code, **params):
        params.setdefault('periode', 'jour')
        reponse = self.client_chef.get(reverse('comptabilite:etat', args=[code]), params)
        self.assertEqual(reponse.status_code, 200, code)
        return reponse.context['etat']

    def _total(self, etat, tableau=0):
        return etat['tableaux'][tableau]['lignes'][-1]['cellules']

    def test_tous_les_etats_s_affichent_et_s_exportent(self):
        self.assertEqual(self.client_chef.get(reverse('comptabilite:etats')).status_code, 200)
        for code in ETATS:
            self._etat(code)
            reponse = self.client_chef.get(reverse('comptabilite:etat', args=[code]),
                                           {'periode': 'mois', 'format': 'xlsx'})
            self.assertEqual(reponse['Content-Type'],
                             'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', code)

    def test_recettes(self):
        etat = self._etat('recettes')
        self.assertEqual(self._total(etat)[-1], Decimal('5000'))          # par jour et caisse
        self.assertEqual(self._total(etat, 3)[-1], Decimal('5000'))       # recettes nettes

    def test_balance_equilibree(self):
        total = self._total(self._etat('balance'))
        self.assertEqual(total[4], total[5])      # mouvements débit = crédit
        self.assertEqual(total[6], total[7])      # soldes de fin débit = crédit

    def test_grand_livre_d_un_compte(self):
        etat = self._etat('grand_livre', compte='41250000')
        groupes = [l['cellules'][0] for l in etat['tableaux'][0]['lignes'] if l['type'] == 'groupe']
        self.assertEqual(len(groupes), 1)
        self.assertTrue(groupes[0].startswith('41250000'))

    def test_resultat(self):
        etat = self._etat('resultat')
        # 5 000 de prestations (le paiement suit une facture de 3 000 et une de 2 000 ;
        # la facture impayée de 7 000 est aussi une vente) moins le manquant de 500.
        self.assertEqual(self._total(etat)[-1], Decimal('11500'))

    def test_creances_par_anciennete(self):
        etat = self._etat('creances')
        self.assertEqual(self._total(etat)[5], Decimal('7000'))

    def test_ecarts(self):
        self.assertEqual(self._total(self._etat('ecarts'))[5], Decimal('-500'))

    def test_brouillard(self):
        etat = self._etat('brouillard', caisse=self.caisse.pk)
        # fonds 1 000 + 3 000 encaissés − 500 de manquant = 3 500 comptés
        self.assertEqual(self._total(etat)[5], Decimal('3500'))

    def test_controle_tout_est_comptabilise(self):
        lignes = self._etat('controle')['tableaux'][0]['lignes']
        valeurs = {l['cellules'][0]: l['cellules'][1] for l in lignes}
        self.assertEqual(valeurs['Factures non comptabilisées'], 0)
        self.assertEqual(valeurs['Paiements non comptabilisés'], 0)
        self.assertEqual(valeurs['Écritures en brouillon'], 0)

    def test_droits(self):
        self.assertEqual(_client(self.awa).get(reverse('comptabilite:etats')).status_code, 403)
        lecteur = _perm(User.objects.create_user('lecteur', password='x'), 'facturation', 'view_facture')
        client = _client(lecteur)
        self.assertEqual(client.get(reverse('comptabilite:etat', args=['recettes'])).status_code, 200)
        self.assertEqual(client.get(reverse('comptabilite:etat', args=['balance'])).status_code, 403)

    def test_le_menu_etats_suit_les_groupes_et_les_droits(self):
        html = self.client_chef.get(reverse('comptabilite:etat', args=['balance'])).content.decode()
        nav = html[html.index('<nav class="o-nav">'):html.index('</nav>')]
        self.assertLess(nav.index('Caisse et recettes'), nav.index('Recettes'))
        self.assertLess(nav.index('Comptabilité générale'), nav.index('Grand livre'))
        for code in ETATS:
            self.assertIn(reverse('comptabilite:etat', args=[code]), nav)
        lecteur = _perm(User.objects.create_user('lecteur_menu', password='x'), 'facturation', 'view_facture')
        html = _client(lecteur).get(reverse('comptabilite:etat', args=['recettes'])).content.decode()
        nav = html[html.index('<nav class="o-nav">'):html.index('</nav>')]
        self.assertIn(reverse('comptabilite:etat', args=['recettes']), nav)
        self.assertNotIn(reverse('comptabilite:etat', args=['balance']), nav)



# ─── Lot 5 : financements ──────────────────────────────────────────────────────

from . import financements  # noqa: E402
from .models import Bailleur, Convention, Don, LigneBudget, LigneBudgetaire, Versement  # noqa: E402


class TestFinancements(TestCase):
    """Un projet financé de bout en bout : convention, budget, versement,
    dépense imputée depuis la caisse, don affecté, suivi, fonds dédiés."""

    def setUp(self):
        self.admin = User.objects.create_superuser('admin5', password='x')
        self.client_admin = _client(self.admin)
        self.bailleur = Bailleur.objects.create(nom='Fonds mondial', sigle='FM')
        self.jour = timezone.localdate()
        self.convention = Convention.objects.create(
            bailleur=self.bailleur, intitule='Prise en charge du paludisme', date_debut=self.jour.replace(month=1, day=1),
            date_fin=self.jour.replace(month=12, day=31), montant_accorde=Decimal('1000000'),
            compte_ressource=Compte.objects.get(numero='71300200'))
        LigneBudgetaire.objects.create(convention=self.convention, libelle='Transport des agents',
                                       compte=Compte.objects.get(numero='61830002'), montant_prevu=Decimal('100000'))

    def _verser(self, montant):
        v = Versement.objects.create(convention=self.convention, date=self.jour, montant=Decimal(montant), mode='virement')
        return moteur.ecriture_versement(v)

    def _depenser_en_caisse(self, montant):
        caisse = _caisse(nom='Caisse Projet', code='PRJ', seuil_sortie=Decimal('1000000'))
        awa = _caissiere('awa_prj')
        session = regles.ouvrir_session(awa, caisse, Decimal(montant))
        sortie = regles.creer_sortie(session, awa, MotifSortie.objects.get(libelle='Transport / course'),
                                     'Déplacement des relais', Decimal(montant), convention=self.convention)
        return moteur.ecriture_sortie(sortie)

    def test_code_de_convention(self):
        self.assertTrue(self.convention.code.startswith('CONV'))

    def test_versement_credite_le_compte_de_la_convention(self):
        ecriture = self._verser(400000)
        self.assertEqual(ecriture.journal.code, 'BQ SIB')
        lignes = {l.compte.numero: l for l in ecriture.lignes.all()}
        self.assertEqual(lignes['52110002'].debit, Decimal('400000'))
        self.assertEqual(lignes['71300200'].credit, Decimal('400000'))
        self.assertEqual(lignes['71300200'].convention, self.convention)

    def test_suivi_et_budget_prevu_realise(self):
        self._verser(400000)
        self._depenser_en_caisse(30000)
        s = financements.suivi(self.convention)
        self.assertEqual(s['recu'], Decimal('400000'))
        self.assertEqual(s['depense'], Decimal('30000'))
        self.assertEqual(s['reste_a_recevoir'], Decimal('600000'))
        self.assertEqual(s['disponible'], Decimal('370000'))
        ligne = s['lignes_budget'][0]
        self.assertEqual((ligne['prevu'], ligne['realise'], ligne['reste']),
                         (Decimal('100000'), Decimal('30000'), Decimal('70000')))
        self.assertEqual(s['hors_budget'], Decimal('0'))

    def test_don_en_nature_et_don_affecte(self):
        don = Don.objects.create(donateur_nom='Pharmacie du Lac', date=self.jour, nature='nature',
                                 montant=Decimal('50000'), description='Paracétamol, 200 boîtes')
        lignes = {l.compte.numero: l for l in moteur.ecriture_don(don).lignes.all()}
        self.assertEqual(lignes['32100000'].debit, Decimal('50000'))
        self.assertEqual(lignes['70410000'].credit, Decimal('50000'))
        affecte = Don.objects.create(donateur=self.bailleur, date=self.jour, nature='especes',
                                     montant=Decimal('20000'), convention=self.convention)
        lignes = {l.compte.numero: l for l in moteur.ecriture_don(affecte).lignes.all()}
        self.assertEqual(lignes['71300200'].convention, self.convention)
        self.assertEqual(financements.suivi(self.convention)['dons'], Decimal('20000'))

    def test_fonds_dedies(self):
        self._verser(400000)
        self._depenser_en_caisse(30000)
        exercice = Exercice.objects.get(libelle=str(self.jour.year))
        calcul = financements.calcul_fonds_dedies(exercice)
        self.assertEqual(calcul[0]['fonds_dedies'], Decimal('370000'))
        constitution, reprise = financements.ecritures_fonds_dedies(exercice, self.admin)
        lignes = {l.compte.numero: l for l in constitution.lignes.all()}
        self.assertEqual(lignes['69110000'].debit, Decimal('370000'))
        self.assertEqual(lignes['16510000'].credit, Decimal('370000'))
        self.assertEqual(reprise.date, exercice.date_fin + timedelta(days=1))
        # La constitution ne compte pas comme une dépense du projet.
        self.assertEqual(financements.suivi(self.convention)['depense'], Decimal('30000'))
        self.assertEqual(financements.ecritures_fonds_dedies(exercice, self.admin), (None, None))

    def test_budget_realise(self):
        self._depenser_en_caisse(30000)
        exercice = Exercice.objects.get(libelle=str(self.jour.year))
        LigneBudget.objects.create(exercice=exercice, compte=Compte.objects.get(numero='61830002'), montant=Decimal('120000'))
        ligne = financements.budget_realise(exercice, self.jour)[0]
        self.assertEqual((ligne['prevu'], ligne['realise']), (Decimal('120000'), Decimal('30000')))

    def test_ecrans(self):
        self._verser(400000)
        don = Don.objects.create(donateur_nom='Anonyme', date=self.jour, montant=Decimal('5000'))
        for url in [reverse('comptabilite:bailleurs'), reverse('comptabilite:conventions'),
                    reverse('comptabilite:convention_nouvelle'),
                    reverse('comptabilite:convention', args=[self.convention.pk]),
                    reverse('comptabilite:convention_modifier', args=[self.convention.pk]),
                    reverse('comptabilite:dons'), reverse('comptabilite:don_nouveau'),
                    reverse('comptabilite:don_recu', args=[don.pk]), reverse('comptabilite:budget'),
                    reverse('comptabilite:fonds_dedies')]:
            self.assertEqual(self.client_admin.get(url).status_code, 200, url)
        for code in ('conventions', 'rapport_convention', 'budget', 'dons'):
            reponse = self.client_admin.get(reverse('comptabilite:etat', args=[code]),
                                            {'periode': 'annee', 'convention': self.convention.pk})
            self.assertEqual(reponse.status_code, 200, code)

    def test_creer_une_convention_avec_son_budget(self):
        self.client_admin.post(reverse('comptabilite:convention_nouvelle'), {
            'bailleur': self.bailleur.pk, 'intitule': 'Santé maternelle', 'date_debut': '2026-01-01',
            'date_fin': '2027-12-31', 'montant_accorde': '500000', 'statut': 'active',
            'compte_ressource': Compte.objects.get(numero='71300200').pk,
            'budget-TOTAL_FORMS': '1', 'budget-INITIAL_FORMS': '0',
            'budget-0-libelle': 'Médicaments', 'budget-0-compte': Compte.objects.get(numero='60210001').pk,
            'budget-0-montant_prevu': '200000'})
        convention = Convention.objects.get(intitule='Santé maternelle')
        self.assertEqual(convention.lignes_budget.get().montant_prevu, Decimal('200000'))

    def test_enregistrer_un_versement_depuis_la_fiche(self):
        self.client_admin.post(reverse('comptabilite:convention', args=[self.convention.pk]),
                               {'date': self.jour.isoformat(), 'montant': '250000', 'mode': 'virement'})
        self.assertEqual(self.convention.versements.get().montant, Decimal('250000'))
        self.assertTrue(Ecriture.objects.filter(origine__startswith='versement:').exists())

    def test_operation_diverse_imputee(self):
        od = Journal.objects.get(code='OD')
        self.client_admin.post(reverse('comptabilite:od_saisie'), {
            'journal': od.pk, 'date': self.jour.isoformat(), 'libelle': 'Prime des relais',
            'compte_0': '66110000', 'debit_0': '45000', 'convention_0': str(self.convention.pk),
            'compte_1': '52110002', 'credit_1': '45000'})
        self.assertEqual(financements.suivi(self.convention)['depense'], Decimal('45000'))

    def test_le_menu_financements(self):
        html = self.client_admin.get(reverse('comptabilite:conventions')).content.decode()
        nav = html[html.index('<nav class="o-nav">'):html.index('</nav>')]
        for nom in ('conventions', 'bailleurs', 'dons', 'budget', 'fonds_dedies'):
            self.assertIn(reverse(f'comptabilite:{nom}'), nav)
        self.assertIn('Financements et dons', nav)
        caissiere = _caissiere('sans_fin')
        html = _client(caissiere).get(reverse('facturation:list')).content.decode()
        self.assertNotIn(reverse('comptabilite:conventions'), html)



# ─── Lot 6 : tiers payants ─────────────────────────────────────────────────────

from patients.models import Assurance  # noqa: E402

from . import assurances as tiers  # noqa: E402
from .models import BordereauAssurance, LigneEcriture, ReglementAssurance  # noqa: E402


class TestAssurances(TestCase):
    """Un patient assuré à 80 % : il paie sa part, l'assureur le reste."""

    def setUp(self):
        self.mugef = Assurance.objects.create(nom='MUGEF-CI', code='MUGEF', taux_prise_en_charge=Decimal('80'))
        self.patient = _patient()
        self.patient.assurance = self.mugef
        self.patient.save()
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa6')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.comptable = User.objects.create_superuser('comptable6', password='x')
        self.client_c = _client(self.comptable)

    def _facture(self, total=10000, assurance=8000):
        f = Facture.objects.create(patient=self.patient, type_facture='consultation', statut='emise',
                                   montant_total=Decimal(total), montant_assurance=Decimal(assurance))
        return Facture.objects.get(pk=f.pk)

    def test_la_facture_reprend_l_assureur_du_patient(self):
        f = self._facture()
        self.assertEqual(f.assurance, self.mugef)
        self.assertEqual((f.part_assurance, f.part_patient), (Decimal('8000'), Decimal('2000')))

    def test_le_patient_regle_sa_part_et_repart(self):
        f = self._facture()
        self.assertFalse(f.reglee_par_le_patient)
        _payer(self.awa, f, 2000)
        f = Facture.objects.get(pk=f.pk)
        self.assertEqual(f.statut, 'emise')                 # l'assureur doit encore
        self.assertTrue(f.reglee_par_le_patient)
        self.assertEqual((f.reste_patient, f.reste_assurance), (Decimal('0'), Decimal('8000')))

    def test_la_fiche_propose_la_part_patient(self):
        f = self._facture()
        html = _client(self.awa).get(reverse('facturation:detail', args=[f.pk])).content.decode()
        self.assertIn('value="2000"', html)

    def test_bordereau_puis_reglement(self):
        f1, f2 = self._facture(), self._facture(5000, 4000)
        for f in (f1, f2):
            _payer(self.awa, f, f.part_patient)
        jour = timezone.localdate()
        bordereau = tiers.preparer_bordereau(self.mugef, jour.replace(day=1), jour, self.comptable)
        self.assertTrue(bordereau.numero.startswith('BOR'))
        self.assertEqual(tiers.contenu_bordereau(bordereau)['total'], Decimal('12000'))
        with self.assertRaises(tiers.ErreurAssurance):        # déjà sur un bordereau
            tiers.preparer_bordereau(self.mugef, jour.replace(day=1), jour, self.comptable)
        tiers.marquer_envoye(bordereau)

        reglement, affectations = tiers.enregistrer_reglement(self.mugef, Decimal('8000'), jour, 'virement',
                                                              self.comptable, 'VIR-1', bordereau)
        self.assertEqual(len(affectations), 1)
        bordereau.refresh_from_db()
        self.assertEqual(bordereau.statut, 'regle_partiel')
        self.assertEqual(Facture.objects.get(pk=f1.pk).statut, 'payee')

        tiers.enregistrer_reglement(self.mugef, Decimal('4000'), jour, 'virement', self.comptable, 'VIR-2', bordereau)
        bordereau.refresh_from_db()
        self.assertEqual(bordereau.statut, 'regle')
        self.assertEqual(tiers.creances(self.mugef), [])

    def test_un_reglement_trop_eleve_est_refuse(self):
        self._facture()
        with self.assertRaises(tiers.ErreurAssurance):
            tiers.enregistrer_reglement(self.mugef, Decimal('9000'), timezone.localdate(), 'virement', self.comptable)
        self.assertFalse(ReglementAssurance.objects.exists())

    def test_ecritures_du_tiers_payant(self):
        f = self._facture()
        _payer(self.awa, f, 2000)
        jour = timezone.localdate()
        tiers.enregistrer_reglement(self.mugef, Decimal('8000'), jour, 'virement', self.comptable)
        session = SessionCaissiere.objects.get()
        regles.cloturer_session(session, self.awa, {}, Decimal('2000'))
        regles.cloturer_journee(session.journee, self.comptable)
        resultat = moteur.generer(jour, jour)
        self.assertEqual(resultat['erreurs'], [])
        moteur.ecriture_journee(session.journee)
        # La journée : la part patient est encaissée (41250000 soldé dans l'écriture),
        # la part de l'assureur reste due par lui.
        vente = Ecriture.objects.get(origine=f'journee:{session.journee_id}')
        lignes = {l.compte.numero: l for l in vente.lignes.all()}
        self.assertNotIn('41250000', lignes)
        self.assertEqual(lignes['41250001'].debit, Decimal('8000'))
        self.assertEqual(lignes['41250001'].tiers, 'MUGEF-CI')
        reglement = Ecriture.objects.get(origine__startswith='reglement:')
        lignes = {l.compte.numero: l for l in reglement.lignes.all()}
        self.assertEqual((lignes['52110002'].debit, lignes['41250001'].credit), (Decimal('8000'), Decimal('8000')))
        # Le paiement « Assurance » issu du règlement n'est pas compté deux fois.
        paiement_assurance = Paiement.objects.get(reglement_assurance__isnull=False)
        self.assertFalse(Ecriture.objects.filter(origine=f'paiement:{paiement_assurance.pk}').exists())
        # Plus rien dû : les comptes 4111 et 4112 de la facture sont soldés.
        from django.db.models import Sum
        for numero in ('41250000', '41250001'):
            t = LigneEcriture.objects.filter(compte__numero=numero).aggregate(d=Sum('debit'), c=Sum('credit'))
            self.assertEqual(t['d'], t['c'], numero)

    def test_balance_agee(self):
        self._facture()
        lignes = tiers.balance_agee(timezone.localdate())
        self.assertEqual(lignes[0]['tranches'][0], Decimal('8000'))

    def test_ecrans_et_etats(self):
        f = self._facture()
        jour = timezone.localdate()
        bordereau = tiers.preparer_bordereau(self.mugef, jour.replace(day=1), jour, self.comptable)
        for url in [reverse('comptabilite:assurances'), reverse('comptabilite:creances_assureur', args=[self.mugef.pk]),
                    reverse('comptabilite:bordereaux'), reverse('comptabilite:bordereau', args=[bordereau.pk]),
                    reverse('comptabilite:bordereau_imprimer', args=[bordereau.pk]), reverse('comptabilite:reglements'),
                    reverse('comptabilite:reglement_nouveau') + f'?bordereau={bordereau.pk}']:
            self.assertEqual(self.client_c.get(url).status_code, 200, url)
        for code in ('creances_assurances', 'reglements_assurances'):
            self.assertEqual(self.client_c.get(reverse('comptabilite:etat', args=[code])).status_code, 200, code)
        self.client_c.post(reverse('comptabilite:reglement_nouveau'), {
            'assurance': self.mugef.pk, 'bordereau': bordereau.pk, 'date': jour.isoformat(),
            'montant': '8000', 'mode': 'cheque', 'reference': 'CHQ-77'})
        f = Facture.objects.get(pk=f.pk)
        # L'assureur a réglé sa part ; le patient n'a pas encore payé la sienne.
        self.assertEqual((f.reste_assurance, f.reste_patient, f.statut), (Decimal('0'), Decimal('2000'), 'emise'))
        html = self.client_c.get(reverse('comptabilite:reglements')).content.decode()
        self.assertIn('CHQ-77', html)


class TestPermissionsEnFrancais(TestCase):
    """Toutes les permissions du module Comptabilité se lisent en français
    dans l'écran d'attribution des droits."""

    def test_aucune_permission_en_anglais(self):
        anglaises = list(Permission.objects.filter(
            content_type__app_label__in=['comptabilite', 'facturation'], name__startswith='Can ')
            .values_list('codename', flat=True))
        self.assertEqual(anglaises, [])

    def test_quelques_libelles(self):
        noms = dict(Permission.objects.filter(content_type__app_label='comptabilite')
                    .values_list('codename', 'name'))
        self.assertEqual(noms['view_ecriture'], 'Peut consulter : écriture comptable')
        self.assertEqual(noms['add_reglementassurance'], "Peut créer : règlement d'assurance")
        self.assertTrue(noms['superviser_caisse'].startswith('Peut superviser les caisses'))
        self.assertTrue(noms['passer_ecritures'].startswith('Peut valider'))



# ─── Lot 7 : trésorerie, rapprochements, refus des assureurs ───────────────────

from . import tresorerie as treso  # noqa: E402
from .models import CompteTresorerie, LigneReleve, RejetAssurance, RemiseBanque  # noqa: E402


class TestTresorerie(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin7', password='x')
        self.client_admin = _client(self.admin)
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa7')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        _payer(self.awa, _facture(Decimal('40000')), 40000)
        self.jour = timezone.localdate()
        self.banque = CompteTresorerie.objects.get(libelle='Banque')

    def test_comptes_de_tresorerie_de_depart(self):
        self.assertEqual(self.banque.compte.numero, '52110002')
        operateurs = {c.libelle: c.compte.numero for c in CompteTresorerie.objects.filter(type='mobile_money', actif=True)}
        self.assertEqual(operateurs, {'Wave': '55800002', 'Orange Money': '55800001', 'MoMo': '55800000'})

    def test_remise_en_banque(self):
        remise = treso.creer_remise(self.caisse, self.banque, Decimal('30000'), self.jour, self.admin, 'BV-1')
        self.assertTrue(remise.numero.startswith('REM'))
        # Le OK de la remise passe ses deux écritures : validées et numérotées.
        for genre in ('sortie', 'entree'):
            ecriture = Ecriture.objects.get(origine=f'remise_{genre}:{remise.pk}')
            self.assertEqual(ecriture.statut, 'validee')
            self.assertIsNotNone(ecriture.numero)
        caisse = moteur.compte_de_caisse(self.caisse)
        # Les ventes du jour n'entrent qu'avec l'écriture de la journée.
        self.assertEqual(treso.solde_comptable(caisse), Decimal('-30000'))
        session = SessionCaissiere.objects.get()
        regles.cloturer_session(session, self.awa, {}, Decimal('40000'))   # comptés à la clôture de session
        regles.cloturer_journee(session.journee, self.admin)
        moteur.comptabiliser_journee(session.journee, self.admin)
        moteur.generer(self.jour, self.jour)
        self.assertEqual(treso.solde_comptable(caisse), Decimal('10000'))
        self.assertEqual(treso.solde_comptable(self.banque.compte), Decimal('30000'))
        self.assertEqual(treso.solde_comptable(moteur.compte('virement_interne')), Decimal('0'))

    def test_le_montant_propose_est_celui_de_la_caisse(self):
        page = self.client_admin.get(reverse('comptabilite:remises')).content.decode()
        self.assertIn('40 000 F en caisse', page.replace('\xa0', ' ').replace('\u202f', ' '))   # encaissé, pas encore comptabilisé

    def test_pas_de_remise_au_dela_de_la_caisse(self):
        with self.assertRaises(treso.ErreurTresorerie):
            treso.creer_remise(self.caisse, self.banque, Decimal('50000'), self.jour, self.admin)
        self.assertFalse(RemiseBanque.objects.exists())

    def test_import_du_releve_deux_formats(self):
        crees, ignorees = treso.importer_releve(
            self.banque, "Date;Libellé;Montant\n01/10/2026;Virement reçu;150 000\n02/10/2026;Agios;-1 200,50\n",
            self.admin)
        self.assertEqual((crees, ignorees), (2, [1]))
        self.assertEqual(LigneReleve.objects.get(libelle='Agios').montant, Decimal('-1200.50'))
        crees, _ = treso.importer_releve(self.banque, "2026-10-03,Frais SMS,500,,REF9\n", self.admin, 'debit_credit')
        self.assertEqual(LigneReleve.objects.get(libelle='Frais SMS').montant, Decimal('-500'))
        # Réimporter ne double rien.
        crees, _ = treso.importer_releve(self.banque, "01/10/2026;Virement reçu;150 000\n", self.admin)
        self.assertEqual(crees, 0)

    def test_rapprochement_automatique_et_etat(self):
        treso.creer_remise(self.caisse, self.banque, Decimal('30000'), self.jour, self.admin, 'BV-1')
        LigneReleve.objects.create(compte_tresorerie=self.banque, date=self.jour, libelle='Versement espèces',
                                   montant=Decimal('30000'))
        frais = LigneReleve.objects.create(compte_tresorerie=self.banque, date=self.jour, libelle='Frais',
                                           montant=Decimal('-2000'))
        self.assertEqual(treso.rapprochement_automatique(self.banque), 1)
        e = treso.etat_rapprochement(self.banque, self.jour)
        self.assertEqual(e['solde_releve'] - e['solde_explique'], Decimal('0'))
        self.assertEqual(len(e['releve_seul']), 1)
        treso.comptabiliser_ligne_releve(frais, moteur.compte('frais_bancaires'), self.admin)
        e = treso.etat_rapprochement(self.banque, self.jour)
        self.assertEqual((e['solde_releve'], e['solde_compta']), (Decimal('28000'), Decimal('28000')))
        self.assertEqual(e['releve_seul'], [])

    def test_rapprochement_manuel_refuse_un_montant_different(self):
        treso.creer_remise(self.caisse, self.banque, Decimal('30000'), self.jour, self.admin)
        ligne = LigneReleve.objects.create(compte_tresorerie=self.banque, date=self.jour, libelle='X',
                                           montant=Decimal('29000'))
        ecriture = treso.ecritures_non_rapprochees(self.banque)[0]
        with self.assertRaises(treso.ErreurTresorerie):
            treso.rapprocher(ligne, ecriture)

    def test_ecrans_et_etats(self):
        for url in [reverse('comptabilite:tresorerie'), reverse('comptabilite:remises'),
                    reverse('comptabilite:comptes_tresorerie'), reverse('comptabilite:rapprochement', args=[self.banque.pk])]:
            self.assertEqual(self.client_admin.get(url).status_code, 200, url)
        for code in ('position_tresorerie', 'rapprochement', 'rejets_assurances'):
            self.assertEqual(self.client_admin.get(reverse('comptabilite:etat', args=[code])).status_code, 200, code)
        self.client_admin.post(reverse('comptabilite:remises'), {
            'caisse': self.caisse.pk, 'compte_tresorerie': self.banque.pk, 'date': self.jour.isoformat(),
            'du': self.jour.isoformat(), 'au': self.jour.isoformat(), 'reference': 'BV-9',
            'ligne': f'{self.caisse.pk}:{self.jour.isoformat()}'})
        self.assertTrue(RemiseBanque.objects.filter(reference='BV-9').exists())
        html = self.client_admin.get(reverse('comptabilite:tresorerie')).content.decode()
        nav = html[html.index('<nav class="o-nav">'):html.index('</nav>')]
        self.assertIn(reverse('comptabilite:rapprochement', args=[self.banque.pk]), nav)


class TestRefusAssurance(TestCase):

    def setUp(self):
        self.mugef = Assurance.objects.create(nom='MUGEF-CI', code='MUGEF', taux_prise_en_charge=Decimal('80'))
        self.patient = _patient()
        self.patient.assurance = self.mugef
        self.patient.save()
        self.admin = User.objects.create_superuser('admin7b', password='x')
        self.jour = timezone.localdate()
        f = Facture.objects.create(patient=self.patient, type_facture='consultation', statut='emise',
                                   montant_total=Decimal('10000'), montant_assurance=Decimal('8000'),
                                   montant_paye=Decimal('2000'))
        self.facture = Facture.objects.get(pk=f.pk)

    def test_report_sur_le_patient(self):
        tiers.rejeter(self.facture, Decimal('3000'), 'patient', 'Acte non couvert', self.jour, self.admin)
        f = Facture.objects.get(pk=self.facture.pk)
        self.assertEqual((f.reste_assurance, f.reste_patient), (Decimal('5000'), Decimal('3000')))
        self.assertEqual(f.statut, 'emise')

    def test_passage_en_perte_solde_la_facture(self):
        tiers.rejeter(self.facture, Decimal('8000'), 'perte', 'Assuré hors droits', self.jour, self.admin)
        f = Facture.objects.get(pk=self.facture.pk)
        self.assertEqual((f.reste_assurance, f.solde_restant, f.statut), (Decimal('0'), Decimal('0'), 'payee'))

    def test_pas_plus_que_le_du(self):
        with self.assertRaises(tiers.ErreurAssurance):
            tiers.rejeter(self.facture, Decimal('9000'), 'perte', 'x', self.jour, self.admin)
        with self.assertRaises(tiers.ErreurAssurance):
            tiers.rejeter(self.facture, Decimal('1000'), 'perte', '  ', self.jour, self.admin)

    def test_ecritures_des_refus(self):
        rejet = tiers.rejeter(self.facture, Decimal('3000'), 'patient', 'Acte non couvert', self.jour, self.admin)
        ecriture = moteur.ecriture_rejet(rejet)
        lignes = {l.compte.numero: l for l in ecriture.lignes.all()}
        self.assertEqual((lignes['41250000'].debit, lignes['41250001'].credit), (Decimal('3000'), Decimal('3000')))
        # La vente reconnaît la part d'origine (8 000), le refus en reporte 3 000 sur le patient.
        vente = {l.compte.numero: l for l in Ecriture.objects.get(origine=f'facture:{self.facture.pk}').lignes.all()}
        self.assertEqual(vente['41250001'].debit, Decimal('8000'))
        perte = tiers.rejeter(Facture.objects.get(pk=self.facture.pk), Decimal('5000'), 'perte', 'Forclusion',
                              self.jour, self.admin)
        lignes = {l.compte.numero: l for l in moteur.ecriture_rejet(perte).lignes.all()}
        self.assertEqual(lignes['65110000'].debit, Decimal('5000'))

    def test_ecran_de_refus(self):
        client = _client(self.admin)
        url = reverse('comptabilite:rejet_assurance', args=[self.facture.pk])
        self.assertEqual(client.get(url).status_code, 200)
        client.post(url, {'montant': '8000', 'decision': 'perte', 'motif': 'Hors délai', 'date': self.jour.isoformat()})
        self.assertEqual(RejetAssurance.objects.get().montant, Decimal('8000'))



# ─── Lot 8 : achats, dons en nature en stock, clôture, états financiers ────────

from stock.models import CommandeStock, LigneCommande, MouvementStock, Produit  # noqa: E402

from . import cloture  # noqa: E402
from . import fournisseurs as achats  # noqa: E402
from .models import FactureFournisseur, LigneDon, ReglementFournisseur  # noqa: E402


def _compte(numero):
    return Compte.objects.get(numero=numero)


class TestAchats(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin8', password='x')
        self.jour = timezone.localdate()

    def _facture(self):
        f = FactureFournisseur(fournisseur='LABOREX', reference='F-123', date=self.jour)
        return achats.enregistrer_facture(f, [(_compte('60210001'), 'Médicaments', Decimal('100000')),
                                              (_compte('60410000'), 'Gants', Decimal('20000'))], self.admin)

    def test_facture_et_reglement(self):
        f = self._facture()
        self.assertTrue(f.numero.startswith('FFO'))
        achat = Ecriture.objects.get(origine=f'facture_fournisseur:{f.pk}')
        self.assertEqual(achat.journal.code, 'ACH')
        self.assertEqual(_lignes(achat), {'60210001': (Decimal('100000'), Decimal('0')),
                                          '60410000': (Decimal('20000'), Decimal('0')),
                                          '40110000': (Decimal('0'), Decimal('120000'))})
        r = achats.regler(f, Decimal('50000'), self.jour, 'virement', self.admin, reference='VIR-1')
        self.assertEqual(_lignes(Ecriture.objects.get(origine=f'reglement_fournisseur:{r.pk}')),
                         {'40110000': (Decimal('50000'), Decimal('0')), '52110002': (Decimal('0'), Decimal('50000'))})
        self.assertEqual(FactureFournisseur.objects.get(pk=f.pk).reste, Decimal('70000'))
        with self.assertRaises(achats.ErreurAchat):
            achats.regler(f, Decimal('80000'), self.jour, 'virement', self.admin)

    def test_reglement_depuis_un_compte_choisi(self):
        f = self._facture()
        mm = CompteTresorerie.objects.get(libelle='Orange Money')
        r = achats.regler(f, Decimal('1000'), self.jour, 'mobile_money', self.admin, compte_tresorerie=mm)
        e = Ecriture.objects.get(origine=f'reglement_fournisseur:{r.pk}')
        self.assertEqual((e.journal.code, _lignes(e)['55800001']), ('OD', (Decimal('0'), Decimal('1000'))))

    def test_compte_hors_charges_refuse(self):
        f = FactureFournisseur(fournisseur='X', date=self.jour)
        with self.assertRaises(achats.ErreurAchat):
            achats.enregistrer_facture(f, [(_compte('41250000'), '', Decimal('100'))], self.admin)
        with self.assertRaises(achats.ErreurAchat):
            achats.enregistrer_facture(f, [], self.admin)

    def test_reprise_d_une_commande_de_stock(self):
        p = Produit.objects.create(nom='Paracétamol 500', type='medicament', prix_achat=Decimal('25'))
        g = Produit.objects.create(nom='Gants', type='consommable', prix_achat=Decimal('50'))
        cmd = CommandeStock.objects.create(statut='recu')
        LigneCommande.objects.create(commande=cmd, produit=p, quantite_commandee=20, quantite_recue=10,
                                     prix_unitaire=Decimal('500'))
        LigneCommande.objects.create(commande=cmd, produit=g, quantite_commandee=4, quantite_recue=4,
                                     prix_unitaire=Decimal('250'))
        lignes = {c.numero: m for c, _, m in achats.lignes_commande_stock(cmd)}
        self.assertEqual(lignes, {'60210001': Decimal('5000'), '60410000': Decimal('1000')})
        reponse = _client(self.admin).get(reverse('comptabilite:facture_fournisseur_nouvelle') + f'?commande_stock={cmd.pk}')
        self.assertContains(reponse, cmd.numero)

    def test_ecrans(self):
        client = _client(self.admin)
        reponse = client.post(reverse('comptabilite:facture_fournisseur_nouvelle'), {
            'fournisseur': 'UBIPHARM', 'reference': 'U-9', 'date': self.jour.isoformat(), 'objet': 'Réassort',
            'nb_lignes': '2', 'compte_0': _compte('60210001').pk, 'libelle_0': 'Antibiotiques', 'montant_0': '45 000',
            'compte_1': '', 'libelle_1': '', 'montant_1': ''})
        f = FactureFournisseur.objects.get(reference='U-9')
        self.assertRedirects(reponse, reverse('comptabilite:facture_fournisseur', args=[f.pk]))
        self.assertEqual(f.montant_total, Decimal('45000'))
        client.post(reverse('comptabilite:facture_fournisseur', args=[f.pk]),
                    {'montant': '45000', 'mode': 'cheque', 'date': self.jour.isoformat(), 'reference': 'CHQ-1'})
        self.assertEqual(ReglementFournisseur.objects.get().montant, Decimal('45000'))
        for url in [reverse('comptabilite:factures_fournisseurs') + '?filtre=toutes',
                    reverse('comptabilite:facture_fournisseur', args=[f.pk]),
                    reverse('comptabilite:facture_fournisseur_modifier', args=[f.pk])]:
            self.assertEqual(client.get(url).status_code, 200, url)
        for code in ('dettes_fournisseurs', 'bilan', 'compte_resultat'):
            self.assertEqual(client.get(reverse('comptabilite:etat', args=[code])).status_code, 200, code)

    def test_dettes_fournisseurs(self):
        f = self._facture()
        achats.regler(f, Decimal('20000'), self.jour, 'virement', self.admin)
        etat = ETATS['dettes_fournisseurs']['fonction'](self.jour, self.jour, {})
        total = etat['tableaux'][0]['lignes'][-1]
        self.assertEqual(total['cellules'][-1], Decimal('100000'))


class TestDonEnStock(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin8b', password='x')
        self.para = Produit.objects.create(nom='Paracétamol 500', type='medicament', prix_achat=Decimal('25'),
                                           stock_actuel=Decimal('100'))
        self.gants = Produit.objects.create(nom='Gants', type='consommable', prix_achat=Decimal('50'))
        self.don = Don.objects.create(donateur_nom='ONG Santé Plus', date=timezone.localdate(), nature='nature',
                                      montant=Decimal('1'), description='Médicaments et gants')

    def test_entree_en_stock_et_ecriture(self):
        achats.entrer_don_en_stock(self.don, [(self.para, Decimal('10'), Decimal('300'), 'L-1', None),
                                              (self.gants, Decimal('5'), Decimal('100'), '', None)], self.admin)
        self.assertEqual(Produit.objects.get(pk=self.para.pk).stock_actuel, Decimal('110'))
        mvt = MouvementStock.objects.get(produit=self.para)
        self.assertEqual((mvt.type, mvt.motif, mvt.reference), ('entree', 'don', self.don.numero))
        self.assertEqual(mvt.lot.numero_lot, 'L-1')
        self.assertEqual(Don.objects.get(pk=self.don.pk).montant, Decimal('3500'))
        ecriture = Ecriture.objects.get(origine=f'don:{self.don.pk}')
        self.assertEqual(_lignes(ecriture), {'32100000': (Decimal('3000'), Decimal('0')),
                                             '33100001': (Decimal('500'), Decimal('0')),
                                             '70410000': (Decimal('0'), Decimal('3500'))})
        with self.assertRaises(achats.ErreurAchat):
            achats.entrer_don_en_stock(self.don, [(self.para, Decimal('1'), Decimal('1'), '', None)], self.admin)

    def test_don_en_especes_refuse(self):
        self.don.nature = 'especes'
        self.don.save()
        with self.assertRaises(achats.ErreurAchat):
            achats.entrer_don_en_stock(self.don, [(self.para, Decimal('1'), Decimal('1'), '', None)], self.admin)

    def test_ecran(self):
        client = _client(self.admin)
        url = reverse('comptabilite:don_stock', args=[self.don.pk])
        self.assertEqual(client.get(url).status_code, 200)
        client.post(url, {f'qte_{self.para.pk}': '4', f'valeur_{self.para.pk}': '250', f'lot_{self.para.pk}': 'X'})
        self.assertEqual(LigneDon.objects.get().montant, Decimal('1000'))
        # Entré en stock, le don ne se modifie plus.
        reponse = client.get(reverse('comptabilite:don_modifier', args=[self.don.pk]))
        self.assertRedirects(reponse, reverse('comptabilite:dons'))


class TestClotureExercice(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin8c', password='x')
        self.e2025 = Exercice.objects.create(libelle='2025', date_debut=_date(2025, 1, 1), date_fin=_date(2025, 12, 31))
        od = moteur.journal('OD')
        ecritures = [
            moteur.creer_ecriture(od, _date(2025, 3, 1), 'Subvention reçue',
                                  [(_compte('52110002'), None, Decimal('100000'), Decimal('0'), ''),
                                   (_compte('71300200'), None, Decimal('0'), Decimal('100000'), '')]),
            moteur.creer_ecriture(moteur.journal('ACH'), _date(2025, 4, 1), 'Achat médicaments',
                                  [(_compte('60210001'), None, Decimal('30000'), Decimal('0'), ''),
                                   (_compte('40110000'), None, Decimal('0'), Decimal('30000'), 'LABOREX')]),
        ]
        moteur.valider(ecritures, self.admin)

    def _cloturer(self):
        return cloture.cloturer(self.e2025, self.admin, malgre_avertissements=True)

    def test_inventaire(self):
        e = cloture.comptabiliser_inventaire(self.e2025, None, {'medicament': Decimal('20000'),
                                                                'consommable': Decimal('0')}, self.admin)
        self.assertEqual(_lignes(e), {'32100000': (Decimal('20000'), Decimal('0')), '60320000': (Decimal('0'), Decimal('20000'))})
        self.assertEqual(e.date, _date(2025, 12, 31))
        # Refaite tant qu'elle est en brouillon : la nouvelle remplace l'ancienne.
        e = cloture.comptabiliser_inventaire(self.e2025, None, {'medicament': Decimal('15000')}, self.admin)
        self.assertEqual(_lignes(e)['32100000'], (Decimal('15000'), Decimal('0')))
        self.assertEqual(Ecriture.objects.filter(origine__startswith='inventaire:').count(), 1)

    def test_controles(self):
        verif = cloture.controles(self.e2025)
        self.assertEqual(verif['bloquants'], [])
        self.assertTrue(any('inventaire' in a for a in verif['avertissements']))
        moteur.creer_ecriture(moteur.journal('OD'), _date(2025, 5, 1), 'Brouillon',
                              [(_compte('52110002'), None, Decimal('1'), Decimal('0'), ''),
                               (_compte('75880000'), None, Decimal('0'), Decimal('1'), '')])
        self.assertTrue(any('brouillon' in b for b in cloture.controles(self.e2025)['bloquants']))
        with self.assertRaises(moteur.ErreurCompta):
            self._cloturer()

    def test_avertissements_a_confirmer(self):
        with self.assertRaises(moteur.ErreurCompta):
            cloture.cloturer(self.e2025, self.admin)
        self.assertEqual(Exercice.objects.get(pk=self.e2025.pk).statut, 'ouvert')

    def test_cloture_et_a_nouveaux(self):
        self._cloturer()
        e = Exercice.objects.get(pk=self.e2025.pk)
        self.assertEqual((e.statut, e.resultat), ('cloture', Decimal('70000')))
        an = Ecriture.objects.get(origine__startswith=f'an:{e.pk}:')
        self.assertEqual((an.journal.code, an.date, an.statut), ('RAN', _date(2026, 1, 1), 'validee'))
        self.assertEqual(_lignes(an), {'52110002': (Decimal('100000'), Decimal('0')),
                                       '40110000': (Decimal('0'), Decimal('30000')),
                                       '12810000': (Decimal('0'), Decimal('70000'))})
        self.assertEqual(an.lignes.get(compte__numero='40110000').tiers, 'LABOREX')
        # L'exercice clos est figé.
        with self.assertRaises(moteur.ErreurCompta):
            moteur.creer_ecriture(moteur.journal('OD'), _date(2025, 6, 1), 'Trop tard',
                                  [(_compte('52110002'), None, Decimal('1'), Decimal('0'), ''),
                                   (_compte('75880000'), None, Decimal('0'), Decimal('1'), '')])

    def test_soldes_apres_cloture_sans_double_compte(self):
        self._cloturer()
        fin = _date(2026, 12, 31)
        self.assertEqual(treso.solde_comptable(_compte('52110002'), fin), Decimal('100000'))
        balance = ETATS['balance']['fonction'](_date(2026, 1, 1), fin, {})
        ligne_521 = next(l for l in balance['tableaux'][0]['lignes'] if l['cellules'][0] == '52110002')
        # À-nouveau en solde de début, pas en mouvement de la période.
        self.assertEqual(ligne_521['cellules'][2:7], [Decimal('100000'), None, None, None, Decimal('100000')])
        bilan = ETATS['bilan']['fonction'](_date(2026, 1, 1), fin, {})
        self.assertFalse(any('Attention' in n for n in bilan['notes']))
        actif = bilan['tableaux'][0]['lignes'][-1]['cellules']
        passif = bilan['tableaux'][1]['lignes'][-1]['cellules']
        self.assertEqual((actif[3], passif[1]), (Decimal('100000'), Decimal('100000')))
        # Le bilan de 2025 reste lisible après sa clôture.
        bilan_2025 = ETATS['bilan']['fonction'](_date(2025, 1, 1), _date(2025, 12, 31), {})
        self.assertEqual(bilan_2025['tableaux'][1]['lignes'][-1]['cellules'][1], Decimal('100000'))

    def test_compte_de_resultat(self):
        cr = ETATS['compte_resultat']['fonction'](_date(2025, 1, 1), _date(2025, 12, 31), {})
        self.assertEqual(cr['tableaux'][0]['lignes'][-1]['cellules'], ['Excédent net', Decimal('70000')])

    def test_bilan_equilibre_avant_cloture(self):
        bilan = ETATS['bilan']['fonction'](_date(2025, 1, 1), _date(2025, 12, 31), {})
        self.assertFalse(any('Attention' in n for n in bilan['notes']))
        passif = {l['cellules'][0]: l['cellules'][1] for l in bilan['tableaux'][1]['lignes'] if l['type'] == 'ligne'}
        self.assertEqual(passif["Résultat de l'exercice (non clôturé)"], Decimal('70000'))
        self.assertEqual(passif['Fournisseurs'], Decimal('30000'))

    def test_rouvrir(self):
        self._cloturer()
        cloture.rouvrir(Exercice.objects.get(pk=self.e2025.pk), self.admin)
        self.assertEqual(Exercice.objects.get(pk=self.e2025.pk).statut, 'ouvert')
        self.assertFalse(Ecriture.objects.filter(origine__startswith='an:').exists())

    def test_ecrans(self):
        client = _client(self.admin)
        self.assertEqual(client.get(reverse('comptabilite:exercices')).status_code, 200)
        url = reverse('comptabilite:exercice', args=[self.e2025.pk])
        self.assertEqual(client.get(url).status_code, 200)
        self.assertContains(client.post(url, {'action': 'verifier'}), 'Points à examiner')
        client.post(url, {'action': 'inventaire', 'valeur_medicament': '5000', 'valeur_consommable': '0'})
        e = Ecriture.objects.get(origine__startswith='inventaire:')
        moteur.valider([e], self.admin)
        client.post(url, {'action': 'cloturer', 'malgre': '1'})
        self.assertEqual(Exercice.objects.get(pk=self.e2025.pk).statut, 'cloture')
        self.assertEqual(client.get(url).status_code, 200)

    def test_cloture_reservee(self):
        user = _perm(User.objects.create_user('compta8', password='x'), 'comptabilite', 'view_exercice')
        client = _client(user)
        url = reverse('comptabilite:exercice', args=[self.e2025.pk])
        self.assertEqual(client.post(url, {'action': 'cloturer', 'malgre': '1'}).status_code, 403)
        self.assertEqual(Exercice.objects.get(pk=self.e2025.pk).statut, 'ouvert')


class TestEcranAssureurs(TestCase):
    """« Assureurs et taux » s'ouvre dans le module, sans passer par l'admin."""

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_ass', password='x')

    def test_ajout_modification_et_menu(self):
        client = _client(self.admin)
        url = reverse('comptabilite:assureurs')
        self.assertEqual(client.get(url).status_code, 200)
        client.post(url, {'nom': 'MUGEF-CI', 'code': 'mugef', 'telephone': '', 'taux_prise_en_charge': '80',
                          'actif': 'on'})
        a = Assurance.objects.get(code='MUGEF')
        client.post(reverse('comptabilite:assureur_modifier', args=[a.pk]),
                    {'nom': 'MUGEF-CI', 'code': 'MUGEF', 'taux_prise_en_charge': '70', 'actif': 'on'})
        self.assertEqual(Assurance.objects.get(pk=a.pk).taux_prise_en_charge, Decimal('70'))
        html = client.get(url).content.decode()
        self.assertNotIn('/admin/patients/assurance/', html)

    def test_taux_borne(self):
        reponse = _client(self.admin).post(reverse('comptabilite:assureurs'),
                                           {'nom': 'X', 'code': 'X', 'taux_prise_en_charge': '120'})
        self.assertContains(reponse, 'entre 0 et 100')
        self.assertFalse(Assurance.objects.filter(code='X').exists())

    def test_reserve(self):
        user = User.objects.create_user('sans_droit', password='x')
        self.assertEqual(_client(user).get(reverse('comptabilite:assureurs')).status_code, 403)


class TestOperateursMobileMoney(TestCase):
    """Un paiement Mobile Money dit par quel opérateur il est arrivé."""

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa_mm')
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))

    def test_operateur_exige_transaction_facultative(self):
        facture = _facture(Decimal('3000'))
        client = _client(self.awa)
        url = reverse('facturation:payer', args=[facture.pk])
        client.post(url, {'pay_montant': '3000', 'pay_mode': 'mobile_money', 'pay_transaction': 'TX1'})
        self.assertFalse(Paiement.objects.filter(facture=facture).exists())
        _payer(self.awa, facture, 1000, mode='mobile_money', operateur='Orange Money', transaction='OM-778')
        client.post(url, {'pay_montant': '2000', 'pay_mode': 'mobile_money',
                          'pay_operateur': CompteTresorerie.objects.get(libelle='Wave').pk, 'pay_transaction': ' '})
        paiements = {p.operateur.libelle: p.reference for p in Paiement.objects.filter(facture=facture)}
        self.assertEqual(paiements, {'Orange Money': 'OM-778', 'Wave': ''})

    def test_ordre_des_operateurs(self):
        from facturation.views import operateurs_mobile_money
        self.assertEqual([o.libelle for o in operateurs_mobile_money()][:3], ['Wave', 'Orange Money', 'MoMo'])

    def test_meme_transaction_refusee(self):
        _payer(self.awa, _facture(Decimal('1000')), 1000, mode='mobile_money', transaction='WV-1')
        doublon = _facture(Decimal('1000'))
        _payer(self.awa, doublon, 1000, mode='mobile_money', transaction='wv-1')
        self.assertFalse(Paiement.objects.filter(facture=doublon).exists())
        # Le même numéro chez un autre opérateur est une autre transaction.
        _payer(self.awa, doublon, 1000, mode='mobile_money', operateur='MoMo', transaction='WV-1')
        self.assertTrue(Paiement.objects.filter(facture=doublon).exists())

    def test_operateur_inactif_refuse(self):
        CompteTresorerie.objects.filter(libelle='Wave').update(actif=False)
        facture = _facture(Decimal('1000'))
        _payer(self.awa, facture, 1000, mode='mobile_money')
        self.assertFalse(Paiement.objects.filter(facture=facture).exists())

    def test_bilan_de_session_et_journee_par_operateur(self):
        _payer(self.awa, _facture(Decimal('2000')), 2000, mode='mobile_money', operateur='Wave')
        _payer(self.awa, _facture(Decimal('3000')), 3000, mode='mobile_money', operateur='Wave')
        _payer(self.awa, _facture(Decimal('1500')), 1500, mode='mobile_money', operateur='Orange Money')
        _payer(self.awa, _facture(Decimal('4000')), 4000)
        modes = {m['libelle']: (m['nb'], m['montant']) for m in regles.resume_session(self.session)['par_mode']}
        self.assertEqual(modes, {'Espèces': (1, Decimal('4000')),
                                 'Mobile Money — Wave': (2, Decimal('5000')),
                                 'Mobile Money — Orange Money': (1, Decimal('1500'))})
        journee = regles.resume_journee(self.session.journee)
        self.assertEqual([m['libelle'] for m in journee['totaux']['par_mode']],
                         ['Espèces', 'Mobile Money — Orange Money', 'Mobile Money — Wave'])
        admin = User.objects.create_superuser('admin_mm', password='x')
        html = _client(admin).get(reverse('comptabilite:journee', args=[self.session.journee.pk])).content.decode()
        self.assertIn('Mobile Money — Wave', html)

    def test_ancien_paiement_sans_operateur(self):
        p = Paiement.objects.create(facture=_facture(Decimal('1000')), montant=Decimal('1000'),
                                    mode_paiement='mobile_money', session=self.session, caisse=self.caisse)
        self.assertEqual(_lignes(moteur.ecriture_paiement(p))['55200000'], (Decimal('1000'), 0))
        libelles = [m['libelle'] for m in regles.resume_session(self.session)['par_mode']]
        self.assertEqual(libelles, ['Mobile Money (opérateur non précisé)'])

    def test_etat_des_recettes(self):
        _payer(self.awa, _facture(Decimal('2500')), 2500, mode='mobile_money', operateur='MoMo')
        jour = timezone.localdate()
        etat = ETATS['recettes']['fonction'](jour, jour, {})
        par_mode = {l['cellules'][0]: l['cellules'][2] for l in etat['tableaux'][1]['lignes'] if l['type'] == 'ligne'}
        self.assertEqual(par_mode, {'Mobile Money — MoMo': Decimal('2500')})

    def test_ecrans_d_encaissement(self):
        facture = _facture(Decimal('1000'))
        html = _client(self.awa).get(reverse('facturation:detail', args=[facture.pk])).content.decode()
        self.assertIn('name="pay_operateur"', html)
        self.assertIn('Orange Money', html)


# ─── Import / export du plan comptable ─────────────────────────────────────────

import io  # noqa: E402

from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402

from . import plan_import  # noqa: E402


def _classeur_sage(lignes):
    """Classeur imitant l'export « Liste des comptes » de Sage 100 : bandeau,
    en-têtes décalés par les cellules fusionnées, en-tête répété en page 2."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append([])
    ws.append([None] * 9 + ['Liste des comptes'])
    ws.append(['CENTRE MEDICO-SOCIAL WALE'])
    entete = ['Type', 'N°compte', None, None, None, None, None, 'Intitulé du compte', None, None, None, None,
              'Raccourci', None, None, None, 'Nature de compte']
    ws.append(entete)
    for i, (type_, numero, intitule, nature) in enumerate(lignes):
        if i == 2:
            ws.append(entete)  # saut de page
        ws.append([type_, numero, None, None, intitule, None, None, None, None, None, None, '', None, None, nature])
    tampon = io.BytesIO()
    wb.save(tampon)
    return SimpleUploadedFile('plan.xlsx', tampon.getvalue())


LIGNES_SAGE = [
    ('Total', '70590000', 'AUTRES VENTES', 'Aucune'),
    ('Détail', '70590001', 'VENTE DE KITS', 'Produit'),
    ('Détail', '57100001', 'CAISSE ACCUEIL', 'Aucune'),
    ('Détail', '57100001', 'DOUBLON', 'Aucune'),
    ('Total', '57100004', 'CAISSE PRINCIPALE', 'Aucune'),
    ('Détail', '70520000', 'SERVICES VENDUS ET PRESTATIONS', 'Produit'),
    ('Détail', '62510000', 'ASSURANCES MULTIRISQUES', 'Charge'),
]


class TestImportPlanComptable(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_plan', password='x')

    def test_lecture_format_sage(self):
        comptes, anomalies = plan_import.lire(_classeur_sage(LIGNES_SAGE))
        par_numero = {c['numero']: c for c in comptes}
        self.assertEqual(len(comptes), 6)
        self.assertEqual(len(anomalies), 1)  # le doublon
        self.assertEqual(par_numero['70590001'],
                         {'numero': '70590001', 'intitule': 'VENTE DE KITS',
                          'totalisation': False, 'nature': 'produit'})
        self.assertTrue(par_numero['70590000']['totalisation'])
        self.assertEqual(par_numero['62510000']['nature'], 'charge')

    def test_fichier_sans_entete(self):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(['bonjour'])
        tampon = io.BytesIO()
        wb.save(tampon)
        with self.assertRaises(plan_import.ErreurImport):
            plan_import.lire(SimpleUploadedFile('x.xlsx', tampon.getvalue()))

    def test_apercu_puis_confirmation(self):
        client = _client(self.admin)
        r = client.post(reverse('comptabilite:plan_comptable_import'), {'fichier': _classeur_sage(LIGNES_SAGE)})
        self.assertRedirects(r, reverse('comptabilite:plan_comptable_import'))
        self.assertFalse(Compte.objects.filter(numero='70590001').exists())  # rien avant confirmation
        apercu = client.get(reverse('comptabilite:plan_comptable_import')).content.decode()
        self.assertIn('Confirmer l', apercu)
        self.assertIn('VENTE DE KITS', apercu)
        client.post(reverse('comptabilite:plan_comptable_import'), {'action': 'confirmer'})
        c = Compte.objects.get(numero='70590001')
        self.assertEqual((c.intitule, c.nature, c.totalisation, c.a_valider),
                         ('VENTE DE KITS', 'produit', False, False))
        self.assertTrue(Compte.objects.get(numero='70590000').totalisation)
        self.assertEqual(Compte.objects.get(numero='70520000').intitule, 'SERVICES VENDUS ET PRESTATIONS')
        # 57100004, désigné par la correspondance « caisse », ne devient pas
        # compte de totalisation (conflit).
        self.assertFalse(Compte.objects.get(numero='57100004').totalisation)
        self.assertNotIn(plan_import_cle(), client.session)

    def test_abandon(self):
        client = _client(self.admin)
        client.post(reverse('comptabilite:plan_comptable_import'), {'fichier': _classeur_sage(LIGNES_SAGE)})
        client.post(reverse('comptabilite:plan_comptable_import'), {'action': 'annuler'})
        self.assertFalse(Compte.objects.filter(numero='70590001').exists())

    def test_import_reserve(self):
        lecteur = _perm(User.objects.create_user('lecteur', password='x'), 'comptabilite', 'view_compte')
        r = _client(lecteur).post(reverse('comptabilite:plan_comptable_import'),
                                  {'fichier': _classeur_sage(LIGNES_SAGE)})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(_client(lecteur).get(reverse('comptabilite:plan_comptable_export')).status_code, 200)

    def test_export_reimportable(self):
        r = _client(self.admin).get(reverse('comptabilite:plan_comptable_export'))
        self.assertEqual(r.status_code, 200)
        comptes, anomalies = plan_import.lire(io.BytesIO(r.content))
        self.assertEqual(anomalies, [])
        self.assertEqual(len(comptes), Compte.objects.count())
        rapport = plan_import.analyser(comptes)
        self.assertEqual((len(rapport['nouveaux']), len(rapport['modifies']), len(rapport['conflits'])), (0, 0, 0))

    def test_compte_de_totalisation_non_imputable(self):
        total = Compte.objects.get(numero='70500000')
        self.assertNotIn(total, Compte.objects.imputables())
        with self.assertRaises(moteur.ErreurCompta):
            moteur.creer_ecriture(Journal.objects.first(), timezone.localdate(), 'Test',
                                  [(total, '', Decimal('100'), None, ''),
                                   (_compte('57100004'), '', None, Decimal('100'), '')])


def plan_import_cle():
    from .vues_compta import CLE_IMPORT_PLAN
    return CLE_IMPORT_PLAN


# ─── Modules Caisse et Comptabilité, documents des ventes ─────────────────────

from facturation.models import LigneFacture  # noqa: E402


class TestModulesCaisseEtComptabilite(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_mod', password='x')

    def test_barre_du_module_caisse(self):
        html = _client(self.admin).get(reverse('facturation:list')).content.decode()
        self.assertIn('Ma caisse', html)
        self.assertIn('Journées de caisse', html)
        self.assertNotIn('Documents des ventes', html)
        self.assertNotIn('>\n    Écritures', html)

    def test_barre_du_module_comptabilite(self):
        html = _client(self.admin).get(reverse('comptabilite:ecritures')).content.decode()
        self.assertIn('Documents des ventes', html)
        self.assertIn('Gratuités', html)
        self.assertNotIn('Ma caisse', html)
        self.assertNotIn('Journées de caisse', html)

    def test_configuration_des_caisses_reste_en_comptabilite(self):
        html = _client(self.admin).get(reverse('facturation:caisses_list')).content.decode()
        self.assertIn('Documents des ventes', html)

    def test_modules_et_menus(self):
        from modules_permissions.models import Module, NavItem
        self.assertEqual(Module.objects.get(code='caisse').name, 'Caisse')
        self.assertEqual(Module.objects.get(code='facturation').url_name, 'comptabilite:accueil')
        for code in ('comptabilite.caisse', 'facturation.list', 'comptabilite.journees'):
            self.assertEqual(NavItem.objects.get(code=code).module.code, 'caisse')
        self.assertEqual(NavItem.objects.get(code='comptabilite.documents_ventes').module.code, 'facturation')

    def test_accueil_de_la_comptabilite(self):
        self.assertRedirects(_client(self.admin).get(reverse('comptabilite:accueil')),
                             reverse('comptabilite:documents_ventes'))


class TestDocumentsDesVentes(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Pharmacie', code='PH')
        self.awa = _caissiere('awa')
        self.chef = _superviseur()
        self.admin = User.objects.create_superuser('admin_dv', password='x')
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.f1 = self._facture([('SERINGUE 5CC', 3, 100), ('GANTS', 2, 200)])
        self.f2 = self._facture([('SERINGUE 5CC', 1, 100)])
        _payer(self.awa, self.f1, 700)
        _payer(self.awa, self.f2, 100)

    def _facture(self, lignes):
        f = _facture(Decimal(sum(q * p for _, q, p in lignes)))
        for libelle, q, p in lignes:
            LigneFacture.objects.create(facture=f, libelle=libelle, quantite=q, prix_unitaire=p)
        return f

    def _valider(self, compte=Decimal('800')):
        regles.cloturer_session(self.session, self.awa, {}, compte)
        regles.valider_session(self.session, self.chef)

    def _documents(self):
        jour = timezone.localdate()
        from . import ventes
        return ventes.documents(jour, jour)

    def test_le_statut_suit_le_circuit_de_la_journee(self):
        self.assertEqual(self._documents(), [])                 # session ouverte : pas encore de document
        regles.cloturer_session(self.session, self.awa, {}, Decimal('800'))
        docs = self._documents()
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]['statut'], 'en_attente')       # le contrôleur n'est pas passé
        regles.cloturer_journee(self.session.journee, self.awa)
        self.assertEqual(self._documents()[0]['statut'], 'en_attente')
        regles.valider_journee(self.session.journee, self.chef)
        d = self._documents()[0]
        self.assertEqual((d['piece'], d['type'], d['statut'], d['total'], d['nb_factures']),
                         (self.session.numero, 'FA', 'a_comptabiliser', Decimal('800'), 2))
        self.assertEqual(d['intitule_client'], 'CLIENT CAISSE PHARMACIE')
        self.assertEqual(d['numero_client'], moteur.compte_de_caisse(self.caisse).numero)

    def test_lignes_regroupees_par_article_et_prix(self):
        self._valider()
        from . import ventes
        doc = ventes.document(self.session)
        lignes = {l['designation']: (l['quantite'], l['montant']) for l in doc['lignes']}
        self.assertEqual(lignes, {'SERINGUE 5CC': (Decimal('4'), Decimal('400')), 'GANTS': (Decimal('2'), Decimal('400'))})
        self.assertEqual(doc['total'], Decimal('800'))

    def test_facture_payee_en_deux_fois_vendue_une_fois(self):
        f3 = self._facture([('CONSULTATION ADULTE', 1, 1000)])
        _payer(self.awa, f3, 400)
        self._valider(Decimal('1200'))
        autre = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        _payer(self.awa, f3, 600)
        regles.cloturer_session(autre, self.awa, {}, Decimal('600'))
        regles.valider_session(autre, self.chef)
        totaux = {d['piece']: d['total'] for d in self._documents()}
        self.assertEqual(totaux, {self.session.numero: Decimal('1800'), autre.numero: Decimal('0')})

    def test_le_comptable_comptabilise_toute_la_journee(self):
        mariam = _caissiere('mariam')
        autre = regles.ouvrir_session(mariam, self.caisse, Decimal('0'))
        _payer(mariam, self._facture([('GANTS', 1, 200)]), 200)
        self._valider()
        regles.cloturer_session(autre, mariam, {}, Decimal('200'))
        regles.cloturer_journee(self.session.journee, self.awa)
        url = reverse('comptabilite:comptabiliser_ventes')
        _client(self.admin).post(url, {'sessions': [self.session.pk]})       # pas encore contrôlée
        self.assertFalse(Ecriture.objects.exists())
        regles.valider_journee(self.session.journee, self.chef)
        _client(self.admin).post(url, {'sessions': [self.session.pk]})       # une seule session cochée
        self.assertEqual({d['piece']: d['statut'] for d in self._documents()},
                         {self.session.numero: 'comptabilise', autre.numero: 'comptabilise'})
        e = Ecriture.objects.get(origine=f'journee:{self.session.journee_id}')
        self.assertEqual((e.statut, e.validee_par), ('validee', self.admin))

    def test_comptabiliser_demande_le_droit_de_passer_les_ecritures(self):
        self._valider()
        regles.cloturer_journee(self.session.journee, self.chef)
        lecteur = _perm(User.objects.create_user('lecteur', password='x'), 'comptabilite', 'view_ecriture')
        page = _client(lecteur).get(reverse('comptabilite:documents_ventes')).content.decode()
        self.assertNotIn('Comptabiliser la sélection', page)
        self.assertIn('Comptabiliser la sélection',
                      _client(self.admin).get(reverse('comptabilite:documents_ventes')).content.decode())
        r = _client(lecteur).post(reverse('comptabilite:comptabiliser_ventes'), {'sessions': [self.session.pk]})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(Ecriture.objects.exists())

    def test_ecrans(self):
        self._valider()
        client = _client(self.admin)
        liste = client.get(reverse('comptabilite:documents_ventes')).content.decode()
        self.assertIn(self.session.numero, liste)
        self.assertIn('CLIENT CAISSE PHARMACIE', liste)
        detail = client.get(reverse('comptabilite:document_vente', args=[self.session.pk])).content.decode()
        self.assertIn('SERINGUE 5CC', detail)
        self.assertIn(self.f1.numero, detail)
        self.assertEqual(_client(self.awa).get(reverse('comptabilite:documents_ventes')).status_code, 403)

    def test_session_ouverte_introuvable(self):
        r = _client(self.admin).get(reverse('comptabilite:document_vente', args=[self.session.pk]))
        self.assertEqual(r.status_code, 404)


class TestJournauxDeLExpert(TestCase):

    def test_journaux_du_fichier_de_l_expert(self):
        codes = set(Journal.objects.values_list('code', flat=True))
        self.assertEqual(codes, {'ACH', 'BQ CC', 'BQ EGP', 'BQ SIB', 'BQDASY', 'BQICLI', 'BQIRC', 'BQMANO',
                                 'BQTENE', 'CAI AC', 'CAI PH', 'CAI PP', 'CAI TB', 'CAISPC', 'OD', 'RAN', 'RAN.',
                                 'SIBDEP', 'VTE'})
        self.assertEqual(Journal.objects.get(code='CAI PH').compte_tresorerie.numero, '57100002')
        self.assertEqual(Journal.objects.get(code='RAN').type, 'an')

    def test_journal_choisi_par_le_compte_de_tresorerie(self):
        self.assertEqual(moteur.journal_de_tresorerie(_compte('52110002')).code, 'BQ SIB')
        self.assertEqual(moteur.journal_de_tresorerie(_compte('57100004')).code, 'CAI PP')
        self.assertEqual(moteur.journal_de_tresorerie(_compte('55800002')).code, 'OD')   # Wave : pas de journal

    def test_ecran(self):
        admin = User.objects.create_superuser('admin_jx', password='x')
        html = _client(admin).get(reverse('comptabilite:journaux')).content.decode()
        self.assertIn('BQ SIB', html)
        self.assertIn('57100001', html)


# ─── Plan tiers de l'expert-comptable ─────────────────────────────────────────

from . import tiers_import  # noqa: E402
from .models import Tiers  # noqa: E402


def _classeur_tiers_sage(lignes):
    """Classeur présenté comme l'export Sage « Liste des tiers » : bandeau,
    en-têtes, valeurs décalées par les cellules fusionnées."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append([None] * 9 + ['Liste des tiers'])
    ws.append(['CENTRE MEDICO-SOCIAL WALE'])
    ws.append(['Type', None, 'Compte tiers', None, None, None, None, 'Intitulé du tiers', None, None, None, None,
               None, None, 'Code postal/Ville'])
    for type_, numero, intitule, ville in lignes:
        ws.append([type_, numero, None, None, None, intitule, None, None, None, None, None, '', ville])
    tampon = io.BytesIO()
    wb.save(tampon)
    return SimpleUploadedFile('PLAN TIERS.xlsx', tampon.getvalue())


class TestPlanTiers(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_tiers', password='x')

    def test_plan_tiers_de_l_expert(self):
        self.assertEqual(Tiers.objects.count(), 453)
        self.assertEqual(Tiers.objects.filter(type='salarie').count(), 257)
        self.assertEqual(Tiers.objects.filter(type='fournisseur').count(), 128)
        t = Tiers.objects.get(numero='40110002')
        self.assertEqual((t.intitule, t.type, t.compte_collectif.numero), ('CIE', 'fournisseur', '40110000'))
        # Le numéro du tiers peut aussi être celui d'un compte : le collectif est son parent.
        self.assertEqual(Tiers.objects.get(numero='41250001').compte_collectif.numero, '41250000')
        self.assertEqual(Tiers.objects.get(numero='48124078').compte_collectif.numero, '48124000')
        self.assertEqual(Tiers.objects.get(numero='42200033').ville, 'TOUMBOKRO')
        self.assertIsNone(Tiers.objects.get(numero='411TBKRO').compte_collectif)

    def test_lecture_format_sage(self):
        tiers, anomalies = tiers_import.lire(_classeur_tiers_sage([
            ('Fournisseur', '40110999', 'NOUVEAU FOURNISSEUR', ''),
            ('Salarié', '42200999', 'KOUAME JEAN', 'YAMOUSSOUKRO'),
            ('Salarié', '42200999', 'DOUBLON', ''),
            ('Client', '411tbkro', 'CAISSE TOUMBOKRO', ''),
        ]))
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(tiers[1], {'numero': '42200999', 'intitule': 'KOUAME JEAN', 'type': 'salarie',
                                    'ville': 'YAMOUSSOUKRO'})
        self.assertEqual(tiers[2]['numero'], '411TBKRO')

    def test_apercu_puis_confirmation(self):
        client = _client(self.admin)
        url = reverse('comptabilite:plan_tiers_import')
        client.post(url, {'fichier': _classeur_tiers_sage([
            ('Fournisseur', '40110999', 'NOUVEAU FOURNISSEUR', ''),
            ('Fournisseur', '40110002', 'CIE (COMPAGNIE IVOIRIENNE D\'ELECTRICITE)', ''),
            ('Fournisseur', '40110003', 'SODECI', ''),
        ])})
        self.assertFalse(Tiers.objects.filter(numero='40110999').exists())  # rien avant confirmation
        apercu = client.get(url).content.decode()
        self.assertIn('NOUVEAU FOURNISSEUR', apercu)
        client.post(url, {'action': 'confirmer'})
        self.assertEqual(Tiers.objects.get(numero='40110999').compte_collectif.numero, '40110000')
        self.assertTrue(Tiers.objects.get(numero='40110002').intitule.startswith('CIE (COMPAGNIE'))
        self.assertEqual(Tiers.objects.count(), 454)  # rien de supprimé

    def test_export_reimportable(self):
        t = Tiers.objects.get(numero='411TBKRO')
        t.compte_collectif = Compte.objects.get(numero='41111000')
        t.save()
        reponse = _client(self.admin).get(reverse('comptabilite:plan_tiers_export'))
        tiers, anomalies = tiers_import.lire(SimpleUploadedFile('plan_tiers.xlsx', reponse.content))
        self.assertEqual((len(tiers), anomalies), (453, []))
        rapport = tiers_import.analyser(tiers)
        self.assertEqual((rapport['identiques'], rapport['nouveaux'], rapport['modifies']), (453, [], []))
        # Le compte collectif du fichier est repris.
        tiers[0]['collectif'] = '40112000'
        tiers_import.appliquer(tiers[:1])
        self.assertEqual(Tiers.objects.get(numero=tiers[0]['numero']).compte_collectif.numero, '40112000')

    def test_ecran(self):
        client = _client(self.admin)
        html = client.get(reverse('comptabilite:plan_tiers'), {'type': 'autre'}).content.decode()
        self.assertIn('MANOS UNIDAS', html)
        self.assertNotIn('SODECI', html)
        self.assertIn('Salarié (257)', html)
        t = Tiers.objects.get(numero='411TBKRO')
        client.post(reverse('comptabilite:tiers_modifier', args=[t.pk]), {
            'numero': t.numero, 'intitule': t.intitule, 'type': 'client',
            'compte_collectif': Compte.objects.get(numero='41111000').pk, 'ville': '', 'actif': 'on'})
        t.refresh_from_db()
        self.assertEqual(t.compte_collectif.numero, '41111000')

    def test_sans_permission(self):
        user = User.objects.create_user('sans_droit_tiers', password='x')
        self.assertEqual(_client(user).get(reverse('comptabilite:plan_tiers')).status_code, 403)


# ─── Écritures rattachées au plan tiers ───────────────────────────────────────

from .models import CorrespondanceTiers  # noqa: E402


def _tiers(numero):
    return Tiers.objects.get(numero=numero)


class TestEcrituresSurLePlanTiers(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.admin = User.objects.create_superuser('admin_pt', password='x')
        self.jour = timezone.localdate()

    def _designer_caisse(self):
        CorrespondanceTiers.objects.create(cle='caisse:ACC', libelle='Caisse Accueil', tiers=_tiers('41250008'))

    def _tiers_des_lignes(self, ecriture):
        return {(l.compte.numero, l.compte_tiers.numero if l.compte_tiers else None)
                for l in ecriture.lignes.select_related('compte', 'compte_tiers')}

    def test_patient_rattache_au_client_de_sa_caisse(self):
        self._designer_caisse()
        facture = _facture(Decimal('5000'))
        _payer(self.awa, facture, 5000)
        paiement = moteur.ecriture_paiement(Paiement.objects.get(facture=facture))
        vente = moteur.ecriture_facture(facture)
        self.assertIn(('41250000', '41250008'), self._tiers_des_lignes(paiement))
        self.assertIn(('41250000', '41250008'), self._tiers_des_lignes(vente))
        # Ni la caisse ni le produit ne portent de compte tiers ; le nom du patient reste.
        self.assertIn(('70520100', None), self._tiers_des_lignes(vente))
        self.assertTrue(all(l.tiers.startswith('Kouassi') for l in vente.lignes.all()))
        # La contre-passation garde le compte tiers.
        moteur.valider([vente], self.admin)
        inverse = moteur.contre_passer(vente, self.admin)
        self.assertIn(('41250000', '41250008'), self._tiers_des_lignes(inverse))

    def test_sans_designation_le_nom_seul(self):
        facture = _facture(Decimal('5000'))
        _payer(self.awa, facture, 5000)
        ecriture = moteur.ecriture_paiement(Paiement.objects.get(facture=facture))
        self.assertIn(('41250000', None), self._tiers_des_lignes(ecriture))

    def test_fournisseur_du_plan_tiers(self):
        f = achats.enregistrer_facture(FactureFournisseur(fournisseur='cie', date=self.jour),
                                       [(_compte('60520000'), 'Électricité', Decimal('30000'))], self.admin)
        self.assertEqual(f.compte_tiers.numero, '40110002')
        achat = Ecriture.objects.get(origine=f'facture_fournisseur:{f.pk}')
        self.assertIn(('40110000', '40110002'), self._tiers_des_lignes(achat))
        r = achats.regler(f, Decimal('30000'), self.jour, 'virement', self.admin)
        self.assertIn(('40110000', '40110002'),
                      self._tiers_des_lignes(Ecriture.objects.get(origine=f'reglement_fournisseur:{r.pk}')))
        # Fournisseur d'immobilisation : la dette va sur son collectif 481.
        f = achats.enregistrer_facture(FactureFournisseur(fournisseur='ELITE MEDICAL', date=self.jour),
                                       [(_compte('24410000'), 'Échographe', Decimal('900000'))], self.admin)
        achat = Ecriture.objects.get(origine=f'facture_fournisseur:{f.pk}')
        self.assertIn(('48124000', '48124138'), self._tiers_des_lignes(achat))

    def test_saisie_d_od_avec_compte_tiers(self):
        client = _client(self.admin)
        od = Journal.objects.get(code='OD')
        donnees = {'date': self.jour.isoformat(), 'libelle': 'Avance', 'journal': od.pk,
                   'compte_0': '42110000', 'tiers_0': '42110013 KAMAGATE ALASSANE', 'debit_0': '10000',
                   'compte_1': '57100004', 'credit_1': '10000'}
        client.post(reverse('comptabilite:od_saisie'), donnees)
        ligne = LigneEcriture.objects.get(compte__numero='42110000')
        self.assertEqual((ligne.compte_tiers.numero, ligne.tiers), ('42110013', 'KAMAGATE ALASSANE'))
        # Un compte tiers sur un compte qui n'est pas de classe 4 est refusé.
        donnees.update({'compte_0': '65880000', 'libelle': 'Erreur'})
        r = client.post(reverse('comptabilite:od_saisie'), donnees, follow=True)
        self.assertContains(r, 'classe 4')
        self.assertFalse(Ecriture.objects.filter(libelle='Erreur').exists())

    def test_designation_a_l_ecran_des_correspondances(self):
        from patients.models import Assurance
        Assurance.objects.create(nom='NSIA', code='NSIA')
        client = _client(self.admin)
        page = client.get(reverse('comptabilite:correspondances')).content.decode()
        self.assertIn('assurance:NSIA', page)
        cles = [cle for cle, _, _ in client.get(reverse('comptabilite:correspondances')).context['clients_du_centre']]
        donnees = {f'tiers_{i}': '' for i in range(len(cles))}
        donnees[f'tiers_{cles.index("assurance:NSIA")}'] = _tiers('41250003').pk
        client.post(reverse('comptabilite:correspondances'), donnees)
        self.assertEqual(moteur.tiers_designe('assurance:NSIA').numero, '41250003')


# ─── Lettrage, grand livre et balance des tiers ───────────────────────────────

from . import lettrage  # noqa: E402


class TestLettrage(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        CorrespondanceTiers.objects.create(cle='caisse:ACC', libelle='Caisse Accueil', tiers=_tiers('41250008'))
        self.awa = _caissiere('awa')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.admin = User.objects.create_superuser('admin_lt', password='x')
        self.jour = timezone.localdate()

    def _comptabiliser(self):
        """Une écriture par facture et par paiement : le schéma d'avant les
        journées de caisse, que gardent les écritures déjà passées."""
        for f in Facture.objects.exclude(statut='brouillon'):
            moteur.ecriture_facture(f)
        for p in Paiement.objects.all():
            moteur.ecriture_paiement(p)

    def _vente(self, montant, paye):
        facture = _facture(Decimal(montant))
        if paye:
            _payer(self.awa, facture, paye)
        self._comptabiliser()
        moteur.valider(list(Ecriture.objects.filter(statut='brouillon')), self.admin)
        return facture

    def _client_ligne(self, origine):
        return LigneEcriture.objects.get(ecriture__origine=origine, compte__numero='41250000')

    def test_lettrage_automatique_des_factures_soldees(self):
        soldee = self._vente(5000, 5000)
        partielle = self._vente(8000, 3000)
        self.assertEqual(lettrage.lettrage_automatique(), 1)
        vente = self._client_ligne(f'facture:{soldee.pk}')
        paiement = self._client_ligne(f'paiement:{Paiement.objects.get(facture=soldee).pk}')
        self.assertEqual((vente.lettre, paiement.lettre), ('A', 'A'))
        self.assertEqual(self._client_ligne(f'facture:{partielle.pk}').lettre, '')
        # Le reste est payé : le document se lettre, lettre suivante.
        _payer(self.awa, partielle, 5000)
        self._comptabiliser()
        moteur.valider(list(Ecriture.objects.filter(statut='brouillon')), self.admin)
        self.assertEqual(lettrage.lettrage_automatique(), 1)
        self.assertEqual(self._client_ligne(f'facture:{partielle.pk}').lettre, 'B')
        # Délettrer rend les lignes au « reste dû ».
        self.assertEqual(lettrage.delettrer(vente.compte_id, vente.compte_tiers_id, 'A'), 2)
        self.assertEqual(LigneEcriture.objects.get(pk=vente.pk).lettre, '')

    def test_lettrage_manuel_controle(self):
        a = self._vente(5000, None)
        b = self._vente(3000, None)
        la, lb = self._client_ligne(f'facture:{a.pk}'), self._client_ligne(f'facture:{b.pk}')
        with self.assertRaises(lettrage.ErreurLettrage):
            lettrage.lettrer([la, lb])                      # deux débits : ne se soldent pas
        _payer(self.awa, a, 5000)
        self._comptabiliser()               # paiement en brouillon
        lp = LigneEcriture.objects.get(ecriture__origine__startswith='paiement:', compte__numero='41250000')
        with self.assertRaises(lettrage.ErreurLettrage):
            lettrage.lettrer([la, lp])                      # brouillon : pas encore lettrable
        moteur.valider(list(Ecriture.objects.filter(statut='brouillon')), self.admin)
        client = _client(self.admin)
        url = reverse('comptabilite:lettrage') + '?tiers=41250008'
        page = client.get(url).content.decode()
        self.assertIn('Lettrer la sélection', page)
        client.post(url, {'action': 'lettrer', 'ligne': [la.pk, lp.pk]})
        self.assertEqual(LigneEcriture.objects.get(pk=la.pk).lettre, 'A')

    def test_fournisseur_lettre_avec_son_reglement(self):
        f = achats.enregistrer_facture(FactureFournisseur(fournisseur='SODECI', date=self.jour),
                                       [(_compte('60510000'), 'Eau', Decimal('12000'))], self.admin)
        achats.regler(f, Decimal('12000'), self.jour, 'virement', self.admin)
        moteur.valider(list(Ecriture.objects.filter(statut='brouillon')), self.admin)
        self.assertEqual(lettrage.lettrage_automatique(), 1)
        self.assertEqual(set(LigneEcriture.objects.filter(compte_tiers__numero='40110003')
                             .values_list('lettre', flat=True)), {'A'})

    def test_etats_des_tiers(self):
        self._vente(5000, 5000)
        self._vente(8000, 3000)
        lettrage.lettrage_automatique()
        client = _client(self.admin)
        balance = client.get(reverse('comptabilite:etat', args=['balance_tiers']), {'periode': 'mois'})
        self.assertContains(balance, '41250008 — CLIENT CAISSE ACC')
        self.assertContains(balance, '5\xa0000')            # reste dû de la facture partielle
        gl = client.get(reverse('comptabilite:etat', args=['grand_livre_tiers']),
                        {'periode': 'mois', 'tiers': '41250008'}).content.decode()
        self.assertIn('CLIENT CAISSE ACC', gl)
        self.assertIn('>A<', gl.replace(' ', ''))


# ─── Clôture des journaux ─────────────────────────────────────────────────────

from . import cloture_journaux  # noqa: E402
from .models import PeriodeCloturee  # noqa: E402


class TestClotureDesJournaux(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_cj', password='x')
        self.jour = timezone.localdate()
        self.od = Journal.objects.get(code='OD')

    def _od(self, journal=None, jour=None):
        return moteur.creer_ecriture(journal or self.od, jour or self.jour, 'Régularisation',
                                     [(_compte('65880000'), None, Decimal('1000'), Decimal('0'), ''),
                                      (_compte('57100004'), None, Decimal('0'), Decimal('1000'), '')], par=self.admin)

    def test_un_mois_cloture_est_fige(self):
        brouillon = self._od()
        with self.assertRaises(moteur.ErreurCompta):
            cloture_journaux.cloturer(self.od, self.jour, self.admin)      # brouillon à valider d'abord
        moteur.valider([brouillon], self.admin)
        cloture_journaux.cloturer(self.od, self.jour, self.admin)
        with self.assertRaises(moteur.ErreurCompta):
            self._od()                                                      # rien n'entre plus
        with self.assertRaises(moteur.ErreurCompta):
            moteur.contre_passer(Ecriture.objects.get(pk=brouillon.pk), self.admin)
        self._od(Journal.objects.get(code='ACH'))                           # les autres journaux restent ouverts
        cloture_journaux.rouvrir(self.od, self.jour)
        self._od()

    def test_mois_futur_refuse(self):
        futur = (self.jour.replace(day=1) + timedelta(days=40))
        with self.assertRaises(moteur.ErreurCompta):
            cloture_journaux.cloturer(self.od, futur, self.admin)

    def test_tout_cloturer_sauf_les_brouillons(self):
        moteur.valider([self._od()], self.admin)
        self._od(Journal.objects.get(code='ACH'))                           # reste en brouillon
        faites, refus = cloture_journaux.cloturer_jusqu_a(self.jour, self.admin)
        self.assertTrue(PeriodeCloturee.objects.filter(journal=self.od, mois=self.jour.replace(day=1)).exists())
        self.assertFalse(PeriodeCloturee.objects.filter(journal__code='ACH', mois=self.jour.replace(day=1)).exists())
        self.assertTrue(any('ACH' in r for r in refus))
        self.assertGreater(faites, 0)

    def test_generation_signale_un_mois_cloture(self):
        caisse = _caisse(nom='Caisse Accueil', code='ACC')
        awa = _caissiere('awa')
        regles.ouvrir_session(awa, caisse, Decimal('0'))
        facture = _facture(Decimal('5000'))
        cloture_journaux.cloturer(Journal.objects.get(code='VTE'), self.jour, self.admin)
        resultat = moteur.generer(self.jour, self.jour)
        self.assertTrue(any(facture.numero in e and 'clôturé' in e for e in resultat['erreurs']))

    def test_ecran(self):
        moteur.valider([self._od()], self.admin)
        client = _client(self.admin)
        url = reverse('comptabilite:cloture_journaux')
        self.assertContains(client.get(url), 'CAI AC')
        client.post(url, {'action': 'cloturer', 'journal': self.od.pk, 'mois': self.jour.replace(day=1).isoformat()})
        self.assertTrue(PeriodeCloturee.objects.filter(journal=self.od).exists())
        client.post(url, {'action': 'rouvrir', 'journal': self.od.pk, 'mois': self.jour.replace(day=1).isoformat()})
        self.assertFalse(PeriodeCloturee.objects.filter(journal=self.od).exists())
        caissiere = _caissiere('lea')
        self.assertEqual(_client(caissiere).get(url).status_code, 403)


# ─── Numérotation des pièces ──────────────────────────────────────────────────

class TestNumerotationDesPieces(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser('admin_num', password='x')
        self.jour = timezone.localdate()
        # Un mois plus tôt dans le même exercice (ou le mois même en janvier).
        self.avant = (self.jour.replace(day=1) - timedelta(days=1)).replace(day=1) \
            if self.jour.month > 1 else self.jour

    def _valider(self, code, jour):
        e = moteur.creer_ecriture(Journal.objects.get(code=code), jour, 'Pièce',
                                  [(_compte('65880000'), None, Decimal('500'), Decimal('0'), ''),
                                   (_compte('57100004'), None, Decimal('0'), Decimal('500'), '')], par=self.admin)
        moteur.valider([e], self.admin)
        return Ecriture.objects.get(pk=e.pk)

    def test_mensuelle_repart_a_un_chaque_mois(self):
        self.assertEqual(Journal.objects.get(code='OD').numerotation, 'mensuelle')
        a = self._valider('OD', self.avant)
        b = self._valider('OD', self.jour)
        c = self._valider('OD', self.jour)
        if self.avant.month != self.jour.month:
            self.assertEqual((a.numero, b.numero, c.numero), (1, 1, 2))
        self.assertEqual(c.reference, f'OD-{self.jour:%Y-%m}-0002')

    def test_journal_numerote_en_continu(self):
        self.assertEqual(Journal.objects.get(code='RAN.').numerotation, 'journal')
        a = self._valider('RAN.', self.avant)
        b = self._valider('RAN.', self.jour)
        self.assertEqual((a.numero, b.numero), (1, 2))
        self.assertEqual(b.reference, f'RAN.-{b.exercice.libelle}-00002')

    def test_changer_de_mode_ne_touche_pas_aux_numeros_deja_pris(self):
        od = Journal.objects.get(code='OD')
        od.numerotation = 'journal'
        od.save()
        ancienne = self._valider('OD', self.jour)
        od.numerotation = 'mensuelle'
        od.save()
        nouvelle = self._valider('OD', self.jour)
        self.assertEqual((ancienne.numero, nouvelle.numero), (1, 1))
        self.assertNotEqual(Ecriture.objects.get(pk=ancienne.pk).reference, nouvelle.reference)


# ─── Une écriture par journée de caisse, comptes de vente par famille ─────────

class TestEcritureDeLaJournee(TestCase):

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Pharmacie', code='PH')
        CorrespondanceTiers.objects.create(cle='caisse:PH', libelle='Caisse Pharmacie', tiers=_tiers('41250007'))
        self.awa = _caissiere('awa')
        self.chef = _superviseur()
        self.admin = User.objects.create_superuser('admin_jr', password='x')
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        self.jour = timezone.localdate()

    def _facture(self, montant, produit=None):
        f = _facture(Decimal(montant))
        LigneFacture.objects.create(facture=f, libelle='Article', quantite=1, prix_unitaire=Decimal(montant),
                                    produit=produit)
        return f

    def _fermer(self, especes):
        regles.cloturer_session(self.session, self.awa, {}, Decimal(especes))
        regles.cloturer_journee(self.session.journee, self.chef)

    def test_une_seule_ecriture_au_nom_du_client_de_la_caisse(self):
        a, b = self._facture(5000), self._facture(3000)
        _payer(self.awa, a, 5000)
        _payer(self.awa, b, 1000)                       # 2 000 restent dus
        self.assertIsNone(moteur.ecriture_journee(self.session.journee))   # journée pas encore validée
        self._fermer(6000)
        moteur.ecriture_journee(self.session.journee)
        self.assertEqual(Ecriture.objects.count(), 1)
        e = Ecriture.objects.get()
        self.assertEqual((e.origine, e.journal.code), (f'journee:{self.session.journee.pk}', 'CAI AC'))
        caisse = moteur.compte_de_caisse(self.caisse).numero
        self.assertEqual(_lignes(e), {caisse: (Decimal('6000'), 0), '41250000': (Decimal('2000'), 0),
                                      '70520100': (0, Decimal('8000'))})
        self.assertEqual(LigneEcriture.objects.get(compte__numero='41250000').compte_tiers.numero, '41250007')
        self.assertIsNone(moteur.ecriture_journee(self.session.journee))          # jamais deux fois
        from . import ventes
        moteur.valider([e], self.admin)
        self.assertEqual(ventes.documents(self.jour, self.jour)[0]['statut'], 'comptabilise')
        self.assertEqual(ETATS['controle']['fonction'](self.jour, self.jour, {})['tableaux'][0]['lignes'][0]
                         ['cellules'][1], 0)                                   # rien d'oublié

    def test_compte_de_vente_par_famille(self):
        from stock.models import CategorieStock, Produit
        from .models import Correspondance
        eau = CategorieStock.objects.create(nom='Eaux minérales', type='consommable')
        produit = Produit.objects.create(nom='Eau 1,5 L', type='consommable', categorie=eau)
        Correspondance.objects.create(cle=f'vente:famille:{eau.pk}', libelle='Eaux minérales',
                                      compte=_compte('70512001'))
        f = self._facture(500, produit)
        self.assertEqual(_lignes(moteur.ecriture_facture(f))['70512001'], (0, Decimal('500')))

    def test_rouvrir_une_journee_comptabilisee(self):
        _payer(self.awa, self._facture(5000), 5000)
        self._fermer(5000)
        e = moteur.ecriture_journee(self.session.journee)
        regles.rouvrir_journee(self.session.journee, self.chef)        # brouillon : retiré
        self.assertFalse(Ecriture.objects.filter(pk=e.pk).exists())
        regles.cloturer_journee(self.session.journee, self.chef)
        moteur.comptabiliser_journee(self.session.journee, self.admin)
        with self.assertRaises(regles.ErreurCaisse):
            regles.rouvrir_journee(self.session.journee, self.chef)

    def test_ventes_comptoir_pharmacie_dans_la_journee(self):
        from pharmacie.models import LigneVente, VentePharmacie
        from stock.models import Produit
        from . import ventes
        produit = Produit.objects.create(nom='Paracétamol 500', type='medicament', code='PARA500')

        def vendre(quantite, mode='especes', remise=Decimal('0'), statut='payee'):
            prix = Decimal('500')
            v = VentePharmacie.objects.create(pharmacie='wale_toumbokro', mode_paiement=mode, statut=statut,
                                              montant_total=prix * quantite, remise=remise, session=self.session)
            LigneVente.objects.create(vente=v, produit=produit, quantite=quantite, prix_unitaire=prix)
            return v

        _payer(self.awa, self._facture(5000), 5000)
        vendre(Decimal('6'), remise=Decimal('500'))        # 3 000 brut, 2 500 en espèces
        vendre(Decimal('4'), mode='mobile_money')          # 2 000 hors pochette, sans opérateur (ancienne vente)
        from .models import CompteTresorerie
        wave = CompteTresorerie.objects.get(libelle='Wave')
        v_wave = vendre(Decimal('2'), mode='mobile_money')  # 1 000 sur le compte Wave
        VentePharmacie.objects.filter(pk=v_wave.pk).update(operateur=wave)
        vendre(Decimal('10'), statut='annulee')            # ne compte pas
        self._fermer(7500)

        doc = ventes.documents(self.jour, self.jour)[0]
        self.assertEqual((doc['nb_factures'], doc['nb_ventes_pharmacie'], doc['total']), (1, 3, Decimal('10500')))
        detail = ventes.document(self.session)
        self.assertEqual(detail['total'], Decimal('10500'))
        para = [l for l in detail['lignes'] if l['reference'] == 'PARA500'][0]
        self.assertEqual((para['quantite'], para['montant']), (Decimal('12'), Decimal('6000')))

        moteur.comptabiliser_journee(self.session.journee, self.admin)
        e = Ecriture.objects.get(origine=f'journee:{self.session.journee.pk}')
        self.assertEqual(e.statut, 'validee')
        lignes = _lignes(e)
        self.assertEqual(lignes[moteur.compte_de_caisse(self.caisse).numero], (Decimal('7500'), 0))
        self.assertEqual(lignes[moteur.compte('mode:mobile_money').numero], (Decimal('2000'), 0))
        self.assertEqual(lignes[wave.compte.numero], (Decimal('1000'), 0))
        self.assertEqual(lignes[moteur.compte('remise').numero], (Decimal('500'), 0))
        self.assertEqual(lignes[moteur.compte('nature:pharmacie').numero], (0, Decimal('6000')))
        self.assertEqual(lignes['70520100'], (0, Decimal('5000')))


class TestRemiseALaPetiteCaisse(TestCase):

    def test_remise_par_les_virements_internes(self):
        from .models import CompteTresorerie, RemiseBanque
        from .tresorerie import ecritures_remise
        caisse = _caisse(nom='Caisse Pharmacie', code='PH')
        petite = CompteTresorerie.objects.get(libelle='Petite caisse')
        self.assertEqual((petite.type, petite.compte.numero), ('caisse', '57100005'))
        self.assertEqual(moteur.compte('virement_interne').numero, '58800000')
        remise = RemiseBanque.objects.create(caisse=caisse, compte_tresorerie=petite, montant=Decimal('273950'),
                                             date=timezone.localdate())
        sortie, entree = ecritures_remise(remise)
        compte_caisse = moteur.compte_de_caisse(caisse).numero
        self.assertEqual(_lignes(sortie), {'58800000': (Decimal('273950'), 0), compte_caisse: (0, Decimal('273950'))})
        self.assertEqual(_lignes(entree), {'57100005': (Decimal('273950'), 0), '58800000': (0, Decimal('273950'))})
        self.assertEqual(entree.journal.code, 'CAISPC')


# ─── Saisie des journaux (journal × mois, comme Sage) ──────────────────────────

from . import saisie_journaux as sj  # noqa: E402


class TestSaisieDesJournaux(TestCase):

    def setUp(self):
        from .tresorerie import ecritures_remise
        self.admin = User.objects.create_superuser('compta', password='x')
        self.client_admin = _client(self.admin)
        self.jour = timezone.localdate()
        self.mois = self.jour.replace(day=1)
        self.caispc = Journal.objects.get(code='CAISPC')
        self.petite = CompteTresorerie.objects.get(libelle='Petite caisse')
        caisse = _caisse(nom='Caisse Pharmacie', code='PH')
        self.remise = RemiseBanque.objects.create(caisse=caisse, compte_tresorerie=self.petite,
                                                  montant=Decimal('30000'), date=self.jour, numero='REMT0001')
        self.sortie_caisse, self.entree = ecritures_remise(self.remise)

    def _url(self, journal=None, mois=None):
        mois = mois or self.mois
        return reverse('comptabilite:journal_mois', args=[(journal or self.caispc).pk, mois.year, mois.month])

    def _saisie(self, debit='5000', credit='5000', jour=None, **extra):
        return {'date': (jour or self.jour).isoformat(), 'piece': 'P1', 'libelle': 'Achat de timbres',
                'compte_0': '60580001 Fournitures', 'libelle_0': '', 'tiers_0': '', 'convention_0': '',
                'debit_0': debit, 'credit_0': '',
                'compte_1': '57100005', 'libelle_1': '', 'tiers_1': '', 'convention_1': '',
                'debit_1': '', 'credit_1': credit, **extra}

    def test_une_ligne_par_journal_et_par_mois(self):
        exercice = Exercice.objects.get(date_debut__lte=self.jour, date_fin__gte=self.jour)
        lignes = sj.periodes(exercice)
        self.assertEqual(len(lignes), Journal.objects.filter(actif=True).count() * 12)
        caispc = next(l for l in lignes if l['journal'] == self.caispc and l['mois'] == self.mois)
        self.assertEqual((caispc['ecritures'], caispc['brouillons'], caispc['etat']), (1, 1, 'brouillon'))
        self.assertEqual(caispc['debit'], Decimal('30000'))
        mouvementes = sj.periodes(exercice, mouvementes=True)
        self.assertEqual({(l['journal'].code, l['mois']) for l in mouvementes},
                         {('CAISPC', self.mois), (self.sortie_caisse.journal.code, self.mois)})
        page = self.client_admin.get(reverse('comptabilite:saisie_journaux')).content.decode()
        self.assertIn(self._url(), page)

    def test_journal_de_la_caisse_montre_la_remise(self):
        page = self.client_admin.get(self._url()).content.decode()
        self.assertIn('Remise REMT0001 : Caisse Pharmacie → Petite caisse, via le compte 58800000', page)
        self.assertIn(reverse('comptabilite:ecriture', args=[self.sortie_caisse.pk]), page)   # l'autre côté
        contenu = sj.journal_du_mois(self.caispc, self.mois)
        self.assertEqual((contenu['solde_debut'], contenu['solde_fin']), (Decimal('0'), Decimal('30000')))
        self.assertEqual(contenu['autres_journaux'], Decimal('0'))

    def test_saisie_dans_le_journal(self):
        r = self.client_admin.post(self._url(), self._saisie(action='valider'))
        ecriture = Ecriture.objects.get(libelle='Achat de timbres')
        self.assertRedirects(r, f'{self._url()}#e{ecriture.pk}', fetch_redirect_response=False)
        self.assertEqual((ecriture.journal, ecriture.statut, ecriture.piece), (self.caispc, 'validee', 'P1'))
        self.assertEqual(_lignes(ecriture), {'60580001': (Decimal('5000'), 0), '57100005': (0, Decimal('5000'))})
        self.assertEqual(sj.journal_du_mois(self.caispc, self.mois)['solde_fin'], Decimal('25000'))

    def test_saisie_par_le_jour_comme_sage(self):
        # Une entrée en caisse : le 1er, la petite caisse est encore vide.
        donnees = self._saisie(debit='', credit='', debit_1='5000', credit_0='5000')
        del donnees['date']
        self.client_admin.post(self._url(), {**donnees, 'jour': '1'})
        self.assertEqual(Ecriture.objects.get(libelle='Achat de timbres').date, self.mois)
        self.client_admin.post(self._url(), {**donnees, 'jour': '32', 'libelle': 'Jour impossible'})
        self.assertFalse(Ecriture.objects.filter(libelle='Jour impossible').exists())

    def test_grille_a_plat_et_solde_par_compte(self):
        page = self.client_admin.get(self._url()).content.decode()
        self.assertIn('N° compte général', page)
        self.assertIn('data-numero="57100005"', page)
        self.assertIn('data-solde="30', page)          # solde de la petite caisse : 30 000
        self.assertIn('id="jm-entree"', page)          # ligne de saisie au-dessus des titres
        self.assertIn('"57100005":', page)             # intitulés pour le champ « Compte »

    def test_libelle_propre_a_une_ligne(self):
        self.client_admin.post(self._url(), {**self._saisie(), 'libelle': 'Achat de timbres',
                                             'libelle_1': 'Sortie petite caisse', 'action': 'valider'})
        ecriture = Ecriture.objects.get(libelle='Achat de timbres')
        self.assertEqual(sorted(ecriture.lignes.values_list('libelle', flat=True)), ['Achat de timbres', 'Sortie petite caisse'])

    def test_saisie_refusee(self):
        # Débit ≠ crédit.
        self.client_admin.post(self._url(), self._saisie(credit='4000'))
        # Date hors du mois du journal.
        self.client_admin.post(self._url(), self._saisie(jour=self.mois - timedelta(days=1)))
        self.assertFalse(Ecriture.objects.filter(libelle='Achat de timbres').exists())

    def test_caisse_jamais_negative(self):
        # La petite caisse a reçu 30 000 F (la remise) : on ne peut pas en sortir 30 001.
        reponse = self.client_admin.post(self._url(), self._saisie(debit='30001', credit='30001', action='valider'),
                                         follow=True)
        self.assertFalse(Ecriture.objects.filter(libelle='Achat de timbres').exists())
        self.assertContains(reponse, 'Caisse insuffisante')
        page = reponse.content.decode()
        self.assertIn('"30001"', page)                   # les lignes tapées sont reprises
        self.assertIn('id="jm-disponibles"', page)       # de quoi alerter pendant la frappe
        # Toute la caisse : accepté, elle tombe à zéro.
        self.client_admin.post(self._url(), self._saisie(debit='30000', credit='30000', action='valider'))
        self.assertTrue(Ecriture.objects.filter(libelle='Achat de timbres').exists())
        self.assertEqual(sj.disponible_caisse(self.petite.compte, self.jour), Decimal('0'))

    def test_alerte_caisse_deja_negative(self):
        # Une sortie passée ailleurs (OD) a mis la petite caisse en négatif.
        moteur.creer_ecriture(Journal.objects.get(code='OD'), self.jour, 'Sortie hors journal',
                              [(_compte('60580001'), '', Decimal('35000'), Decimal('0'), None, None),
                               (self.petite.compte, '', Decimal('0'), Decimal('35000'), None, None)])
        page = self.client_admin.get(self._url()).content.decode().replace('\xa0', ' ').replace(' ', ' ')
        self.assertIn('Caisse négative', page)
        self.assertIn('-5 000 F', page)

    def test_mois_cloture(self):
        from . import cloture_journaux
        moteur.valider([self.entree], self.admin)
        cloture_journaux.cloturer(self.caispc, self.mois, self.admin)
        page = self.client_admin.get(self._url()).content.decode()
        self.assertNotIn('id="saisie"', page)
        self.assertIn('Mois clôturé', page)
        self.client_admin.post(self._url(), self._saisie())
        self.assertFalse(Ecriture.objects.filter(libelle='Achat de timbres').exists())
        lignes = sj.periodes(self.entree.exercice, code='CAISPC')
        self.assertEqual(next(l for l in lignes if l['mois'] == self.mois)['etat'], 'cloture')

    def test_filtre_d_etat_comme_sage(self):
        exercice = self.entree.exercice
        def etats(filtre):
            return {l['etat'] for l in sj.periodes(exercice, filtre=filtre)}
        self.assertEqual(etats('ouverts'), {'brouillon'})
        self.assertEqual(etats('non_ouverts'), {'vide'})
        self.assertEqual(len(sj.periodes(exercice, filtre='brouillons')), 2)   # les deux côtés de la remise
        self.assertEqual(etats('clotures'), set())
        page = self.client_admin.get(reverse('comptabilite:saisie_journaux') + '?etat=ouverts').content.decode()
        self.assertEqual(page.count('class="lien'), 2)

    def test_numero_de_facture(self):
        donnees = self._saisie(numero_facture='FA 0985', action='valider')
        self.client_admin.post(self._url(), donnees)
        ecriture = Ecriture.objects.get(libelle='Achat de timbres')
        self.assertEqual(ecriture.numero_facture, 'FA 0985')
        page = self.client_admin.get(self._url()).content.decode()
        self.assertIn('<th>N° facture</th>', page)
        self.assertIn('<td>FA 0985</td>', page)
        inverse = moteur.contre_passer(ecriture, self.admin)
        self.assertEqual(inverse.numero_facture, 'FA 0985')

    def test_menu(self):
        html = self.client_admin.get(reverse('comptabilite:ecritures')).content.decode()
        nav = html[html.index('<nav class="o-nav">'):html.index('</nav>')]
        for nom in ('saisie_journaux', 'ecritures', 'od_saisie', 'lettrage', 'cloture_journaux'):
            self.assertIn(reverse(f'comptabilite:{nom}'), nav, nom)


class TestRemiseParEncaissements(TestCase):
    """« Règlements à remettre en banque » : on coche les encaissements en
    espèces de la caisse ; la remise vaut leur total, et ils ne repartent plus."""

    def setUp(self):
        self.admin = User.objects.create_superuser('admin8', password='x')
        self.client_admin = _client(self.admin)
        self.caisse = _caisse(nom='Caisse Pharmacie', code='PH')
        self.awa = _caissiere('awa8')
        regles.ouvrir_session(self.awa, self.caisse, Decimal('0'))
        _payer(self.awa, _facture(Decimal('10000')), 10000)
        _payer(self.awa, _facture(Decimal('4000')), 4000)
        _payer(self.awa, _facture(Decimal('2500')), 2500, mode='mobile_money')
        self.jour = timezone.localdate()
        self.petite = CompteTresorerie.objects.get(libelle='Petite caisse')

    def test_liste_des_encaissements_a_remettre(self):
        a_remettre = list(treso.encaissements_a_remettre(self.caisse, self.jour, self.jour))
        self.assertEqual(sorted(p.montant for p in a_remettre), [Decimal('4000'), Decimal('10000')])   # pas le Mobile Money
        page = self.client_admin.get(reverse('comptabilite:remises')).content.decode()
        self.assertIn('Sélection des règlements à remettre', page)
        self.assertNotIn('Règlements à remettre en banque', page)      # la fenêtre attend OK
        # OK : une ligne par caisse et par jour, pointée d'office.
        page = self.client_admin.get(reverse('comptabilite:remises'), {
            'afficher': 1, 'compte_tresorerie': self.petite.pk, 'du': self.jour, 'au': self.jour}).content.decode()
        self.assertIn('Règlements à remettre en banque', page)
        self.assertEqual(page.count('class="rem-case" data-montant="14000" checked'), 1)
        self.assertIn('Remettre en banque</button>', page)

    def _remettre(self):
        return self.client_admin.post(reverse('comptabilite:remises'), {
            'caisse': '', 'compte_tresorerie': self.petite.pk, 'date': self.jour.isoformat(),
            'du': self.jour.isoformat(), 'au': self.jour.isoformat(),
            'ligne': f'{self.caisse.pk}:{self.jour.isoformat()}'})

    def test_ok_remet_tous_les_reglements_de_la_periode(self):
        self._remettre()
        remise = RemiseBanque.objects.get()
        self.assertEqual(remise.montant, Decimal('14000'))                     # pas le Mobile Money
        self.assertEqual(sorted(p.montant for p in remise.paiements.all()), [Decimal('4000'), Decimal('10000')])
        sortie = Ecriture.objects.get(origine=f'remise_sortie:{remise.pk}')
        self.assertEqual(_lignes(sortie)['58800000'], (Decimal('14000'), 0))
        # Remis une fois, ils ne se représentent plus.
        self.assertEqual(list(treso.encaissements_a_remettre(self.caisse, self.jour, self.jour)), [])
        self._remettre()
        self.assertEqual(RemiseBanque.objects.count(), 1)

    def test_remise_des_encaissements_coches(self):
        dix_mille = Paiement.objects.get(montant=10000)
        treso.creer_remise(self.caisse, self.petite, None, self.jour, self.admin, paiements=[dix_mille])
        remise = RemiseBanque.objects.get()
        self.assertEqual(remise.montant, Decimal('10000'))
        self.assertEqual(list(remise.paiements.all()), [dix_mille])
        # Remis une fois, il ne se représente plus.
        self.assertEqual([p.montant for p in treso.encaissements_a_remettre(self.caisse, self.jour, self.jour)],
                         [Decimal('4000')])
        with self.assertRaises(treso.ErreurTresorerie):
            treso.creer_remise(self.caisse, self.petite, None, self.jour, self.admin, paiements=[dix_mille])

    def test_le_mobile_money_ne_se_remet_pas_depuis_la_caisse(self):
        mm = Paiement.objects.get(mode_paiement='mobile_money')
        with self.assertRaises(treso.ErreurTresorerie):
            treso.creer_remise(self.caisse, self.petite, None, self.jour, self.admin, paiements=[mm])

    def test_caisse_d_un_autre_centre(self):
        """La comptabilité est commune aux centres : on remet la caisse de
        Toumbokro depuis Yamoussoukro. Une journée ouverte depuis le mauvais
        centre est rangée dans celui de sa caisse."""
        from centres.models import Centre
        from core.middleware import centre_actif
        yakro = Centre.objects.create(nom='Yamoussoukro', code='YK')
        tbkro = Centre.objects.create(nom='Toumbokro', code='TB')
        caisse = _caisse(nom='Caisse Toumbokro', code='TBK', centre=tbkro)
        caissiere = _caissiere('tbk8')
        with centre_actif(yakro):              # ouverte par quelqu'un dont le centre actif est Yamoussoukro
            session = regles.ouvrir_session(caissiere, caisse, Decimal('0'))
        self.assertEqual((session.centre, session.journee.centre), (tbkro, tbkro))
        _payer(caissiere, _facture(Decimal('2000')), 2000)
        with centre_actif(yakro):
            self.assertEqual(treso.disponible_sans_generer(caisse, self.jour), Decimal('2000'))
            [paiement] = treso.encaissements_a_remettre(caisse, self.jour, self.jour)
            remise = treso.creer_remise(caisse, self.petite, None, self.jour, self.admin, paiements=[paiement])
        self.assertEqual(remise.centre, tbkro)
        self.assertEqual(Ecriture.all_objects.get(origine=f'remise_sortie:{remise.pk}').centre, tbkro)

    def test_montant_libre_toujours_possible(self):
        treso.creer_remise(self.caisse, self.petite, Decimal('3000'), self.jour, self.admin)
        self.assertEqual(RemiseBanque.objects.get().paiements.count(), 0)

    def test_numero_de_facture_de_l_ecriture_de_journee(self):
        session = SessionCaissiere.objects.get()
        regles.cloturer_session(session, self.awa, {}, Decimal('14000'))
        regles.cloturer_journee(session.journee, self.admin)
        moteur.ecriture_journee(session.journee)
        ecriture = Ecriture.objects.get(origine=f'journee:{session.journee_id}')
        self.assertEqual(ecriture.numero_facture, session.numero)


# ─── Comptabilité commune aux centres ──────────────────────────────────────────

class TestComptabiliteCommuneAuxCentres(TestCase):
    """Les écrans de la comptabilité montrent tous les centres, quel que soit
    le centre sélectionné ; le module Caisse reste propre au centre de la
    caissière, sauf pour le superviseur, seul pour tous les centres."""

    def setUp(self):
        from centres.models import Centre
        self.yakro = Centre.objects.create(nom='Yamoussoukro', code='YK')
        self.tbkro = Centre.objects.create(nom='Toumbokro', code='TB')
        self.jour = timezone.localdate()
        self.caisse_tb = _caisse(nom='Caisse Toumbokro', code='TBK', centre=self.tbkro)
        JourneeCaisse.all_objects.create(caisse=self.caisse_tb, date_journee=self.jour, centre=self.tbkro)
        self.od = Journal.objects.get(code='OD')
        moteur.creer_ecriture(self.od, self.jour, 'Loyer de Toumbokro',
                              [(_compte('60580001'), '', Decimal('7000'), Decimal('0'), None, None),
                               (_compte('57100005'), '', Decimal('0'), Decimal('7000'), None, None)],
                              centre=self.tbkro)

    def _a_yamoussoukro(self, user):
        user.profile.centres.set([self.yakro, self.tbkro])
        user.profile.centre_actif = self.yakro
        user.profile.save()
        return _client(user)

    def test_les_ecrans_comptables_montrent_les_deux_centres(self):
        client = self._a_yamoussoukro(User.objects.create_superuser('compta9', password='x'))
        url = reverse('comptabilite:journal_mois', args=[self.od.pk, self.jour.year, self.jour.month])
        self.assertContains(client.get(url), 'Loyer de Toumbokro')
        self.assertContains(client.get(reverse('comptabilite:ecritures')), 'Loyer de Toumbokro')

    def test_la_caisse_reste_au_centre_de_la_caissiere(self):
        caissiere = self._a_yamoussoukro(_caissiere('awa9'))
        page = caissiere.get(reverse('comptabilite:journees')).content.decode()
        self.assertNotIn('Caisse Toumbokro', page)
        superviseur = self._a_yamoussoukro(_superviseur('chef9'))
        self.assertContains(superviseur.get(reverse('comptabilite:journees')), 'Caisse Toumbokro')

    def test_hors_comptabilite_le_centre_actif_filtre_toujours(self):
        from django.test import RequestFactory
        from django.urls import resolve
        from .acces import lit_tous_les_centres
        requete = RequestFactory().get('/')
        requete.user = _caissiere('awa10')
        for url, attendu in ((reverse('comptabilite:ecritures'), True),
                             (reverse('comptabilite:journees'), False),
                             (reverse('facturation:list'), False),
                             (reverse('dashboard'), False)):
            requete.resolver_match = resolve(url)
            self.assertEqual(lit_tous_les_centres(requete), attendu, url)


class TestVentesPharmacieDansLaSession(TestCase):
    """Les ventes au comptoir de la pharmacie entrent dans la pochette de la
    caissière : elles comptent dans son point de caisse et sa clôture."""

    def setUp(self):
        self.caisse = _caisse(nom='Caisse Accueil', code='ACC')
        self.awa = _caissiere('awa')
        self.session = regles.ouvrir_session(self.awa, self.caisse, Decimal('10000'))

    def _vente(self, montant, mode='especes', remise=Decimal('0'), statut='payee'):
        from pharmacie.models import VentePharmacie
        return VentePharmacie.objects.create(pharmacie='wale_toumbokro', mode_paiement=mode,
                                             montant_total=montant, remise=remise, statut=statut,
                                             cree_par=self.awa, session=self.session)

    def test_resume_et_especes_attendues(self):
        _payer(self.awa, _facture(Decimal('5000')), 5000)
        self._vente(Decimal('3000'), remise=Decimal('500'))
        self._vente(Decimal('2000'), mode='mobile_money')
        self._vente(Decimal('9000'), statut='annulee')
        r = regles.resume_session(self.session)
        self.assertEqual(r['especes_encaissees'], Decimal('7500'))
        self.assertEqual(r['especes_attendues'], Decimal('17500'))
        self.assertEqual(r['autres_modes'], Decimal('2000'))
        self.assertEqual(r['nb_paiements'], 3)
        self.assertEqual(r['total_ventes_pharmacie'], Decimal('4500'))
        self.assertIn((regles.NATURE_VENTE_PHARMACIE, Decimal('4500')), r['par_nature'])
        journee = regles.resume_journee(self.session.journee)
        self.assertEqual(journee['totaux']['especes'], Decimal('7500'))

    def test_mobile_money_detaille_par_operateur(self):
        from .models import CompteTresorerie
        from pharmacie.models import VentePharmacie
        wave = CompteTresorerie.objects.get(libelle='Wave')
        _payer(self.awa, _facture(Decimal('1000')), 1000, mode='mobile_money', operateur='Wave')
        v = self._vente(Decimal('2000'), mode='mobile_money')
        VentePharmacie.objects.filter(pk=v.pk).update(operateur=wave, reference='WV-77')
        modes = {m['libelle']: (m['nb'], m['montant']) for m in regles.resume_session(self.session)['par_mode']}
        self.assertEqual(modes, {'Mobile Money — Wave': (2, Decimal('3000'))})
        # La même transaction ne paie pas ensuite une facture.
        f = _facture(Decimal('2000'))
        _payer(self.awa, f, 2000, mode='mobile_money', operateur='Wave', transaction='wv-77')
        self.assertFalse(Paiement.objects.filter(facture=f).exists())

    def test_page_de_cloture(self):
        vente = self._vente(Decimal('3000'))
        html = _client(self.awa).get(reverse('comptabilite:cloturer', args=[self.session.pk])).content.decode()
        self.assertIn('Ventes comptoir pharmacie', html)
        self.assertIn(vente.numero, html)
        self.assertIn('13 000 F', html.replace('\u202f', ' ').replace('\xa0', ' '))
