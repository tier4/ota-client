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
"""Tests for downloading a resource that is kept in a bundle."""

from __future__ import annotations

import hashlib
import os
import threading
from contextlib import closing
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from ota_image_libs._resource_filter import BundleFilter
from ota_image_libs.v1.resource_table import utils as rst_utils
from ota_image_libs.v1.resource_table.db import (
    ResourceTableDBHelper,
    ResourceTableORM,
)
from ota_image_libs.v1.resource_table.schema import ResourceTableManifest
from ota_image_libs.v1.resource_table.utils import PrepareResourceHelper
from pytest_mock import MockerFixture

from otaclient.ota_core._download_resources import (
    DownloadHelperForOTAImageV1,
    _PartialDownloads,
)
from otaclient_common.downloader import DownloaderPool, DownloadResult

BASE_URL = "https://example.com/ota/blobs/sha256/"


class _BundleBlobStorage:
    """Downloads the bundle blob and counts the requests; with `fail_next` set, the
    next request is cut after half of the blob arrived, as a dropped link does."""

    def __init__(self, bundle: bytes) -> None:
        self._bundle = bundle
        self.requests = 0
        self.fail_next = False

    def download(self, url, dst, **_) -> DownloadResult:
        assert url == f"{BASE_URL}{hashlib.sha256(self._bundle).hexdigest()}"
        self.requests += 1
        _cut, self.fail_next = self.fail_next, False
        _data = self._bundle[: len(self._bundle) // 2] if _cut else self._bundle
        Path(dst).write_bytes(_data)
        if _cut:
            raise ValueError("broken stream")
        return DownloadResult(download_size=len(_data), traffic_on_wire=len(_data))


@pytest.fixture
def bundled(tmp_path: Path, mocker: MockerFixture):
    """A resource table with a bundle and one file kept in it, and the download of
    that file as a download thread does it."""
    bundle = os.urandom(4096)
    _offset, _len = 1024, 512
    member = bundle[_offset : _offset + _len]
    member_digest = hashlib.sha256(member).digest()
    entries = [
        ResourceTableManifest(
            resource_id=1, digest=hashlib.sha256(bundle).digest(), size=len(bundle)
        ),
        ResourceTableManifest(
            resource_id=2,
            digest=member_digest,
            size=_len,
            filter_applied=BundleFilter(bundle_resource_id=1, offset=_offset, len=_len),
        ),
    ]
    db_helper = ResourceTableDBHelper(tmp_path / "resource_table.sqlite3")
    db_helper.bootstrap_db()
    with closing(db_helper.connect_rstable_db()) as _conn:
        ResourceTableORM(_conn).orm_insert_entries(entries)
        _conn.commit()

    storage = _BundleBlobStorage(bundle)
    pool = mocker.MagicMock(spec=DownloaderPool)
    pool.instance_num = 1
    helper = DownloadHelperForOTAImageV1(
        downloader_pool=pool, max_concurrent=1, download_inactive_timeout=10
    )
    helper._downloader_mapper[threading.get_native_id()] = storage  # type: ignore[assignment]
    resource_dir, download_tmp_dir = tmp_path / "resources", tmp_path / "download"
    resource_dir.mkdir()
    download_tmp_dir.mkdir()

    with PrepareResourceHelper(
        db_helper.get_orm_pool(1),
        resource_dir=resource_dir,
        download_tmp_dir=download_tmp_dir,
    ) as rst_helper:
        yield SimpleNamespace(
            storage=storage,
            member=member,
            member_f=resource_dir / member_digest.hex(),
            download=partial(
                helper._download_single_resource_at_thread,
                member_digest,
                _rst_helper=rst_helper,
                _base_url=BASE_URL,
                _partials=_PartialDownloads(download_tmp_dir),
            ),
        )


def test_a_file_kept_in_a_bundle_is_cut_out_of_the_downloaded_bundle(bundled):
    res = bundled.download()

    assert bundled.member_f.read_bytes() == bundled.member
    assert bundled.storage.requests == 1
    assert res.download_size == len(bundled.member)


def test_a_failed_download_of_a_bundle_does_not_keep_the_bundle_locked(
    bundled, mocker: MockerFixture
):
    """The retry downloads the bundle itself, also while the failed attempt is still
    referred to; it does not wait for a lock the failed attempt never gives back."""
    # a retry that finds the bundle locked waits this long, 6 times, then fails
    mocker.patch.object(rst_utils, "WAITING_BUNDLE_INTERVAL", 0)
    bundled.storage.fail_next = True

    with pytest.raises(ValueError, match="broken stream") as failed_attempt:
        bundled.download()

    # NOTE: `failed_attempt` holds the traceback of the failed attempt, and through its
    #   frames the generator that was preparing the bundle. In an OTA the exception of
    #   the failed task does the same: a reference cycle in it keeps the frames until
    #   the next garbage collection, which a process that only waits for its last
    #   download does not get to.
    bundled.download()

    assert failed_attempt.type is ValueError  # still referred to during the retry
    assert bundled.member_f.read_bytes() == bundled.member
    assert bundled.storage.requests == 2
