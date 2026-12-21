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

import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Protocol

import pytest
import pytest_mock

from otaclient import errors as ota_errors
from otaclient import ota_core
from otaclient._status_monitor import (
    OTAClientStatusCollector,
    OTAStatusChangeReport,
    SetStandbyImageIdReport,
    StatusReport,
)
from otaclient._types import (
    ClientUpdateRequestV2,
    FailureType,
    IPCResEnum,
    OTAStatus,
    UpdateRequestV2,
)
from otaclient.boot_control import BootControllerProtocol
from otaclient.boot_control._base import BootControllerBase
from otaclient.boot_control.protocol import (
    OverlayBootControllerProtocol,
    PartitionLayoutBootControllerProtocol,
)
from otaclient.errors import OTAErrorRecoverable
from otaclient.ota_core import (
    OTAClient,
    OTAClientUpdater,
    OTAUpdaterForLegacyOTAImage,
    OTAUpdaterForOTAImageV1,
)
from otaclient.ota_core._overlay import OTAUpdaterForOverlay
from otaclient.ota_core._partition_image import OTAUpdaterForPartitionImage

OTA_CORE_MAIN_MODULE = ota_core._main.__name__
OTA_CORE_COMMON_MODULE = ota_core._common.__name__


class _StopMainLoop(Exception):
    """Raised from a mocked request queue to leave OTAClient.main()."""


