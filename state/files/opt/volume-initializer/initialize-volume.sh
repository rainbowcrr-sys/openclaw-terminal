#!/usr/bin/env bash
set -Eeuo pipefail

IMDS_TOKEN=$(curl -fsS --connect-timeout 2 --max-time 5 -X PUT http://169.254.169.254/latest/api/token \
    -H "X-aws-ec2-metadata-token-ttl-seconds: 21600" || true)
if [[ -z "$IMDS_TOKEN" ]]; then
    exit 0
fi
INITIALIZE_VOLUME=$(curl -fs \
    -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" \
    http://169.254.169.254/latest/meta-data/tags/instance/hosted_compute.initialize_volume || true)

if [[ "$INITIALIZE_VOLUME" != "true" ]]; then
    exit 0
fi

ROOT_DEVICE=$(readlink -f "$(findmnt -no SOURCE /)")

echo "Root fs mounted on $ROOT_DEVICE..."

if [[ ${ROOT_DEVICE##*/} == dm-* ]]; then
    ORIGIN=$(sudo dmsetup table "$ROOT_DEVICE" | awk '$3 == "snapshot" {print $4; exit}')
    ROOT_DEVICE="/dev/$(sed -n 's/^DEVNAME=//p' "/sys/dev/block/$ORIGIN/uevent")"
fi

echo "Initializing $ROOT_DEVICE volume..."

sudo fio --filename="$ROOT_DEVICE" --rw=read --bs=1M --iodepth=32 --ioengine=libaio --direct=1 --name=volume-initialize --eta=always --eta-newline=10s

echo "Volume initialization completed successfully."
