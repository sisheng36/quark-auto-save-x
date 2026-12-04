"""Coordinate the transfer process and web operations during a directory move."""

import os
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Quark's Docker deployment provides flock.
    fcntl = None


class TransferOperationBusy(RuntimeError):
    pass


@contextmanager
def transfer_operation_lock(config_path, *, exclusive=False, wait=False):
    if fcntl is None:
        if exclusive:
            raise TransferOperationBusy("当前平台不支持安全的转存目录移动")
        yield
        return
    path = os.path.realpath(config_path) + ".transfer.lock"
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not wait:
        mode |= fcntl.LOCK_NB
    with open(path, "a", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream, mode)
        except BlockingIOError as error:
            message = "有转存或文件操作正在执行，请稍后再试" if exclusive else "正在整理旧媒体目录，请稍后再试"
            raise TransferOperationBusy(message) from error
        yield
