from django.contrib import admin
from django.urls import path
from django.contrib.auth import views as auth_views
from inventory import views
from inventory import review_views

urlpatterns = [
    path('workspace/review/', admin.site.admin_view(review_views.queue), name='workspace_review'),
    path('workspace/import/<int:run_id>/review/', admin.site.admin_view(review_views.detail), name='workspace_import_review'),
    path('workspace/import/<int:run_id>/match-batch/<int:event_id>/undo/', admin.site.admin_view(review_views.undo_batch), name='workspace_undo_match_batch'),
    path('', views.staff_entry, name='staff_workspace'),
    path('workspace/price/profile/<int:profile_id>/prepare/', admin.site.admin_view(views.workspace_prepare_price), name='workspace_prepare_price'),
    path('workspace/price/release/<int:publication_id>/publish/', admin.site.admin_view(views.workspace_publish_price), name='workspace_publish_price'),
    path('workspace/quarantine/settings/', admin.site.admin_view(views.workspace_quarantine_settings), name='workspace_quarantine_settings'),
    path('workspace/quarantine/', admin.site.admin_view(views.workspace_quarantine), name='workspace_quarantine'),
    path('workspace/quarantine/<int:quarantine_id>/approve/', admin.site.admin_view(views.workspace_quarantine_approve), name='workspace_quarantine_approve'),
    path('workspace/<str:section>/', admin.site.admin_view(views.staff_workspace), name='staff_workspace_section'),
    path('workspace/mail/message/<int:message_id>/acknowledge/', admin.site.admin_view(views.workspace_mail_acknowledge), name='workspace_mail_acknowledge'),
    path('workspace/mail/log/<str:kind>/', admin.site.admin_view(views.workspace_mail_log), name='workspace_mail_log'),
    path('workspace/source/new/', admin.site.admin_view(views.workspace_source_create), name='workspace_source_create'),
    path('workspace/source/trust/', admin.site.admin_view(views.workspace_source_trust), name='workspace_source_trust'),
    path('workspace/source/<int:source_id>/settings/', admin.site.admin_view(views.workspace_source_settings), name='workspace_source_settings'),
    path('workspace/source/<int:source_id>/fetch/', admin.site.admin_view(views.workspace_fetch_source), name='workspace_fetch_source'),
    path('workspace/source/<int:source_id>/setup/', admin.site.admin_view(views.workspace_source_setup), name='workspace_source_setup'),
    path('workspace/import/<int:run_id>/apply/', admin.site.admin_view(views.workspace_import_apply), name='workspace_import_apply'),
    path('technical/', admin.site.admin_view(admin.site.index), name='staff_technical'),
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
    path('backup/', admin.site.admin_view(views.staff_backups), name='staff_backups'),
    path('backup/upload/', admin.site.admin_view(views.staff_backup_upload), name='staff_backup_upload'),
    path('status/', admin.site.admin_view(views.staff_status), name='staff_status'),
    path('backup/<str:filename>/', admin.site.admin_view(views.staff_backup_download), name='staff_backup_download'),
    path('', admin.site.urls),
]
