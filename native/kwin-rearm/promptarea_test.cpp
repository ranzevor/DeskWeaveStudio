// SPDX-License-Identifier: Apache-2.0
#include "promptarea.h"

#include <cstdlib>

int main()
{
    // The upper-right section of the bounding desktop is a gap above the right output.
    const QRectF left(0, 0, 1280, 960);
    const QRectF right(1280, 640, 1024, 768);
    const QRectF desktop = left.united(right);
    const QRectF owner(1180.25, 450.5, 660, 725);
    const QRectF workOnRight(1280, 688, 1024, 720); // A top panel occupies the first 48 pixels.
    const QRect onRight = DeskWeave::visiblePromptArea(owner, right, workOnRight);
    if (owner.intersected(desktop) == QRectF(onRight) || onRight != QRect(1280, 688, 560, 487)) {
        return EXIT_FAILURE;
    }
    const QRect onLeft = DeskWeave::visiblePromptArea(owner, left, left);
    if (onLeft != QRect(1181, 451, 99, 509)) {
        return EXIT_FAILURE;
    }
    // Even an oversized reported work area cannot authorize an invisible part of the output.
    if (DeskWeave::visiblePromptArea(owner, right, desktop) != QRect(1280, 640, 560, 535)
        || !DeskWeave::visiblePromptArea(QRectF(1300, 100, 200, 160), right, desktop).isEmpty()) {
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
