#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Stage the private overlay alias and absent-volume RAM fallback for WR3600."""
from pathlib import Path
import hashlib
import shutil
import sys

root = Path(sys.argv[1])
restore = sys.argv[2:] == ['--restore']
recipe = root / 'package/system/fstools/Makefile'
baselines = {
    '49df81bceddcbed4ace6893ce8fb9c091dcfda8d44d5f236c5d88340164b682d',
    '0323d0b0435a81024c1bd58c55eca12e72fe14c57d41b60a129993c334b1aeda',
}
original = recipe.read_text()
apk_recipe = 'PKG_SOURCE_VERSION:=16718b6e3c0fc7db7be6ae5848db0eae88ac8a8b\n' in original
release = 'PKG_RELEASE:=2\n' if apk_recipe else 'PKG_RELEASE:=1.cudy2\n'
edits = [
    ('PKG_RELEASE:=1\n', release),
    ('PKG_CONFIG_DEPENDS := CONFIG_NAND_SUPPORT CONFIG_FSTOOLS_UBIFS_EXTROOT\n',
     'PKG_CONFIG_DEPENDS := CONFIG_NAND_SUPPORT CONFIG_FSTOOLS_UBIFS_EXTROOT CONFIG_TARGET_bcm6764\n'),
    ('include $(INCLUDE_DIR)/cmake.mk\n',
     '# Preserve the WR3600 factory overlay in both boot and reset paths.\n'
     'TARGET_CFLAGS += $(if $(CONFIG_TARGET_bcm6764),-DCUDY_WR3600_PRIVATE_OVERLAY)\n'
     'include $(INCLUDE_DIR)/cmake.mk\n'),
]
source = original
if 'CUDY_WR3600_PRIVATE_OVERLAY' in source:
    # Upgrade the previous exact owned recipe; baseline verification below
    # still rejects unrelated changes before writing either recipe or patch.
    source = source.replace('PKG_RELEASE:=1.cudy1\n', release).replace('PKG_RELEASE:=1.cudy2\n', release)
    restored = source
    for before, after in reversed(edits):
        assert restored.count(after) == 1, 'fstools recipe patch drift'
        restored = restored.replace(after, before)
    assert hashlib.sha256(restored.encode()).hexdigest() in baselines
    if restore:
        source = restored
else:
    assert hashlib.sha256(source.encode()).hexdigest() in baselines, 'Pinned fstools recipe changed'
    if not restore:
        for before, after in edits:
            assert source.count(before) == 1
            source = source.replace(before, after)
owned = Path(__file__).resolve().parents[1] / 'kernel/independent/openwrt/fstools/999-cudy-private-overlay.patch'
destination = root / 'package/system/fstools/patches' / owned.name
if destination.exists():
    previous_owned = '273508d1ec2ecf448e5d78f82ab9980923dc44791e9911d655fc641e42d0e929'
    assert destination.read_bytes() == owned.read_bytes() or hashlib.sha256(destination.read_bytes()).hexdigest() == previous_owned, 'Existing overlay patch differs'
if source != original:
    recipe.write_text(source)
if restore:
    destination.unlink(missing_ok=True)
    sys.exit(0)
destination.parent.mkdir(exist_ok=True)
if not destination.exists() or destination.read_bytes() != owned.read_bytes():
    shutil.copyfile(owned, destination)
print('Staged target-scoped private overlay alias and missing-volume RAM fallback; upstream revision unchanged.')
