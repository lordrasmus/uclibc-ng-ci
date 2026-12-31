"""Was ein Lauf für andere ablegt: das Devel-Package für uc_devel und das Rootfs,
wie es das Target braucht, für die Webseite."""


def pack_name(target):
    return f"devel_pack_{target}.tar"


def boot_name(target, c):
    """Das Rootfs so, wie das Target es braucht: als Platte, als initrd oder schon
    im Kernel-Image. Dieselbe Regel steht in web/index.html."""
    if "rootfs.ext2" in c["qemu_cmd"]:
        return f"rootfs-{target}.ext2.xz"
    if "rootfs.img" in c["qemu_cmd"]:
        return f"rootfs-{target}.img.xz"
    return f"kernel-{target}.img.xz"
