// SPDX-License-Identifier: Apache-2.0
#include "gesture.h"

#include <cstdlib>

using namespace DeskWeave;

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
    check(click.button(&first, false, true, true) == GestureResult::Denied);
    check(click.button(&first, true, true, true) == GestureResult::Pending);
    check(click.button(&first, false, true, true) == GestureResult::Confirmed);
    check(click.button(&first, false, true, true) == GestureResult::Denied);
    check(click.button(nullptr, true, true, true) == GestureResult::Denied);
    check(click.button(&first, true, true, false) == GestureResult::Denied);
    check(click.button(&first, true, true, true) == GestureResult::Pending);
    check(click.button(&second, false, true, true) == GestureResult::Denied);
    check(click.button(&first, true, true, true) == GestureResult::Pending);
    click.leave();
    check(click.button(&first, false, true, true) == GestureResult::Denied);
    check(click.button(&first, true, false, true) == GestureResult::Pending);
    check(click.button(&first, false, true, true) == GestureResult::Denied);
    check(click.button(&first, true, true, true) == GestureResult::Pending);
    check(click.button(&first, false, true, false) == GestureResult::Denied);
    check(click.button(&first, true, true, true) == GestureResult::Pending);
    check(click.button(&first, true, true, true) == GestureResult::Denied);
    return 0;
}
