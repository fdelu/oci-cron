import base64
import hashlib
import json
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import app


def _make_response(status_code, text="", json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = text or json.dumps(json_data)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = text
    return resp


def _generate_rsa_keypair(pass_phrase=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encryption = (
        serialization.BestAvailableEncryption(pass_phrase.encode("utf-8"))
        if pass_phrase
        else serialization.NoEncryption()
    )
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    ).decode("utf-8")
    return key, pem


def _base_vm_env(**overrides):
    env = {
        "VM_SSH": "ssh-ed25519 AAAA_TEST test-key",
        "VM_COMPARTMENT": "ocid1.tenancy.oc1..test",
        "VM_NAME": "test-vm",
        "VM_DOMAIN": "AbCd:SA-SAOPAULO-1-AD-1",
        "VM_BOOT_IMAGE": "ocid1.image.oc1.sa-saopaulo-1.test",
        "VM_SUBNET": "ocid1.subnet.oc1.sa-saopaulo-1.test",
        "VM_CPU_COUNT": "2",
    }
    env.update(overrides)
    return env


class TestPayloadAndEnv(unittest.TestCase):
    def _load_template(self):
        with open(app.PAYLOAD_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_fill_payload_with_boot_vol_size(self):
        env = _base_vm_env(VM_BOOT_VOL_SIZE="100")
        with patch.dict(os.environ, env, clear=True):
            payload = app.fill_payload(self._load_template())

        self.assertEqual(payload["metadata"]["ssh_authorized_keys"], env["VM_SSH"])
        self.assertEqual(payload["compartmentId"], env["VM_COMPARTMENT"])
        self.assertEqual(payload["displayName"], env["VM_NAME"])
        self.assertEqual(payload["availabilityDomain"], env["VM_DOMAIN"])
        self.assertEqual(payload["sourceDetails"]["imageId"], env["VM_BOOT_IMAGE"])
        self.assertEqual(payload["sourceDetails"]["bootVolumeSizeInGBs"], 100)
        self.assertNotIn("bootVolumeVpusPerGB", payload["sourceDetails"])
        self.assertEqual(payload["createVnicDetails"]["subnetId"], env["VM_SUBNET"])
        self.assertEqual(payload["createVnicDetails"]["assignIpv6Ip"], False)
        self.assertEqual(payload["isPvEncryptionInTransitEnabled"], True)
        self.assertEqual(payload["instanceOptions"]["areLegacyImdsEndpointsDisabled"], True)
        self.assertEqual(payload["shapeConfig"]["ocpus"], 2)
        self.assertEqual(payload["shapeConfig"]["memoryInGBs"], 12)

    def test_fill_payload_without_boot_vol_size(self):
        env = _base_vm_env()
        with patch.dict(os.environ, env, clear=True):
            payload = app.fill_payload(self._load_template())

        self.assertNotIn("bootVolumeSizeInGBs", payload["sourceDetails"])
        self.assertNotIn("bootVolumeVpusPerGB", payload["sourceDetails"])
        self.assertEqual(payload["shapeConfig"]["ocpus"], 2)
        self.assertEqual(payload["shapeConfig"]["memoryInGBs"], 12)

    def test_fill_payload_with_memory_and_vpu_overrides(self):
        env = _base_vm_env(VM_CPU_COUNT="1", VM_MEMORY_GB="8", VM_BOOT_VOL_VPUS="10")
        with patch.dict(os.environ, env, clear=True):
            payload = app.fill_payload(self._load_template())

        self.assertEqual(payload["shapeConfig"]["ocpus"], 1)
        self.assertEqual(payload["shapeConfig"]["memoryInGBs"], 8)
        self.assertEqual(payload["sourceDetails"]["bootVolumeVpusPerGB"], 10)

    def test_template_plugins_updated(self):
        payload = self._load_template()
        plugin_names = {p["name"] for p in payload["agentConfig"]["pluginsConfig"]}
        self.assertNotIn("Oracle Autonomous Linux", plugin_names)
        self.assertNotIn("OS Management Service Agent", plugin_names)
        self.assertIn("OS Management Hub Agent", plugin_names)
        self.assertIn("Cloud Guard Workload Protection", plugin_names)

    def test_env_backwards_compatibility_in_handler(self):
        _, pem = _generate_rsa_keypair()
        legacy_env = _base_vm_env(
            KEY=pem.replace("\n", "\\n"),
            FINGERPRINT="aa:bb:cc:dd",
            TENACY="ocid1.tenancy.oc1..legacy",
            USER="ocid1.user.oc1..legacy",
        )
        fake_resp = _make_response(
            500,
            json_data={"code": "InternalError", "message": "Out of host capacity."},
        )
        with patch.dict(os.environ, legacy_env, clear=True), patch.object(
            app.requests, "post", return_value=fake_resp
        ) as mock_post:
            result = app.handler({}, None)

        self.assertEqual(result["statusCode"], 500)
        self.assertEqual(mock_post.call_count, 1)
        called_url = mock_post.call_args.args[0]
        self.assertEqual(
            called_url, "https://iaas.sa-saopaulo-1.oraclecloud.com/20160918/instances/"
        )
        signer = mock_post.call_args.kwargs["auth"]
        self.assertIsInstance(signer, app.OCISigner)
        self.assertEqual(
            signer.api_key,
            "ocid1.tenancy.oc1..legacy/ocid1.user.oc1..legacy/aa:bb:cc:dd",
        )

    def test_new_env_names_and_custom_region_in_handler(self):
        _, pem = _generate_rsa_keypair()
        new_env = _base_vm_env(
            KEY=pem.replace("\n", "\\n"),
            KEY_FINGERPRINT="11:22:33:44",
            TENANCY="ocid1.tenancy.oc1..new",
            OCI_USER="ocid1.user.oc1..new",
            OCI_REGION="us-ashburn-1",
            VM_BOOT_VOL_SIZE="100",
        )
        fake_resp = _make_response(
            500,
            json_data={"code": "InternalError", "message": "Out of host capacity."},
        )
        with patch.dict(os.environ, new_env, clear=True), patch.object(
            app.requests, "post", return_value=fake_resp
        ) as mock_post:
            result = app.handler({}, None)

        self.assertEqual(result["statusCode"], 500)
        self.assertEqual(
            mock_post.call_args.args[0],
            "https://iaas.us-ashburn-1.oraclecloud.com/20160918/instances/",
        )
        signer = mock_post.call_args.kwargs["auth"]
        self.assertEqual(
            signer.api_key,
            "ocid1.tenancy.oc1..new/ocid1.user.oc1..new/11:22:33:44",
        )


class TestOCISigner(unittest.TestCase):
    def _parse_auth_header(self, header_value):
        match = re.fullmatch(
            r'Signature algorithm="([^"]+)",headers="([^"]+)",keyId="([^"]+)",signature="([^"]+)",version="([^"]+)"',
            header_value,
        )
        self.assertIsNotNone(match, f"Unexpected authorization header: {header_value}")
        return match.groups()

    def test_post_request_signing_and_crypto_verification(self):
        key, pem = _generate_rsa_keypair()
        signer = app.OCISigner(
            tenancy="ocid1.tenancy.oc1..test",
            user="ocid1.user.oc1..test",
            fingerprint="aa:bb:cc:dd:ee:ff",
            private_key_content=pem,
        )
        req = requests.Request(
            "POST",
            "https://iaas.sa-saopaulo-1.oraclecloud.com/20160918/instances/",
            json={"displayName": "test"},
        ).prepare()
        signed = signer(req)

        body_bytes = req.body.encode("utf-8") if isinstance(req.body, str) else req.body
        expected_sha = base64.b64encode(hashlib.sha256(body_bytes).digest()).decode("utf-8")
        self.assertEqual(signed.headers["x-content-sha256"], expected_sha)
        self.assertEqual(signed.headers["host"], "iaas.sa-saopaulo-1.oraclecloud.com")
        self.assertEqual(signed.headers["content-type"], "application/json")
        self.assertEqual(signed.headers["content-length"], str(len(body_bytes)))

        algo, headers_str, key_id, sig_b64, version = self._parse_auth_header(
            signed.headers["authorization"]
        )
        self.assertEqual(algo, "rsa-sha256")
        self.assertEqual(
            headers_str,
            "date (request-target) host content-length content-type x-content-sha256",
        )
        self.assertEqual(
            key_id,
            "ocid1.tenancy.oc1..test/ocid1.user.oc1..test/aa:bb:cc:dd:ee:ff",
        )
        self.assertEqual(version, "1")

        signing_string = "\n".join(
            [
                f"date: {signed.headers['date']}",
                "(request-target): post /20160918/instances/",
                "host: iaas.sa-saopaulo-1.oraclecloud.com",
                f"content-length: {signed.headers['content-length']}",
                f"content-type: {signed.headers['content-type']}",
                f"x-content-sha256: {signed.headers['x-content-sha256']}",
            ]
        ).encode("ascii")
        key.public_key().verify(
            base64.b64decode(sig_b64),
            signing_string,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_get_request_signing_uses_generic_headers_only(self):
        _, pem = _generate_rsa_keypair()
        signer = app.OCISigner(
            tenancy="ocid1.tenancy.oc1..test",
            user="ocid1.user.oc1..test",
            fingerprint="aa:bb:cc:dd:ee:ff",
            private_key_content=pem,
        )
        req = requests.Request(
            "GET",
            "https://iaas.sa-saopaulo-1.oraclecloud.com/20160918/instances/?compartmentId=abc",
        ).prepare()
        signed = signer(req)

        self.assertNotIn("x-content-sha256", signed.headers)
        _, headers_str, _, _, _ = self._parse_auth_header(signed.headers["authorization"])
        self.assertEqual(headers_str, "date (request-target) host")

    def test_passphrase_encrypted_private_key(self):
        key, pem = _generate_rsa_keypair(pass_phrase="super-secret")
        signer = app.OCISigner(
            tenancy="ocid1.tenancy.oc1..test",
            user="ocid1.user.oc1..test",
            fingerprint="aa:bb:cc:dd:ee:ff",
            private_key_content=pem,
            pass_phrase="super-secret",
        )
        req = requests.Request(
            "POST",
            "https://iaas.sa-saopaulo-1.oraclecloud.com/20160918/instances/",
            json={"displayName": "encrypted-test"},
        ).prepare()
        signed = signer(req)
        self.assertIn("authorization", signed.headers)
        self.assertEqual(
            signer.private_key.public_key().public_numbers(),
            key.public_key().public_numbers(),
        )


class TestNotifications(unittest.TestCase):
    def test_should_notify_cases(self):
        self.assertTrue(app.should_notify(_make_response(200, json_data={"id": "ocid1.instance"})))
        self.assertFalse(
            app.should_notify(
                _make_response(
                    500, json_data={"code": "InternalError", "message": "Out of host capacity."}
                )
            )
        )
        self.assertTrue(
            app.should_notify(
                _make_response(
                    500, json_data={"code": "InternalError", "message": "Something else broke."}
                )
            )
        )
        self.assertFalse(
            app.should_notify(
                _make_response(
                    429, json_data={"code": "TooManyRequests", "message": "Too many requests."}
                )
            )
        )
        self.assertFalse(
            app.should_notify(
                _make_response(
                    400, json_data={"code": "LimitExceeded", "message": "Limit exceeded."}
                )
            )
        )
        self.assertTrue(
            app.should_notify(
                _make_response(
                    401, json_data={"code": "NotAuthenticated", "message": "Auth failed."}
                )
            )
        )
        self.assertTrue(
            app.should_notify(_make_response(502, text="<html><body>Bad Gateway</body></html>"))
        )

    def test_send_resend_skipped_when_unconfigured(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            app.requests, "post"
        ) as mock_post:
            res = app.send_resend("Subject", "Body")
        self.assertIsNone(res)
        mock_post.assert_not_called()

    def test_send_resend_sends_expected_payload(self):
        env = {
            "RESEND_API_KEY": "re_test_key",
            "RESEND_TO": "one@example.com, two@example.com ",
        }
        mock_resp = _make_response(200, json_data={"id": "email-123"})
        with patch.dict(os.environ, env, clear=True), patch.object(
            app.requests, "post", return_value=mock_resp
        ) as mock_post:
            app.send_resend("Test Subject", "Test Body")

        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://api.resend.com/emails")
        self.assertEqual(
            mock_post.call_args.kwargs["headers"], {"Authorization": "Bearer re_test_key"}
        )
        self.assertEqual(
            mock_post.call_args.kwargs["json"],
            {
                "from": "OCI Cron <onboarding@resend.dev>",
                "to": ["one@example.com", "two@example.com"],
                "subject": "Test Subject",
                "text": "Test Body",
            },
        )
        self.assertEqual(mock_post.call_args.kwargs["timeout"], app.NOTIF_TIMEOUT)

    def test_send_telegram_skipped_when_unconfigured(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            app.requests, "post"
        ) as mock_post:
            res = app.send_telegram("Subject", "Body")
        self.assertIsNone(res)
        mock_post.assert_not_called()

    def test_send_telegram_escapes_html_and_truncates_large_body(self):
        env = {
            "TELEGRAM_TOKEN": "123:ABC",
            "TELEGRAM_CHAT": "99999",
        }
        large_body = "<b>&" + ("x" * 10000)
        mock_resp = _make_response(200, json_data={"ok": True})
        with patch.dict(os.environ, env, clear=True), patch.object(
            app.requests, "post", return_value=mock_resp
        ) as mock_post:
            app.send_telegram("Sub <test> & more", large_body)

        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.args[0], "https://api.telegram.org/bot123:ABC/sendMessage"
        )
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "99999")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("<b>Sub &lt;test&gt; &amp; more</b>", payload["text"])
        self.assertIn("&lt;b&gt;&amp;", payload["text"])
        self.assertIn("... (truncated)</pre>", payload["text"])
        self.assertLessEqual(len(payload["text"]), app.TELEGRAM_MAX_LEN)
        self.assertLess(len(payload["text"]), 4096)

    def test_notify_sends_both_and_isolates_failures(self):
        env = {
            "RESEND_API_KEY": "re_test",
            "RESEND_TO": "me@example.com",
            "TELEGRAM_TOKEN": "123:ABC",
            "TELEGRAM_CHAT": "456",
        }
        resp = _make_response(
            200,
            json_data={
                "id": "ocid1.instance.test",
                "displayName": "my-vm",
                "lifecycleState": "PROVISIONING",
                "shape": "VM.Standard.A1.Flex",
                "shapeConfig": {"ocpus": 2, "memoryInGBs": 12},
                "availabilityDomain": "AD-1",
            },
        )
        telegram_ok = _make_response(200, json_data={"ok": True})
        with patch.dict(os.environ, env, clear=True), patch.object(
            app.requests,
            "post",
            side_effect=[requests.ConnectionError("resend down"), telegram_ok],
        ) as mock_post:
            app.notify(resp)

        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_post.call_args_list[0].args[0], app.RESEND_URL)
        self.assertEqual(
            mock_post.call_args_list[1].args[0],
            "https://api.telegram.org/bot123:ABC/sendMessage",
        )


