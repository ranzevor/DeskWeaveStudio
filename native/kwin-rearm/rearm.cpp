// SPDX-License-Identifier: Apache-2.0
#include "gesture.h"
#include "physicalpointer.h"
#include "presentation.h"
#include "promptarea.h"

#include <core/inputdevice.h>
#include <core/output.h>
#include <core/session.h>
#include <input.h>
#include <input_event.h>
#include <internalwindow.h>
#include <main.h>
#include <plugin.h>
#include <pointer_input.h>
#include <wayland/clientconnection.h>
#include <wayland/display.h>
#include <wayland/surface.h>
#include <wayland_server.h>
#include <window.h>
#include <workspace.h>

#include <QDialog>
#include <QDialogButtonBox>
#include <QDir>
#include <QFile>
#include <QHash>
#include <QLabel>
#include <QPointer>
#include <QProcess>
#include <QProcessEnvironment>
#include <QPushButton>
#include <QSet>
#include <QSocketNotifier>
#include <QStandardPaths>
#include <QTimer>
#include <QVBoxLayout>
#include <QWindow>

#include <cerrno>
#include <cstddef>
#include <cstring>
#include <linux/input-event-codes.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <utility>

namespace DeskWeave
{
using namespace KWin;

namespace
{
constexpr auto denied = "ERROR RESOURCE_DENIED";
constexpr auto cancelled = "ERROR CANCELLED";
constexpr auto invalid = "ERROR INVALID_ARGUMENT";

struct Endpoint {
    QByteArray path;
    dev_t device;
    ino_t inode;

    bool current() const
    {
        struct stat entry{};
        return ::lstat(path.constData(), &entry) == 0 && S_ISSOCK(entry.st_mode) && entry.st_uid == ::getuid()
            && entry.st_dev == device && entry.st_ino == inode;
    }
};

int listenAt(const QByteArray &name)
{
    sockaddr_un address{};
    if (size_t(name.size()) + 1 > sizeof(address.sun_path)) {
        return -1;
    }
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path + 1, name.constData(), name.size());
    const int fd = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    const int passCredentials = 1;
    const socklen_t length = offsetof(sockaddr_un, sun_path) + 1 + name.size();
    if (fd >= 0 && (::setsockopt(fd, SOL_SOCKET, SO_PASSCRED, &passCredentials, sizeof(passCredentials)) < 0
                    || ::bind(fd, reinterpret_cast<const sockaddr *>(&address), length) < 0 || ::listen(fd, 16) < 0)) {
        ::close(fd);
        return -1;
    }
    return fd;
}

// A connected file descriptor can change hands. Authenticate each individual request.
bool readPacket(int fd, const ucred &peer, QByteArray &result)
{
    char payload[128];
    alignas(cmsghdr) char ancillary[CMSG_SPACE(sizeof(ucred)) + CMSG_SPACE(sizeof(int) * 8)]{};
    iovec vec{payload, sizeof(payload)};
    msghdr message{};
    message.msg_iov = &vec;
    message.msg_iovlen = 1;
    message.msg_control = ancillary;
    message.msg_controllen = sizeof(ancillary);
    const ssize_t count = ::recvmsg(fd, &message, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
    if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) {
        return true;
    }
    bool valid = count > 0 && !(message.msg_flags & (MSG_TRUNC | MSG_CTRUNC));
    bool authenticated = false;
    if (count >= 0) {
        for (auto *item = CMSG_FIRSTHDR(&message); item; item = CMSG_NXTHDR(&message, item)) {
            if (item->cmsg_level == SOL_SOCKET && item->cmsg_type == SCM_CREDENTIALS
                && item->cmsg_len == CMSG_LEN(sizeof(ucred))) {
                ucred sender{};
                std::memcpy(&sender, CMSG_DATA(item), sizeof(sender));
                valid = valid && !authenticated && sender.pid == peer.pid && sender.uid == peer.uid;
                authenticated = true;
            } else {
                valid = false;
                if (item->cmsg_level == SOL_SOCKET && item->cmsg_type == SCM_RIGHTS) {
                    const size_t n = (item->cmsg_len - CMSG_LEN(0)) / sizeof(int);
                    const auto *fds = reinterpret_cast<const int *>(CMSG_DATA(item));
                    for (size_t i = 0; i < n; ++i) {
                        ::close(fds[i]);
                    }
                }
            }
        }
    }
    if (!(valid && authenticated)) {
        return false;
    }
    result = QByteArray(payload, count);
    return true;
}
}

