// SPDX-License-Identifier: Apache-2.0
#include "gesture.h"

#include <cstdlib>

using namespace DeskWeave;
using namespace std::chrono_literals;

static void check(bool passed)
{
    if (!passed) {
        std::abort();
    }
}

int main()
{
    int first = 0;
    int second = 0;
    LeftClick click;
    auto button = [&](const void *device, bool pressed, bool inside, bool eligible) {
        return click.button(device, pressed, inside, eligible, pressed ? 11us : 12us, 10us, 20us);
    };
    check(button(&first, false, true, true) == GestureResult::Denied);
    check(button(&first, true, true, true) == GestureResult::Pending);
    check(button(&first, false, true, true) == GestureResult::Confirmed);
    check(button(&first, false, true, true) == GestureResult::Denied);
    check(button(nullptr, true, true, true) == GestureResult::Denied);
    check(button(&first, true, true, false) == GestureResult::Denied);
    check(button(&first, true, true, true) == GestureResult::Pending);
    check(button(&second, false, true, true) == GestureResult::Denied);
    check(button(&first, true, true, true) == GestureResult::Pending);
    click.leave();
    check(button(&first, false, true, true) == GestureResult::Denied);
    check(button(&first, true, false, true) == GestureResult::Pending);
    check(button(&first, false, true, true) == GestureResult::Denied);
    check(button(&first, true, true, true) == GestureResult::Pending);
    check(button(&first, false, true, false) == GestureResult::Denied);
    check(button(&first, true, true, true) == GestureResult::Pending);
    check(button(&first, true, true, true) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 11us, std::nullopt, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 9us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 10us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, false, true, true, 13us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 14us, 10us, 20us) == GestureResult::Pending);
    check(click.button(&first, false, true, true, 13us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 21us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 14us, 10us, 20us) == GestureResult::Pending);
    check(click.button(&first, false, true, true, 9us, 10us, 20us) == GestureResult::Denied);
    check(click.button(&first, true, true, true, 14us, 10us, 20us) == GestureResult::Pending);
    check(click.button(&first, false, true, true, 15us, 10us, 20us) == GestureResult::Confirmed);
    check(click.button(&first, true, true, true, 14us, 10us, 20us) == GestureResult::Pending);
    check(click.button(&first, false, true, true, 18us, 16us, 20us) == GestureResult::Denied);
    return 0;
}
