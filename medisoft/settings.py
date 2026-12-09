import os
import sys
import tempfile
from pathlib import Path
from decouple import config

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = 'medisoft-wale-secret-key-change-in-production-xyz123'
DEBUG = True
ALLOWED_HOSTS = ['*']

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'centres',
    'patients',
    'gynecologie',
    'medecins',
    'consultations.apps.ConsultationsConfig',
    'pharmacie',
    'laboratoire.apps.LaboratoireConfig',
    'hospitalisation',
    'facturation',
    'comptabilite',
    'employer',
    'conges',
    'presence',
    'planning',
    'core.apps.CoreConfig',
    'modules_permissions',
    'ordonnance',
    'services',
    'soins',
    'stock',
    'achats',
    'rapports',
    'blockchain_bridge',
    'guide',
    'journal',
    'django_browser_reload',
]

MIDDLEWARE = [
    'django_browser_reload.middleware.BrowserReloadMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'core.middleware.CurrentUserMiddleware',
    # Après SessionMiddleware : vide la sélection des listes des autres
    # modules, et avant la vue, pour qu'une liste lise une session nette.
    'core.middleware.MemoireListingMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'core.middleware.SessionTimeoutMiddleware',
    'core.middleware.ActivityLogMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Pages qui lisent les données de tous les centres : la comptabilité est
# commune aux centres (voir core.middleware.lit_tous_les_centres).
CENTRES_COMMUNS = 'comptabilite.acces.lit_tous_les_centres'

ROOT_URLCONF = 'medisoft.urls'
TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'modules_permissions.context_processors.user_modules',
                'planning.context_processors.planning_alertes_ctx',
                'employer.context_processors.alertes_contrat',
                'conges.context_processors.conge_context',
                'core.context_processors.header_stats',
                'core.context_processors.user_profile',
                'core.context_processors.logo_saison',
                'stock.context_processors.stock_alertes',
                'pharmacie.context_processors.pharmacie_alertes',
                'soins.context_processors.soins_alertes',
                'laboratoire.context_processors.resultats_a_lire',
                'presence.context_processors.permanence_medecins_ctx',
                'comptabilite.context_processors.session_caisse',
            ],
        },
    },
]

WSGI_APPLICATION = 'medisoft.wsgi.application'
if config('DB_HOST', default=''):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': config('DB_NAME', default='postgres'),
            'USER': config('DB_USER', default='postgres'),
            'PASSWORD': config('DB_PASSWORD', default=''),
            'HOST': config('DB_HOST', default=''),
            'PORT': config('DB_PORT', default='5432'),
            'CONN_MAX_AGE': 60,
            'OPTIONS': {
                'connect_timeout': 5,
            },
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'OPTIONS': {
                'timeout': 20,
            },
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
]

LANGUAGE_CODE = 'fr-fr'
TIME_ZONE = 'Africa/Abidjan'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']

# Les adresses des fichiers statiques portent la date du fichier (voir
# core/staticfiles.py) : un script corrigé est réellement rechargé, au lieu de
# rester celui que le navigateur avait gardé.
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'core.staticfiles.StockageStatiqueDate'},
}
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'

# Cookie de session sans durée de vie propre : le navigateur l'efface quand il
# ferme réellement (pas juste un onglet), ce qui force une reconnexion complète
# au lieu de retomber sur l'écran de verrouillage (core.middleware.
# SessionTimeoutMiddleware) le lendemain. Tant que le navigateur reste ouvert,
# même inactif longtemps, c'est toujours ce verrouillage qui s'applique.
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
DEFAULT_FROM_EMAIL = 'planning@cms-wale.ci'

# Intégration blockchain (voir blockchain/README.md) : désactivée par défaut
# tant que le réseau Fabric et sa passerelle REST ne sont pas démarrés — les
# signaux de blockchain_bridge vérifient ce flag avant tout appel réseau.
BLOCKCHAIN_ENABLED = config('BLOCKCHAIN_ENABLED', default=False, cast=bool)
BLOCKCHAIN_GATEWAY_URL = config('BLOCKCHAIN_GATEWAY_URL', default='http://localhost:8090')


# ── Recherche de doublons patients (patients/doublons.py) ───────────────────
# Vide, et non [(1, 1)] comme le défaut de la bibliothèque : le champ
# `Patient.date_naissance_approx` dit désormais quelles dates sont des
# estimations. Garder la règle du 1er janvier ferait un second pari, à tort,
# sur les personnes réellement nées ce jour-là.
DOUBLONS_PATIENTS_DATES_PAR_DEFAUT = []

# Le verrou du recalcul est un fichier, pris par `fcntl.flock` : il cloisonne
# les processus, ce qui est le but en production. Lancer la suite de tests
# pendant qu'un serveur de développement recalcule la rendait rouge d'un coup
# — « un recalcul tourne déjà » —, et deux suites lancées en parallèle se
# gênaient pareillement. Sous test, chaque processus prend donc le sien.
if 'test' in sys.argv:
    DOUBLONS_PATIENTS_VERROU = (Path(tempfile.gettempdir())
                                / f'.verrou-doublons-test-{os.getpid()}')
