"""Opt-in retention, preserving current snapshots and all order history."""
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from .models import CustomerOrder, CustomerOrderLine, Delivery, ImportRun, PriceProfile, Source


def prune_history(now=None):
    now = now or timezone.now()
    removed_runs = removed_publications = 0
    for source in Source.objects.filter(retention_days__isnull=False):
        if source.retention_days <= 0:
            continue
        with transaction.atomic():
            Source.objects.select_for_update().get(pk=source.pk)
            # Retain the newest full snapshot and all following deltas for traceability.
            baseline = ImportRun.objects.filter(source=source, status='applied', is_delta=False).order_by('-applied_at', '-id').first()
            if not baseline:
                continue
            old = ImportRun.objects.filter(source=source, status='applied',
                         applied_at__lt=baseline.applied_at, created_at__lt=now - timedelta(days=source.retention_days),
                         mailmessage__isnull=True, quarantined_prices__isnull=True)
            count, _ = old.delete()
            removed_runs += count
    for profile in PriceProfile.objects.filter(retention_days__isnull=False):
        if profile.retention_days <= 0:
            continue
        with transaction.atomic():
            PriceProfile.objects.select_for_update().get(pk=profile.pk)
            current = profile.publications.filter(status='published').order_by('-published_at', '-id').first()
            if not current:
                continue
            candidates = list(profile.publications.filter(status='published',
                              published_at__lt=now - timedelta(days=profile.retention_days)).exclude(pk=current.pk))
            for publication in candidates:
                if (CustomerOrder.objects.filter(publication=publication).exists() or
                        CustomerOrderLine.objects.filter(source_line__publication=publication).exists() or
                        Delivery.objects.filter(publication=publication).exists()):
                    continue
                publication.diagnostics.all().delete()
                from .models import PublicationDependency
                PublicationDependency.objects.filter(line__publication=publication).delete()
                publication.lines.all().delete()
                publication.delete()
                removed_publications += 1
    return removed_runs, removed_publications
