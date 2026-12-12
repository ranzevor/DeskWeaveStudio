// SPDX-License-Identifier: Apache-2.0
#include "physicalpointer.h"

#include <core/inputdevice.h>
#include <input.h>

#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QMetaProperty>
#include <QRegularExpression>
#include <QVariant>
#include <libudev.h>
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/magic.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/vfs.h>
#include <sys/xattr.h>
#include <unistd.h>

#include <memory>

namespace DeskWeave
{
namespace
{
bool localInputGroup(gid_t gid)
{
    QFile groups(QStringLiteral("/etc/group"));
    if (!groups.open(QIODevice::ReadOnly)) {
        return false;
    }
    // Event handling must not wait for a network identity service.
    const QByteArray contents = groups.read(1024 * 1024);
    if (!groups.atEnd()) {
        return false;
    }
    for (const auto &line : contents.split('\n')) {
        if (line.startsWith("input:")) {
            const auto fields = line.split(':');
            return fields.size() == 4 && fields[2] == QByteArray::number(qulonglong(gid));
        }
    }
    return false;
}

bool protectedMouseNode(udev_device *node, const QString &name)
{
    const auto *mouse = udev_device_get_property_value(node, "ID_INPUT_MOUSE");
    const char *devnode = udev_device_get_devnode(node);
    const QByteArray expected = "/dev/input/" + name.toLatin1();
    if (::geteuid() == 0 || !mouse || std::strcmp(mouse, "1") != 0 || !devnode || expected != devnode
        || udev_device_has_tag(node, "uaccess") || udev_device_get_property_value(node, "ID_INPUT_TOUCHPAD")
        || udev_device_get_property_value(node, "ID_INPUT_JOYSTICK") || udev_device_get_property_value(node, "ID_INPUT_TABLET")) {
        return false;
    }
    // Inspect the node without opening an input reader or writer.
    const int fd = ::open(devnode, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    struct stat info{};
    struct statfs mount{};
    bool protectedNode = ::fstat(fd, &info) == 0 && S_ISCHR(info.st_mode) && info.st_rdev == udev_device_get_devnum(node)
        && info.st_uid == 0 && !(info.st_mode & S_IWOTH) && ::fstatfs(fd, &mount) == 0 && mount.f_type == TMPFS_MAGIC;
    if (protectedNode && (info.st_mode & S_IWGRP) && info.st_gid != 0) {
        // Only the system input group may have delegated raw-device access.
        protectedNode = localInputGroup(info.st_gid);
    }
    if (protectedNode) {
        const QByteArray reference = "/proc/self/fd/" + QByteArray::number(fd);
        const ssize_t acl = ::getxattr(reference.constData(), "system.posix_acl_access", nullptr, 0);
        protectedNode = acl < 0 && (errno == ENODATA || errno == ENOTSUP)
            && ::syscall(SYS_faccessat2, fd, "", W_OK, AT_EACCESS | AT_EMPTY_PATH) < 0 && errno == EACCES;
    }
    ::close(fd);
    return protectedNode;
}

bool physicalUsbController(QDir parent)
{
    bool onUsbBus = false;
    while (parent.path().startsWith(QStringLiteral("/sys/devices/"))) {
        const QString subsystem = QFileInfo(parent.filePath(QStringLiteral("subsystem"))).canonicalFilePath();
        if (subsystem == QStringLiteral("/sys/bus/usb")) {
            onUsbBus = true;
        } else if (onUsbBus && subsystem == QStringLiteral("/sys/bus/pci")) {
            const QString driver = QFileInfo(parent.filePath(QStringLiteral("driver"))).canonicalFilePath();
            static const QStringList usbDrivers = {
                QStringLiteral("/sys/bus/pci/drivers/xhci_hcd"), QStringLiteral("/sys/bus/pci/drivers/ehci-pci"),
                QStringLiteral("/sys/bus/pci/drivers/ohci-pci"), QStringLiteral("/sys/bus/pci/drivers/uhci_hcd")
            };
            QFile deviceClass(parent.filePath(QStringLiteral("class")));
            return usbDrivers.contains(driver) && deviceClass.open(QIODevice::ReadOnly)
                && deviceClass.read(16).trimmed().startsWith("0x0c03");
        }
        if (!parent.cdUp()) {
            break;
        }
    }
    return false;
}
}

bool physicalUsbPointer(KWin::InputDevice *device, const QString &sessionSeat)
{
    if (!device || sessionSeat.isEmpty() || !device->inherits("KWin::LibInput::Device")
        || !KWin::input()->devices().contains(device) || !device->isEnabled() || !device->isPointer()
        || device->busType() != BUS_USB) {
        return false;
    }
    const auto *meta = device->metaObject();
    const int virtualIndex = meta->indexOfProperty("isVirtual");
    const int nameIndex = meta->indexOfProperty("sysName");
    if (virtualIndex < 0 || nameIndex < 0) {
        return false;
    }
    const auto virtualProperty = meta->property(virtualIndex);
    const auto nameProperty = meta->property(nameIndex);
    const QVariant virtualValue = virtualProperty.read(device);
    const QVariant nameValue = nameProperty.read(device);
    if (!virtualProperty.isConstant() || !nameProperty.isConstant() || virtualValue.metaType().id() != QMetaType::Bool
        || virtualValue.toBool() || nameValue.metaType().id() != QMetaType::QString) {
        return false;
    }
    const QString name = nameValue.toString();
    static const QRegularExpression eventName(QStringLiteral("^event[0-9]+$"));
    const QString path = device->sysPath();
    if (!eventName.match(name).hasMatch() || !path.startsWith(QStringLiteral("/sys/devices/"))
        || path.startsWith(QStringLiteral("/sys/devices/virtual/"))
        || QFileInfo(path).canonicalFilePath() != path || QFileInfo(path).fileName() != name
        || QFileInfo(QStringLiteral("/sys/class/input/") + name).canonicalFilePath() != path) {
        return false;
    }

    std::unique_ptr<udev, decltype(&udev_unref)> context(udev_new(), udev_unref);
    if (!context) {
        return false;
    }
    const auto bytes = QFile::encodeName(path);
    std::unique_ptr<udev_device, decltype(&udev_device_unref)> node(
        udev_device_new_from_syspath(context.get(), bytes.constData()), udev_device_unref);
    if (!node || !udev_device_get_is_initialized(node.get()) || !protectedMouseNode(node.get(), name)) {
        return false;
    }
    const char *seat = udev_device_get_property_value(node.get(), "ID_SEAT");
    return sessionSeat == QString::fromLocal8Bit(seat ? seat : "seat0")
        && physicalUsbController(QFileInfo(path).dir());
}
}
