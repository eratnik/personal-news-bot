"""Exercise the automatic-update and quarantine migration on a disposable prior database."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class QuarantineMigrationTests(unittest.TestCase):
    def test_upgrade_from_installed_alpha27(self):
        self.check_upgrade('0042_mailbox_import_since_and_mailmessage_metadata')

    def test_upgrade_from_alpha28(self):
        self.check_upgrade('0045_source_use_source_code_for_product')

    def check_upgrade(self, migration_name):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, DJANGO_SETTINGS_MODULE='portal.settings',
                       B2B_DB_PATH=str(Path(directory) / 'upgrade.sqlite3'))
            env.pop('B2B_PRODUCTION', None)
            code = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from datetime import time, timedelta
executor = MigrationExecutor(connection)
target = [('inventory', '%s')]
executor.migrate(target)
old = executor.loader.project_state(target).apps
Source = old.get_model('inventory', 'Source')
Product = old.get_model('inventory', 'Product')
Offer = old.get_model('inventory', 'Offer')
SourceMatch = old.get_model('inventory', 'SourceMatch')
PriceProfile = old.get_model('inventory', 'PriceProfile')
PublicationJob = old.get_model('inventory', 'PublicationJob')
Organisation = old.get_model('inventory', 'Organisation')
MailRecipient = old.get_model('inventory', 'MailRecipient')
Mailbox = old.get_model('inventory', 'Mailbox')
MailFilter = old.get_model('inventory', 'MailFilter')
source = Source.objects.create(name='Existing', supplier='Existing', scheduled_time=time(8, 0))
product = Product.objects.create(code='P1', name='Existing')
SourceMatch.objects.create(source=source, source_code='S1', product=product)
Offer.objects.create(source=source, source_code='S1', product=product, price=100, quantity=3)
profile = PriceProfile.objects.create(name='Existing profile', auto_publish=False)
profile.allowed_sources.add(source)
organisation = Organisation.objects.create(name='Existing client', profile=profile)
recipient = MailRecipient.objects.create(organisation=organisation, email='client@example.invalid',
                                         mode='attachment', scheduled_time=time(10, 30))
mailbox = Mailbox.objects.create(name='Existing mailbox', host='mail.example.invalid',
                                 username='prices@example.invalid', password_env='B2B_IMAP_TEST',
                                 scheduled_time=time(9, 0))
mail_filter = MailFilter.objects.create(mailbox=mailbox, source=source, sender='supplier@example.invalid',
                                        subject_contains='Минск SM')
pending_profile = PriceProfile.objects.create(name='Profile with pending job', auto_publish=False)
pending_job = PublicationJob.objects.create(profile=pending_profile,
                                              scheduled_for=timezone.now() + timedelta(hours=1))
executor = MigrationExecutor(connection)
executor.migrate(executor.loader.graph.leaf_nodes())
from inventory.models import (Offer, Source, SourceMatch, PriceProfile, PublicationJob, PriceQuarantine,
                              MailRecipient, Mailbox, MailFilter)
assert Offer.objects.get(source_code='S1').price == 100
assert SourceMatch.objects.get(source_code='S1').product.code == 'P1'
assert PriceProfile.objects.get(pk=profile.pk).auto_publish is True
assert PublicationJob.objects.filter(profile_id=profile.pk, status='pending').count() == 1
assert PriceQuarantine.objects.count() == 0
assert Source.objects.get(pk=source.pk).scheduled_time == time(8, 0)
assert Source.objects.get(pk=source.pk).poll_interval_minutes is None
assert PriceProfile.objects.get(pk=profile.pk).allowed_sources.filter(pk=source.pk).exists()
assert MailRecipient.objects.get(pk=recipient.pk).scheduled_time == time(10, 30)
assert Mailbox.objects.get(pk=mailbox.pk).password_env == 'B2B_IMAP_TEST'
assert Mailbox.objects.get(pk=mailbox.pk).scheduled_time == time(9, 0)
assert Mailbox.objects.get(pk=mailbox.pk).poll_interval_minutes is None
assert MailFilter.objects.get(pk=mail_filter.pk).subject_contains == 'Минск SM'
assert PriceProfile.objects.get(pk=pending_profile.pk).auto_publish is True
assert list(PublicationJob.objects.filter(profile_id=pending_profile.pk, status='pending')
            .values_list('pk', flat=True)) == [pending_job.pk]
""" % migration_name
            result = subprocess.run([sys.executable, '-c', code], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
