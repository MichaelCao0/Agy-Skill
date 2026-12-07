# 账号 GPU Dashboard

轻量级单账号 Kubernetes GPU / Job / Coder 工作区监控面板。

## 对照此前规划
- 实现：服务器采集，Mac 通过 Coder 端口转发访问；账号概览、节点分布、Job / workspace、逐卡遥测。
- 实现：近15分钟 GPU 忙碌率、有效采样覆盖率、错误与过期状态。
- 当前不可得：节点总容量、其他用户资源、可调度余量。不能推断节点剩余卡闲置或浪费。
- 后续：持久化卡时统计、管理员聚合指标、日志浏览。第一版不提供任务修改或删除。

## 设计
采用 Anthropic 官方 frontend-design：
https://github.com/anthropics/skills/tree/main/skills/frontend-design

底色 #f3f6fa，内容 #ffffff，文字 #172d45，次级 #596d80，强调 #245ac7，警示 #a34b16。
字体采用 Mac 的 Avenir Next / PingFang SC，数字等宽对齐。标题 30px，正文 15px。
左对齐、最大宽度1320px；一条总览、一组节点行、一张任务表。小屏允许表格横向滚动。

布局：标题 / 更新状态 → GPU忙碌率与资源摘要 → 节点资源 → 可筛选任务 → 展开逐卡详情。
审视：去除无用侧栏、装饰渐变和重复指标卡；资源数字只表达有证据的事实。

## 指标
GPU-Util 是内核执行时间比例，不是峰值算力效率。15分钟指标为有效 GPU 样本平均；每个采样周期逐卡采集。未知样本不作零值。覆盖率是当前成功采集卡数 / Running Pod申请卡数。
Pod卡数是调度资源申请，不等于实测设备数量；按UUID校验且仅采集分配卡。
不将 Pending 申请卡计入运行占卡。Job状态与Pod状态分别保留。节点统计仅包含本账号 Running/Pending且已调度的Pod。
第一版历史只保存在内存，服务重启后重新累计；不宣称已有完整15分钟历史。
