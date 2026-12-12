// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <QRectF>
#include <QtMath>

namespace DeskWeave
{
inline QRect visiblePromptArea(const QRectF &window, const QRectF &output, const QRectF &placement)
{
    const QRectF visible = window.intersected(output).intersected(placement);
    if (visible.isEmpty()) {
        return {};
    }
    const int left = qCeil(visible.left());
    const int top = qCeil(visible.top());
    return QRect(left, top, qFloor(visible.right()) - left, qFloor(visible.bottom()) - top);
}
}
