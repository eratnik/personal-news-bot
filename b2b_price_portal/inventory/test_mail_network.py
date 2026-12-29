"""Local protocol simulations; no external mailboxes are contacted."""
import ipaddress
import base64
import imaplib
import os
import socketserver
import ssl
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from unittest import skipUnless
from unittest.mock import MagicMock, patch
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.test import TransactionTestCase
from django.utils import timezone as django_timezone
from .delivery import deliver, queue_delivery
from .incoming_mail import poll_mailbox
from .import_service import apply_snapshot, stage_configured
from .models import Mailbox, MailFilter, MailMessage, MailRecipient, Offer, Organisation, PriceProfile, Product, Source, SourceMatch, SourceTemplate
from .sales import publish_profile


class ReusableServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ImapHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection = self.server.context.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile('rb')
        self.wfile = self.connection.makefile('wb')
        self.wfile.write(b'* OK local IMAP ready\r\n'); self.wfile.flush()
        while True:
            line = self.rfile.readline()
            if not line: break
            self.server.commands.append(line.decode('ascii', 'replace').upper())
            tag, _, command = line.strip().partition(b' ')
            upper = command.upper()
            if upper.startswith(b'CAPABILITY'):
                reply = b'* CAPABILITY IMAP4rev1\r\n' + tag + b' OK capability\r\n'
            elif upper.startswith(b'LOGIN'):
                reply = tag + b' OK authenticated\r\n'
            elif upper.startswith(b'EXAMINE'):
                validity = str(getattr(self.server, 'uidvalidity', 77)).encode('ascii')
                reply = b'* FLAGS (\\Seen)\r\n* 1 EXISTS\r\n* OK [UIDVALIDITY ' + validity + b'] valid\r\n' + tag + b' OK [READ-ONLY] selected\r\n'
            elif upper.startswith(b'UID SEARCH'):
                reply = b'* SEARCH 1\r\n' + tag + b' OK search\r\n'
            elif upper.startswith(b'UID FETCH') and b'RFC822.SIZE' in upper:
                received_at = getattr(self.server, 'received_at', datetime.now(timezone.utc))
                internaldate = imaplib.Time2Internaldate(received_at).encode('ascii')
                reply = b'* 1 FETCH (UID 1 RFC822.SIZE ' + str(len(self.server.message)).encode() + b' INTERNALDATE ' + internaldate + b')\r\n' + tag + b' OK size\r\n'
            elif upper.startswith(b'UID FETCH') and b'BODY.PEEK' in upper:
                raw = self.server.message
                reply = b'* 1 FETCH (UID 1 BODY[] {' + str(len(raw)).encode() + b'}\r\n' + raw + b')\r\n' + tag + b' OK body\r\n'
            elif upper.startswith(b'LOGOUT'):
                reply = b'* BYE closing\r\n' + tag + b' OK logout\r\n'
                self.wfile.write(reply); self.wfile.flush(); break
            else:
                reply = tag + b' BAD unsupported\r\n'
            self.wfile.write(reply); self.wfile.flush()


class SmtpHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b'220 localhost ESMTP\r\n'); self.wfile.flush()
        while True:
            line = self.rfile.readline()
            if not line: break
            command = line.upper()
            if command.startswith(b'EHLO'):
                self.wfile.write(b'250-localhost\r\n250-STARTTLS\r\n250 SIZE 20000000\r\n')
            elif command.startswith(b'STARTTLS'):
                self.wfile.write(b'220 Ready to start TLS\r\n'); self.wfile.flush()
                self.connection = self.server.context.wrap_socket(self.connection, server_side=True)
                self.rfile = self.connection.makefile('rb')
                self.wfile = self.connection.makefile('wb')
            elif command.startswith((b'MAIL FROM', b'RCPT TO')):
                self.wfile.write(b'250 OK\r\n')
            elif command.startswith(b'DATA'):
                self.wfile.write(b'354 Send data\r\n'); self.wfile.flush()
                body = []
                while True:
                    part = self.rfile.readline()
                    if not part or part == b'.\r\n': break
                    body.append(part)
                self.server.received.append(b''.join(body))
                if getattr(self.server, 'drop_after_data', False):
                    return
                self.wfile.write(b'250 Queued\r\n')
            else:
                self.wfile.write(b'250 OK\r\n')
            self.wfile.flush()


