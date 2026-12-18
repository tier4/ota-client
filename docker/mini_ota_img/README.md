# Mini OTA image for deterministic OTAClient test

Repo: [ota_img_for_test](https://github.com/tier4/ota-client/pkgs/container/ota-client%2Fota_img_for_test)

Old OTA image: `ghcr.io/tier4/ota-client/ota_img_for_test:ubuntu_22.04`
New OTA image: `ghcr.io/tier4/ota-client/ota_img_for_test:ubuntu_22.04-ota_image_v1`

## Build OTA image

The build uses ota-image-builder v0.3.2. Download it first; `gh` works after ota-image-builder becomes private, as long as you can read it:

```bash
# at the root of this repo
gh release download v0.3.2 --repo tier4/ota-image-builder \
    --pattern ota-image-builder-x86_64 --dir docker/mini_ota_img
```

The Dockerfile checks the binary against the sha256 it pins (`OTA_IMAGE_BUILDER_SHA256`).

```bash
# at the root of this repo
sudo docker build \
    -f docker/mini_ota_img/new_ota_image.Dockerfile -t ghcr.io/tier4/ota-client/ota_img_for_test:ubuntu_22.04-ota_image_v1 .
```
