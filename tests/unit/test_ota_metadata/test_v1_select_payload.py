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
"""Selecting this ECU's payload from a version 1 image index, file by file.

An index may list payloads of both kinds (spec/partition_image.md): a consumer that
rebuilds the standby slot from files must tell a partition-based payload for its ECU
apart from an index that carries nothing for it, and refuse the former as what it is.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from ota_image_libs.v1.image_index.schema import ImageIndex
from ota_image_libs.v1.image_manifest.schema import (
    ImageIdentifier,
    ImageManifest,
    OTAReleaseKey,
)
from ota_image_libs.v1.media_types import (
    IMAGE_MANIFEST,
    OVERLAY_ARTIFACT,
    PARTITION_IMAGE_ARTIFACT,
)
from ota_image_libs.v1.overlay.schema import OverlayManifest
from ota_image_libs.v1.partition_image.schema import PartitionImageManifest

from ota_metadata.errors import ImageMetadataInvalid, ImagePayloadNotFound
from ota_metadata.utils.cert_store import CAStoreMap
from ota_metadata.v1 import OTAImageHelper

THIS_ECU = ImageIdentifier("autoware", OTAReleaseKey.dev)


def _descriptor(
    cls, *, ecu: str, artifact_type: str | None = None, release_key: str = "dev"
):
    _raw = {
        "mediaType": IMAGE_MANIFEST,
        "digest": f"sha256:{'1' * 64}",
        "size": 1210,
        "annotations": {
            "vnd.tier4.pilot-auto.platform.ecu": ecu,
            "vnd.tier4.ota.release-key": release_key,
        },
    }
    if artifact_type is not None:
        _raw["artifactType"] = artifact_type
    return cls.model_validate(_raw)


def file_based_payload(ecu: str) -> ImageManifest.Descriptor:
    return _descriptor(ImageManifest.Descriptor, ecu=ecu)


def partition_based_payload(ecu: str) -> PartitionImageManifest.Descriptor:
    return _descriptor(
        PartitionImageManifest.Descriptor,
        ecu=ecu,
        artifact_type=PARTITION_IMAGE_ARTIFACT,
    )


def helper_with(tmp_path: Path, *manifests) -> OTAImageHelper:
    _helper = OTAImageHelper(
        session_dir=tmp_path,
        base_url="http://ota.example/image/",
        ca_store=CAStoreMap(),
    )
    _helper.image_index = ImageIndex(
        manifests=list(manifests),
        annotations={"vnd.tier4.ota.ota-image-builder.version": "0.16.0"},
    )
    return _helper


def select(helper: OTAImageHelper):
    """Drive the selection up to its first download request."""
    return next(helper.select_image_payload(THIS_ECU, threading.Condition()))


def test_a_partition_based_payload_for_this_ecu_is_refused_as_such(tmp_path: Path):
    """Not "no payload for this ECU": the payload is there, and it is not one a slot rebuilt
    from files can take."""
    _helper = helper_with(tmp_path, partition_based_payload("autoware"))

    with pytest.raises(ImageMetadataInvalid, match="partition-based"):
        select(_helper)


def test_an_overlay_for_this_ecu_is_refused_as_such(tmp_path: Path):
    """An overlay image that reached the file-based updater (its kind could not be
    told before): refused as an overlay, not as an image with nothing for it."""
    _overlay = _descriptor(
        OverlayManifest.Descriptor,
        ecu="autoware",
        artifact_type=OVERLAY_ARTIFACT,
    )
    _helper = helper_with(tmp_path, _overlay)

    with pytest.raises(ImageMetadataInvalid, match="is an overlay"):
        select(_helper)


def test_an_image_with_nothing_for_this_ecu_names_the_ecus_it_is_for(tmp_path: Path):
    """A valid image built for other ECUs: not found, and the message says which
    ECUs the image is for, so that it does not read as a broken image."""
    _helper = helper_with(
        tmp_path, file_based_payload("perception"), partition_based_payload("main")
    )

    with pytest.raises(ImagePayloadNotFound) as exc_info:
        select(_helper)

    assert str(exc_info.value) == (
        "the OTA image has no payload for ECU 'autoware' with release key 'dev'; "
        "it has payloads for ECU main, perception"
    )
    # still an invalid image's metadata to a caller that knows only that
    assert isinstance(exc_info.value, ImageMetadataInvalid)


def test_this_ecus_payload_for_another_release_key_is_named(tmp_path: Path):
    """An overlay image built only for the prd release key, sent to a dev ECU."""
    _overlay_prd = _descriptor(
        OverlayManifest.Descriptor,
        ecu="autoware",
        artifact_type=OVERLAY_ARTIFACT,
        release_key="prd",
    )
    _helper = helper_with(tmp_path, _overlay_prd, file_based_payload("main"))

    with pytest.raises(ImagePayloadNotFound) as exc_info:
        select(_helper)

    assert str(exc_info.value) == (
        "the OTA image has no payload for ECU 'autoware' with release key 'dev'; "
        "it has this ECU's payload for release key prd(overlay)"
    )


def test_many_other_ecus_are_cut_short(tmp_path: Path):
    """failure_reason keeps 256 chars of the detail: the list of ECUs is capped."""
    _ecus = [f"ecu{i:02d}" for i in range(10)]
    _helper = helper_with(tmp_path, *(file_based_payload(e) for e in _ecus))

    with pytest.raises(ImagePayloadNotFound) as exc_info:
        select(_helper)

    assert str(exc_info.value).endswith(
        "it has payloads for ECU ecu00, ecu01, ecu02, ecu03, ecu04, ecu05 and 4 more"
    )


def test_an_image_with_no_ecu_payload_at_all_says_so(tmp_path: Path):
    _helper = helper_with(tmp_path)

    with pytest.raises(ImagePayloadNotFound, match="it has no ECU payload$"):
        select(_helper)


def test_this_ecus_file_based_payload_is_selected_beside_other_kinds(tmp_path: Path):
    """Another ECU's partition-based payload in the same index changes nothing."""
    _helper = helper_with(
        tmp_path, partition_based_payload("main"), file_based_payload("autoware")
    )

    [_download] = select(_helper)

    assert _download.url.endswith(f"/blobs/sha256/{'1' * 64}")
