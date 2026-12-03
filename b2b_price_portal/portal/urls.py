from django.contrib import admin
from django.urls import path
from django.contrib.auth import views as auth_views
from inventory import views

urlpatterns = [
    path('price/<str:token>/', views.token_download, name='token_download'),
    path('buyer/', views.buyer_index, name='buyer_index'),
    path('buyer/login/', auth_views.LoginView.as_view(template_name='inventory/login.html'), name='login'),
    path('buyer/register/', views.register, name='buyer_register'),
    path('buyer/<int:org_id>/', views.catalog, name='buyer_catalog'),
    path('buyer/<int:org_id>/price.xlsx', views.download, name='buyer_download'),
    path('buyer/<int:org_id>/add/<int:line_id>/', views.add_to_cart, name='buyer_add'),
    path('buyer/<int:org_id>/cart/', views.cart_view, name='buyer_cart'),
    path('buyer/<int:org_id>/order/<int:order_id>/', views.order_view, name='buyer_order'),
    path('buyer/<int:org_id>/orders/', views.order_list, name='buyer_orders'),
    path('', admin.site.urls),
]
