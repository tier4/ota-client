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
"""Shared utils for boot_controller."""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from typing import Callable, Optional, Union

from otaclient._types import FailureType, OTAStatus, VersionDetail
from otaclient.configs.cfg import cfg
from otaclient_common import _env
from otaclient_common._io import (
    read_str_from_file,
    remove_file,
    write_str_to_file_atomic,
)

logger = logging.getLogger(__name__)

FinalizeSwitchBootFunc = Callable[[], bool]
MAX_VERSION_STRING_LEN = 2048
RECORDS_OF_ONE_WRITE_WITHIN = 60
"""Seconds: how far apart the mtimes of two records in one status dir may lie for them
to be taken as made by one write. One write makes them one right after the other; two
writes of a slot's records lie an update and a reboot apart."""


class OTAStatusFilesControl:
    """Logics for controlling otaclient's OTA status with corresponding files.

    OTAStatus files:
        status: current slot's OTA status
        slot_in_use: expected active slot
        version: image version in current slot

    If status or slot_in_use file is missing, initialization is required.
    status will be set to INITIALIZED, and slot_in_use will be set to current slot.
    """

    def __init__(
        self,
        *,
        active_slot: str,
        standby_slot: str,
        current_ota_status_dir: Union[str, Path],
        standby_ota_status_dir: Union[str, Path],
        finalize_switching_boot: FinalizeSwitchBootFunc,
        force_initialize: bool = False,
    ) -> None:
        self.active_slot = active_slot
        self.standby_slot = standby_slot
        self.current_ota_status_dir = Path(current_ota_status_dir)
        self.standby_ota_status_dir = Path(standby_ota_status_dir)
        self.finalize_switching_boot = finalize_switching_boot

        self._force_initialize = force_initialize
        self.current_ota_status_dir.mkdir(exist_ok=True, parents=True)
        self._load_slot_in_use_file()
        self._load_status_file()

        logger.info(
            f"ota_status files parsing completed:\n"
            f"ota_status: {self._ota_status.name}\n"
            f"version: {self.load_active_slot_version()}"
        )

    def _load_status_file(self):
        """Check and/or init ota_status files for current slot."""
        _loaded_ota_status = self._load_current_status()
        if self._force_initialize:
            _loaded_ota_status = None

        # initialize ota_status files if not presented/incompleted/invalid
        if _loaded_ota_status is None:
            logger.info(
                "ota_status files incompleted/not presented, "
                f"initializing and set/store status to {OTAStatus.INITIALIZED.name}..."
            )
            self._store_current_status(OTAStatus.INITIALIZED)
            self._ota_status = OTAStatus.INITIALIZED
            return

        # NOTE(20251017): as we separate the downloaded dynamic loading app and
        #                 systemd managed otaclient app image, change to check
        #                 is_running_as_downloaded_dynamic_app here.
        if _env.is_running_as_downloaded_dynamic_app():
            # TODO(airkei) [2025-06-17]: Currently, there is no way to know the "ClientUpdate" result status.
            # When the last "Update" is "Failure", Next OTA might show "Failure" on FMS Console in the middle of OTA.
            # This is because ota-client reports "Failure" after the "ClientUpdate" is done.
            # As temporary workaround, we set the status to SUCCESS here when current process is dynamic client.
            # In future, we should store the "ClientUpdate" status in the dedicated file, then notify the status to upper layer.
            # 1. ota-client prepares the dedicated status file for ClientUpdate
            # 2. ota-client API adds new ClientUpdate status field in gRPC Status API
            # 3. Edge migrate Status handling from v1 to v2
            # 4. Edge handle its ClientUpdate status correctly.
            logger.info(
                f"downloaded dynamic client is running, setting status to {OTAStatus.SUCCESS.name}"
            )
            self._ota_status = OTAStatus.SUCCESS
            return

        logger.info(f"status loaded from file: {_loaded_ota_status.name}")

        # NOTE(20261026): ABORTED is only known by otaclient >= v3.14.0. A main ECU
        #                 running an older otaclient cannot parse it, drops this ECU
        #                 from its status API response, and the upper layer then
        #                 refuses any OTA as this ECU is "not responding".
        #                 The upper layer only needs to observe ABORTED once to finish
        #                 the abort, so ABORTED is loaded as the booted status for this
        #                 startup only (ota_core further limits how long it is reported,
        #                 see ABORTED_STATUS_REPORT_DURATION in ota_core/_main.py), and
        #                 INITIALIZED, which every otaclient version understands, is
        #                 persisted for the following startups.
        if _loaded_ota_status == OTAStatus.ABORTED:
            self._ota_status = OTAStatus.ABORTED
            self._store_current_status(OTAStatus.INITIALIZED)
            return

        # status except UPDATING and ROLLBACKING(like SUCCESS/FAILURE/ROLLBACK_FAILURE)
        # are remained as it
        if _loaded_ota_status not in [OTAStatus.UPDATING, OTAStatus.ROLLBACKING]:
            self._ota_status = _loaded_ota_status
            return

        # updating or rollbacking,
        # NOTE: pre-assign live ota_status with the loaded ota_status before entering finalizing_switch_boot,
        #       as some of the platform might have slow finalizing process(like raspberry).
        self._ota_status = _loaded_ota_status
        # if is_switching_boot, execute the injected finalize_switching_boot function from
        # boot controller, transit the ota_status according to the execution result.
        # NOTE(20230614): for boot controller during multi-stage reboot(like rpi_boot),
        #                 calling finalize_switching_boot might result in direct reboot,
        #                 in such case, otaclient will terminate and ota_status will not be updated.
        if self._is_switching_boot(self.active_slot):
            if self.finalize_switching_boot():
                self._ota_status = OTAStatus.SUCCESS
                self._store_current_status(OTAStatus.SUCCESS)
            else:
                self._ota_status = (
                    OTAStatus.ROLLBACK_FAILURE
                    if _loaded_ota_status == OTAStatus.ROLLBACKING
                    else OTAStatus.FAILURE
                )
                self._store_current_status(self._ota_status)
                logger.error(
                    "finalization failed on first reboot during switching boot"
                )

        else:
            logger.error(
                f"we are in {_loaded_ota_status.name} ota_status, "
                "but ota_status files indicate that we are not in switching boot mode, "
                "this indicates a failed first reboot"
            )
            self._ota_status = (
                OTAStatus.ROLLBACK_FAILURE
                if _loaded_ota_status == OTAStatus.ROLLBACKING
                else OTAStatus.FAILURE
            )
            self._store_current_status(self._ota_status)

    def _load_slot_in_use_file(self):
        _loaded_slot_in_use = self._load_current_slot_in_use()
        if self._force_initialize:
            _loaded_slot_in_use = None

        if not _loaded_slot_in_use:
            # NOTE(20230831): this can also resolve the backward compatibility issue
            #                 in is_switching_boot method when old otaclient doesn't create
            #                 slot_in_use file.
            self._store_current_slot_in_use(self.active_slot)
            return
        logger.info(f"slot_in_use loaded from file: {_loaded_slot_in_use}")

        # check potential failed switching boot
        if _loaded_slot_in_use != self.active_slot:
            logger.error(
                f"boot into old slot {self.active_slot}, "
                f"but slot_in_use indicates it should boot into {_loaded_slot_in_use}, "
                "this might indicate a failed finalization at first reboot after update/rollback"
            )

    # slot_in_use control

    def _store_current_slot_in_use(self, _slot: str):
        write_str_to_file_atomic(
            self.current_ota_status_dir / cfg.SLOT_IN_USE_FNAME, _slot
        )

    def _store_standby_slot_in_use(self, _slot: str):
        write_str_to_file_atomic(
            self.standby_ota_status_dir / cfg.SLOT_IN_USE_FNAME, _slot
        )

    def _load_current_slot_in_use(self) -> Optional[str]:
        if res := read_str_from_file(
            self.current_ota_status_dir / cfg.SLOT_IN_USE_FNAME, _default=""
        ):
            return res

    # status control

    def _store_current_status(self, _status: OTAStatus):
        write_str_to_file_atomic(
            self.current_ota_status_dir / cfg.OTA_STATUS_FNAME, _status.name
        )

    def _store_standby_status(self, _status: OTAStatus):
        write_str_to_file_atomic(
            self.standby_ota_status_dir / cfg.OTA_STATUS_FNAME, _status.name
        )

    def _load_current_status(self) -> Optional[OTAStatus]:
        if _status_str := read_str_from_file(
            self.current_ota_status_dir / cfg.OTA_STATUS_FNAME, _default=""
        ).upper():
            with contextlib.suppress(KeyError):
                # invalid status string
                return OTAStatus[_status_str]

    # version control

    def _store_standby_version(self, _version: str):
        write_str_to_file_atomic(
            self.standby_ota_status_dir / cfg.OTA_VERSION_FNAME,
            _version,
        )

    def _store_standby_version_detail(self, version_detail: VersionDetail):
        _store_version_detail(self.standby_ota_status_dir, version_detail)

    # helper methods

    @staticmethod
    def _written_together(ota_status_dir: Path, *fnames: str) -> bool:
        """Whether the records `fnames` in `ota_status_dir` are there and were made by
        one write (`RECORDS_OF_ONE_WRITE_WITHIN`)."""
        try:
            _mtimes = [(ota_status_dir / _f).stat().st_mtime for _f in fnames]
        except OSError:
            return False
        return max(_mtimes) - min(_mtimes) <= RECORDS_OF_ONE_WRITE_WITHIN

    def _is_switching_boot(self, active_slot: str) -> bool:
        """Detect whether we should switch boot or not with ota_status files."""
        # evidence: ota_status
        _is_updating_or_rollbacking = self._load_current_status() in [
            OTAStatus.UPDATING,
            OTAStatus.ROLLBACKING,
        ]

        # evidence: slot_in_use
        _is_switching_slot = self._load_current_slot_in_use() == active_slot

        logger.info(
            f"switch_boot detecting result:"
            f"{_is_updating_or_rollbacking=}, "
            f"{_is_switching_slot=}"
        )
        return _is_updating_or_rollbacking and _is_switching_slot

    # public methods

    # boot control used methods

    def store_current_version(
        self, *, version: str, version_detail: Optional[VersionDetail]
    ) -> None:
        """Rewrite the current slot's version records in place: what an update that
        does not switch slots (an overlay) changes."""
        write_str_to_file_atomic(
            self.current_ota_status_dir / cfg.OTA_VERSION_FNAME, version
        )
        if version_detail is None:
            remove_file(self.current_ota_status_dir / cfg.OTA_VERSION_DETAIL_FNAME)
        else:
            _store_version_detail(self.current_ota_status_dir, version_detail)

    def on_overlay_applied(
        self, *, version: str, version_detail: Optional[VersionDetail]
    ) -> None:
        """An overlay is in place on the current slot: its release is the slot's,
        and the slot's status is SUCCESS, with no failure left over."""
        self.store_current_version(version=version, version_detail=version_detail)
        self._store_current_status(OTAStatus.SUCCESS)
        remove_file(self.current_ota_status_dir / cfg.OTA_FAILURE_INFO_FNAME)

    def pre_update_current(self):
        """On pre_update stage, set current slot's status to FAILURE
        and set slot_in_use to standby slot."""
        self._store_current_status(OTAStatus.FAILURE)
        self._store_current_slot_in_use(self.standby_slot)
        # failure info of previous OTA is not relevant anymore
        remove_file(self.current_ota_status_dir / cfg.OTA_FAILURE_INFO_FNAME)

    def post_update_standby(
        self,
        *,
        version: str,
        version_detail: Optional[VersionDetail] = None,
    ):
        """On pre_update stage, set standby slot's status to UPDATING,
        set slot_in_use to standby slot, and set version.

        NOTE: expecting standby slot to be mounted and ready for use!
        NOTE(20250613): update standby slot at post-update phase, as
            in in-place update mode, after pre-update phase, the standby slot
            will be cleaned up.
        """
        # create the ota-status folder unconditionally
        self.standby_ota_status_dir.mkdir(exist_ok=True, parents=True)
        # store status to standby slot
        self._store_standby_status(OTAStatus.UPDATING)
        self._store_standby_version(version)
        if version_detail is not None:
            self._store_standby_version_detail(version_detail)
        self._store_standby_slot_in_use(self.standby_slot)
        # cleanup the failure info left by previous OTA on the standby slot
        remove_file(self.standby_ota_status_dir / cfg.OTA_FAILURE_INFO_FNAME)

    def remove_standby_version_detail(self) -> None:
        """Drop the standby slot's version detail: the slot is about to be written,
        and the image the detail names does not survive the write."""
        remove_file(self.standby_ota_status_dir / cfg.OTA_VERSION_DETAIL_FNAME)

    def standby_version_detail_written_with_version(self) -> bool:
        """Whether the standby slot's version detail was recorded by the write that
        recorded its version. Every otaclient records the two together, but one given
        no version detail (a request that named no release) leaves the detail before
        it, of the image its write replaced, unless it removes that first (this one
        does, at pre_update; older ones do not)."""
        return self._written_together(
            self.standby_ota_status_dir,
            cfg.OTA_VERSION_FNAME,
            cfg.OTA_VERSION_DETAIL_FNAME,
        )

    # the standby slot's image, as the current slot's record says

    def load_recorded_standby_image_id(self) -> str:
        """The image ID of what the standby slot holds, as recorded in the current
        slot's status dir by the update that switched to this slot; "" when nothing
        is recorded, or when the record is not of the last switch to this slot.

        The record is bound to the slot_in_use file the switch wrote (as the failure
        info is to the status file), which every otaclient rewrites when it switches
        to a slot and when it starts an update from it (pre_update), also one that
        does not know this record: a slot_in_use rewritten since tells that the
        standby slot has been written since, or may have been.
        """
        _raw = read_str_from_file(
            self.current_ota_status_dir / cfg.OTA_STANDBY_IMAGE_ID_FNAME, _default=""
        )
        if not _raw:
            return ""
        try:
            _data = json.loads(_raw)
            _image_id = str(_data["image_id"])[:MAX_VERSION_STRING_LEN]
            _stat = (self.current_ota_status_dir / cfg.SLOT_IN_USE_FNAME).stat()
            if (
                _data["slot_in_use_ino"] != _stat.st_ino
                or _data["slot_in_use_mtime_ns"] != _stat.st_mtime_ns
            ):
                logger.info(
                    f"the standby slot was recorded as holding image {_image_id!r:.80}"
                    ", but this slot's slot_in_use was rewritten since (an update "
                    "started from this slot, or another switch to it): not read"
                )
                return ""
            return _image_id
        except Exception as e:
            logger.warning(f"failed to load the standby slot's image, ignored: {e!r}")
            return ""

    def remove_recorded_standby_image_id(self) -> None:
        """Forget the standby slot's image ID: the slot is about to be written."""
        remove_file(self.current_ota_status_dir / cfg.OTA_STANDBY_IMAGE_ID_FNAME)

    def record_current_image_on_standby(self, image_id: str) -> None:
        """Record in the standby slot's status dir the image ID of what the current
        slot holds: the current slot is the standby once the standby slot runs.
        "" removes the record. Made right after post_update_standby, bound to the
        standby's slot_in_use it wrote (see load_recorded_standby_image_id).

        NOTE: expecting standby slot to be mounted and ready for use!
        """
        _record = self.standby_ota_status_dir / cfg.OTA_STANDBY_IMAGE_ID_FNAME
        if not image_id:
            remove_file(_record)
            return
        _stat = (self.standby_ota_status_dir / cfg.SLOT_IN_USE_FNAME).stat()
        write_str_to_file_atomic(
            _record,
            json.dumps(
                {
                    "image_id": image_id,
                    "slot_in_use_ino": _stat.st_ino,
                    "slot_in_use_mtime_ns": _stat.st_mtime_ns,
                }
            ),
        )

    def pre_rollback_current(self):
        self._store_current_status(OTAStatus.FAILURE)

    def post_rollback_standby(self):
        # store ROLLBACKING status to standby
        self.standby_ota_status_dir.mkdir(exist_ok=True, parents=True)
        self._store_standby_status(OTAStatus.ROLLBACKING)

    def load_active_slot_version(self) -> str:
        try:
            return read_str_from_file(
                self.current_ota_status_dir / cfg.OTA_VERSION_FNAME
            )[:MAX_VERSION_STRING_LEN]
        except Exception as e:
            logger.warning(f"failed to load current slot's version: {e!r}")
            return cfg.DEFAULT_VERSION_STR

    def load_standby_slot_version(self) -> str:
        try:
            return read_str_from_file(
                self.standby_ota_status_dir / cfg.OTA_VERSION_FNAME
            )[:MAX_VERSION_STRING_LEN]
        except Exception as e:
            logger.warning(f"failed to load standby slot's version: {e!r}")
            return cfg.DEFAULT_VERSION_STR

    def _load_version_detail_from_dir(
        self, ota_status_dir: Path
    ) -> Optional[VersionDetail]:
        """Try to load version_detail JSON. Returns None if not available."""
        _detail_str = read_str_from_file(
            ota_status_dir / cfg.OTA_VERSION_DETAIL_FNAME, _default=""
        )
        if not _detail_str:
            return None
        try:
            _data = json.loads(_detail_str)
            return VersionDetail(
                release_name=_data.get("release_name", ""),
                release_id=_data.get("release_id", ""),
                image_id=_data.get("image_id", ""),
            )
        except Exception:
            logger.warning("failed to parse version_detail")
            return None

    def load_active_slot_version_detail(self) -> Optional[VersionDetail]:
        return self._load_version_detail_from_dir(self.current_ota_status_dir)

    def load_standby_slot_version_detail(self) -> Optional[VersionDetail]:
        return self._load_version_detail_from_dir(self.standby_ota_status_dir)

    def on_failure(self):
        """Store FAILURE to status file on failure."""
        self._store_current_status(OTAStatus.FAILURE)
        # when standby slot is not created, otastatus is not needed to be set
        if self.standby_ota_status_dir.is_dir():
            self._store_standby_status(OTAStatus.FAILURE)

    def on_abort(self):
        """Store ABORTED to status file on abort, and point slot_in_use back to the
        active slot.

        An abort is accepted only between pre_update and post_update, so the standby
        slot was never switched to. pre_update set slot_in_use to the standby slot;
        left as it is, every following startup reports a failed switch that never
        happened. It is rewritten only when it was changed, as rewriting it drops
        the standby slot's image record (see load_recorded_standby_image_id).
        """
        self._store_current_status(OTAStatus.ABORTED)
        if self._load_current_slot_in_use() != self.active_slot:
            self._store_current_slot_in_use(self.active_slot)

    # failure info control

    def store_failure_info(
        self, *, failure_type: FailureType, failure_reason: str
    ) -> None:
        """Persist the failure of the OTA operation to the current slot.

        The current slot's ota_status is also set to FAILURE, so that the failure
            with its reason is still reported after otaclient restarts or the ECU reboots.
        """
        self._store_current_status(OTAStatus.FAILURE)
        _status_stat = (self.current_ota_status_dir / cfg.OTA_STATUS_FNAME).stat()
        write_str_to_file_atomic(
            self.current_ota_status_dir / cfg.OTA_FAILURE_INFO_FNAME,
            json.dumps(
                {
                    "failure_type": str(failure_type),
                    "failure_reason": failure_reason,
                    # NOTE: bind the failure info to the status file written above,
                    #       see load_booted_failure_info for more details.
                    "status_ino": _status_stat.st_ino,
                    "status_mtime_ns": _status_stat.st_mtime_ns,
                }
            ),
        )

    def load_booted_failure_info(self) -> tuple[FailureType, str] | None:
        """Load the persisted failure info when the booted ota_status is FAILURE.

        The failure info is only valid when the status file is exactly the one written
            together with the failure info. If the status file has been re-written after that,
            for example, by an older otaclient which doesn't know the failure info file
            (new -> old -> new otaclient), or by the first reboot after OTA,
            the failure info is stale and will be ignored.

        Returns:
            A tuple of failure_type and failure_reason, or None if not available.
        """
        if self._ota_status not in (OTAStatus.FAILURE, OTAStatus.ROLLBACK_FAILURE):
            return None

        _failure_info_f = self.current_ota_status_dir / cfg.OTA_FAILURE_INFO_FNAME
        _raw = read_str_from_file(_failure_info_f, _default="")
        if not _raw:
            return None
        try:
            _data = json.loads(_raw)
            _status_stat = (self.current_ota_status_dir / cfg.OTA_STATUS_FNAME).stat()
            if (
                _data["status_ino"] != _status_stat.st_ino
                or _data["status_mtime_ns"] != _status_stat.st_mtime_ns
            ):
                logger.info(
                    "failure_info is stale as status file has been re-written, ignored"
                )
                return None
            return FailureType(_data["failure_type"]), str(_data["failure_reason"])
        except Exception as e:
            logger.warning(f"failed to load failure_info, ignored: {e!r}")
            return None

    @property
    def booted_ota_status(self) -> OTAStatus:
        """Loaded current slot's ota_status during boot control starts.

        NOTE: distinguish between the live ota_status maintained by otaclient.

        This property is only meant to be used once when otaclient starts up,
        switch to use live_ota_status by otaclient after otaclient is running.
        """
        return self._ota_status


def _store_version_detail(ota_status_dir: Path, version_detail: VersionDetail) -> None:
    _data = {
        "release_name": version_detail.release_name,
        "release_id": version_detail.release_id,
        "image_id": version_detail.image_id,
    }
    write_str_to_file_atomic(
        ota_status_dir / cfg.OTA_VERSION_DETAIL_FNAME, json.dumps(_data)
    )