class TestOTAClient:
    """Testing on OTAClient workflow."""

    OTACLIENT_VERSION = "otaclient_version"
    CURRENT_FIRMWARE_VERSION = "firmware_version"
    UPDATE_FIRMWARE_VERSION = "update_firmware_version"

    UPDATE_COOKIES_JSON = r'{"test": "my-cookie"}'
    OTA_IMAGE_URL = "url"
    MY_ECU_ID = "autoware"

    @pytest.fixture(autouse=True)
    def mock_setup(
        self,
        ota_status_collector: tuple[OTAClientStatusCollector, Queue[StatusReport]],
        mocker: pytest_mock.MockerFixture,
    ):
        _, status_report_queue = ota_status_collector
        ecu_status_flags = mocker.MagicMock()
        ecu_status_flags.any_child_ecu_in_update.is_set = mocker.MagicMock(
            return_value=False
        )
        client_update_control_flags = mocker.MagicMock()

        self.control_flags = ecu_status_flags
        self.ota_updater = mocker.MagicMock(spec=OTAUpdaterForLegacyOTAImage)
        self.ota_client_updater = mocker.MagicMock(spec=OTAClientUpdater)

        self.boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        self.boot_controller.load_version.return_value = self.CURRENT_FIRMWARE_VERSION
        self.boot_controller.get_booted_ota_status = mocker.MagicMock(
            return_value=OTAStatus.SUCCESS
        )
        # NOTE: the instance OTAClient builds from it is spec'd like the real
        #       controllers: on Python < 3.12 a runtime_checkable Protocol is checked
        #       with hasattr, which an unspec'd MagicMock answers for any name, and
        #       would make every test run on a partition layout.
        _instance = mocker.MagicMock(spec=BootControllerProtocol)
        _instance.load_version.return_value = self.CURRENT_FIRMWARE_VERSION
        _instance.get_booted_ota_status = mocker.MagicMock(
            return_value=OTAStatus.SUCCESS
        )
        self.boot_controller.return_value = _instance

        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForLegacyOTAImage",
            return_value=self.ota_updater,
        )
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAClientUpdater",
            return_value=self.ota_client_updater,
        )
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=self.boot_controller,
        )
        # The image server hosts a legacy image unless a test says otherwise: an
        #   answer, not a probe of OTA_IMAGE_URL, which is no URL to reach.
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=False
        )

        self.ota_client = OTAClient(
            ecu_status_flags=ecu_status_flags,
            status_report_queue=status_report_queue,
            client_update_control_flags=client_update_control_flags,
            shm_metrics_reader=mocker.MagicMock(),
        )
        # Mock abort handler (normally created by OTAClient.main())
        self.ota_client._abort_handler = mocker.MagicMock()

    def test_update_normal_finished(self, mocker: pytest_mock.MockerFixture):
        mock_publish = mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_normal_finished",
            )
        )

        self.ota_updater.execute.assert_called_once()
        assert self.ota_client.live_ota_status == OTAStatus.UPDATING

        mock_publish.assert_called_once()

    def test_update_on_a_partition_layout_goes_through_its_installer(
        self, mocker: pytest_mock.MockerFixture
    ):
        """A boot controller of a partition-based layout provides the installer;
        a version 1 image is then applied through it, not file by file."""

        class _PartitionLayoutBootController(
            BootControllerProtocol, PartitionLayoutBootControllerProtocol, Protocol
        ): ...

        _boot_controller = mocker.MagicMock(spec=_PartitionLayoutBootController)
        _boot_controller.payload_staging_dir = Path("/opt/data/otaclient/staging")
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=False)
        _file_based_updater = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOTAImageV1"
        )
        _partition_updater = mocker.MagicMock(spec=OTAUpdaterForPartitionImage)
        _partition_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForPartitionImage",
            return_value=_partition_updater,
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_on_a_partition_layout",
            )
        )

        _partition_updater.execute.assert_called_once()
        _file_based_updater.assert_not_called()
        _kwargs = _partition_updater_cls.call_args.kwargs
        assert _kwargs["installer"] is _boot_controller.partition_installer
        assert _kwargs["staging_dir"] == Path("/opt/data/otaclient/staging")
        assert _kwargs["boot_controller"] is _boot_controller

    def test_a_delta_that_does_not_fit_is_reported_as_e465_and_recoverable(
        self, mocker: pytest_mock.MockerFixture
    ):
        """What the status API reports when a partition-based payload's delta does
        not fit this ECU: FAILURE with E465, recoverable, the code the caller tells
        it apart by to send the full image instead. Persisted as any failure is."""

        class _PartitionLayoutBootController(
            BootControllerProtocol, PartitionLayoutBootControllerProtocol, Protocol
        ): ...

        _boot_controller = mocker.MagicMock(spec=_PartitionLayoutBootController)
        _boot_controller.payload_staging_dir = Path("/opt/data/otaclient/staging")
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=False)
        _partition_updater = mocker.MagicMock(spec=OTAUpdaterForPartitionImage)
        _partition_updater.execute.side_effect = ota_errors.DeltaNotApplicable(
            "the vendor package delta is built from sha256:aaaaaaaaaaaa..., "
            "this ECU holds sha256:bbbbbbbbbbbb...",
            module=__name__,
        )
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForPartitionImage",
            return_value=_partition_updater,
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")
        _on_failure_spy = mocker.spy(self.ota_client, "_on_failure")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_a_delta_that_does_not_fit",
            )
        )

        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _reported = _on_failure_spy.call_args.kwargs
        assert _reported["failure_reason"].startswith(
            "E465: delta does not fit this ECU, nothing is changed; cause: "
            "the vendor package delta is built from sha256:aaaaaaaaaaaa..."
        )
        assert _reported["failure_type"] == FailureType.RECOVERABLE
        _stored = _boot_controller.store_failure_info.call_args.kwargs
        assert _stored["failure_reason"] == _reported["failure_reason"]
        assert _stored["failure_type"] == FailureType.RECOVERABLE

    def test_update_with_a_legacy_image_on_a_partition_layout_is_refused(
        self, mocker: pytest_mock.MockerFixture
    ):
        """A legacy image is applied file by file into a mounted standby slot, which
        a partition-based layout does not have: refused as an invalid image before
        any status record is written, not as an 'unspecific error' half-way."""

        class _PartitionLayoutBootController(
            BootControllerProtocol, PartitionLayoutBootControllerProtocol, Protocol
        ): ...

        _boot_controller = mocker.MagicMock(spec=_PartitionLayoutBootController)
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_chains_store = mocker.MagicMock()
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=False
        )
        _legacy_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForLegacyOTAImage"
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_with_a_legacy_image_on_a_partition_layout",
            )
        )

        _legacy_updater_cls.assert_not_called()
        _boot_controller.pre_update.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _boot_controller.store_failure_info.assert_called_once()
        assert (
            "E422"
            in _boot_controller.store_failure_info.call_args.kwargs["failure_reason"]
        )

    @pytest.mark.parametrize("reboot", (False, True))
    def test_an_overlay_is_laid_over_the_base_and_ends_at_success(
        self, mocker: pytest_mock.MockerFixture, reboot: bool
    ):
        """No standby slot and no reboot: SUCCESS in the same session, reported with
        the slot's new version; a reboot only when a slot's apply asks, after that."""
        _boot_controller = mocker.MagicMock(spec=BootControllerBase)
        _boot_controller.load_version.return_value = self.UPDATE_FIRMWARE_VERSION
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=True)
        _order = mocker.MagicMock()
        _updater = mocker.MagicMock(spec=OTAUpdaterForOverlay)
        _updater.execute.return_value = reboot
        _order.attach_mock(_updater.reboot_for_apply, "reboot_for_apply")
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOverlay", return_value=_updater
        )
        _file_based = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOTAImageV1")
        mocker.patch.object(
            self.ota_client._status_report_queue,
            "put_nowait",
            side_effect=lambda _r: _order.report(
                type(_r.payload).__name__,
                getattr(_r.payload, "new_ota_status", None),
                getattr(_r.payload, "firmware_version", None),
                _r.session_id,
            ),
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        _exit = mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_an_overlay",
            )
        )

        _updater.execute.assert_called_once()
        _file_based.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.SUCCESS
        assert self.ota_client.current_version == self.UPDATE_FIRMWARE_VERSION
        _calls = [(_c[0], _c[1]) for _c in _order.mock_calls]
        _success = (
            "report",
            ("OTAStatusChangeReport", OTAStatus.SUCCESS, None, "test_an_overlay"),
        )
        assert _success in _calls, "SUCCESS is reported, in this session"
        assert (
            "report",
            ("SetOTAClientMetaReport", None, self.UPDATE_FIRMWARE_VERSION, ""),
        ) in _calls, "the new version is reported"
        if reboot:
            assert _calls.index(("reboot_for_apply", ())) > _calls.index(_success), (
                "the reboot comes after SUCCESS is reported"
            )
        else:
            _updater.reboot_for_apply.assert_not_called()
        # the app image goes on serving: no exit after an overlay in place
        _exit.assert_not_called()

    def test_a_downloaded_client_steps_back_after_an_overlay_once_sub_ecus_are_done(
        self, mocker: pytest_mock.MockerFixture
    ):
        _boot_controller = mocker.MagicMock(spec=BootControllerBase)
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=True)
        _updater = mocker.MagicMock(spec=OTAUpdaterForOverlay)
        _updater.execute.return_value = False
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOverlay", return_value=_updater
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(
            ota_core._main._env,
            "is_running_as_downloaded_dynamic_app",
            return_value=True,
        )
        _order = mocker.MagicMock()
        mocker.patch.object(
            self.ota_client, "_wait_for_sub_ecus", side_effect=lambda: _order.wait()
        )
        mocker.patch.object(
            self.ota_client,
            "_exit_from_dynamic_client",
            side_effect=lambda: _order.exit(),
        )

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_a_downloaded_client",
            )
        )

        assert self.ota_client.live_ota_status == OTAStatus.SUCCESS
        assert [_c[0] for _c in _order.mock_calls] == ["wait", "exit"]

    def test_an_image_server_not_reached_is_a_failed_download_not_a_legacy_image(
        self, mocker: pytest_mock.MockerFixture
    ):
        """The image's version could not be told (the server was not reached): a
        recoverable network error, not E422 for a legacy image on this layout."""

        class _PartitionLayoutBootController(
            BootControllerProtocol, PartitionLayoutBootControllerProtocol, Protocol
        ): ...

        _boot_controller = mocker.MagicMock(spec=_PartitionLayoutBootController)
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        self.ota_client.ca_chains_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=None)
        _legacy_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForLegacyOTAImage"
        )
        _partition_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForPartitionImage"
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_an_image_server_not_reached",
            )
        )

        _legacy_updater_cls.assert_not_called()
        _partition_updater_cls.assert_not_called()
        _boot_controller.pre_update.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _kwargs = _boot_controller.store_failure_info.call_args.kwargs
        _code = int(ota_errors.OTAErrorCode.E_OTAMETA_DOWNLOAD_FAILED)
        assert _kwargs["failure_reason"].startswith(f"E{_code}: "), _kwargs
        assert _kwargs["failure_type"] == FailureType.RECOVERABLE

    def test_a_payload_kind_that_cannot_be_told_is_a_failed_download(
        self, mocker: pytest_mock.MockerFixture
    ):
        """No guess at the updater: the index could not be read, as a network error."""
        _boot_controller = mocker.MagicMock(spec=BootControllerBase)
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=None)
        _overlay = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOverlay")
        _file_based = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOTAImageV1")
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_a_payload_kind_unknown",
            )
        )

        _overlay.assert_not_called()
        _file_based.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _reason = _boot_controller.store_failure_info.call_args.kwargs["failure_reason"]
        _code = int(ota_errors.OTAErrorCode.E_OTAMETA_DOWNLOAD_FAILED)
        assert _reason.startswith(f"E{_code}: "), _reason

    def test_an_overlay_on_a_partition_layout_is_laid_as_on_any_other(
        self, mocker: pytest_mock.MockerFixture
    ):
        """The overlay is laid over the running slot, not through the DPI's installer:
        the partition updater is not involved."""

        class _PartitionLayoutBootController(
            BootControllerProtocol,
            PartitionLayoutBootControllerProtocol,
            OverlayBootControllerProtocol,
            Protocol,
        ): ...

        _boot_controller = mocker.MagicMock(spec=_PartitionLayoutBootController)
        _boot_controller.load_version.return_value = self.UPDATE_FIRMWARE_VERSION
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=True)
        _updater = mocker.MagicMock(spec=OTAUpdaterForOverlay)
        _updater.execute.return_value = False
        _updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOverlay", return_value=_updater
        )
        _partition_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForPartitionImage"
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_an_overlay_on_a_partition_layout",
            )
        )

        _updater.execute.assert_called_once()
        assert _updater_cls.call_args.kwargs["boot_controller"] is _boot_controller
        assert _updater_cls.call_args.kwargs["base_committed"] is True
        _partition_updater_cls.assert_not_called()
        _boot_controller.pre_update.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.SUCCESS

    def test_a_boot_controller_without_the_overlay_protocol_refuses_an_overlay(
        self, mocker: pytest_mock.MockerFixture
    ):
        """Every boot controller provides it; one that would not is refused before
        anything changes."""
        _boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        self.ota_client.boot_controller = _boot_controller
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=True)
        _updater_cls = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOverlay")
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_a_boot_controller_without_the_protocol",
            )
        )

        _updater_cls.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        assert (
            "E463"
            in _boot_controller.store_failure_info.call_args.kwargs["failure_reason"]
        )

    def test_update_with_a_v1_image_on_an_ordinary_boot_controller_is_file_based(
        self, mocker: pytest_mock.MockerFixture
    ):
        """A boot controller that provides no partition installer (every one today)
        applies a version 1 image file by file, as before this updater existed."""
        # NOTE: a spec'd mock, as the real controllers: on Python < 3.12 a
        #       runtime_checkable Protocol is checked with hasattr, which an
        #       unspec'd MagicMock answers for any name.
        self.ota_client.boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        self.ota_client.ca_store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.check_if_ota_image_v1", return_value=True)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.has_overlay_for", return_value=False)
        _file_based_updater = mocker.MagicMock(spec=OTAUpdaterForOTAImageV1)
        _file_based_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForOTAImageV1",
            return_value=_file_based_updater,
        )
        _partition_updater_cls = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.OTAUpdaterForPartitionImage"
        )
        mocker.patch.object(type(self.ota_client._metrics), "publish")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_on_an_ordinary_boot_controller",
            )
        )

        _file_based_updater.execute.assert_called_once()
        _partition_updater_cls.assert_not_called()
        _kwargs = _file_based_updater_cls.call_args.kwargs
        assert _kwargs["boot_controller"] is self.ota_client.boot_controller

    def test_update_interrupted(self, mocker: pytest_mock.MockerFixture):
        mock_exit_from_dynamic_client = mocker.patch.object(
            self.ota_client, "_exit_from_dynamic_client"
        )
        mock_publish = mocker.patch.object(type(self.ota_client._metrics), "publish")

        _error = OTAErrorRecoverable("interrupted by test as expected", module=__name__)
        self.ota_updater.execute.side_effect = _error

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_interrupted",
            )
        )

        self.ota_updater.execute.assert_called_once()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE

        mock_publish.assert_called_once()
        mock_exit_from_dynamic_client.assert_called_once()
        # the failure is persisted for being reported after otaclient restarts
        self.ota_client.boot_controller.store_failure_info.assert_called_once_with(
            failure_type=_error.failure_type,
            failure_reason=_error.get_failure_reason(),
        )

    def test_restore_failure_info_on_startup(
        self,
        ota_status_collector: tuple[OTAClientStatusCollector, Queue[StatusReport]],
        mocker: pytest_mock.MockerFixture,
    ):
        _, status_report_queue = ota_status_collector
        _boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        _boot_controller.load_version.return_value = self.CURRENT_FIRMWARE_VERSION
        _boot_controller.load_version_detail.return_value = None
        _boot_controller.get_booted_ota_status.return_value = OTAStatus.FAILURE
        _boot_controller.get_booted_failure_info.return_value = (
            FailureType.RECOVERABLE,
            "E504: stalled",
        )
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=lambda: _boot_controller,
        )
        _put_spy = mocker.spy(status_report_queue, "put_nowait")

        OTAClient(
            ecu_status_flags=mocker.MagicMock(),
            status_report_queue=status_report_queue,
            client_update_control_flags=mocker.MagicMock(),
            shm_metrics_reader=mocker.MagicMock(),
        )

        _status_change_reports = [
            _call.args[0].payload
            for _call in _put_spy.call_args_list
            if isinstance(_call.args[0].payload, OTAStatusChangeReport)
        ]
        assert _status_change_reports == [
            OTAStatusChangeReport(
                new_ota_status=OTAStatus.FAILURE,
                failure_type=FailureType.RECOVERABLE,
                failure_reason="E504: stalled",
            )
        ]

    @pytest.mark.parametrize(
        "recorded, expected",
        [
            pytest.param("image-b", ["image-b"], id="recorded"),
            pytest.param("", [""], id="unknown"),
            pytest.param("image-b\nE999: forged", [""], id="no_image_id"),
            pytest.param("x" * 257, [""], id="too_long"),
            pytest.param(PermissionError(), [], id="unreadable"),
        ],
    )
    def test_the_standby_image_is_reported_on_startup(
        self,
        recorded: str | Exception,
        expected: list[str],
        mocker: pytest_mock.MockerFixture,
    ):
        """On every layout; one that cannot be read does not stop otaclient from
        starting."""
        _boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        _boot_controller.load_version.return_value = self.CURRENT_FIRMWARE_VERSION
        _boot_controller.load_version_detail.return_value = None
        _boot_controller.get_booted_ota_status.return_value = OTAStatus.SUCCESS
        _boot_controller.get_booted_failure_info.return_value = None
        if isinstance(recorded, Exception):
            _boot_controller.load_standby_image_id.side_effect = recorded
        else:
            _boot_controller.load_standby_image_id.return_value = recorded
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=lambda: _boot_controller,
        )
        _queue: Queue[StatusReport] = Queue()

        _ota_client = OTAClient(
            ecu_status_flags=mocker.MagicMock(),
            status_report_queue=_queue,
            client_update_control_flags=mocker.MagicMock(),
            shm_metrics_reader=mocker.MagicMock(),
        )

        assert _ota_client.started
        assert [
            _r.payload.standby_image_id
            for _r in [_queue.get_nowait() for _ in range(_queue.qsize())]
            if isinstance(_r.payload, SetStandbyImageIdReport)
        ] == expected

    def _make_ota_client_booted_with(
        self,
        booted_ota_status: OTAStatus,
        status_report_queue: Queue[StatusReport],
        mocker: pytest_mock.MockerFixture,
    ) -> OTAClient:
        _boot_controller = mocker.MagicMock(spec=BootControllerProtocol)
        _boot_controller.load_version.return_value = self.CURRENT_FIRMWARE_VERSION
        _boot_controller.load_version_detail.return_value = None
        _boot_controller.get_booted_ota_status.return_value = booted_ota_status
        _boot_controller.get_booted_failure_info.return_value = None
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=lambda: _boot_controller,
        )
        return OTAClient(
            ecu_status_flags=mocker.MagicMock(),
            status_report_queue=status_report_queue,
            client_update_control_flags=mocker.MagicMock(),
            shm_metrics_reader=mocker.MagicMock(),
        )

    def test_aborted_status_reported_briefly_on_startup(
        self,
        ota_status_collector: tuple[OTAClientStatusCollector, Queue[StatusReport]],
        mocker: pytest_mock.MockerFixture,
    ):
        """ABORTED loaded at startup is reported for ABORTED_STATUS_REPORT_DURATION,
        then INITIALIZED is reported so that a main ECU running otaclient < v3.14.0
        can parse this ECU's status again."""
        _, status_report_queue = ota_status_collector

        # a startup with any other status does not open the ABORTED report window
        _normal = self._make_ota_client_booted_with(
            OTAStatus.SUCCESS, status_report_queue, mocker
        )
        assert _normal.live_ota_status == OTAStatus.SUCCESS
        assert _normal._aborted_status_report_deadline is None

        _put_spy = mocker.spy(status_report_queue, "put_nowait")
        ota_client = self._make_ota_client_booted_with(
            OTAStatus.ABORTED, status_report_queue, mocker
        )
        assert ota_client.live_ota_status == OTAStatus.ABORTED
        _deadline = ota_client._aborted_status_report_deadline
        assert _deadline is not None

        # within the report window ABORTED stays
        ota_client._expire_aborted_status_report(_deadline - 1)
        assert ota_client.live_ota_status == OTAStatus.ABORTED
        assert ota_client._aborted_status_report_deadline == _deadline

        # after the report window INITIALIZED is reported
        ota_client._expire_aborted_status_report(_deadline)
        assert ota_client.live_ota_status == OTAStatus.INITIALIZED
        assert ota_client._aborted_status_report_deadline is None

        # an expired window never overwrites a live status other than ABORTED
        ota_client._aborted_status_report_deadline = _deadline
        ota_client._live_ota_status = OTAStatus.UPDATING
        ota_client._expire_aborted_status_report(_deadline)
        assert ota_client.live_ota_status == OTAStatus.UPDATING
        assert ota_client._aborted_status_report_deadline is None

        _status_change_reports = [
            _call.args[0].payload
            for _call in _put_spy.call_args_list
            if isinstance(_call.args[0].payload, OTAStatusChangeReport)
        ]
        assert _status_change_reports == [
            OTAStatusChangeReport(new_ota_status=OTAStatus.ABORTED),
            OTAStatusChangeReport(new_ota_status=OTAStatus.INITIALIZED),
        ]

    def test_main_loop_expires_aborted_status_report(
        self, mocker: pytest_mock.MockerFixture
    ):
        """The request dispatching loop replaces ABORTED with INITIALIZED once the
        report window has passed, also when no request arrives."""
        self.ota_client._live_ota_status = OTAStatus.ABORTED
        self.ota_client._aborted_status_report_deadline = time.monotonic() - 1
        req_queue = mocker.MagicMock()
        req_queue.get.side_effect = [Empty(), _StopMainLoop()]

        with pytest.raises(_StopMainLoop):
            self.ota_client.main(req_queue=req_queue, resp_queue=mocker.MagicMock())

        assert self.ota_client.live_ota_status == OTAStatus.INITIALIZED
        assert self.ota_client._aborted_status_report_deadline is None

    @pytest.mark.parametrize(
        "request_cls, handler_name",
        [
            (UpdateRequestV2, "update"),
            (ClientUpdateRequestV2, "client_update"),
        ],
    )
    def test_main_loop_closes_aborted_status_report_window_on_request(
        self,
        request_cls: type,
        handler_name: str,
        mocker: pytest_mock.MockerFixture,
    ):
        """Accepting an update or a client update closes the ABORTED report window,
        so the loop never overwrites the status of the OTA that follows."""
        mocker.patch.object(self.ota_client, handler_name)
        self.ota_client._live_ota_status = OTAStatus.ABORTED
        self.ota_client._aborted_status_report_deadline = time.monotonic() + 300
        req_queue = mocker.MagicMock()
        req_queue.get.side_effect = [
            request_cls(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id=f"test_window_closed_on_{handler_name}",
            ),
            _StopMainLoop(),
        ]
        resp_queue = mocker.MagicMock()

        with pytest.raises(_StopMainLoop):
            self.ota_client.main(req_queue=req_queue, resp_queue=resp_queue)

        assert resp_queue.put_nowait.call_args.args[0].res == IPCResEnum.ACCEPT
        assert self.ota_client._aborted_status_report_deadline is None

    def _request(self, request_cls: type, session_id: str):
        return request_cls(
            version=self.UPDATE_FIRMWARE_VERSION,
            url_base=self.OTA_IMAGE_URL,
            cookies_json=self.UPDATE_COOKIES_JSON,
            request_id="test-request-id",
            session_id=session_id,
        )

    @staticmethod
    def _join_executors() -> None:
        for _thread in threading.enumerate():
            if _thread.name in ("ota_update_executor", "ota_client_update_executor"):
                _thread.join(timeout=5)

    @pytest.mark.parametrize(
        "request_cls, handler_name",
        [
            (UpdateRequestV2, "update"),
            (ClientUpdateRequestV2, "client_update"),
        ],
    )
    def test_main_loop_holds_off_a_request_while_the_executor_runs(
        self,
        request_cls: type,
        handler_name: str,
        mocker: pytest_mock.MockerFixture,
    ):
        """While the executor of the request accepted last still runs, the next
        request within the hold is refused, whatever status it has published."""
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.time").monotonic.return_value = 100.0
        _release = threading.Event()
        _update = mocker.patch.object(self.ota_client, "update")
        _executor = mocker.patch.object(
            self.ota_client, handler_name, side_effect=lambda _: _release.wait(10)
        )
        req_queue = mocker.MagicMock()
        req_queue.get.side_effect = [
            self._request(request_cls, "first"),
            self._request(UpdateRequestV2, "second"),
            _StopMainLoop(),
        ]
        resp_queue = mocker.MagicMock()

        try:
            with pytest.raises(_StopMainLoop):
                self.ota_client.main(req_queue=req_queue, resp_queue=resp_queue)
        finally:
            _release.set()
            self._join_executors()

        assert [
            _call.args[0].res for _call in resp_queue.put_nowait.call_args_list
        ] == [IPCResEnum.ACCEPT, IPCResEnum.REJECT_BUSY]
        assert "held for" in resp_queue.put_nowait.call_args.args[0].msg
        assert [_call.args[0].session_id for _call in _executor.call_args_list] == [
            "first"
        ]
        if handler_name == "client_update":
            _update.assert_not_called()

    @pytest.mark.parametrize(
        "request_cls, handler_name",
        [
            (UpdateRequestV2, "update"),
            (ClientUpdateRequestV2, "client_update"),
        ],
    )
    def test_main_loop_ends_the_hold_once_the_executor_has_ended(
        self,
        request_cls: type,
        handler_name: str,
        mocker: pytest_mock.MockerFixture,
    ):
        """An executor that has ended (a client update that failed at once, for one)
        has published its final status, so the next request is taken at once: a
        main ECU passes the update that follows a client update to its sub ECUs
        first, and a sub ECU must not refuse it."""
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.time").monotonic.return_value = 100.0
        mocker.patch.object(self.ota_client, "update")
        _executor = mocker.patch.object(self.ota_client, handler_name)

        def _get(timeout: float):
            _requests = (
                self._request(request_cls, "first"),
                self._request(UpdateRequestV2, "second"),
            )
            if req_queue.get.call_count <= len(_requests):
                self._join_executors()
                return _requests[req_queue.get.call_count - 1]
            raise _StopMainLoop

        req_queue = mocker.MagicMock()
        req_queue.get.side_effect = _get
        resp_queue = mocker.MagicMock()

        with pytest.raises(_StopMainLoop):
            self.ota_client.main(req_queue=req_queue, resp_queue=resp_queue)
        self._join_executors()

        assert [
            _call.args[0].res for _call in resp_queue.put_nowait.call_args_list
        ] == [IPCResEnum.ACCEPT, IPCResEnum.ACCEPT]
        assert _executor.call_args_list[0].args[0].session_id == "first"
        assert self.ota_client.update.call_args.args[0].session_id == "second"

    def test_main_loop_times_the_hold_from_the_request_arrival(
        self, mocker: pytest_mock.MockerFixture
    ):
        """The hold is timed from when a request arrives, not from before the wait
        for it, which is up to OP_CHECK_INTERVAL earlier."""
        _clock = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.time")
        _clock.monotonic.return_value = 100.0
        _release = threading.Event()
        mocker.patch.object(
            self.ota_client, "client_update", side_effect=lambda _: _release.wait(10)
        )
        _update = mocker.patch.object(self.ota_client, "update")
        _hold = ota_core._main.HOLD_REQ_HANDLING_ON_ACK_CLIENT_UPDATE_REQUEST

        def _get(timeout: float):
            if req_queue.get.call_count == 1:
                return self._request(ClientUpdateRequestV2, "client-update")
            if req_queue.get.call_count == 2:
                # the update arrives at the end of the wait, just after the hold
                _clock.monotonic.return_value = 100.0 + _hold + 0.5
                return self._request(UpdateRequestV2, "update")
            raise _StopMainLoop

        req_queue = mocker.MagicMock()
        req_queue.get.side_effect = _get
        resp_queue = mocker.MagicMock()

        try:
            with pytest.raises(_StopMainLoop):
                self.ota_client.main(req_queue=req_queue, resp_queue=resp_queue)
        finally:
            _release.set()
            self._join_executors()

        assert [
            _call.args[0].res for _call in resp_queue.put_nowait.call_args_list
        ] == [IPCResEnum.ACCEPT, IPCResEnum.ACCEPT]
        assert _update.call_args.args[0].session_id == "update"

    def test_update_upper_otaproxy_unreachable(self, mocker: pytest_mock.MockerFixture):
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")
        mocker.patch(
            f"{OTA_CORE_COMMON_MODULE}.ensure_otaproxy_start",
            side_effect=ConnectionError("timeout"),
        )
        _on_failure_spy = mocker.spy(self.ota_client, "_on_failure")
        self.ota_client.proxy = "http://10.0.0.1:8082"

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_upper_otaproxy_unreachable",
            )
        )

        self.ota_updater.execute.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _on_failure_spy.assert_called_once()
        _failure_reason = _on_failure_spy.call_args.kwargs["failure_reason"]
        assert _failure_reason.startswith("E523: ")
        assert "http://10.0.0.1:8082" in _failure_reason

    def test_update_unexpected_exception(self, mocker: pytest_mock.MockerFixture):
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")
        self.ota_updater.execute.side_effect = RuntimeError("unexpected by test")
        _on_failure_spy = mocker.spy(self.ota_client, "_on_failure")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_update_unexpected_exception",
            )
        )

        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _on_failure_spy.assert_called_once()
        _failure_reason = _on_failure_spy.call_args.kwargs["failure_reason"]
        assert _failure_reason.startswith("E500: ")
        assert "unexpected by test" in _failure_reason

    def test_update_invalid_cookies(self, mocker: pytest_mock.MockerFixture):
        mocker.patch.object(type(self.ota_client._metrics), "publish")
        mocker.patch.object(self.ota_client, "_exit_from_dynamic_client")
        _on_failure_spy = mocker.spy(self.ota_client, "_on_failure")

        self.ota_client.update(
            request=UpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json="not-a-json",
                request_id="test-request-id",
                session_id="test_update_invalid_cookies",
            )
        )

        self.ota_updater.execute.assert_not_called()
        assert self.ota_client.live_ota_status == OTAStatus.FAILURE
        _on_failure_spy.assert_called_once()
        _failure_reason = _on_failure_spy.call_args.kwargs["failure_reason"]
        assert _failure_reason.startswith("E400: ")
        assert "not-a-json" not in _failure_reason

    def test_client_update_normal_finished(self):
        """Test client update with normal completion."""
        from otaclient._types import ClientUpdateRequestV2

        self.ota_client.client_update(
            request=ClientUpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_client_update_normal_finished",
            )
        )

        self.ota_client_updater.execute.assert_called_once()
        assert self.ota_client.live_ota_status == OTAStatus.CLIENT_UPDATING

    def test_client_update_interrupted(self, mocker: pytest_mock.MockerFixture):
        """Test client update with interruption."""
        from otaclient._types import ClientUpdateRequestV2

        _error = OTAErrorRecoverable(
            "client update interrupted by test as expected", module=__name__
        )
        self.ota_client_updater.execute.side_effect = _error
        self.ota_client._client_update_control_flags.request_shutdown_event.set = (
            mocker.MagicMock()
        )

        self.ota_client.client_update(
            request=ClientUpdateRequestV2(
                version=self.UPDATE_FIRMWARE_VERSION,
                url_base=self.OTA_IMAGE_URL,
                cookies_json=self.UPDATE_COOKIES_JSON,
                request_id="test-request-id",
                session_id="test_client_update_interrupted",
            )
        )

        self.ota_client_updater.execute.assert_called_once()
        assert self.ota_client.live_ota_status == OTAStatus.SUCCESS