class Broker;
class Peer final : public QObject
{
public:
    Peer(Broker *broker, int fd, ucred credentials, Endpoint endpoint);
    ~Peer() override;
    void reply(const QByteArray &bytes);
    void reject(const QByteArray &reason);
    bool current() const;
    QRect visibleArea() const;
    LogicalOutput *output() const { return m_window ? m_window->output() : nullptr; }
    void revoke();
    bool waiting = false;

private:
    void receive();
    void bindOriginal();
    void closeConnection();
    Broker *m_broker;
    int m_fd;
    ucred m_credentials;
    Endpoint m_endpoint;
    QSocketNotifier *m_notifier;
    QTimer m_bindDeadline;
    QPointer<Window> m_window;
    QPointer<SurfaceInterface> m_surface;
    bool m_bindAttempted = false;
    bool m_confirmAttempted = false;
};

class PromptFilter final : public InputEventFilter
{
public:
    explicit PromptFilter(Broker *broker)
        : InputEventFilter(InputFilterOrder::InternalWindow)
        , m_broker(broker)
    {
    }
    bool pointerButton(PointerButtonEvent *event) override;
    bool pointerMotion(PointerMotionEvent *event) override;

private:
    Broker *m_broker;
};

class Broker final : public Plugin
{
public:
    Broker();
    ~Broker() override;
    void confirm(Peer *peer, const QByteArray &generation);
    void forget(Peer *peer);
    bool pointerButton(PointerButtonEvent *event);
    void pointerMotion(PointerMotionEvent *event);

private:
    void refreshListeners();
    void acceptPeer(int fd, const Endpoint &endpoint);
    bool hitButton(const QPointF &position) const;
    void finishSoon(const QByteArray &result);
    void finish();
    void clearPrompt();

    QHash<QByteArray, int> m_listeners;
    QSet<Peer *> m_peers;
    QPointer<Peer> m_waiter;
    std::unique_ptr<PromptFilter> m_filter;
    std::unique_ptr<PromptPresentation> m_presentation;
    QPointer<QDialog> m_dialog;
    QPointer<QPushButton> m_button;
    LeftClick m_gesture;
    QByteArray m_generation;
    QRect m_ownerArea;
    QByteArray m_result;
    QTimer m_promptTimeout;
    bool m_bareMetal = false;
};

Peer::Peer(Broker *broker, int fd, ucred credentials, Endpoint endpoint)
    : QObject(broker)
    , m_broker(broker)
    , m_fd(fd)
    , m_credentials(credentials)
    , m_endpoint(std::move(endpoint))
    , m_notifier(new QSocketNotifier(fd, QSocketNotifier::Read, this))
{
    connect(m_notifier, &QSocketNotifier::activated, this, [this] { receive(); });
    m_bindDeadline.setSingleShot(true);
    connect(&m_bindDeadline, &QTimer::timeout, this, [this] {
        receive(); // The first packet may already be pending when the timer dispatches.
        if (!m_window) {
            closeConnection();
        }
    });
    m_bindDeadline.start(std::chrono::seconds(5));
    connect(workspace(), &Workspace::windowActivated, this, [this](Window *window) {
        if (m_window && m_window != window) {
            revoke();
        }
    });
    connect(waylandServer(), &WaylandServer::lockStateChanged, this, [this] { revoke(); });
    connect(kwinApp()->session(), &Session::activeChanged, this, [this] { revoke(); });
}

