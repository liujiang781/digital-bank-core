# 隔离五服务业务与并发证据

日期2026年11月29日；真实用户/账户/风险/交易/网关五进程，私有H2 TCP、当前22表兼容转换。脚本scripts/verify-exp4-isolated.py由原有Maven测试XML取得classpath，不读取部署凭据，不接现有MySQL，结束后关闭自身子进程。

isolated-results.json是1秒请求间隔的正式复测，10不同身份、10独立账户、60秒预热/120秒测量；isolated-requests.csv保留预热和测量全部逐请求数据。存取转、幂等、双边资金/流水和每个性能账户余额均自动断言，脚本失败返回非零。

stress-first-failure.json与stress-diagnostic.txt保留0.05秒间隔的首轮失败摘要和临时端口耗尽诊断。首轮正常CSV导出前中断，未保存逐请求明细，不补造。限定频率复测不表示高频问题消失。

复现：先在backend执行现有Maven test，再从仓库根运行Python脚本，参数--java <JDK21/bin/java.exe> --work <新临时目录> --out <新证据目录> --clients 10 --warmup 60 --duration 120 --pacing 1。运行产生的教学交易仅在新建私有内存库；初始化兼容转换不代表MySQL全部特性。服务最大堆256MiB、ActiveProcessorCount=4。
