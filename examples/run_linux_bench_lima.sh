#!/usr/bin/env bash
set -euo pipefail

# Helper script to run Experiment 4B inside a disposable Linux VM (Lima/OrbStack)
# with a loopback Btrfs image and ext4 directory.

IMG="${TMPDIR:-/tmp}/cowtx-btrfs.img"
MNT="${TMPDIR:-/tmp}/cowtx-btrfs-mnt"
EXT4_DIR="${TMPDIR:-/tmp}/cowtx-ext4-bench"

echo "==> Creating 2G loopback Btrfs image at $IMG"
truncate -s 2G "$IMG"
mkfs.btrfs -f "$IMG"
mkdir -p "$MNT" "$EXT4_DIR"
sudo mount -o loop "$IMG" "$MNT"
sudo chown "$USER:$USER" "$MNT"

trap 'sudo umount "$MNT" || true; rm -rf "$IMG" "$MNT" "$EXT4_DIR"' EXIT

echo "==> Running Btrfs cp --reflink=always benchmark"
uv run python examples/bench_linux_backends.py --work-dir "$MNT" --mode btrfs --agents 4

echo "==> Running ext4 rootless OverlayFS benchmark"
uv run python examples/bench_linux_backends.py --work-dir "$EXT4_DIR" --mode overlayfs --agents 4