Peer::~Peer()
{
    if (m_fd >= 0) {
        ::close(m_fd);
    }
}

void Peer::closeConnection()
{
    if (m_fd >= 0) {
        m_bindDeadline.stop();
        m_notifier->setEnabled(false);
        ::close(m_fd);
        m_fd = -1;
        m_broker->forget(this);
        deleteLater();
    }
}

void Peer::reply(const QByteArray &bytes)
{
    if (m_fd < 0 || ::send(m_fd, bytes.constData(), bytes.size(), MSG_DONTWAIT | MSG_NOSIGNAL) != bytes.size()) {
        closeConnection();
    }
}

bool Peer::current() const
{
    if (!m_window || !m_surface || m_fd < 0 || !m_endpoint.current() || !kwinApp()->session()->isActive()
        || waylandServer()->isScreenLocked() || workspace()->activeWindow() != m_window
        || m_window->isDeleted() || !m_window->isShown() || m_window->isMinimized() || m_window->isHidden()
        || m_window->isHiddenByShowDesktop() || !m_window->isOnCurrentDesktop() || !m_window->isOnCurrentActivity()
        || m_window->surface() != m_surface || !m_surface->isMapped()) {
        return false;
    }
    const auto *client = m_surface->client();
    return client && client->processId() == m_credentials.pid && client->userId() == m_credentials.uid;
}

QRect Peer::visibleArea() const
{
    if (!current() || !m_window->output()) {
        return {};
    }
    const auto *output = m_window->output();
    const RectF placement = workspace()->clientArea(PlacementArea, m_window, output);
    return visiblePromptArea(m_window->frameGeometry(), output->geometryF(), placement);
}

void Peer::revoke()
{
    reject(denied);
}

void Peer::reject(const QByteArray &reason)
{
    if (m_fd >= 0) {
        reply(reason);
        closeConnection();
    }
}

void Peer::bindOriginal()
{
    if (m_bindAttempted) {
        reject(invalid);
        return;
    }
    m_bindAttempted = true;
    Window *original = workspace()->activeWindow();
    if (!original || !original->inherits("KWin::XdgToplevelWindow") || original->internalId().isNull()) {
        revoke();
        return;
    }
    m_window = original;
    m_surface = original->surface();
    if (!current()) {
        revoke();
        return;
    }
    m_bindDeadline.stop();
    connect(original, &Window::frameGeometryChanged, this, [this] { revoke(); });
    connect(original, &Window::outputChanged, this, [this] { revoke(); });
    connect(original, &Window::desktopsChanged, this, [this] { revoke(); });
    connect(original, &Window::activitiesChanged, this, [this] { revoke(); });
    connect(workspace(), &Workspace::outputsChanged, this, [this] { revoke(); });
    connect(workspace(), &Workspace::currentDesktopChanged, this, [this] { revoke(); });
    connect(workspace(), &Workspace::currentActivityChanged, this, [this] { revoke(); });
    connect(original, &Window::closed, this, [this] { revoke(); });
    connect(original, &Window::surfaceChanged, this, [this] { revoke(); });
    connect(original, &Window::minimizedChanged, this, [this] { revoke(); });
    connect(original, &Window::hiddenChanged, this, [this] { revoke(); });
    connect(original, &Window::hiddenByShowDesktopChanged, this, [this] { revoke(); });
    connect(m_surface, &SurfaceInterface::unmapped, this, [this] { revoke(); });
    connect(m_surface, &SurfaceInterface::aboutToBeDestroyed, this, [this] { revoke(); });
    connect(original, &QObject::destroyed, this, [this] { revoke(); });
    reply("BOUND " + original->internalId().toString(QUuid::WithoutBraces).toLatin1());
}

