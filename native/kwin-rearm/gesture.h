// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <chrono>
#include <optional>

namespace DeskWeave
{
using InputTime = std::chrono::microseconds;

enum class GestureResult { Pending, Confirmed, Denied };

// A release can complete only the press from this dialog and this device.
class LeftClick
{
public:
    GestureResult button(const void *device, bool pressed, bool inside, bool eligible, InputTime timestamp,
                         std::optional<InputTime> presented, InputTime now)
    {
        if (inside && (!presented || timestamp <= *presented || timestamp > now)) {
            leave();
            return GestureResult::Denied;
        }
        if (pressed) {
            if (m_pressed || (inside && (!device || !eligible))) {
                m_pressed = nullptr;
                return GestureResult::Denied;
            }
            m_pressed = inside ? device : nullptr;
            m_pressedAt = timestamp;
            return GestureResult::Pending;
        }

        const auto original = m_pressed;
        m_pressed = nullptr;
        if (!inside) {
            return GestureResult::Pending;
        }
        return device && eligible && device == original && m_pressedAt > *presented && timestamp >= m_pressedAt ? GestureResult::Confirmed : GestureResult::Denied;
    }

    void leave()
    {
        m_pressed = nullptr;
    }

private:
    const void *m_pressed = nullptr;
    InputTime m_pressedAt{};
};
}
