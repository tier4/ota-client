# Copyright 2022 TIER IV, INC. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""What a sign certificate that is not trusted is reported as."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ota_metadata.utils.cert_store import why_cert_is_not_trusted

NOW = datetime.now(tz=timezone.utc)
TODAY = f"{NOW:%Y-%m-%d}"


def _cert(*, not_before: datetime, not_after: datetime) -> x509.Certificate:
    _key = ec.generate_private_key(ec.SECP256R1())
    _name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ota-sign.example")])
    return (
        x509.CertificateBuilder()
        .subject_name(_name)
        .issuer_name(_name)
        .public_key(_key.public_key())
        .serial_number(1)
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .sign(_key, hashes.SHA256())
    )


def test_an_expired_cert_is_named_as_expired_with_the_date_of_the_ecu():
    """Not "could not be verified": the image is to be signed again, or the clock
    of the ECU is wrong, and the two dates tell which."""
    _expired = _cert(
        not_before=NOW - timedelta(days=400), not_after=NOW - timedelta(days=30)
    )

    assert why_cert_is_not_trusted(_expired, trusted=["dev", "prd"]) == (
        "sign certificate 'CN=ota-sign.example' expired on "
        f"{NOW - timedelta(days=30):%Y-%m-%d} (this ECU's date: {TODAY})"
    )


def test_a_cert_of_the_future_points_at_the_clock_of_the_ecu():
    _not_yet = _cert(
        not_before=NOW + timedelta(days=30), not_after=NOW + timedelta(days=400)
    )

    assert why_cert_is_not_trusted(_not_yet, trusted=["dev", "prd"]) == (
        "sign certificate 'CN=ota-sign.example' is not valid before "
        f"{NOW + timedelta(days=30):%Y-%m-%d} (this ECU's date: {TODAY})"
    )


def test_a_cert_of_another_ca_names_the_cas_this_ecu_trusts():
    _valid = _cert(
        not_before=NOW - timedelta(days=1), not_after=NOW + timedelta(days=30)
    )

    assert why_cert_is_not_trusted(_valid, trusted={"prd": 1, "dev": 2}) == (
        "sign certificate 'CN=ota-sign.example' is not issued by a CA of this ECU: "
        "dev, prd"
    )
