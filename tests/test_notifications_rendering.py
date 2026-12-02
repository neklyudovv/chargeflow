from django.template.loader import render_to_string
from django.test import SimpleTestCase


class PlainTextNotificationTemplatesTests(SimpleTestCase):
    def test_customer_and_plan_names_are_preserved_in_all_plain_text_bodies(self):
        context = {
            'customer_name': "O'Neil & Sons <billing>",
            'plan_name': 'Research & Development "Pro"',
        }
        for kind in ('payment_failed', 'update_card', 'renewal_soon', 'closed'):
            with self.subTest(kind=kind):
                body = render_to_string(f'notifications/{kind}.txt', context)
                self.assertIn(context['customer_name'], body)
                self.assertIn(context['plan_name'], body)
