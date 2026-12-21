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

from abc import abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Callable, NoReturn, Protocol, runtime_checkable

from otaclient._types import FailureType, OTAStatus, VersionDetail

from ._ota_status_control import OTAStatusFilesControl

if TYPE_CHECKING:
    from ._ota_config_files import OTAConfigFiles


class BootControllerProtocol(Protocol):
    """Boot controller protocol for otaclient."""

    _ota_status_control: OTAStatusFilesControl

    @abstractmethod
    def get_booted_ota_status(self) -> OTAStatus:
        """Get the ota_status loaded from status file during otaclient starts up.

        This value is meant to be used only once during otaclient starts up,
            to init the live_ota_status maintained by otaclient.
        """

    @abstractmethod
    def get_standby_slot_path(self) -> Path:
        """Get the Path points to the standby slot mount point."""

    @property
    @abstractmethod
    def bootloader_type(self) -> str:
        """The type of bootloader."""

    @property
    @abstractmethod
    def standby_slot_dev(self) -> Path:
        """The device of the standby slot."""

    @abstractmethod
    def get_standby_slot_dev(self) -> str:
        """Get the dev to the standby slot."""

    @abstractmethod
    def load_version(self) -> str:
        """Read the version info from the current slot."""

    @abstractmethod
    def load_version_detail(self) -> VersionDetail | None:
        """Read the version detail from the current slot."""

    @abstractmethod
    def load_standby_slot_version(self) -> str:
        """Read the version info from the standby slot."""

    @abstractmethod
    def load_standby_image_id(self) -> str:
        """The image ID of what the standby slot holds, as otaclient recorded it when
        it last switched slots, without mounting the standby slot; "" when it is not
        known. The image's own ID (its version file's), not the release of an overlay
        applied over it. pre_update forgets it before the standby slot is written.

        On a partition-based layout it is what a delta in a vendor package (DRIVE
            Update's) is applied on, the inactive chain. A delta the installer applies
            itself is not (`source_digest`).
        """

    @abstractmethod
    def on_operation_failure(self) -> None:
        """Cleanup by boot_control implementation when OTA failed."""

    @abstractmethod
    def on_abort(self) -> None:
        """Cleanup by boot_control implementation when OTA is aborted."""

    @abstractmethod
    def store_failure_info(
        self, *, failure_type: FailureType, failure_reason: str
    ) -> None:
        """Persist the failure of the OTA operation to the current slot."""

    @abstractmethod
    def get_booted_failure_info(self) -> tuple[FailureType, str] | None:
        """Get the persisted failure info if the booted ota_status is FAILURE."""

    #
    # ------ update ------ #
    #

    @abstractmethod
    def pre_update(self, *, standby_as_ref: bool, erase_standby: bool): ...

    @abstractmethod
    def post_update(
        self,
        update_version: str,
        *,
        version_detail: VersionDetail | None = None,
        ota_config_files: OTAConfigFiles | None = None,
    ) -> None:
        """Configure the standby slot to be booted.

        Args:
            ota_config_files: the OTA config files(ecu_info.yaml, proxy_info.yaml)
                loaded from the OTA image, to install for the next boot.
        """

    @abstractmethod
    def finalizing_update(self, *, chroot: str | None = None) -> None:
        """Normally this method only reboots the device."""


#
# ------ partition-based layout ------ #
#


class PartitionInstallError(Exception):
    """The partition installer refused the payload, failed, or could not be run."""


class PartitionInstallerVerdict(PartitionInstallError):
    """The installer ran to its end and failed the operation itself, with its reason:
    what it does on a failure (an abort, a release, a rollback) has run, and what it
    leaves is what it says. Not raised for an installer that could not be run, did not
    finish in time or was killed: what that one left is not known."""


SOURCE_DIGEST_ROLE = "rootfs"
"""The partition role `PartitionInstallerProtocol.source_digest` hashes when no data
image is named: the installer is asked for no role, and answers for this one."""


