# 风险服务应用回滚与前滚证据

本轮从71b7cd8的风险源码编译旧JAR，在新建私有H2当前22表库中执行当前→旧JAR→当前的风险服务替换，配置和数据库保持一致，其余四服务不降版。isolated-results.json记录旧JAR的SHA256、规则读取、待确认存款保留及后台收敛仅一次的资金证据；不包含MySQL或全应用降版结论。

复现：scripts/verify-exp4-isolated.py --java <JDK21/bin/java.exe> --work <全新临时目录> --out <新证据目录> --rollback --skip-performance。需要本地保留71b7cd8 Git对象、JDK含javac/jar及原有Maven test classpath。程序仅停止其启动的临时风险进程和其他子进程，不操作用户现有服务。