void Peer::receive()
{
    QByteArray packet;
    if (!readPacket(m_fd, m_credentials, packet)) {
        closeConnection();
        return;
    }
    if (packet.isEmpty()) {
        return;
    }
    if (waiting) {
        closeConnection(); // Strict request/reply ordering; closing also dismisses this dialog.
    } else if (packet == "BIND") {
        bindOriginal();
    } else if (packet == "CHECK") {
        if (!current()) {
            revoke();
        } else {
            reply("OK");
        }
    } else if (packet.startsWith("CONFIRM ") && !m_confirmAttempted) {
        m_confirmAttempted = true;
        const QByteArray generation = packet.sliced(8);
        bool ok = false;
        const qulonglong number = generation.toULongLong(&ok);
        if (!ok || number > 9007199254740991ULL || QByteArray::number(number) != generation) {
            reject(invalid);
        } else if (!current()) {
            revoke();
        } else {
            m_broker->confirm(this, generation);
        }
    } else {
        reject(invalid);
    }
}

bool PromptFilter::pointerButton(PointerButtonEvent *event)
{
    return m_broker->pointerButton(event);
}

bool PromptFilter::pointerMotion(PointerMotionEvent *event)
{
    m_broker->pointerMotion(event);
    return false;
}

Broker::Broker()
{
    if (!waylandServer() || !kwinApp()->session() || !input() || !workspace()) {
        return;
    }
    auto *probe = new QProcess(this);
    connect(probe, qOverload<int, QProcess::ExitStatus>(&QProcess::finished), this,
            [this, probe](int code, QProcess::ExitStatus status) {
                m_bareMetal = status == QProcess::NormalExit && code == 1 && probe->readAllStandardOutput().trimmed() == "none";
                probe->deleteLater();
            });
    QProcessEnvironment systemEnvironment;
    systemEnvironment.insert(QStringLiteral("PATH"), QStringLiteral("/usr/bin:/bin"));
    systemEnvironment.insert(QStringLiteral("LANG"), QStringLiteral("C"));
    probe->setProcessEnvironment(systemEnvironment);
    probe->start(QStringLiteral("/usr/bin/systemd-detect-virt"), QStringList{});
    connect(waylandServer()->display(), &KWin::Display::socketNamesChanged, this, [this] { refreshListeners(); });
    refreshListeners();
    m_promptTimeout.setSingleShot(true);
    m_promptTimeout.setInterval(300000);
    connect(&m_promptTimeout, &QTimer::timeout, this, [this] { finishSoon(cancelled); });
    connect(input(), &InputRedirection::deviceRemoved, this, [this] {
        if (m_waiter) {
            m_gesture.leave();
        }
    });
}

Broker::~Broker()
{
    for (auto *peer : std::as_const(m_peers)) {
        peer->waiting = false;
    }
    clearPrompt();
    for (const int fd : std::as_const(m_listeners)) {
        ::close(fd);
    }
}

void Broker::refreshListeners()
{
    const QString runtime = QStandardPaths::writableLocation(QStandardPaths::RuntimeLocation);
    for (const QString &name : waylandServer()->display()->socketNames()) {
        if (!QDir::isAbsolutePath(name) && runtime.isEmpty()) {
            continue;
        }
        const QByteArray path = QFile::encodeName(QDir(runtime).absoluteFilePath(name));
        struct stat entry{};
        if (::lstat(path.constData(), &entry) != 0 || !S_ISSOCK(entry.st_mode) || entry.st_uid != ::getuid()) {
            continue;
        }
        const QByteArray key = "deskweave.kwin.rearm.v1." + QByteArray::number(qulonglong(entry.st_dev))
            + '.' + QByteArray::number(qulonglong(entry.st_ino));
        if (m_listeners.contains(key)) {
            continue;
        }
        const int fd = listenAt(key);
        if (fd < 0) {
            continue;
        }
        m_listeners.insert(key, fd);
        const Endpoint endpoint{path, entry.st_dev, entry.st_ino};
        auto *notifier = new QSocketNotifier(fd, QSocketNotifier::Read, this);
        connect(notifier, &QSocketNotifier::activated, this, [this, fd, endpoint] { acceptPeer(fd, endpoint); });
    }
}