@runtime_checkable
class PartitionInstallerProtocol(Protocol):
    """What writes a partition-based OTA image payload on this device.

    The implementation owns everything that touches a partition: which slot is
        standby, how a block diff is applied, what makes a boot blob and a rootfs
        blob a bootable pair, when a trial boot may be committed. otaclient asks it
        two things only: what bytes the device holds, and to install what otaclient
        has staged.
    """

    @abstractmethod
    def source_digest(self, *, size: int, data_image: str | None = None) -> str:
        """The hex sha256 of the first <size> bytes of the partition of role
            `SOURCE_DIGEST_ROLE` that the installer applies a delta from, or of the
            file the data image <data_image> is mounted from. That partition is the
            committed slot's for a partition delta and the running slot's for a
            vendor package delta.

        A delta names the bytes it applies to by digest, so this is what tells
            whether a delta fits this device, before it is downloaded.

        Raises:
            PartitionInstallError: when the device cannot answer.
        """

    @abstractmethod
    def install(
        self,
        *,
        package: Path,
        version: str,
        ecu_id: str,
        release_key: str,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        """Write the payload of the unpacked OTA image at <package> onto this device
            and arm one trial boot of it.

        The installer verifies index.jwt against its own trust anchor and every
            blob it writes against the digest the index names: otaclient's checks
            while staging are not relied on. The update is concluded by the trial
            boot otaclient reboots into afterwards, so a payload that would take
            effect without a reboot is not one this protocol describes.

        Args:
            package: the unpacked OTA image otaclient staged: index.json, index.jwt
                and the blobs this device needs.
            version: the version the installer records the payload under.
            ecu_id, release_key: which payload of a multi-ECU image is this device's.
            on_progress: called with the percent of the whole write done (every
                partition and data image together), as it is made.

        Raises:
            PartitionInstallerVerdict: when the installer refuses the payload or fails
                the write itself, with its reason; it arms nothing it did not finish.
            PartitionInstallError: when it could not be run or did not end by itself.
        """


@runtime_checkable
class PartitionLayoutBootControllerProtocol(Protocol):
    """What a boot controller of a partition-based layout provides beside
        BootControllerProtocol.

    A version 1 OTA image is applied on such a boot controller by the partition
        image updater, through the installer it provides, not file by file.
    """

    @property
    @abstractmethod
    def partition_installer(self) -> PartitionInstallerProtocol:
        """What writes the payload on this device."""

    @property
    @abstractmethod
    def payload_staging_dir(self) -> Path:
        """Where this device can hold a payload, gigabytes, until the installer has
        consumed it: on persistent storage, as the session directory is a tmpfs.

        The boot controller guarantees the directory is on a mounted filesystem
            whenever an update runs. otaclient owns what it puts there: it creates a
            subdirectory of its own (0700), stages every update under it, and removes
            anything else under that subdirectory at the start of an update.
        """


@runtime_checkable
class OverlayBootControllerProtocol(Protocol):
    """What a boot controller provides, beside BootControllerProtocol, for an
        overlay: the current slot's version records, rewritten in place, as an
        overlay is laid over the running slot without a slot switch, and the reboot
        of that same slot an overlay may end with.

    Every boot controller provides it, the file-based and the partition-based
        layouts alike: the overlay itself is laid the same way on all of them.
    """

    @abstractmethod
    def load_recorded_version(self) -> tuple[str, VersionDetail | None]:
        """The version and version detail the current slot recorded, as recorded."""

    @abstractmethod
    def restore_recorded_version(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """Record `version` and `version_detail` as the current slot's again."""

    @abstractmethod
    def on_overlay_applied(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """An overlay is in place: its release is the current slot's, SUCCESS."""

    @abstractmethod
    def store_failure_info(
        self, *, failure_type: FailureType, failure_reason: str
    ) -> None:
        """Persist a failure (and the status FAILURE) to the current slot."""

    @abstractmethod
    def standby_armed_in_this_boot(self) -> bool:
        """Whether an update staged in this boot may have armed the standby slot for
        a trial boot (a full update that failed after that): any reboot from
        now on may boot it, so no overlay is taken until one has
        happened."""

    @abstractmethod
    def reboot_current_slot(self) -> NoReturn:
        """Reboot into the slot that runs now, with no slot switch: what an overlay
            whose changed slot's `apply` is `reboot` ends with, once its SUCCESS is
            reported.

        Does not return, as `finalizing_update`: the reboot is requested and this
            process waits for the shutdown to terminate it, or exits 1 when the reboot
            cannot be requested or does not come.
        """
