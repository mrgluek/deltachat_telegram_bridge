"""Core 2.71 removed `Contact.is_key_contact` (and Message.show_padlock, is_encrypted, ChatType.Mailinglist).
The bot must treat a missing key as "key contact" and keep the old behaviour while the key is present (2.66).
The contacts here are real deltachat2 `AttrDict`s built from core-shaped JSON, as `rpc.get_contact` returns them."""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import dc_commands
import dc_helpers
from deltachat2.types import AttrDict
from test_security_group_a import EMAIL, FP40, TempDatabaseTest
import database

FP_A = "A" * 40


def contact(**kw):
    return AttrDict({"address": EMAIL, "displayName": "Owner", **kw})


class CompatBase(TempDatabaseTest):
    def setUp(self):
        super().setUp()
        self.dc = MagicMock()
        self.dc.rpc.get_contact_ids.return_value = [10]
        self.dc.rpc.lookup_contact_id_by_addr.return_value = None
        for mod in (bot, dc_helpers):
            p = patch.object(mod, "_get_contact_fingerprint", side_effect=lambda b, a, c, *args: FP_A)
            p.start()
            self.addCleanup(p.stop)

    def set_contact(self, c):
        self.dc.rpc.get_contact.side_effect = lambda a, cid: c


class TestMissingIsKeyContact(CompatBase):
    """2.71 payload: no `isKeyContact` at all."""

    def setUp(self):
        super().setUp()
        self.set_contact(contact())
        self.assertFalse(hasattr(contact(), "is_key_contact"))

    def test_by_name(self):
        self.assertEqual(dc_commands._dc_contacts_by_name(self.dc, 1, "owner"), [(EMAIL, "Owner", [FP_A])])

    def test_key_fingerprints(self):
        fps, name = dc_commands._dc_contact_key_fingerprints(self.dc, 1, EMAIL)
        self.assertEqual((fps, name), ([FP_A], "Owner"))

    def test_admin_contact(self):
        database.set_config("admin_dc_email", EMAIL)
        database.set_config("admin_dc_fingerprint", FP_A)
        self.assertEqual(dc_helpers.admin_key_contact_id(self.dc, 1), 10)
        self.dc.rpc.lookup_contact_id_by_addr.assert_not_called()


class TestPresentIsKeyContact(CompatBase):
    """2.66 payload: the key is there, True or False."""

    def test_true_is_used(self):
        self.set_contact(contact(isKeyContact=True))
        self.assertEqual(len(dc_commands._dc_contacts_by_name(self.dc, 1, "owner")), 1)
        self.assertEqual(dc_commands._dc_contact_key_fingerprints(self.dc, 1, EMAIL)[0], [FP_A])

    def test_false_is_skipped(self):
        self.set_contact(contact(isKeyContact=False))
        self.assertEqual(dc_commands._dc_contacts_by_name(self.dc, 1, "owner"), [])
        self.assertEqual(dc_commands._dc_contact_key_fingerprints(self.dc, 1, EMAIL)[0], [])
        database.set_config("admin_dc_email", EMAIL)
        database.set_config("admin_dc_fingerprint", FP_A)
        self.assertIsNone(dc_helpers.admin_key_contact_id(self.dc, 1))


if __name__ == "__main__":
    unittest.main()
