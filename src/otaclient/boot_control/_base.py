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
"""Common base class for boot controllers to reduce code duplication."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import NoReturn

from otaclient import errors as ota_errors
from otaclient._types import FailureType, OTAStatus, VersionDetail
from otaclient_common import _env, cmdhelper

from ._image_version_file import resolve_active_slot_version_detail
from ._ota_config_files import OTAConfigFiles
from ._ota_status_control import OTAStatusFilesControl
from ._slot_mnt_helper import SlotMountHelper

logger = logging.getLogger(__name__)


class BootControllerBase(ABC):
    """Abstract base class for boot controllers implementing common patterns.

    This class implements the Template Method pattern to reduce code duplication
    across different boot controller implementations (GRUB, Jetson UEFI, Jetson cboot, RPI).
    Note: This class provides concrete implementations of BootControllerProtocol methods.
    """

    # These must be initialized by subclasses in __init__
    _mp_control: SlotMountHelper
    _ota_status_control: OTAStatusFilesControl

    # ====== Abstract properties that subclasses must implement ======

    @property
    @abstractmethod
    def bootloader_type(self) -> str:
        """The type of bootloader. Must be implemented by subclasses."""
        ...

    # ====== Common property implementations ======

    @property
    def standby_slot_dev(self) -> Path:
        """Return the standby slot device path."""
        return Path(self._mp_control.standby_slot_dev)

    def get_standby_slot_path(self) -> Path:
        """Get the Path points to the standby slot mount point."""
        return self._mp_control.standby_slot_mount_point

    def get_standby_slot_dev(self) -> str:
        """Get the dev to the standby slot."""
        return self._mp_control.standby_slot_dev

    def load_version(self) -> str:
        """Read the version info from the current slot."""
        return self._ota_status_control.load_active_slot_version()

    def load_version_detail(self) -> VersionDetail | None:
        """Read the version detail of the current slot: the image ID from the running
        image's version file, the release from the slot's record."""
        return resolve_active_slot_version_detail(self._ota_status_control)

    def load_recorded_version(self) -> tuple[str, VersionDetail | None]:
        """The version and version detail the current slot recorded, as recorded."""
        return (
            self._ota_status_control.load_active_slot_version(),
            self._ota_status_control.load_active_slot_version_detail(),
        )

    def on_overlay_applied(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """An overlay is in place on the current slot (no slot switch): record
        its release as the slot's, with the status SUCCESS."""
        self._ota_status_control.on_overlay_applied(
            version=version, version_detail=version_detail
        )

    def restore_recorded_version(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """Record `version` and `version_detail` as the current slot's again: the
        base's, when its overlay is dropped."""
        self._ota_status_control.store_current_version(
            version=version, version_detail=version_detail
        )

    def standby_armed_in_this_boot(self) -> bool:
        """The standby slot is switched to by post_update, which a failed update
        leaves undone (or undoes), never by itself before a reboot: False."""
        return False

    def reboot_current_slot(self) -> NoReturn:
        """Reboot into the slot that runs now: a plain reboot, as nothing was switched
        (an overlay whose changed slot's `apply` is `reboot`)."""
        cmdhelper.reboot(chroot=_env.get_dynamic_client_chroot_path())

    def load_standby_slot_version(self) -> str:
        """Read the version info from the standby slot."""
        return self._ota_status_control.load_standby_slot_version()

    def load_standby_image_id(self) -> str:
        """The image ID of what the standby slot holds, from the current slot's record.

        The standby slot's own records are inside the standby slot, which is not
            mounted here. The update that wrote the current slot recorded instead the
            image of the slot it ran from: that slot is the standby now, and the update
            left it as it was. "" when nothing is recorded: the current slot was
            written by an otaclient older than this record, or an update has started
            writing the standby slot since (see pre_update).
        """
        return self._ota_status_control.load_recorded_standby_image_id()

    def _load_current_image_id(self) -> str:
        """The image ID of the running slot, "" when it is not known."""
        try:
            _detail = self.load_version_detail()
        except Exception as e:
            logger.warning(f"failed to load the current slot's image ID: {e!r}")
            return ""
        return _detail.image_id if _detail else ""

    def get_booted_ota_status(self) -> OTAStatus:
        """Get the ota_status loaded from status file during otaclient starts up."""
        return self._ota_status_control.booted_ota_status

    def store_failure_info(
        self, *, failure_type: FailureType, failure_reason: str
    ) -> None:
        """Persist the failure of the OTA operation to the current slot."""
        self._ota_status_control.store_failure_info(
            failure_type=failure_type, failure_reason=failure_reason
        )

    def get_booted_failure_info(self) -> tuple[FailureType, str] | None:
        """Get the persisted failure info if the booted ota_status is FAILURE."""
        return self._ota_status_control.load_booted_failure_info()

    # ====== Common error handling ======

    def on_operation_failure(self):
        """Cleanup by boot_control implementation when OTA failed."""
        logger.warning("on failure trying to unmount standby slot...")
        self._ota_status_control.on_failure()
        self._mp_control.umount_all(ignore_error=True)

    def on_abort(self):
        """Persist ABORTED status to disk.

        Standby slot unmount is skipped here because SIGUSR1 terminates the
        process immediately after, and on restart OTAClient.__init__ handles
        mount cleanup.  Attempting to unmount while the updater thread is
        still active can block for up to 12s (busy mount retries), during
        which the updater may call on_operation_failure() and overwrite the
        ABORTED status with FAILURE.
        """
        logger.info("on abort: persisting ABORTED status to disk")
        self._ota_status_control.on_abort()

    # ====== Template Method pattern for update flow ======

    def pre_update(self, *, standby_as_ref: bool, erase_standby: bool):
        """Template method for pre-update setup.

        Common flow:
        1. Update active slot's OTA status
        2. Prepare standby device
        3. Mount standby and active slots
        4. Platform-specific pre-update operations
        """
        try:
            logger.info(f"{self.bootloader_type}: pre-update setup...")

            # Step 1: Update active slot's ota_status. The standby slot is written
            #   from here on, so what it held is no longer known.
            self._ota_status_control.pre_update_current()
            self._ota_status_control.remove_recorded_standby_image_id()

            _module = self.__class__.__module__
            # Step 2: Prepare standby slot device
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlStandbySlotPrepareFailed, module=_module
            ):
                self._pre_update_prepare_standby(erase_standby=erase_standby)

            # Step 3: Mount slots
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlSlotMountFailed, module=_module
            ):
                self._mp_control.mount_standby()
                self._mp_control.mount_active()

            # Step 4: Platform-specific operations
            self._pre_update_platform_specific(
                standby_as_ref=standby_as_ref, erase_standby=erase_standby
            )

        except ota_errors.OTAError as e:
            logger.error(f"failed on pre_update: {e!r}")
            raise  # keep the more specific error from the inner steps
        except Exception as e:
            logger.error(f"failed on pre_update: {e!r}")
            raise ota_errors.BootControlPreUpdateFailed(
                ota_errors.describe_exc(e), module=self.__class__.__module__
            ) from e

    def post_update(
        self,
        update_version: str,
        *,
        version_detail: VersionDetail | None = None,
        ota_config_files: OTAConfigFiles | None = None,
    ):
        """Template method for post-update setup.

        Common flow:
        1. Update standby slot's OTA status
        2. Platform-specific post-update operations
        3. Unmount all slots

        Args:
            ota_config_files: the OTA config files loaded from the OTA image,
                see load_ota_config_files_from_image for which files are loaded.
        """
        try:
            logger.info(f"{self.bootloader_type}: post-update setup...")

            # Step 1: Update standby slot's ota-status. The current slot becomes the
            #   standby once the updated slot runs, holding the image it runs now.
            self._ota_status_control.post_update_standby(
                version=update_version,
                version_detail=version_detail,
            )
            self._ota_status_control.record_current_image_on_standby(
                self._load_current_image_id()
            )

            # Step 2: Platform-specific operations (fstab, boot config, firmware, etc.)
            self._post_update_platform_specific(
                update_version=update_version,
                ota_config_files=(
                    ota_config_files
                    if ota_config_files is not None
                    else OTAConfigFiles()
                ),
            )

            # Step 3: Prepare to reboot
            self._mp_control.umount_all(ignore_error=True)
            logger.info("post update finished, wait for reboot...")

        except ota_errors.OTAError as e:
            logger.error(f"failed on post_update: {e!r}")
            raise  # keep the more specific error from the inner steps
        except Exception as e:
            logger.error(f"failed on post_update: {e!r}")
            raise ota_errors.BootControlPostUpdateFailed(
                ota_errors.describe_exc(e), module=self.__class__.__module__
            ) from e

    # ====== Platform-specific hook methods ======

    def _pre_update_prepare_standby(self, *, erase_standby: bool):
        """Prepare standby device before mounting.

        Default implementation uses SlotMountHelper.prepare_standby_dev.
        Override if platform needs different behavior (e.g., RPI needs fslabel).
        """
        self._mp_control.prepare_standby_dev(erase_standby=erase_standby)

    def _pre_update_platform_specific(  # noqa: B027
        self, *, standby_as_ref: bool, erase_standby: bool
    ):
        """Platform-specific operations during pre_update (optional hook).

        This hook is called after mounting slots.
        Override to implement platform-specific pre-update logic.

        Default implementation does nothing, which is appropriate for most platforms.
        Example use cases:
        - GRUB: cleanup standby ota_partition folder
        - Jetson cboot: set standby rootfs as unbootable if unified AB is disabled
        """
        pass  # Default: no additional operations (intentionally empty for optional hook)

    @abstractmethod
    def _post_update_platform_specific(
        self, *, update_version: str, ota_config_files: OTAConfigFiles
    ):
        """Platform-specific operations during post_update.

        This is where platforms should:
        - Install the OTA config files for the next boot
        - Update boot configuration files
        - Update fstab
        - Perform firmware updates
        - Switch boot configuration

        This method is called after updating standby slot's OTA status
        and before unmounting slots.
        """
        ...

    @abstractmethod
    def finalizing_update(self, *, chroot: str | None = None) -> NoReturn:
        """Finalize update and reboot.

        Normally this method only reboots the device.
        Some platforms may need custom reboot logic.
        """
        ...
