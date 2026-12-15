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

from __future__ import annotations

import json
import logging
import os
import threading
from functools import partial
from pathlib import Path
from typing import Optional

import pytest
from pytest_mock import MockerFixture

from otaclient._types import FailureType, OTAStatus, VersionDetail
from otaclient.boot_control._ota_status_control import OTAStatusFilesControl
from otaclient.configs.cfg import cfg as otaclient_cfg
from otaclient_common._io import read_str_from_file, write_str_to_file_atomic

logger = logging.getLogger(__name__)


def _dummy_finalize_switch_boot(
    flag: threading.Event, boot_control_switch_boot_result: bool
):
    flag.set()
    return boot_control_switch_boot_result


class TestOTAStatusFilesControl:
    SLOT_A_ID, SLOT_B_ID = "slot_a", "slot_b"

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path: Path):
        self.slot_a, self.slot_b = self.SLOT_A_ID, self.SLOT_B_ID
        self.slot_a_ota_status_dir = tmp_path / "slot_a_ota_status_dir"
        self.slot_a_ota_status_dir.mkdir()
        self.slot_b_ota_status_dir = tmp_path / "slot_b_ota_status_dir"
        self.slot_b_ota_status_dir.mkdir()

        self.slot_a_status_file = (
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_STATUS_FNAME
        )
        self.slot_b_status_file = (
            self.slot_b_ota_status_dir / otaclient_cfg.OTA_STATUS_FNAME
        )
        self.slot_a_slot_in_use_file = (
            self.slot_a_ota_status_dir / otaclient_cfg.SLOT_IN_USE_FNAME
        )
        self.slot_b_slot_in_use_file = (
            self.slot_b_ota_status_dir / otaclient_cfg.SLOT_IN_USE_FNAME
        )

        self.finalize_switch_boot_flag = threading.Event()
        self.finalize_switch_boot_func = partial(
            _dummy_finalize_switch_boot, self.finalize_switch_boot_flag
        )

    def _make_status_control(
        self,
        *,
        active_slot: Optional[str] = None,
        standby_slot: Optional[str] = None,
        current_ota_status_dir: Optional[Path] = None,
        standby_ota_status_dir: Optional[Path] = None,
        finalizing_result: bool = True,
        force_initialize: bool = False,
    ) -> OTAStatusFilesControl:
        return OTAStatusFilesControl(
            active_slot=active_slot or self.slot_a,
            standby_slot=standby_slot or self.slot_b,
            current_ota_status_dir=current_ota_status_dir or self.slot_a_ota_status_dir,
            standby_ota_status_dir=standby_ota_status_dir or self.slot_b_ota_status_dir,
            finalize_switching_boot=partial(
                self.finalize_switch_boot_func, finalizing_result
            ),
            force_initialize=force_initialize,
        )

    @pytest.mark.parametrize(
        (
            "input_slot_a_status",
            "input_slot_a_slot_in_use",
            "force_initialize",
            "output_slot_a_status",
            "output_slot_a_slot_in_use",
        ),
        [
            pytest.param(
                None,
                "",
                False,
                OTAStatus.INITIALIZED,
                SLOT_A_ID,
                id="initialize_when_status_files_missing",
            ),
            pytest.param(
                OTAStatus.SUCCESS,
                SLOT_A_ID,
                True,
                OTAStatus.INITIALIZED,
                SLOT_A_ID,
                id="force_initialize_resets_to_initialized",
            ),
            pytest.param(
                OTAStatus.SUCCESS,
                SLOT_A_ID,
                False,
                OTAStatus.SUCCESS,
                SLOT_A_ID,
                id="normal_boot_loads_success",
            ),
        ],
    )
    def test_ota_status_files_loading(
        self,
        input_slot_a_status: Optional[OTAStatus],
        input_slot_a_slot_in_use: str,
        force_initialize: bool,
        output_slot_a_status: OTAStatus,
        output_slot_a_slot_in_use: str,
    ):
        # ------ setup ------ #
        write_str_to_file_atomic(
            self.slot_a_status_file,
            input_slot_a_status if input_slot_a_status else "",
        )
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, input_slot_a_slot_in_use)

        # ------ execution ------ #
        status_control = self._make_status_control(force_initialize=force_initialize)

        # ------ assertion ------ #
        assert not self.finalize_switch_boot_flag.is_set()
        # check slot a
        assert read_str_from_file(self.slot_a_status_file) == output_slot_a_status
        assert status_control.booted_ota_status == output_slot_a_status
        assert (
            read_str_from_file(self.slot_a_slot_in_use_file)
            == status_control._load_current_slot_in_use()
            == output_slot_a_slot_in_use
        )

    def test_pre_update(self):
        """Test update from slot_a to slot_b."""
        status_control = self._make_status_control()

        # ------ execution ------ #
        status_control.pre_update_current()

        # ------ assertion ------ #
        assert not self.finalize_switch_boot_flag.is_set()
        # slot_a: current slot
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.FAILURE
        assert (
            read_str_from_file(self.slot_a_slot_in_use_file)
            == status_control._load_current_slot_in_use()
            == self.slot_b
        )

    def test_post_update(self):
        status_control = self._make_status_control()

        # ------ execution ------ #
        status_control.post_update_standby(version="dummy_version")

        # ------ assertion ------ #
        assert not self.finalize_switch_boot_flag.is_set()
        # slot_b: standby slot
        assert read_str_from_file(self.slot_b_status_file) == OTAStatus.UPDATING
        assert read_str_from_file(self.slot_b_slot_in_use_file) == self.slot_b

    @pytest.mark.parametrize(
        "finalizing_result",
        [
            pytest.param(False, id="finalizing_failed"),
            pytest.param(True, id="finalizing_succeeded"),
        ],
    )
    def test_switching_boot(self, finalizing_result: bool):
        """First reboot after OTA from slot_a to slot_b."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.FAILURE)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_b)
        write_str_to_file_atomic(self.slot_b_status_file, OTAStatus.UPDATING)
        write_str_to_file_atomic(self.slot_b_slot_in_use_file, self.slot_b)

        # ------ execution ------ #
        # otaclient boots on slot_b
        status_control = self._make_status_control(
            active_slot=self.slot_b,
            standby_slot=self.slot_a,
            current_ota_status_dir=self.slot_b_ota_status_dir,
            standby_ota_status_dir=self.slot_a_ota_status_dir,
            finalizing_result=finalizing_result,
        )

        # ------ assertion ------ #
        # ensure finalizing is called
        assert self.finalize_switch_boot_flag.is_set()

        # check slot a
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.FAILURE
        assert (
            read_str_from_file(self.slot_a_slot_in_use_file)
            == status_control._load_current_slot_in_use()
            == self.slot_b
        )
        assert (
            read_str_from_file(self.slot_b_slot_in_use_file)
            == status_control._load_current_slot_in_use()
            == self.slot_b
        )

        # finalizing succeeded
        if finalizing_result:
            assert status_control.booted_ota_status == OTAStatus.SUCCESS
            assert read_str_from_file(self.slot_b_status_file) == OTAStatus.SUCCESS

        else:
            assert status_control.booted_ota_status == OTAStatus.FAILURE
            assert read_str_from_file(self.slot_b_status_file) == OTAStatus.FAILURE

    def test_accidentally_boots_back_to_standby(self):
        """slot_a should be active slot but boots back to slot_b."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.SUCCESS)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        write_str_to_file_atomic(self.slot_b_status_file, OTAStatus.FAILURE)
        write_str_to_file_atomic(self.slot_b_slot_in_use_file, self.slot_a)

        # ------ execution ------ #
        # otaclient accidentally boots on slot_b
        status_control = self._make_status_control(
            active_slot=self.slot_b,
            standby_slot=self.slot_a,
            current_ota_status_dir=self.slot_b_ota_status_dir,
            standby_ota_status_dir=self.slot_a_ota_status_dir,
        )

        # ------ assertion ------ #
        assert not self.finalize_switch_boot_flag.is_set()
        # slot_b's status is read
        assert status_control.booted_ota_status == OTAStatus.FAILURE

    # NOTE(20251017): as we separate the downloaded dynamic loading app and
    #                 systemd managed otaclient app image, change to check
    #                 is_running_as_downloaded_dynamic_app here.
    @pytest.mark.parametrize(
        "initial_status",
        [OTAStatus.FAILURE, OTAStatus.SUCCESS],
    )
    def test_dynamic_client_running_status_handling(
        self, initial_status: OTAStatus, mocker: MockerFixture
    ):
        """Test that any status is converted to SUCCESS when dynamic client is running."""
        mocker.patch(
            "otaclient.boot_control._ota_status_control._env.is_running_as_downloaded_dynamic_app",
            return_value=True,
        )

        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, initial_status)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)

        # ------ execution ------ #
        status_control = self._make_status_control()

        # ------ assertion ------ #
        assert not self.finalize_switch_boot_flag.is_set()
        # Any status should be converted to SUCCESS when dynamic client is running
        assert status_control.booted_ota_status == OTAStatus.SUCCESS
        # The original status file should remain unchanged
        assert read_str_from_file(self.slot_a_status_file) == initial_status
        assert (
            read_str_from_file(self.slot_a_slot_in_use_file)
            == status_control._load_current_slot_in_use()
            == self.slot_a
        )

    def test_on_abort(self):
        """Test that on_abort writes ABORTED status to the current slot."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.SUCCESS)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        status_control = self._make_status_control()

        # ------ execution ------ #
        status_control.on_abort()

        # ------ assertion ------ #
        # The status file should be set to ABORTED
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.ABORTED

    def test_on_abort_points_slot_in_use_back_to_active_slot(
        self, caplog: pytest.LogCaptureFixture
    ):
        """pre_update points slot_in_use at the standby slot; an abort comes before
        any switch, so it points it back, and no failed switch is reported at the
        following startups."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.SUCCESS)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        status_control = self._make_status_control()
        status_control.pre_update_current()
        assert read_str_from_file(self.slot_a_slot_in_use_file) == self.slot_b

        # ------ execution ------ #
        status_control.on_abort()

        # ------ assertion ------ #
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.ABORTED
        assert read_str_from_file(self.slot_a_slot_in_use_file) == self.slot_a

        with caplog.at_level(logging.ERROR):
            self._make_status_control()
            self._make_status_control()
        assert "boot into old slot" not in caplog.text

    def test_on_abort_keeps_the_standby_image_record_when_slot_in_use_unchanged(self):
        """An abort before pre_update rewrote slot_in_use (an overlay update does not
        rewrite it) leaves slot_in_use, and so the standby slot's image record, as is."""
        on_slot_b = self._switched_to_slot_b_with_record("image-a")

        on_slot_b.on_abort()

        assert on_slot_b.load_recorded_standby_image_id() == "image-a"

    def test_aborted_status_reported_once_then_initialized(self):
        """ABORTED is reported at the first startup after the abort only. INITIALIZED
        is persisted so that the following startups, and otaclient < v3.14.0 which
        does not know ABORTED, read a status they understand."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        self._make_status_control().on_abort()
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.ABORTED

        # ------ execution & assertion ------ #
        # first startup after the abort
        restarted = self._make_status_control()
        assert restarted.booted_ota_status == OTAStatus.ABORTED
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.INITIALIZED

        # following startups
        restarted_again = self._make_status_control()
        assert restarted_again.booted_ota_status == OTAStatus.INITIALIZED

    def test_on_failure(self):
        """Test that on_failure writes FAILURE status to current and standby slots."""
        # ------ setup ------ #
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.SUCCESS)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        # Create standby slot status file to simulate mid-update state
        write_str_to_file_atomic(self.slot_b_status_file, OTAStatus.UPDATING)
        status_control = self._make_status_control()

        # ------ execution ------ #
        status_control.on_failure()

        # ------ assertion ------ #
        # Both current and standby status files should be set to FAILURE
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.FAILURE
        assert read_str_from_file(self.slot_b_status_file) == OTAStatus.FAILURE

    def test_failure_info_restored_after_restart(self):
        """Test that the persisted failure info is restored by the next otaclient instance."""
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.SUCCESS)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        status_control = self._make_status_control()

        status_control.store_failure_info(
            failure_type=FailureType.RECOVERABLE, failure_reason="E504: stalled"
        )
        assert read_str_from_file(self.slot_a_status_file) == OTAStatus.FAILURE

        # otaclient restarts
        restarted = self._make_status_control()
        assert restarted.booted_ota_status == OTAStatus.FAILURE
        assert restarted.load_booted_failure_info() == (
            FailureType.RECOVERABLE,
            "E504: stalled",
        )

    def test_failure_info_ignored_when_status_not_failure(self):
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        status_control = self._make_status_control()
        status_control.store_failure_info(
            failure_type=FailureType.RECOVERABLE, failure_reason="E504: stalled"
        )
        status_control.on_abort()

        restarted = self._make_status_control()
        assert restarted.booted_ota_status == OTAStatus.ABORTED
        assert restarted.load_booted_failure_info() is None

    def test_stale_failure_info_ignored_after_status_rewritten(self):
        """Simulate new -> old -> new otaclient: an older otaclient doesn't know the
        failure info file, it re-writes the status file but leaves the failure info as it."""
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        status_control = self._make_status_control()
        status_control.store_failure_info(
            failure_type=FailureType.RECOVERABLE, failure_reason="E504: stalled"
        )

        # older otaclient re-writes the status file with its own failure
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.FAILURE)

        restarted = self._make_status_control()
        assert restarted.booted_ota_status == OTAStatus.FAILURE
        assert restarted.load_booted_failure_info() is None

    @pytest.mark.parametrize(
        "raw",
        ["not-a-json", json.dumps({"failure_reason": "E504: stalled"})],
    )
    def test_invalid_failure_info_ignored(self, raw: str):
        write_str_to_file_atomic(self.slot_a_status_file, OTAStatus.FAILURE)
        write_str_to_file_atomic(self.slot_a_slot_in_use_file, self.slot_a)
        write_str_to_file_atomic(
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_FAILURE_INFO_FNAME, raw
        )
        status_control = self._make_status_control()
        assert status_control.load_booted_failure_info() is None

    def test_failure_info_cleared_on_new_ota(self):
        """Test that failure info is cleared on pre_update(current) and post_update(standby)."""
        _current_failure_info = (
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_FAILURE_INFO_FNAME
        )
        _standby_failure_info = (
            self.slot_b_ota_status_dir / otaclient_cfg.OTA_FAILURE_INFO_FNAME
        )
        write_str_to_file_atomic(_current_failure_info, "{}")
        write_str_to_file_atomic(_standby_failure_info, "{}")
        status_control = self._make_status_control()

        status_control.pre_update_current()
        assert not _current_failure_info.exists()

        status_control.post_update_standby(version="dummy_version")
        assert not _standby_failure_info.exists()

    def test_post_update_with_version_detail(self):
        """Test that post_update_standby stores version_detail JSON file."""
        status_control = self._make_status_control()

        # ------ execution ------ #
        _version_detail = VersionDetail(
            release_name="release_v1",
            release_id="rid_001",
            image_id="img_001",
        )
        status_control.post_update_standby(
            version="dummy_version",
            version_detail=_version_detail,
        )

        # ------ assertion ------ #
        assert read_str_from_file(self.slot_b_status_file) == OTAStatus.UPDATING
        assert read_str_from_file(self.slot_b_slot_in_use_file) == self.slot_b

        # version_detail file should exist on standby slot
        loaded = status_control.load_standby_slot_version_detail()
        assert loaded is not None
        assert loaded.release_name == "release_v1"
        assert loaded.release_id == "rid_001"
        assert loaded.image_id == "img_001"

    def test_remove_standby_version_detail(self):
        """The standby's version detail goes, the current slot's stays."""
        _detail = VersionDetail(release_name="r", release_id="rid", image_id="img")
        status_control = self._make_status_control()
        status_control.post_update_standby(version="v", version_detail=_detail)
        _current_detail = (
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_VERSION_DETAIL_FNAME
        )
        write_str_to_file_atomic(_current_detail, '{"image_id": "current"}')

        status_control.remove_standby_version_detail()

        assert status_control.load_standby_slot_version_detail() is None
        assert status_control.load_active_slot_version_detail() == VersionDetail(
            image_id="current"
        )
        # nothing to remove is not an error
        status_control.remove_standby_version_detail()

    def test_recorded_standby_image_id(self):
        """The image the current slot's record names for the standby; recorded into
        the standby slot's dir for the boot it is written for."""
        status_control = self._make_status_control()
        assert status_control.load_recorded_standby_image_id() == ""

        status_control.post_update_standby(version="v")
        status_control.record_current_image_on_standby("image-a")
        assert (
            self.slot_b_ota_status_dir / otaclient_cfg.OTA_STANDBY_IMAGE_ID_FNAME
        ).is_file()
        # the current slot's own record is another file
        assert status_control.load_recorded_standby_image_id() == ""

        # once slot_b runs, slot_a is its standby
        on_slot_b = self._make_status_control(
            active_slot=self.slot_b,
            standby_slot=self.slot_a,
            current_ota_status_dir=self.slot_b_ota_status_dir,
            standby_ota_status_dir=self.slot_a_ota_status_dir,
        )
        assert on_slot_b.load_recorded_standby_image_id() == "image-a"

        on_slot_b.remove_recorded_standby_image_id()
        assert on_slot_b.load_recorded_standby_image_id() == ""
        # nothing to remove is not an error
        on_slot_b.remove_recorded_standby_image_id()

    def _switched_to_slot_b_with_record(self, image_id: str) -> OTAStatusFilesControl:
        """slot_a wrote slot_b, recording `image_id` for it; slot_b runs now."""
        self._make_status_control().post_update_standby(version="v")
        self._make_status_control().record_current_image_on_standby(image_id)
        return self._make_status_control(
            active_slot=self.slot_b,
            standby_slot=self.slot_a,
            current_ota_status_dir=self.slot_b_ota_status_dir,
            standby_ota_status_dir=self.slot_a_ota_status_dir,
        )

    def test_the_record_is_not_read_once_an_update_starts_from_the_slot(self):
        """An otaclient that does not know the record (an older one) leaves it, but
        points slot_in_use at the standby, as every otaclient's pre_update does."""
        on_slot_b = self._switched_to_slot_b_with_record("image-a")
        assert on_slot_b.load_recorded_standby_image_id() == "image-a"

        on_slot_b.pre_update_current()

        assert on_slot_b.load_recorded_standby_image_id() == ""

    def test_a_record_made_before_the_last_switch_to_the_slot_is_not_read(self):
        """A record left from an earlier switch to slot_b; an otaclient that does not
        know it switched to slot_b again since (its post_update rewrote slot_in_use)."""
        on_slot_b = self._switched_to_slot_b_with_record("image-a")

        self._make_status_control().post_update_standby(version="v2")

        assert on_slot_b.load_recorded_standby_image_id() == ""

    @pytest.mark.parametrize(
        "content",
        (
            pytest.param("image-a", id="not_json"),
            pytest.param('{"image_id": "image-a"}', id="not_bound"),
        ),
    )
    def test_a_record_that_cannot_be_read_is_not_read(self, content: str):
        on_slot_b = self._switched_to_slot_b_with_record("image-a")
        write_str_to_file_atomic(
            self.slot_b_ota_status_dir / otaclient_cfg.OTA_STANDBY_IMAGE_ID_FNAME,
            content,
        )

        assert on_slot_b.load_recorded_standby_image_id() == ""

    def test_standby_version_detail_written_with_version(self):
        status_control = self._make_status_control()
        assert status_control.standby_version_detail_written_with_version() is False

        status_control.post_update_standby(
            version="v1", version_detail=VersionDetail(image_id="image-1")
        )
        assert status_control.standby_version_detail_written_with_version() is True

        # a day later, an older otaclient writes slot_b for a request that named no
        #   release: the detail before stays
        _detail = self.slot_b_ota_status_dir / otaclient_cfg.OTA_VERSION_DETAIL_FNAME
        _a_day_ago = _detail.stat().st_mtime - 86400
        os.utime(_detail, (_a_day_ago, _a_day_ago))
        status_control.post_update_standby(version="v2")
        assert status_control.load_standby_slot_version_detail() == VersionDetail(
            image_id="image-1"
        )
        assert status_control.standby_version_detail_written_with_version() is False

    def test_record_current_image_on_standby_unknown(self):
        """An image not known removes what an earlier write left in the standby slot."""
        status_control = self._make_status_control()
        _record = self.slot_b_ota_status_dir / otaclient_cfg.OTA_STANDBY_IMAGE_ID_FNAME
        write_str_to_file_atomic(_record, "image-left-by-an-earlier-write")

        status_control.record_current_image_on_standby("")

        assert not _record.exists()

    def test_post_update_without_version_detail(self):
        """Test that post_update_standby without version_detail does not create the file."""
        status_control = self._make_status_control()

        status_control.post_update_standby(version="dummy_version")

        # version_detail should be None when no file exists
        assert status_control.load_standby_slot_version_detail() is None

    def test_load_version_detail_from_active_slot(self):
        """Test loading version_detail from the active slot."""
        # ------ setup ------ #
        _data = {
            "release_name": "active_release",
            "release_id": "active_rid",
            "image_id": "active_img",
        }
        write_str_to_file_atomic(
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_VERSION_DETAIL_FNAME,
            json.dumps(_data),
        )

        loaded = self._make_status_control().load_active_slot_version_detail()

        # ------ assertion ------ #
        assert loaded is not None
        assert loaded.release_name == "active_release"
        assert loaded.release_id == "active_rid"
        assert loaded.image_id == "active_img"

    def test_load_version_detail_returns_none_when_missing(self):
        """Test that load_version_detail returns None when file is missing."""
        assert self._make_status_control().load_active_slot_version_detail() is None

    def test_load_version_detail_returns_none_on_invalid_json(self):
        """Test that load_version_detail returns None on invalid JSON."""
        write_str_to_file_atomic(
            self.slot_a_ota_status_dir / otaclient_cfg.OTA_VERSION_DETAIL_FNAME,
            "not valid json{{{",
        )
        assert self._make_status_control().load_active_slot_version_detail() is None