class ImplicitTlsSmtpHandler(SmtpHandler):
    def setup(self):
        self.request = self.server.context.wrap_socket(self.request, server_side=True)
        super().setup()


class AuthenticatedTlsSmtpHandler(ImplicitTlsSmtpHandler):
    def handle(self):
        self.wfile.write(b'220 localhost ESMTP\r\n'); self.wfile.flush()
        while True:
            line = self.rfile.readline()
            if not line: break
            command = line.upper()
            if command.startswith(b'EHLO'):
                self.wfile.write(b'250-localhost\r\n250-AUTH PLAIN\r\n250 SIZE 20000000\r\n')
            elif command.startswith(b'AUTH PLAIN '):
                supplied = base64.b64decode(line.split()[2])
                self.server.authenticated = supplied == b'\x00sales@example.test\x00synthetic-password'
                self.wfile.write(b'235 Authentication successful\r\n' if self.server.authenticated else b'535 Authentication failed\r\n')
            elif command.startswith((b'MAIL FROM', b'RCPT TO')) and self.server.authenticated:
                self.wfile.write(b'250 OK\r\n')
            elif command.startswith(b'DATA') and self.server.authenticated:
                self.wfile.write(b'354 Send data\r\n'); self.wfile.flush()
                body = []
                while True:
                    part = self.rfile.readline()
                    if not part or part == b'.\r\n': break
                    body.append(part)
                self.server.received.append(b''.join(body))
                self.wfile.write(b'250 Queued\r\n')
            else:
                self.wfile.write(b'530 Authentication required\r\n')
            self.wfile.flush()


class LocalMailProtocolTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp = tempfile.TemporaryDirectory()
        directory = Path(cls.temp.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
                .sign(key, hashes.SHA256()))
        cls.certfile = directory / 'cert.pem'
        keyfile = directory / 'key.pem'
        cls.certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cls.certfile, keyfile)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()
        super().tearDownClass()

    def server(self, handler):
        server = ReusableServer(('127.0.0.1', 0), handler)
        server.context = self.context
        server.commands, server.received = [], []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_poll_prioritizes_newest_unprocessed_uids(self):
        source = Source.objects.create(name='S', supplier='S')
        mailbox = Mailbox.objects.create(name='M', host='imap.example.test', username='user', password_env='B2B_IMAP_TEST')
        MailFilter.objects.create(mailbox=mailbox, source=source, sender='supplier@example.test')
        MailMessage.objects.create(mailbox=mailbox, uidvalidity='77', uid='4', status='ignored')
        client = MagicMock()
        client.select.return_value = ('OK', [])
        client.response.return_value = ('UIDVALIDITY', [b'77'])
        def uid(command, *args):
            if command == 'search':
                return 'OK', [b'1 2 3 4 5']
            if args[1] == '(RFC822.SIZE INTERNALDATE)':
                return 'OK', [b'RFC822.SIZE 4 INTERNALDATE ' + imaplib.Time2Internaldate(datetime.now(timezone.utc)).encode('ascii')]
            return 'OK', [(b'body', b'test')]
        client.uid.side_effect = uid
        with patch.dict(os.environ, {'B2B_IMAP_TEST': 'secret'}), \
             patch('inventory.incoming_mail.imaplib.IMAP4_SSL', return_value=client), \
             patch('inventory.incoming_mail.MAX_PER_POLL', 2), \
             patch('inventory.incoming_mail.process_message') as process:
            self.assertEqual(poll_mailbox(mailbox), 2)
        self.assertEqual([call.args[2] for call in process.call_args_list], ['5', '3'])

    def test_only_new_mail_is_read_and_unmatched_metadata_is_recorded(self):
        source = Source.objects.create(name='S', supplier='S')
        message = EmailMessage(); message['From'] = 'other@example.test'; message['Subject'] = 'Новое письмо'
        message.add_attachment(b'test', maintype='text', subtype='plain', filename='example.txt')
        imap = self.server(ImapHandler); imap.message = message.as_bytes()
        mailbox = Mailbox.objects.create(name='M', host='localhost', port=imap.server_address[1], username='user', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, sender='supplier@example.test')
        imap.received_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'secret'}):
            poll_mailbox(mailbox)
            self.assertFalse(any('BODY.PEEK' in line for line in imap.commands))
            self.assertEqual(MailMessage.objects.get().status, 'before_start')
            imap.uidvalidity = 78
            imap.received_at = datetime.now(timezone.utc)
            poll_mailbox(mailbox)
        new = MailMessage.objects.get(uidvalidity='78')
        self.assertEqual((new.status, new.sender, new.subject, new.attachment_names),
                         ('ignored', 'other@example.test', 'Новое письмо', 'example.txt'))
        self.assertIsNotNone(new.received_at)

    def test_imap_tls_peek_and_smtp_starttls(self):
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
                   columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                   expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        message = EmailMessage(); message['From'] = 'supplier@example.test'; message['Subject'] = 'Price'
        message.add_attachment(b'code;name;price;stock\n001;test;100;2\n', maintype='text', subtype='csv', filename='price.csv')
        imap = self.server(ImapHandler)
        imap.message = message.as_bytes()
        mailbox = Mailbox.objects.create(name='M', host='localhost', port=imap.server_address[1], username='user', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'secret'}):
            poll_mailbox(mailbox)
            poll_mailbox(mailbox)
        self.assertEqual(MailMessage.objects.count(), 1)
        self.assertEqual(MailMessage.objects.get().status, 'review')
        apply_snapshot(MailMessage.objects.get().import_run_id)
        self.assertTrue(any('BODY.PEEK' in line for line in imap.commands))
        self.assertFalse(any('STORE' in line or 'EXPUNGE' in line for line in imap.commands))

        profile = PriceProfile.objects.create(name='P')
        org = Organisation.objects.create(name='O', profile=profile)
        publication = publish_profile(profile.pk)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publication, django_timezone.now())
        smtp = self.server(SmtpHandler)
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                                    'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'from@example.test'}, clear=False):
            deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len(smtp.received), 1)
        self.assertIn(b'filename="price.xlsx"', smtp.received[0])

    def test_smtp_uncertain_result_requires_review(self):
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        Offer.objects.create(source=source, product=product, source_code='001', price=100, quantity=2)
        profile = PriceProfile.objects.create(name='P')
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publish_profile(profile.pk), django_timezone.now())
        smtp = self.server(SmtpHandler)
        smtp.drop_after_data = True
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                                    'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'from@example.test'}, clear=False):
            deliver(delivery.pk)
            with self.assertRaises(ValueError):
                deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'review')
        self.assertEqual(len(smtp.received), 1)

    def test_smtp_implicit_tls_delivers_attachment(self):
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        Offer.objects.create(source=source, product=product, source_code='001', price=100, quantity=2)
        profile = PriceProfile.objects.create(name='P')
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publish_profile(profile.pk), django_timezone.now())
        smtp = self.server(ImplicitTlsSmtpHandler)
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                                    'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'from@example.test',
                                    'B2B_SMTP_SECURITY': 'ssl'}, clear=False):
            deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len(smtp.received), 1)
        self.assertIn(b'filename="price.xlsx"', smtp.received[0])

    def test_smtp_implicit_tls_authentication(self):
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        Offer.objects.create(source=source, product=product, source_code='001', price=100, quantity=2)
        profile = PriceProfile.objects.create(name='P')
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publish_profile(profile.pk), django_timezone.now())
        smtp = self.server(AuthenticatedTlsSmtpHandler)
        smtp.authenticated = False
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'sales@example.test',
                'B2B_SMTP_USER': 'sales@example.test', 'B2B_SMTP_PASSWORD': 'synthetic-password',
                'B2B_SMTP_SECURITY': 'ssl'}, clear=False):
            deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertTrue(smtp.authenticated)
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len(smtp.received), 1)
        smtp.authenticated = False
        recipient.skip_identical = False
        recipient.save(update_fields=['skip_identical'])
        rejected, _ = queue_delivery(recipient, delivery.publication, django_timezone.now() + timedelta(seconds=1))
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'sales@example.test',
                'B2B_SMTP_USER': 'sales@example.test', 'B2B_SMTP_PASSWORD': 'incorrect',
                'B2B_SMTP_SECURITY': 'ssl'}, clear=False):
            deliver(rejected.pk)
        rejected.refresh_from_db()
        self.assertEqual(rejected.status, 'pending')
        self.assertEqual(len(smtp.received), 1)

    def test_incoming_imap_to_published_xlsx_via_authenticated_smtp(self):
        from email import message_from_bytes, policy
        from io import BytesIO
        from openpyxl import load_workbook
        source = Source.objects.create(name='Поставщик', supplier='S')
        product = Product.objects.create(code='00123', manufacturer='A', article='00123', name='Товар')
        SourceMatch.objects.create(source=source, source_code='00123', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
                   columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                   expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        mail = EmailMessage(); mail['From'] = 'supplier@example.test'; mail['Subject'] = 'Price'
        mail.add_attachment(b'code;name;price;stock\n00123;test;100;2\n', maintype='text', subtype='csv', filename='price.csv')
        imap = self.server(ImapHandler); imap.message = mail.as_bytes()
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', port=imap.server_address[1],
                     username='update@example.test', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret'}):
            poll_mailbox(mailbox)
        received = MailMessage.objects.get(mailbox=mailbox)
        self.assertEqual(received.status, 'review')
        apply_snapshot(received.import_run_id)
        profile = PriceProfile.objects.create(name='Сводный')
        publication = publish_profile(profile.pk)
        org = Organisation.objects.create(name='Покупатель', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publication, django_timezone.now())
        smtp = self.server(AuthenticatedTlsSmtpHandler); smtp.authenticated = False
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'sales@example.test',
                'B2B_SMTP_USER': 'sales@example.test', 'B2B_SMTP_PASSWORD': 'synthetic-password',
                'B2B_SMTP_SECURITY': 'ssl'}, clear=False):
            deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        sent = message_from_bytes(smtp.received[0], policy=policy.default)
        attachment = next(sent.iter_attachments()).get_payload(decode=True)
        rows = list(load_workbook(BytesIO(attachment), read_only=True).active.values)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], '00123')
        self.assertEqual(Decimal(str(rows[1][3])), publication.lines.get().price)

    def test_verified_mail_template_auto_applies_later_price(self):
        source = Source.objects.create(name='Поставщик', supplier='Тест')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
            expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        def message(price):
            mail = EmailMessage(); mail['From'] = 'supplier@example.test'; mail['Subject'] = 'Price'
            data = f'code;name;price;stock\n001;test;{price};2\n'.encode()
            mail.add_attachment(data, maintype='text', subtype='csv', filename='price.csv')
            return mail.as_bytes()
        imap = self.server(ImapHandler); imap.message = message(100)
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', port=imap.server_address[1],
                    username='update@example.test', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret'}):
            poll_mailbox(mailbox)
            first = MailMessage.objects.get(mailbox=mailbox).import_run
            self.assertEqual(first.status, 'review')
            apply_snapshot(first.pk)
            template.activated_fingerprint = first.template_fingerprint
            template.save(update_fields=['activated_fingerprint'])
            first.__class__.objects.filter(pk=first.pk).update(applied_at=django_timezone.now() - timedelta(minutes=1))
            imap.uidvalidity = 78
            imap.message = message(105)
            poll_mailbox(mailbox)
        updated = MailMessage.objects.get(mailbox=mailbox, uidvalidity='78')
        self.assertEqual(updated.status, 'applied')
        self.assertEqual(Offer.objects.get(source=source, source_code='001').price, Decimal('105'))

    def test_new_mail_quarantines_price_then_automatically_publishes_and_emails_xlsx(self):
        from email import message_from_bytes, policy
        from io import BytesIO
        from openpyxl import load_workbook
        from .management.commands.b2b_worker import MINSK, tick
        from .models import PriceQuarantine, PublicationJob
        source = Source.objects.create(name='Поставщик', supplier='Тест', row_change_limit=1)
        fallback = Source.objects.create(name='Другой', supplier='Другой')
        first = Product.objects.create(code='001', name='Первый')
        second = Product.objects.create(code='002', name='Второй')
        SourceMatch.objects.create(source=source, source_code='001', product=first)
        SourceMatch.objects.create(source=source, source_code='002', product=second)
        Offer.objects.create(source=fallback, source_code='ALT', product=first, price=110, quantity=2)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
            expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        baseline = b'code;name;price;stock\n001;first;100;2\n002;second;100;3\n'
        run, _ = stage_configured(source, template, baseline)
        apply_snapshot(run.pk)
        template.activated_fingerprint = run.template_fingerprint
        template.save(update_fields=['activated_fingerprint'])
        run.__class__.objects.filter(pk=run.pk).update(applied_at=django_timezone.now() - timedelta(minutes=2))
        profile = PriceProfile.objects.create(name='Опт', markup=Decimal('0.1'))
        old = publish_profile(profile.pk)
        PublicationJob.objects.all().delete()
        org = Organisation.objects.create(name='Покупатель', profile=profile)
        scheduled = django_timezone.now().astimezone(MINSK).time().replace(tzinfo=None, microsecond=0)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test',
                                                  mode='attachment', scheduled_time=scheduled)
        mail = EmailMessage(); mail['From'] = 'supplier@example.test'; mail['Subject'] = 'Price'
        mail.add_attachment(b'code;name;price;stock\n001;first;160;2\n002;second;110;3\n',
                            maintype='text', subtype='csv', filename='price.csv')
        imap = self.server(ImapHandler); imap.message = mail.as_bytes()
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', port=imap.server_address[1],
            username='update@example.test', password_env='B2B_IMAP_TEST_PASSWORD',
            import_since=django_timezone.now() - timedelta(minutes=2))
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        smtp = self.server(AuthenticatedTlsSmtpHandler); smtp.authenticated = False
        env = {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret',
               'B2B_SMTP_HOST': 'localhost', 'B2B_SMTP_PORT': str(smtp.server_address[1]),
               'B2B_SMTP_FROM': 'sales@example.test', 'B2B_SMTP_USER': 'sales@example.test',
               'B2B_SMTP_PASSWORD': 'synthetic-password', 'B2B_SMTP_SECURITY': 'ssl'}
        with patch.dict(os.environ, env, clear=False):
            poll_mailbox(mailbox)
            received = MailMessage.objects.get(mailbox=mailbox)
            self.assertEqual(received.status, 'applied')
            self.assertTrue(PriceQuarantine.objects.get(offer__source=source, offer__source_code='001').pending)
            tick()
        current = profile.publications.filter(status='published').order_by('-published_at', '-pk').first()
        self.assertNotEqual(current.pk, old.pk)
        self.assertEqual(current.lines.get(product=first).offer.source_id, fallback.pk)
        self.assertEqual(len(smtp.received), 1)
        sent = message_from_bytes(smtp.received[0], policy=policy.default)
        attachment = next(sent.iter_attachments()).get_payload(decode=True)
        rows = list(load_workbook(BytesIO(attachment), read_only=True).active.values)
        self.assertEqual({row[0]: Decimal(str(row[3])) for row in rows[1:]},
                         {'001': Decimal('121'), '002': Decimal('121')})
        self.assertTrue(recipient.delivery_set.filter(publication=current, status='sent').exists())

    def test_old_or_undated_new_mail_does_not_replace_current_snapshot(self):
        from .incoming_mail import process_message
        source = Source.objects.create(name='Поставщик', supplier='Тест')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
            expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        initial, _ = stage_configured(source, template, b'code;name;price;stock\n001;test;100;2\n')
        apply_snapshot(initial.pk)
        template.activated_fingerprint = initial.template_fingerprint
        template.save(update_fields=['activated_fingerprint'])
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', username='user',
                                         password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        def message(price):
            mail = EmailMessage(); mail['From'] = 'supplier@example.test'; mail['Subject'] = 'Price'
            mail.add_attachment(f'code;name;price;stock\n001;test;{price};2\n'.encode(),
                                maintype='text', subtype='csv', filename='price.csv')
            return mail.as_bytes()
        process_message(mailbox, '1', '1', message(105), received_at=django_timezone.now() - timedelta(days=1))
        process_message(mailbox, '1', '2', message(110))
        self.assertEqual(list(MailMessage.objects.order_by('uid').values_list('status', flat=True)), ['review', 'review'])
        self.assertTrue(all(item.detail for item in MailMessage.objects.all()))
        self.assertEqual(Offer.objects.get(source=source, source_code='001').price, Decimal('100'))

    def test_auto_apply_rechecks_source_and_template(self):
        from .incoming_mail import auto_apply_recent_mail
        source = Source.objects.create(name='Поставщик', supplier='Тест')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
            expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        initial, _ = stage_configured(source, template, b'code;name;price;stock\n001;test;100;2\n')
        apply_snapshot(initial.pk)
        template.activated_fingerprint = initial.template_fingerprint
        template.save(update_fields=['activated_fingerprint'])
        newer, _ = stage_configured(source, template, b'code;name;price;stock\n001;test;105;2\n')
        source.active = False; source.save(update_fields=['active'])
        self.assertIn('отключён', auto_apply_recent_mail(newer, django_timezone.now()))
        source.active = True; source.save(update_fields=['active'])
        template.columns = {'sku': 0, 'name': 1, 'price': 3, 'stock': 2}
        template.save(update_fields=['columns'])
        self.assertIn('Шаблон изменён', auto_apply_recent_mail(newer, django_timezone.now()))
        self.assertEqual(Offer.objects.get(source=source).price, Decimal('100'))

    def test_identical_mail_refreshes_only_the_latest_full_snapshot(self):
        from .sales import offer_is_fresh
        source = Source.objects.create(name='Поставщик', supplier='Тест', max_age_hours=24)
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        content = b'code;name;price;stock\n001;test;100;2\n'
        original, _ = stage_configured(source, template, content)
        apply_snapshot(original.pk)
        old = django_timezone.now() - timedelta(hours=25)
        original.__class__.objects.filter(pk=original.pk).update(applied_at=old)
        Offer.objects.filter(source=source).update(updated_at=old)
        offer = Offer.objects.select_related('source').get(source=source)
        self.assertFalse(offer_is_fresh(offer, django_timezone.now()))
        mail = EmailMessage(); mail['From'] = 'supplier@example.test'; mail['Subject'] = 'Price'
        mail.add_attachment(content, maintype='text', subtype='csv', filename='price.csv')
        imap = self.server(ImapHandler); imap.message = mail.as_bytes()
        imap.received_at = datetime.now(timezone.utc) - timedelta(seconds=2)
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', port=imap.server_address[1],
                    username='update@example.test', password_env='B2B_IMAP_TEST_PASSWORD',
                    import_since=django_timezone.now() - timedelta(days=1))
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret'}):
            poll_mailbox(mailbox)
        self.assertTrue(offer_is_fresh(Offer.objects.select_related('source').get(source=source), django_timezone.now()))
        newer, _ = stage_configured(source, template, content.replace(b';100;', b';105;'))
        apply_snapshot(newer.pk)
        source.refresh_from_db()
        self.assertIsNone(source.last_successful_url_check)
        imap.uidvalidity = 78
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret'}):
            poll_mailbox(mailbox)
        stale = MailMessage.objects.get(mailbox=mailbox, uidvalidity='78')
        self.assertEqual(stale.status, 'review')
        self.assertEqual(stale.detail, 'Получен ранее заменённый прайс')
        source.refresh_from_db()
        self.assertIsNone(source.last_successful_url_check)
        self.assertEqual(Offer.objects.get(source=source).price, Decimal('105'))

    def test_old_future_or_partial_mail_cannot_extend_freshness(self):
        from .incoming_mail import confirm_repeated_mail_snapshot
        source = Source.objects.create(name='Поставщик', supplier='Тест')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        SourceMatch.objects.create(source=source, source_code='001', product=product)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run, _ = stage_configured(source, template, b'code;name;price;stock\n001;test;100;2\n')
        apply_snapshot(run.pk)
        run.refresh_from_db()
        run.applied_at = django_timezone.now() - timedelta(days=2)
        run.save(update_fields=['applied_at'])
        for value in (None, django_timezone.now() - timedelta(days=3), django_timezone.now() + timedelta(days=1)):
            self.assertFalse(confirm_repeated_mail_snapshot(run, value))
            source.refresh_from_db()
            self.assertIsNone(source.last_successful_url_check)
        run.is_delta = True
        self.assertFalse(confirm_repeated_mail_snapshot(run, django_timezone.now()))
        source.refresh_from_db()
        self.assertIsNone(source.last_successful_url_check)

    @skipUnless(os.environ.get('B2B_ACCEPTANCE_XLS'), 'Передайте путь к частному XLS-образцу')
    def test_own_xls_received_by_imap_and_sent_as_published_xlsx(self):
        from email import message_from_bytes, policy
        from io import BytesIO
        from openpyxl import load_workbook
        source = Source.objects.create(name='Собственный прайс', supplier='Тест', trusted_auto_create=True,
                                       auto_create_without_manufacturer=True)
        template = SourceTemplate.objects.create(source=source, name='XLS', version=1, file_type='xls',
            sheet=0, first_row=6, header_row=3, category_header_rows=True,
            columns={'sku': 0, 'name': 5, 'price': 14, 'stock': 15, 'rrp': 13},
            expected_headers={'3:0': 'артикул', '3:5': 'номенклатура',
                              '3:14': 'цены поставщика (без ндс)', '5:15': 'остаток'},
            manufacturer_keywords=['ATLANT', 'BOSCH', 'BEKO', 'HANSA', 'GEFEST', 'АТЛАНТ', 'ГЕФЕСТ'])
        message = EmailMessage(); message['From'] = 'supplier@example.test'; message['Subject'] = 'Price'
        message.add_attachment(Path(os.environ['B2B_ACCEPTANCE_XLS']).read_bytes(),
                               maintype='application', subtype='vnd.ms-excel', filename='price.xls')
        imap = self.server(ImapHandler); imap.message = message.as_bytes()
        mailbox = Mailbox.objects.create(name='Входящая', host='localhost', port=imap.server_address[1],
                    username='update@example.test', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=mailbox, source=source, template=template, sender='supplier@example.test')
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_IMAP_TEST_PASSWORD': 'incoming-secret'}):
            poll_mailbox(mailbox)
        received = MailMessage.objects.get(mailbox=mailbox)
        self.assertEqual(received.status, 'review')
        self.assertEqual(received.import_run.errors, [])
        apply_snapshot(received.import_run_id)
        self.assertEqual(SourceMatch.objects.filter(source=source).count(), len(received.import_run.rows))
        profile = PriceProfile.objects.create(name='Сводный', markup=Decimal('.15'))
        publication = publish_profile(profile.pk)
        self.assertGreater(publication.lines.count(), 0)
        organisation = Organisation.objects.create(name='Покупатель', profile=profile)
        recipient = MailRecipient.objects.create(organisation=organisation, email='buyer@example.test', mode='attachment')
        delivery, _ = queue_delivery(recipient, publication, django_timezone.now())
        smtp = self.server(AuthenticatedTlsSmtpHandler); smtp.authenticated = False
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(self.certfile), 'B2B_SMTP_HOST': 'localhost',
                'B2B_SMTP_PORT': str(smtp.server_address[1]), 'B2B_SMTP_FROM': 'sales@example.test',
                'B2B_SMTP_USER': 'sales@example.test', 'B2B_SMTP_PASSWORD': 'synthetic-password',
                'B2B_SMTP_SECURITY': 'ssl'}, clear=False):
            deliver(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len(smtp.received), 1)
        sent = message_from_bytes(smtp.received[0], policy=policy.default)
        attachment = next(sent.iter_attachments()).get_payload(decode=True)
        workbook = load_workbook(BytesIO(attachment), read_only=True, data_only=True)
        try:
            rows = list(workbook.active.values)
        finally:
            workbook.close()
        self.assertEqual(len(rows) - 1, publication.lines.count())
        self.assertTrue(any('BODY.PEEK' in command for command in imap.commands))
        self.assertFalse(any('STORE' in command or 'EXPUNGE' in command for command in imap.commands))