class TestAutoStop(unittest.TestCase):
    def test_stop_schedule_skipped_when_unset(self):
        mock_boto3 = MagicMock()
        with patch.dict(os.environ, {}, clear=True), patch.dict(
            sys.modules, {"boto3": mock_boto3}
        ):
            result = app.stop_schedule()
        self.assertIsNone(result)
        mock_boto3.client.assert_not_called()

    def test_stop_schedule_deletes_by_default(self):
        mock_client = MagicMock()
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_client
        with patch.dict(
            os.environ, {"SCHEDULE_NAME": "oci-cron-schedule"}, clear=True
        ), patch.dict(sys.modules, {"boto3": mock_boto3}):
            result = app.stop_schedule()

        mock_boto3.client.assert_called_once_with("scheduler")
        mock_client.delete_schedule.assert_called_once_with(
            Name="oci-cron-schedule", GroupName="default"
        )
        mock_client.get_schedule.assert_not_called()
        mock_client.update_schedule.assert_not_called()
        self.assertIn("Deleted EventBridge schedule 'oci-cron-schedule'", result)

    def test_stop_schedule_disables_and_strips_readonly_keys(self):
        mock_client = MagicMock()
        mock_client.get_schedule.return_value = {
            "Arn": "arn:aws:scheduler:us-east-1:123456789012:schedule/custom/my-sched",
            "CreationDate": "2026-12-19T00:00:00Z",
            "LastModificationDate": "2026-12-19T00:00:00Z",
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "Name": "my-sched",
            "GroupName": "custom",
            "ScheduleExpression": "rate(1 minute)",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {"Arn": "arn:aws:lambda:...", "RoleArn": "arn:aws:iam:..."},
            "State": "ENABLED",
        }
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_client
        env = {
            "SCHEDULE_NAME": "my-sched",
            "SCHEDULE_GROUP": "custom",
            "SCHEDULE_ACTION": "disable",
        }
        with patch.dict(os.environ, env, clear=True), patch.dict(
            sys.modules, {"boto3": mock_boto3}
        ):
            result = app.stop_schedule()

        mock_client.get_schedule.assert_called_once_with(
            Name="my-sched", GroupName="custom"
        )
        mock_client.update_schedule.assert_called_once()
        updated = mock_client.update_schedule.call_args.kwargs
        self.assertEqual(updated["State"], "DISABLED")
        self.assertEqual(updated["Name"], "my-sched")
        self.assertEqual(updated["GroupName"], "custom")
        for ro_key in app.SCHEDULER_READONLY_KEYS:
            self.assertNotIn(ro_key, updated)
        mock_client.delete_schedule.assert_not_called()
        self.assertIn("Disabled EventBridge schedule 'my-sched'", result)

    def test_stop_schedule_error_is_caught_and_does_not_block_notify(self):
        mock_client = MagicMock()
        mock_client.delete_schedule.side_effect = RuntimeError("AccessDenied")
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_client
        env = {
            "SCHEDULE_NAME": "oci-cron-schedule",
            "RESEND_API_KEY": "re_test",
            "RESEND_TO": "me@example.com",
        }
        resp = _make_response(
            200,
            json_data={"id": "ocid1.instance.test", "displayName": "my-vm"},
        )
        with patch.dict(os.environ, env, clear=True), patch.dict(
            sys.modules, {"boto3": mock_boto3}
        ), patch.object(
            app.requests, "post", return_value=_make_response(200, json_data={"id": "ok"})
        ) as mock_post:
            status = app.stop_schedule()
            app.notify(resp, schedule_status=status)

        self.assertIn("Failed to stop schedule 'oci-cron-schedule'", status)
        self.assertIn("AccessDenied", status)
        mock_post.assert_called_once()
        sent_text = mock_post.call_args.kwargs["json"]["text"]
        self.assertIn(f"Auto-stop: {status}", sent_text)

    def test_handler_calls_stop_schedule_only_on_2xx(self):
        _, pem = _generate_rsa_keypair()
        base_env = _base_vm_env(
            KEY=pem.replace("\n", "\\n"),
            KEY_FINGERPRINT="11:22:33:44",
            TENANCY="ocid1.tenancy.oc1..test",
            OCI_USER="ocid1.user.oc1..test",
            SCHEDULE_NAME="oci-cron-schedule",
            RESEND_API_KEY="re_test",
            RESEND_TO="me@example.com",
        )
        ok_resp = _make_response(
            200,
            json_data={"id": "ocid1.instance.created", "displayName": "test-vm"},
        )
        err_resp = _make_response(
            500,
            json_data={"code": "InternalError", "message": "Out of host capacity."},
        )

        # On HTTP 200 -> stop_schedule IS called and included in notification
        mock_client = MagicMock()
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_client
        with patch.dict(os.environ, base_env, clear=True), patch.dict(
            sys.modules, {"boto3": mock_boto3}
        ), patch.object(
            app.requests, "post", side_effect=[ok_resp, _make_response(200, json_data={"id": "e1"})]
        ) as mock_post:
            result = app.handler({}, None)

        self.assertEqual(result["statusCode"], 200)
        mock_client.delete_schedule.assert_called_once_with(
            Name="oci-cron-schedule", GroupName="default"
        )
        email_text = mock_post.call_args_list[1].kwargs["json"]["text"]
        self.assertIn("Auto-stop: Deleted EventBridge schedule 'oci-cron-schedule'", email_text)

        # On HTTP 500 -> stop_schedule is NOT called
        mock_client.reset_mock()
        with patch.dict(os.environ, base_env, clear=True), patch.dict(
            sys.modules, {"boto3": mock_boto3}
        ), patch.object(app.requests, "post", return_value=err_resp):
            result = app.handler({}, None)

        self.assertEqual(result["statusCode"], 500)
        mock_client.delete_schedule.assert_not_called()
        mock_client.get_schedule.assert_not_called()
        mock_client.update_schedule.assert_not_called()


if __name__ == "__main__":
    unittest.main()
