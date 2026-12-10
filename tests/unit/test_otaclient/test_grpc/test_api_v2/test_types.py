# Copyright 2026 TIER IV, INC. All rights reserved.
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

from __future__ import annotations

import pytest

from otaclient._types import OTAClientStatus, OTAStatus, VersionDetail
from otaclient.grpc.api_v2._types import convert_to_apiv2_status


@pytest.mark.parametrize("standby_image_id", ["image-b", ""])
def test_the_versions_of_both_slots_are_reported(standby_image_id: str):
    _status = OTAClientStatus(
        firmware_version="3.0.0",
        version_detail=VersionDetail(
            release_name="3.0.0", release_id="rid", image_id="image-a"
        ),
        standby_image_id=standby_image_id,
        ota_status=OTAStatus.SUCCESS,
    )

    _res = convert_to_apiv2_status(_status)

    assert _res.image_id == "image-a"
    assert _res.standby_image_id == standby_image_id
    assert _res.export_pb().standby_image_id == standby_image_id
