"""Excel / WPS COM 清理收尾。

只装 WPS 的机器上，``Excel.Application`` 是 WPS 注册的 COM 服务。该服务在
``Quit()`` 之后会立刻断开，此时释放最后一个 Python 代理会抛
``0x80010108``（RPC_E_DISCONNECTED）。这一步发生在写回已经落盘成功之后的
清理阶段，一旦冒泡就会把成功判成失败，在 pytest 里还会打印成
``Windows fatal exception``。

处理原则：
1. 仍然正常释放代理，把 COM apartment 干净还给系统（否则后续在同一线程
   DispatchEx 可能踩到已断开的代理，表现为 access violation）；
2. 释放确实失败时只吞掉异常，并把代理留在一个模块级列表里保住引用，
   让解释器不再对它做第二次 Release。
"""

from __future__ import annotations

import gc
import threading

# 释放失败的代理在这里养老：一旦还给它，就不再主动清空。
_BROKEN_PROXIES: list[object] = []
_LOCK = threading.Lock()


def release_com_app(app):
    """Quit 并在受控点释放应用代理；断开异常吞掉，不冒泡成业务失败。"""
    if app is None:
        return
    try:
        app.Quit()
    except Exception:
        pass
    # 在受控点触发释放：引用计数归零发生在这里，异常也只在这里。
    sink = [app]
    try:
        sink.clear()
    except Exception:
        # 释放失败：保住唯一引用，避免帧退出或 GC 时再次 Release 造成进程级崩溃。
        try:
            if sink:
                with _LOCK:
                    _BROKEN_PROXIES.append(sink[0])
        except Exception:
            pass


def safe_gc_collect():
    """gc.collect() 可能顺带触发代理释放，异常不能冒泡成业务失败。"""
    try:
        gc.collect()
    except Exception:
        pass


def safe_uninitialize(pythoncom):
    """CoUninitialize 在代理已断开时也可能报错，吞掉即可。"""
    try:
        pythoncom.CoUninitialize()
    except Exception:
        pass
