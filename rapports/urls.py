from django.urls import path
from . import views

app_name = 'rapports'

urlpatterns = [
    path('', views.rapports_hub, name='hub'),
    path('historique/', views.rapports_historique, name='historique'),
    path('historique/<int:pk>/telecharger/', views.rapports_retelecharger, name='retelecharger'),
    path('maternite/', views.rapports_maternite, name='maternite'),
    path('soins/', views.rapports_soins, name='soins'),
    path('soins/configuration/', views.rapports_soins_configuration,
         name='soins_configuration'),
    path('gynecologie/', views.rapports_gynecologie, name='gynecologie'),
    path('med-generale/', views.rapports_med_generale, name='med_generale'),
    path('sig/', views.rapports_sig, name='sig'),
    path('consultant-pec/', views.rapports_consultant_pec, name='consultant_pec'),
    path('<slug:slug>/', views.rapports_generer, name='generer'),
]