class TestOverlayAtStartup:
    def test_the_set_is_checked_against_the_running_image(
        self, mocker: pytest_mock.MockerFixture
    ):
        """The boot controller is the slot's records; the base's come back typed."""
        _store = mocker.MagicMock()
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OverlayStore", return_value=_store)
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.running_image_id", return_value="base-image"
        )
        _boot_controller = mocker.MagicMock(spec=BootControllerBase)

        ota_core._main._check_overlay_at_startup(_boot_controller, base_committed=True)

        _store.check_at_startup.assert_called_once_with(
            "base-image", slot_records=_boot_controller, base_committed=True
        )

    @pytest.mark.parametrize(
        "status, committed",
        (
            (OTAStatus.SUCCESS, True),
            (OTAStatus.INITIALIZED, True),
            (OTAStatus.FAILURE, False),
            (OTAStatus.UPDATING, False),
            (OTAStatus.ROLLBACKING, False),
            (OTAStatus.ABORTED, False),
        ),
    )
    def test_the_base_is_committed_at_success_or_initialized(
        self, status: OTAStatus, committed: bool
    ):
        """A trial boot the boot controller did not commit (FAILURE) may still fall
        back to the base an overlay of another base was applied on: not dropped then."""
        assert ota_core._main._base_committed(status) is committed

    def test_the_downloaded_client_never_takes_the_base_as_committed(
        self, mocker: pytest_mock.MockerFixture
    ):
        """Its booted status is set to SUCCESS whatever it was; the installed
        otaclient decided at its start in this boot."""
        mocker.patch.object(
            ota_core._main._env,
            "is_running_as_downloaded_dynamic_app",
            return_value=True,
        )
        assert ota_core._main._base_committed(OTAStatus.SUCCESS) is False

    def test_nothing_stored_is_not_checked(
        self, tmp_path: Path, mocker: pytest_mock.MockerFixture
    ):
        _store = mocker.MagicMock()
        _store.applied_dir = tmp_path / "applied"
        _store.previous_dir = tmp_path / "previous"
        _store.discard_dir = tmp_path / "discard"
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OverlayStore", return_value=_store)
        _load = mocker.patch(f"{OTA_CORE_MAIN_MODULE}.running_image_id")
        _boot_controller = mocker.MagicMock(spec=BootControllerBase)
        ota_core._main._check_overlay_at_startup(_boot_controller, base_committed=True)
        _load.assert_not_called()
        _store.check_at_startup.assert_not_called()

    def test_a_failing_check_does_not_stop_otaclient(
        self, mocker: pytest_mock.MockerFixture
    ):
        _store = mocker.MagicMock()
        _store.check_at_startup.side_effect = OSError("cannot read")
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.OverlayStore", return_value=_store)
        mocker.patch(f"{OTA_CORE_MAIN_MODULE}.running_image_id", return_value="")
        ota_core._main._check_overlay_at_startup(
            mocker.MagicMock(spec=BootControllerBase), base_committed=True
        )
        _store.check_at_startup.assert_called_once()

    @pytest.mark.parametrize(
        "status, committed",
        (
            (OTAStatus.SUCCESS, True),
            (OTAStatus.FAILURE, False),
            (OTAStatus.ABORTED, False),
        ),
    )
    def test_otaclient_passes_what_the_boot_controller_concluded(
        self, mocker: pytest_mock.MockerFixture, status: OTAStatus, committed: bool
    ):
        _bc = mocker.MagicMock(spec=BootControllerBase)
        _bc.load_version.return_value = "1.0.0"
        _bc.get_booted_ota_status.return_value = status
        _bc.get_booted_failure_info.return_value = None
        _checked = mocker.patch(f"{OTA_CORE_MAIN_MODULE}._check_overlay_at_startup")
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=mocker.MagicMock(return_value=_bc),
        )
        _client = OTAClient(
            ecu_status_flags=mocker.MagicMock(),
            status_report_queue=Queue(),
            client_update_control_flags=mocker.MagicMock(),
            shm_metrics_reader=mocker.MagicMock(),
        )
        _checked.assert_called_once_with(_bc, base_committed=committed)
        # and the same to an overlay update in this boot
        assert _client._base_committed is committed

    @pytest.mark.parametrize("takes_an_overlay", (True, False))
    def test_otaclient_checks_the_overlay_before_it_loads_the_version(
        self, mocker: pytest_mock.MockerFixture, takes_an_overlay: bool
    ):
        """An overlay dropped at startup gives the slot its base's version back: what
        is reported first is that, not the overlay's."""
        _bc = mocker.MagicMock(
            spec=BootControllerBase if takes_an_overlay else BootControllerProtocol
        )
        _bc.load_version.return_value = "overlay-version"
        _bc.get_booted_ota_status.return_value = OTAStatus.SUCCESS
        _bc.get_booted_failure_info.return_value = None

        def _check(boot_controller, *, base_committed) -> None:
            boot_controller.load_version.return_value = "base-version"

        _checked = mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}._check_overlay_at_startup",
            side_effect=_check,
        )
        mocker.patch(
            f"{OTA_CORE_MAIN_MODULE}.get_boot_controller",
            return_value=mocker.MagicMock(return_value=_bc),
        )
        _queue: Queue[StatusReport] = Queue()
        OTAClient(
            ecu_status_flags=mocker.MagicMock(),
            status_report_queue=_queue,
            client_update_control_flags=mocker.MagicMock(),
            shm_metrics_reader=mocker.MagicMock(),
        )
        _meta = next(
            _r.payload
            for _r in iter(_queue.get_nowait, None)
            if type(_r.payload).__name__ == "SetOTAClientMetaReport"
        )
        if takes_an_overlay:
            # once the boot controller concluded the boot, with what it concluded
            _checked.assert_called_once_with(_bc, base_committed=True)
            assert _meta.firmware_version == "base-version"
        else:
            _checked.assert_not_called()
            assert _meta.firmware_version == "overlay-version"
