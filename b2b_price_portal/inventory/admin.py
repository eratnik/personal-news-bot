from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.template.response import TemplateResponse
from .models import Category, Offer, Product, Source


class CategoryForm(forms.Form):
    category = forms.ModelChoiceField(label='Категория', queryset=Category.objects.all())


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'manufacturer', 'article', 'category')
    search_fields = ('code', 'name', 'article', 'manufacturer')
    list_filter = ('category', 'manufacturer')
    actions = ['assign_category']

    @admin.action(description='Назначить выбранным товарам категорию')
    def assign_category(self, request, queryset):
        form = CategoryForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            count = queryset.update(category=form.cleaned_data['category'])
            self.message_user(request, f'Категория назначена: {count}', messages.SUCCESS)
            return None
        return TemplateResponse(request, 'admin/inventory/assign_category.html', {
            **self.admin_site.each_context(request), 'title': 'Назначить категорию',
            'form': form, 'products': queryset, 'action_checkbox_name': ACTION_CHECKBOX_NAME,
            'opts': self.model._meta,
        })

    list_editable = ('category',)
    list_per_page = 100


@admin.register(Offer)
class OfferAdmin(admin.ModelAdmin):
    list_display = ('product', 'source', 'price', 'currency', 'quantity', 'updated_at')
    search_fields = ('source_code', 'product__code', 'product__name')
    list_filter = ('source',)


admin.site.register(Category)
admin.site.register(Source)
admin.site.site_header = 'B2B-портал — разработка'
admin.site.site_title = 'B2B-портал'
