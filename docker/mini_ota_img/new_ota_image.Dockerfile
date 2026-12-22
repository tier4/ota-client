ARG SYS_IMG=ghcr.io/tier4/ota-client/sys_img_for_test:ubuntu_22.04
ARG UBUNTU_BASE=ubuntu:22.04

#
# ------ stage 1: prepare base image ------ #
#

FROM ${SYS_IMG} AS sys_img


#
# ------ stage 2: build new OTA image ------ #
#

FROM ${UBUNTU_BASE} AS ota_img_builder

# ota-image-builder v0.3.2 x86_64, downloaded into docker/mini_ota_img/ before the build (see README.md)
ARG OTA_IMAGE_BUILDER_SHA256="30ada4217f9b3156fa95d64e91120e031e77222c0e4f665f05f6f078e2163607"

SHELL ["/bin/bash", "-c"]
ENV DEBIAN_FRONTEND=noninteractive

ENV OTA_IMAGE_SERVER_ROOT="/ota-image"
ENV ROOTFS="/rootfs"
ENV CERTS_DIR="/certs"
ENV BUILD_ROOT="/tmp/build_root"

COPY --chmod=755 ./docker/mini_ota_img/keys/gen_certs.sh ${CERTS_DIR}/gen_certs.sh
COPY ./docker/mini_ota_img/ota_image_builder ${BUILD_ROOT}
COPY --chmod=755 ./docker/mini_ota_img/ota-image-builder-x86_64 ${BUILD_ROOT}/ota-image-builder

WORKDIR ${BUILD_ROOT}

RUN --mount=type=bind,source=/,target=/rootfs,from=sys_img,rw \
    set -eux; \
    apt-get update -qq; \
    apt-get install -y -qq --no-install-recommends \
        openssl; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    echo "${OTA_IMAGE_BUILDER_SHA256}  ${BUILD_ROOT}/ota-image-builder" | sha256sum -c -; \
    # --- generate certs --- #
    pushd ${CERTS_DIR}; \
    bash ${CERTS_DIR}/gen_certs.sh; \
    popd; \
    # --- start to build the OTA image --- #
    mkdir -p ${OTA_IMAGE_SERVER_ROOT}; \
    ./ota-image-builder -d init \
        --annotations-file full_annotations.yaml \
        ${OTA_IMAGE_SERVER_ROOT}; \
    ./ota-image-builder -d add-image \
        --annotations-file full_annotations.yaml \
        --release-key dev \
        --sys-config "autoware:sys_config.yaml" \
        --rootfs ${ROOTFS} \
        ${OTA_IMAGE_SERVER_ROOT}; \
    ./ota-image-builder -d add-image \
        --annotations-file full_annotations.yaml \
        --release-key prd \
        --sys-config "autoware:sys_config.yaml" \
        --rootfs ${ROOTFS}/var \
        ${OTA_IMAGE_SERVER_ROOT}; \
    ./ota-image-builder -d finalize ${OTA_IMAGE_SERVER_ROOT}; \
    ./ota-image-builder -d sign \
        --sign-cert ${CERTS_DIR}/sign.pem \
        --sign-key ${CERTS_DIR}/sign.key \
        --ca-cert ${CERTS_DIR}/test.interm.pem \
        ${OTA_IMAGE_SERVER_ROOT}; \
    # --- clean up --- #
    # although the keys are only for tests, and only used for
    #   this test OTA image, still clean it up.
    rm -rf ${CERTS_DIR}/*.key

#
# ------ stage 4: output OTA image ------ #
#

# NOTE: use busybox so that the overall image size will not increase much,
#       while enable us to examine the built OTA image.

FROM ${UBUNTU_BASE}

ARG SYS_IMG

LABEL org.opencontainers.image.description=\
"A mini OTA image v1 OTA image for OTAClient test, based on system image ${SYS_IMG}"

COPY --from=ota_img_builder /ota-image /ota-image
COPY --from=ota_img_builder /certs /certs
