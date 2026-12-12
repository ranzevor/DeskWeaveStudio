// SPDX-License-Identifier: Apache-2.0
#pragma once

namespace KWin { class InputDevice; }
class QString;

namespace DeskWeave
{
bool physicalUsbPointer(KWin::InputDevice *device, const QString &sessionSeat);
}
