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
"""Tests for common boot control base class."""

from __future__ import annotations

from pathlib import Path
from typing import NoReturn

import pytest
from pytest_mock import MockerFixture

from otaclient import errors as ota_errors
from otaclient._types import OTAStatus, VersionDetail
from otaclient.boot_control import _base, _image_version_file
from otaclient.boot_control._base import BootControllerBase
from otaclient.boot_control._ota_config_files import OTAConfigFiles
from otaclient.boot_control._ota_status_control import OTAStatusFilesControl
from otaclient.boot_control._slot_mnt_helper import SlotMountHelper
from otaclient.boot_control.protocol import OverlayBootControllerProtocol


def _make_concrete_boot_controller_cls(mocker: MockerFixture):
    """Create a Concrete BootController class with platform-specific tracking."""

    class ConcreteBootController(BootControllerBase):
        def __init__(self):
            self._mp_control = mocker.MagicMock(spec=SlotMountHelper)
            self._mp_control.standby_slot_dev = "/dev/mock_standby"
            self._mp_control.standby_slot_mount_point = Path("/mnt/standby")

            self._ota_status_control = mocker.MagicMock(spec=OTAStatusFilesControl)
            self._ota_status_control.load_active_slot_version.return_value = "1.0.0"
            self._ota_status_control.booted_ota_status = OTAStatus.SUCCESS

            self.pre_update_platform_called = False
            self.post_update_platform_called = False

        @property
        def bootloader_type(self) -> str:
            return "mock_bootloader"

        def _pre_update_platform_specific(
            self, *, standby_as_ref: bool, erase_standby: bool
        ) -> None:
            self.pre_update_platform_called = True

        def _post_update_platform_specific(
            self, *, update_version: str, ota_config_files: OTAConfigFiles
        ) -> None:
            self.post_update_platform_called = True
            self.post_update_ota_config_files = ota_config_files

        def finalizing_update(self, *, chroot: str | None = None) -> NoReturn:
            raise SystemExit("mock reboot")

    return ConcreteBootController