void Broker::acceptPeer(int fd, const Endpoint &endpoint)
{
    const int connected = ::accept4(fd, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
    if (connected < 0) {
        return;
    }
    ucred peer{};
    socklen_t size = sizeof(peer);
    const int passCredentials = 1;
    if (!endpoint.current() || m_peers.size() >= 32
        || ::getsockopt(connected, SOL_SOCKET, SO_PEERCRED, &peer, &size) < 0 || size != sizeof(peer)
        || peer.pid <= 0 || peer.uid != ::getuid()
        || ::setsockopt(connected, SOL_SOCKET, SO_PASSCRED, &passCredentials, sizeof(passCredentials)) < 0) {
        ::close(connected);
        return;
    }
    auto *connection = new Peer(this, connected, peer, endpoint);
    m_peers.insert(connection);
}

void Broker::confirm(Peer *peer, const QByteArray &generation)
{
    if (m_waiter) {
        peer->reject(denied);
        return;
    }
    m_waiter = peer;
    peer->waiting = true;
    m_generation = generation;
    m_ownerArea = peer->visibleArea();
    // InternalWindow honors application coordinates with BypassWindowManagerHint.
    auto *dialog = new QDialog(nullptr, Qt::Dialog | Qt::BypassWindowManagerHint | Qt::FramelessWindowHint | Qt::WindowStaysOnTopHint);
    m_dialog = dialog;
    dialog->setAttribute(Qt::WA_QuitOnClose, false);
    dialog->setWindowTitle(QStringLiteral("DeskWeaveStudio · 解除急停"));
    auto *layout = new QVBoxLayout(dialog);
    auto *title = new QLabel(dialog->windowTitle(), dialog);
    title->setTextFormat(Qt::PlainText);
    layout->addWidget(title);
    auto *message = new QLabel(QStringLiteral("解除第 %1 次急停后，Agent 可以接受新的桌面操作。").arg(QString::fromLatin1(generation)), dialog);
    message->setTextFormat(Qt::PlainText);
    message->setWordWrap(true);
    layout->addWidget(message);
    auto *buttons = new QDialogButtonBox(dialog);
    m_button = buttons->addButton(QStringLiteral("解除急停"), QDialogButtonBox::AcceptRole);
    auto *cancel = buttons->addButton(QStringLiteral("取消"), QDialogButtonBox::RejectRole);
    m_button->setAutoDefault(false);
    m_button->setEnabled(false);
    cancel->setDefault(true);
    cancel->setFocus();
    layout->addWidget(buttons);
    connect(cancel, &QPushButton::clicked, dialog, &QDialog::reject);
    connect(dialog, &QDialog::rejected, this, [this, dialog] {
        if (m_dialog == dialog) {
            finishSoon(cancelled);
        }
    });
    // Accessibility actions, keyboard activation and touchscreen synthesis cannot attest a mouse.
    connect(m_button, &QPushButton::clicked, this, [this, dialog] {
        if (m_dialog == dialog) {
            finishSoon(denied);
        }
    });
    const QSize size = dialog->sizeHint().boundedTo(m_ownerArea.size());
    if (m_ownerArea.isEmpty() || size.width() < dialog->minimumSizeHint().width()
        || size.height() < qMax(dialog->minimumSizeHint().height(), layout->heightForWidth(size.width()))) {
        finishSoon(denied);
        return;
    }
    dialog->setFixedSize(size);
    const QPoint offset((m_ownerArea.width() - size.width()) / 2, (m_ownerArea.height() - size.height()) / 2);
    dialog->move(m_ownerArea.topLeft() + offset);
    m_filter = std::make_unique<PromptFilter>(this);
    input()->installInputEventFilter(m_filter.get());
    connect(workspace(), &Workspace::windowAdded, dialog, [this, dialog](Window *window) {
        auto *internal = qobject_cast<InternalWindow *>(window);
        if (m_dialog == dialog && m_waiter && m_waiter->current() && !m_presentation && internal
            && internal->handle() == dialog->windowHandle() && internal->surfaceItem()) {
            m_presentation = PromptPresentation::create(internal, m_waiter->output(), m_button);
        }
    });
    m_promptTimeout.start();
    dialog->show();
}

bool Broker::hitButton(const QPointF &position) const
{
    if (!m_dialog || !m_button || !m_dialog->isVisible() || !m_button->isVisible() || !m_button->isEnabled()) {
        return false;
    }
    QWindow *handle = m_dialog->windowHandle();
    Window *focus = input()->pointer()->focus();
    auto *target = qobject_cast<InternalWindow *>(focus);
    return handle && handle->isExposed() && target && target->handle() == handle && m_waiter
        && m_ownerArea == m_waiter->visibleArea() && m_ownerArea.contains(handle->geometry())
        && input()->findToplevel(position) == target && QRectF(m_button->rect()).contains(m_button->mapFromGlobal(position));
}

bool Broker::pointerButton(PointerButtonEvent *event)
{
    if (!m_waiter || !m_result.isEmpty() || event->button != Qt::LeftButton) {
        return false;
    }
    const bool hit = hitButton(event->position);
    const bool pressed = event->state == PointerButtonState::Pressed;
    if (!m_waiter->current()) {
        finishSoon(denied);
        return hit;
    }
    const bool eligible = hit && event->nativeButton == BTN_LEFT && m_bareMetal
        && kwinApp()->session()->inherits("KWin::LogindSession") && physicalUsbPointer(event->device, kwinApp()->session()->seat());
    const auto now = std::chrono::duration_cast<InputTime>(std::chrono::steady_clock::now().time_since_epoch());
    const auto result = m_gesture.button(event->device, pressed, hit, eligible, event->timestamp,
                                         m_presentation ? m_presentation->time() : std::nullopt, now);
    m_button->setDown(result == GestureResult::Pending && pressed && hit);
    if (result == GestureResult::Confirmed) {
        finishSoon("CONFIRMED " + m_generation);
    } else if (result == GestureResult::Denied) {
        finishSoon(denied);
    }
    return hit;
}

void Broker::pointerMotion(PointerMotionEvent *event)
{
    if (m_waiter && (event->warp || !hitButton(event->position))) {
        m_gesture.leave();
        m_button->setDown(false);
    }
}

void Broker::forget(Peer *peer)
{
    if (m_waiter == peer) {
        finishSoon(cancelled);
    }
    m_peers.remove(peer);
}

void Broker::finishSoon(const QByteArray &result)
{
    if (!m_waiter || !m_dialog) {
        return;
    }
    if (!m_result.isEmpty()) {
        if (!result.startsWith("CONFIRMED ")) {
            m_result = result;
        }
        return;
    }
    m_result = result;
    QTimer::singleShot(0, this, [this] { finish(); });
}

void Broker::finish()
{
    QPointer<Peer> owner = m_waiter;
    const QByteArray result = owner && owner->current() && m_ownerArea == owner->visibleArea() ? m_result : QByteArray(denied);
    clearPrompt();
    if (owner) {
        owner->waiting = false;
        if (result.startsWith("CONFIRMED ")) {
            owner->reply(result);
        } else {
            owner->reject(result);
        }
    }
}

void Broker::clearPrompt()
{
    m_promptTimeout.stop();
    m_filter.reset();
    m_presentation.reset();
    m_gesture.leave();
    m_generation.clear();
    m_ownerArea = {};
    m_result.clear();
    m_waiter.clear();
    if (m_dialog) {
        m_dialog->hide();
        m_dialog->deleteLater();
        m_dialog.clear();
    }
    m_button.clear();
}
}

class RearmFactory : public KWin::PluginFactory
{
    Q_OBJECT
    Q_PLUGIN_METADATA(IID PluginFactory_iid FILE "metadata.json")
    Q_INTERFACES(KWin::PluginFactory)
public:
    std::unique_ptr<KWin::Plugin> create() const override
    {
        return std::make_unique<DeskWeave::Broker>();
    }
};

#include "rearm.moc"
