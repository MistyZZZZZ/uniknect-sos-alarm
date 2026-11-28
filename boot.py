# boot.py —— 上电自启动（不需要打开 Thonny）
# 放到板子的 /flash/boot.py，替换掉原来的 boot.py
#
# MicroPython 上电顺序：boot.py → main.py
# main.py 末尾已经调用了 main()，会自动进入主循环
# 所以这里只要不卡住、不进 REPL，板子就会自己跑起来

import gc

# 上电先回收一次内存，给语音录音的大缓冲腾空间
gc.collect()

print("[BOOT] 上电完成，自动启动 main.py（无需 Thonny）")