class TestBootControllerBase:
    @pytest.fixture
    def controller(self, mocker: MockerFixture):
        # an image with no version file, unless a test gives it one
        mocker.patch.object(
            _image_version_file, "load_image_version_detail", return_value=None
        )
        return _make_concrete_boot_controller_cls(mocker)()

    def test_common_properties(self, controller, mocker: MockerFixture):
        assert controller.standby_slot_dev == Path("/dev/mock_standby")
        assert controller.get_standby_slot_path() == Path("/mnt/standby")
        assert controller.get_standby_slot_dev() == "/dev/mock_standby"

        assert controller.load_version() == "1.0.0"
        controller._ota_status_control.load_active_slot_version.assert_called_once()

        _mock_detail = VersionDetail(
            release_name="r1", release_id="rid1", image_id="img1"
        )
        controller._ota_status_control.load_active_slot_version_detail.return_value = (
            _mock_detail
        )
        assert controller.load_version_detail() == _mock_detail
        controller._ota_status_control.load_active_slot_version_detail.assert_called_once()

        controller._ota_status_control.load_active_slot_version_detail.return_value = (
            None
        )
        assert controller.load_version_detail() is None

        assert controller.get_booted_ota_status() == OTAStatus.SUCCESS
        assert controller.bootloader_type == "mock_bootloader"

    def test_the_image_id_is_the_running_images(
        self, controller, mocker: MockerFixture
    ):
        """The image ID comes from the running image's version file; a release
        recorded for another image is not reported with it."""
        _from_image = VersionDetail(image_id="image-of-the-build")
        mocker.patch.object(
            _image_version_file, "load_image_version_detail", return_value=_from_image
        )
        controller._ota_status_control.load_active_slot_version_detail.return_value = (
            VersionDetail(release_name="r1", release_id="rid1", image_id="img1")
        )

        assert controller.load_version_detail() == _from_image

    def test_it_takes_an_overlay(self, controller):
        assert isinstance(controller, OverlayBootControllerProtocol)
        # the standby is switched to by post_update only, never armed before it
        assert controller.standby_armed_in_this_boot() is False

    def test_the_same_slot_is_rebooted_by_a_plain_reboot(
        self, controller, mocker: MockerFixture
    ):
        """What an overlay whose changed slot's apply is `reboot` ends with:
        nothing was switched, so the slot that comes up is the running one."""
        _reboot = mocker.patch.object(
            _base.cmdhelper, "reboot", side_effect=SystemExit(1)
        )
        mocker.patch.object(
            _base._env, "get_dynamic_client_chroot_path", return_value="/host_root"
        )
        with pytest.raises(SystemExit):
            controller.reboot_current_slot()
        _reboot.assert_called_once_with(chroot="/host_root")

    def test_on_operation_failure(self, controller):
        controller.on_operation_failure()

        controller._ota_status_control.on_failure.assert_called_once()
        controller._mp_control.umount_all.assert_called_once()

    def test_on_abort(self, controller):
        controller.on_abort()

        controller._ota_status_control.on_abort.assert_called_once()
        controller._mp_control.umount_all.assert_not_called()

    def test_pre_update_success(self, controller):
        controller.pre_update(standby_as_ref=False, erase_standby=True)

        controller._ota_status_control.pre_update_current.assert_called_once()
        controller._ota_status_control.remove_recorded_standby_image_id.assert_called_once()
        controller._mp_control.prepare_standby_dev.assert_called_once()
        controller._mp_control.mount_standby.assert_called_once()
        controller._mp_control.mount_active.assert_called_once()
        assert controller.pre_update_platform_called is True

    def test_pre_update_failure_handling(self, controller):
        controller._ota_status_control.pre_update_current.side_effect = Exception(
            "write ota_status failed"
        )

        with pytest.raises(ota_errors.BootControlPreUpdateFailed) as exc_info:
            controller.pre_update(standby_as_ref=False, erase_standby=False)

        assert type(exc_info.value) is ota_errors.BootControlPreUpdateFailed
        # the cause is what the inner exception says, without repr or a prefix
        assert exc_info.value.failure_detail == "Exception: write ota_status failed"

    def test_pre_update_prepare_standby_failure(self, controller):
        controller._mp_control.prepare_standby_dev.side_effect = Exception(
            "mkfs failed"
        )

        # NOTE: still the sub-class of BootControlPreUpdateFailed
        with pytest.raises(ota_errors.BootControlPreUpdateFailed) as exc_info:
            controller.pre_update(standby_as_ref=False, erase_standby=True)

        _err = exc_info.value
        assert isinstance(_err, ota_errors.BootControlStandbySlotPrepareFailed)
        assert _err.failure_errcode_str == "E552"
        assert "mkfs failed" in _err.get_failure_reason()
        controller._mp_control.mount_standby.assert_not_called()

    def test_pre_update_mount_failure(self, controller):
        controller._mp_control.mount_standby.side_effect = Exception("Mount failed")

        with pytest.raises(ota_errors.BootControlPreUpdateFailed) as exc_info:
            controller.pre_update(standby_as_ref=False, erase_standby=False)

        _err = exc_info.value
        assert isinstance(_err, ota_errors.BootControlSlotMountFailed)
        assert _err.failure_errcode_str == "E553"
        assert "Mount failed" in _err.get_failure_reason()
        assert controller.pre_update_platform_called is False

    def test_post_update_success(self, controller):
        controller.post_update(update_version="2.0.0")

        controller._ota_status_control.post_update_standby.assert_called_once()
        controller._mp_control.umount_all.assert_called_once()
        assert controller.post_update_platform_called is True
        assert controller.post_update_ota_config_files == OTAConfigFiles()

    @pytest.mark.parametrize(
        "from_image, current_detail, expected",
        [
            pytest.param(
                VersionDetail(image_id="image-of-the-build"),
                VersionDetail(release_name="params", image_id="overlay-image"),
                "image-of-the-build",
                id="the_images_own_not_an_overlays",
            ),
            pytest.param(
                None, VersionDetail(image_id="image-a"), "image-a", id="recorded"
            ),
            pytest.param(None, None, "", id="unknown"),
        ],
    )
    def test_post_update_records_the_current_image_on_standby(
        self, controller, mocker: MockerFixture, from_image, current_detail, expected
    ):
        """The current slot is the updated slot's standby once it runs."""
        mocker.patch.object(
            _image_version_file, "load_image_version_detail", return_value=from_image
        )
        controller._ota_status_control.load_active_slot_version_detail.return_value = (
            current_detail
        )

        controller.post_update(update_version="2.0.0")

        controller._ota_status_control.record_current_image_on_standby.assert_called_once_with(
            expected
        )

    def test_post_update_with_the_current_image_not_readable(self, controller):
        """Not knowing the image is no reason to fail the update: nothing recorded."""
        controller._ota_status_control.load_active_slot_version_detail.side_effect = (
            OSError("unreadable")
        )

        controller.post_update(update_version="2.0.0")

        controller._ota_status_control.record_current_image_on_standby.assert_called_once_with(
            ""
        )
        assert controller.post_update_platform_called is True

    def test_post_update_with_ota_config_files(self, controller):
        _ota_config_files = OTAConfigFiles(ecu_info="ecu_id: autoware\n")
        controller.post_update(
            update_version="2.0.0", ota_config_files=_ota_config_files
        )

        assert controller.post_update_ota_config_files == _ota_config_files

    def test_post_update_with_version_detail(self, controller):
        _version_detail = VersionDetail(
            release_name="r1", release_id="rid1", image_id="img1"
        )
        controller.post_update(update_version="2.0.0", version_detail=_version_detail)

        controller._ota_status_control.post_update_standby.assert_called_once_with(
            version="2.0.0",
            version_detail=_version_detail,
        )
        controller._mp_control.umount_all.assert_called_once()
        assert controller.post_update_platform_called is True

    def test_post_update_failure_handling(self, controller):
        def raise_error(**kwargs):
            raise ValueError("Platform-specific error")

        controller._post_update_platform_specific = raise_error

        with pytest.raises(ota_errors.BootControlPostUpdateFailed) as exc_info:
            controller.post_update(update_version="2.0.0")

        assert type(exc_info.value) is ota_errors.BootControlPostUpdateFailed
        assert exc_info.value.failure_detail == "ValueError: Platform-specific error"

    @pytest.mark.parametrize(
        "error_cls",
        [
            ota_errors.BootControlBootConfigUpdateFailed,
            ota_errors.BootControlFirmwareUpdateFailed,
            ota_errors.BootControlSwitchBootFailed,
        ],
    )
    def test_post_update_platform_specific_error_kept(self, controller, error_cls):
        def raise_error(**kwargs):
            with ota_errors.raise_as_ota_error(
                error_cls, "platform step failed", module=__name__
            ):
                raise ValueError("Platform-specific error")

        controller._post_update_platform_specific = raise_error

        with pytest.raises(ota_errors.BootControlPostUpdateFailed) as exc_info:
            controller.post_update(update_version="2.0.0")

        assert type(exc_info.value) is error_cls

    def test_template_method_execution_order(self, controller):
        call_order: list[str] = []

        controller._ota_status_control.pre_update_current.side_effect = lambda: (
            call_order.append("pre_update_current")
        )
        controller._ota_status_control.remove_recorded_standby_image_id.side_effect = (
            lambda: call_order.append("remove_recorded_standby_image_id")
        )
        controller._mp_control.prepare_standby_dev.side_effect = lambda **kwargs: (
            call_order.append("prepare_standby_dev")
        )
        controller._mp_control.mount_standby.side_effect = lambda: call_order.append(
            "mount_standby"
        )
        controller._mp_control.mount_active.side_effect = lambda: call_order.append(
            "mount_active"
        )

        original_platform_method = controller._pre_update_platform_specific

        def tracked_platform_method(**kwargs):
            call_order.append("platform_specific")
            original_platform_method(**kwargs)

        controller._pre_update_platform_specific = tracked_platform_method

        controller.pre_update(standby_as_ref=False, erase_standby=False)

        assert call_order == [
            "pre_update_current",
            "remove_recorded_standby_image_id",
            "prepare_standby_dev",
            "mount_standby",
            "mount_active",
            "platform_specific",
        ]

    def test_standby_image_id_across_an_update(
        self, tmp_path: Path, mocker: MockerFixture
    ):
        """Slot a runs image-a and updates slot b: once slot b runs, slot a is its
        standby and holds image-a; slot a knows nothing of slot b's image."""
        mocker.patch.object(
            _image_version_file,
            "load_image_version_detail",
            return_value=VersionDetail(image_id="image-a"),
        )
        _dirs = {"a": tmp_path / "a", "b": tmp_path / "b"}

        def _on(active: str, standby: str):
            _ctrl = _make_concrete_boot_controller_cls(mocker)()
            _ctrl._ota_status_control = OTAStatusFilesControl(
                active_slot=active,
                standby_slot=standby,
                current_ota_status_dir=_dirs[active],
                standby_ota_status_dir=_dirs[standby],
                finalize_switching_boot=lambda: True,
            )
            return _ctrl

        # the update that wrote slot a, from slot b, which held image-0 then
        _from_b = _on("b", "a")._ota_status_control
        _from_b.post_update_standby(version="1.0.0")
        _from_b.record_current_image_on_standby("image-0")

        on_a = _on("a", "b")
        assert on_a.load_standby_image_id() == "image-0"

        on_a.pre_update(standby_as_ref=False, erase_standby=True)
        assert on_a.load_standby_image_id() == "", "slot b is being written"

        on_a.post_update(update_version="2.0.0")
        assert on_a.load_standby_image_id() == ""
        assert _on("b", "a").load_standby_image_id() == "image-a"

    def test_default_pre_update_prepare_standby(self, controller):
        controller._pre_update_prepare_standby(erase_standby=True)
        controller._mp_control.prepare_standby_dev.assert_called_once()

    def test_platform_specific_hooks_optional(self, mocker: MockerFixture):
        class MinimalBootController(BootControllerBase):
            def __init__(self):
                self._mp_control = mocker.MagicMock(spec=SlotMountHelper)
                self._mp_control.standby_slot_dev = "/dev/test"
                self._mp_control.standby_slot_mount_point = Path("/mnt/test")
                self._ota_status_control = mocker.MagicMock(spec=OTAStatusFilesControl)

            @property
            def bootloader_type(self) -> str:
                return "minimal"

            def _post_update_platform_specific(
                self, *, update_version: str, ota_config_files: OTAConfigFiles
            ) -> None:
                pass

            def finalizing_update(self, *, chroot: str | None = None) -> NoReturn:
                raise SystemExit("reboot")

        # Should not raise — default _pre_update_platform_specific is a no-op
        MinimalBootController().pre_update(standby_as_ref=False, erase_standby=False)
