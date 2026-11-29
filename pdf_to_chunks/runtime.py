"""运行期间的信号处理和控制台日志。"""

import signal

_stop_flag = None


def set_stop_flag(stop_flag):
    global _stop_flag
    _stop_flag = stop_flag


def register_stop_handlers():
    return {
        signum: signal.signal(signum, _handle_stop)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }


def restore_stop_handlers(handlers):
    for signum, handler in handlers.items():
        signal.signal(signum, handler)


def _handle_stop(_signum, _frame):
    _stop_flag.value = True


def is_exit_signaled() -> bool:
    return _stop_flag is not None and bool(_stop_flag.value)


def safe_print(*args):
    print(*args, flush=True)
