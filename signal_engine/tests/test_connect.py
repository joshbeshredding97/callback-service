"""Account connection, checked against the official SDK. Skipped unless it is installed."""
import json
import os
import tempfile
import unittest
from unittest import mock

from signal_engine import config
from signal_engine.copytrader import connect

try:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from polymarket.environments import PRODUCTION
    from polymarket._internal.environment import get_environment_config
    from polymarket._internal.wallet import derive_beacon_deposit_wallet_address
except ImportError:
    Account = None


@unittest.skipIf(Account is None, "polymarket-client not installed")
class Connect(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = os.path.join(self.dir.name, "key.json")
        patch = mock.patch.object(config, "SESSION_FILE", self.file)
        patch.start()
        self.addCleanup(patch.stop)
        self.owner = Account.create()
        env = get_environment_config(PRODUCTION)
        self.wallet = derive_beacon_deposit_wallet_address(self.owner.address,
                                                           env.wallet_derivation)
        self.posted = []

    def relayer(self, method, path, *args, **kwargs):
        if method == "POST":
            self.posted.append(kwargs["json"])
            return {"transactionId": "tx1"}
        if path.endswith("params"):
            return {"nonce": "7"}
        return {"state": "STATE_CONFIRMED"}

    def flow(self, signer):
        with mock.patch.object(connect, "_relayer", self.relayer):
            req = connect.prepare(self.wallet, self.owner.address, "relayer-key")
            # exactly what a browser wallet receives: it must survive JSON
            typed = json.loads(json.dumps(req["typed_data"]))
            sig = signer.sign_message(encode_typed_data(full_message=typed)).signature
            return req, connect.submit(req["id"], "0x" + bytes(sig).hex())

    def test_owner_signature_authorizes_a_trade_only_key(self):
        req, info = self.flow(self.owner)
        self.assertEqual(self.posted[0]["scopes"], ["CLOB"])
        self.assertEqual(info["wallet"], self.wallet)
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o600)
        with open(self.file) as f:
            key = json.load(f)["private_key"]
        self.assertNotIn(key[2:], json.dumps([req, info, self.posted]))
        connect.disconnect()
        self.assertIsNone(connect.status())

    def test_browser_message_signs_the_same_as_the_sdk_message(self):
        with mock.patch.object(connect, "_relayer", self.relayer):
            req = connect.prepare(self.wallet, self.owner.address, "relayer-key")
        sdk_typed = connect._pending[req["id"]]["typed"]
        a = self.owner.sign_message(encode_typed_data(full_message=sdk_typed))
        b = self.owner.sign_message(encode_typed_data(full_message=req["typed_data"]))
        self.assertEqual(a.signature, b.signature)

    def test_someone_elses_signature_is_refused(self):
        with self.assertRaises(connect.ConnectError):
            self.flow(Account.create())
        self.assertEqual(self.posted, [])
        self.assertIsNone(connect.status())

    def test_wallet_must_belong_to_the_signer(self):
        with self.assertRaises(connect.ConnectError):
            connect.prepare(self.wallet, Account.create().address, "k")


if __name__ == "__main__":
    unittest.main()
