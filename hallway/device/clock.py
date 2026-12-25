"""Waiting for a time of day.

That is not the same as waiting for some seconds. While a phone sleeps, the
seconds of a program do not pass: whoever waits for eight hours may wait for a
whole day. So the clock on the wall has to be asked. Linux can do that, and wakes
the program as soon as the phone is awake again. It does not wake the phone.
"""

from __future__ import annotations

import os
import threading
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.cancel import CancelToken

#: How often to look at the clock where the system cannot do it for us.
LOOK_SECONDS = 60.0
#: From <sys/timerfd.h>: the time is one of the clock, and not from now on.
_ABSOLUTE = 1
#: Wakes us as well when the clock was set, or when the phone was asleep.
_CANCEL_ON_SET = 2


def sleep_until(moment: float, cancel: CancelToken) -> None:
    """Sleep until ``time.time()`` has reached ``moment``, or until cancelled.

    It may also return too soon, because somebody can set the clock in the
    meantime. So have a look at it, and maybe do it again.
    """
    left = moment - time.time()
    if left > 0 and not cancel.cancelled and not _sleep(moment, cancel):
        cancel.wait(min(left, LOOK_SECONDS))


def _sleep(moment: float, cancel: CancelToken) -> bool:
    """The same with a timer of Linux. Returns False if there is none."""
    system: Any = os
    if not hasattr(system, "timerfd_create"):  # Python has it since 3.13
        return False
    try:
        timer = system.timerfd_create(time.CLOCK_REALTIME, flags=system.TFD_CLOEXEC)
    except OSError:
        return False
    lock = threading.Lock()
    is_open = True

    def wake() -> None:
        with lock:
            if is_open:
                system.timerfd_settime(timer, initial=1e-6)

    try:
        system.timerfd_settime(timer, flags=_ABSOLUTE | _CANCEL_ON_SET, initial=moment)
        forget = cancel.on_cancel(wake)
        try:
            os.read(timer, 8)
        finally:
            forget()
    except OSError:
        pass  # this is how it says that the clock has made a jump
    finally:
        with lock:
            is_open = False
            os.close(timer)
    return True
