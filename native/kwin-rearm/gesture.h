// SPDX-License-Identifier: Apache-2.0
#pragma once

namespace DeskWeave
{
enum class GestureResult { Pending, Confirmed, Denied };

// A release can complete only the press from this dialog and this device.
class LeftClick
{
public:
    GestureResult button(const void *device, bool pressed, bool inside, bool eligible)
    {
        if (pressed) {
            if (m_pressed || (inside && (!device || !eligible))) {
                m_pressed = nullptr;
                return GestureResult::Denied;
            }
            m_pressed = inside ? device : nullptr;
            return GestureResult::Pending;
        }

        const auto original = m_pressed;
        m_pressed = nullptr;
        if (!inside) {
            return GestureResult::Pending;
        }
        return device && eligible && device == original ? GestureResult::Confirmed : GestureResult::Denied;
    }

    void leave()
    {
        m_pressed = nullptr;
    }

private:
    const void *m_pressed = nullptr;
};
}
