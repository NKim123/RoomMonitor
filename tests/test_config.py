from unittest import TestCase

from roommonitor.config import AppConfig


class ConfigTests(TestCase):
    def test_accepts_verified_umd_email_domains_and_uid_field_default(self):
        for email in ("n@umd.edu", "n@terpmail.umd.edu", "n@rhsmith.umd.edu"):
            config = AppConfig.model_validate(
                {"user": {"name": "Noah Kim", "email": email, "uid": "123456789"}}
            )
            self.assertEqual(config.user.email, email)
            self.assertEqual(config.libcal.uid_field_name, "q16114")

    def test_rejects_non_umd_email(self):
        with self.assertRaises(Exception):
            AppConfig.model_validate(
                {"user": {"name": "Noah Kim", "email": "n@example.com", "uid": "123456789"}}
            )
