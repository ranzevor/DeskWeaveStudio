// SPDX-License-Identifier: Apache-2.0
#pragma once

#include "gesture.h"

#include <core/output.h>
#include <core/renderbackend.h>
#include <input.h>
#include <internalwindow.h>
#include <scene/item.h>
#include <scene/surfaceitem.h>
#include <scene/windowitem.h>
#include <workspace.h>

#include <QPointer>
#include <QPushButton>
#include <QWindow>
#include <memory>
#include <utility>

namespace DeskWeave
{
class PromptPresentation;
class FirstPresentedFrame final : public KWin::PresentationFeedback
{
public:
    FirstPresentedFrame(PromptPresentation *marker, uint64_t revision);
    void presented(std::chrono::nanoseconds, std::chrono::nanoseconds timestamp, KWin::PresentationMode) override;

private:
    QPointer<PromptPresentation> m_marker;
    uint64_t m_revision;
};

class PromptPresentation final : public KWin::Item
{
public:
    static std::unique_ptr<PromptPresentation> create(KWin::InternalWindow *window, KWin::LogicalOutput *output, QPushButton *button)
    {
        auto *surface = window->surfaceItem();
        auto *container = window->windowItem() ? window->windowItem()->windowContainer() : nullptr;
        if (!surface || !container || surface->parentItem() != container || !output) {
            return {};
        }
        // WindowItem requires every descendant of SurfaceItem to be another SurfaceItem.
        return std::unique_ptr<PromptPresentation>(new PromptPresentation(container, window, surface, output, button));
    }

    std::optional<InputTime> time() const
    {
        return unobscured() ? m_ready : std::nullopt;
    }

    void framePresented(uint64_t revision, std::chrono::nanoseconds timestamp)
    {
        const auto now = std::chrono::steady_clock::now().time_since_epoch();
        if (revision == m_revision && !m_ready && timestamp.count() > 0 && timestamp <= now && unobscured()) {
            m_ready = std::chrono::duration_cast<InputTime>(now);
            m_button->setEnabled(true);
        }
    }

protected:
    // The renderer omits fully clipped windows. Scene frame callbacks alone also visit occluded items.
    void preprocess() override
    {
        m_painted = unobscured();
    }

    void handleFramePainted(KWin::LogicalOutput *output, KWin::OutputFrame *frame, std::chrono::milliseconds) override
    {
        const bool painted = std::exchange(m_painted, false);
        if (output != m_output || !unobscured()) {
            invalidate();
        } else if (frame && painted && !m_ready) {
            frame->addFeedback(std::make_shared<FirstPresentedFrame>(this, m_revision));
        }
    }

private:
    PromptPresentation(KWin::Item *container, KWin::InternalWindow *window, KWin::SurfaceItem *surface,
                       KWin::LogicalOutput *output, QPushButton *button)
        : KWin::Item(container)
        , m_window(window)
        , m_surface(surface)
        , m_output(output)
        , m_button(button)
    {
        const auto reposition = [this] {
            if (m_surface && parentItem()) {
                setPosition(parentItem()->mapFromScene(m_surface->mapToScene(m_surface->boundingRect())).center());
            }
            invalidate();
        };
        connect(surface, &KWin::Item::positionChanged, this, reposition);
        connect(surface, &KWin::Item::boundingRectChanged, this, reposition);
        connect(surface, &KWin::Item::visibleChanged, this, [this] { invalidate(); });
        connect(surface, &QObject::destroyed, this, [this] { invalidate(); });
        connect(KWin::workspace(), &KWin::Workspace::stackingOrderChanged, this, [this] {
            if (!unobscured()) {
                invalidate();
            }
        });
        reposition();
        surface->scheduleRepaint(surface->boundingRect());
    }

    bool unobscured() const
    {
        if (!m_window || !m_surface || !m_output || !m_button || !isVisible() || !m_surface->isVisible()
            || !parentItem() || m_surface->parentItem() != parentItem() || m_window->surfaceItem() != m_surface
            || !m_window->readyForPainting() || m_window->isDeleted() || !m_window->handle()
            || !m_window->handle()->isExposed() || m_window->handle() != m_button->window()->windowHandle()) {
            return false;
        }
        const KWin::RectF bounds = m_surface->mapToScene(m_surface->boundingRect());
        if (bounds.isEmpty() || !m_output->geometryF().contains(bounds)
            || KWin::input()->findToplevel(m_button->mapToGlobal(m_button->rect().center())) != m_window) {
            return false;
        }
        const auto &stack = KWin::workspace()->stackingOrder();
        for (auto it = stack.crbegin(); it != stack.crend(); ++it) {
            auto *window = *it;
            if (window == m_window) {
                return true;
            }
            auto *item = window->windowItem();
            // Include click-through windows. Their input region can be empty while they cover the dialog.
            if (item && item->isVisible() && window->opacity() > 0 && window->visibleGeometry().intersects(bounds)) {
                return false;
            }
        }
        return false;
    }

    void invalidate()
    {
        ++m_revision;
        m_painted = false;
        m_ready.reset();
        if (m_button) {
            m_button->setEnabled(false);
        }
    }

    QPointer<KWin::InternalWindow> m_window;
    QPointer<KWin::SurfaceItem> m_surface;
    QPointer<KWin::LogicalOutput> m_output;
    QPointer<QPushButton> m_button;
    std::optional<InputTime> m_ready;
    uint64_t m_revision = 0;
    bool m_painted = false;
};

inline FirstPresentedFrame::FirstPresentedFrame(PromptPresentation *marker, uint64_t revision)
    : m_marker(marker)
    , m_revision(revision)
{
}

inline void FirstPresentedFrame::presented(std::chrono::nanoseconds, std::chrono::nanoseconds timestamp, KWin::PresentationMode)
{
    if (m_marker) {
        QMetaObject::invokeMethod(m_marker, [marker = m_marker, revision = m_revision, timestamp] {
            if (marker) {
                marker->framePresented(revision, timestamp);
            }
        }, Qt::QueuedConnection);
    }
}
}
